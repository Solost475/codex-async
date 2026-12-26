"""Local Codex App Server RPC over the CLI's WebSocket byte proxy."""

from __future__ import annotations

import base64
import hashlib
import http.client
import json
import os
import struct
import subprocess
import threading
import time
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from typing import Any, BinaryIO

from . import __version__
from .paths import build_codex_argv, get_codex_home, is_windows
from .proc import CREATE_NO_WINDOW, spawn_detached_process

_MAX_MESSAGE = 8 * 1024 * 1024
_WEBSOCKET_GUID = b"258EAFA5-E914-47DA-95CA-C5AB0DC85B11"


class Rejected(Exception):
    """The server explicitly rejected an RPC."""


class Offline(OSError):
    """The proxy could not connect to the local control socket."""


class Unconfirmed(Exception):
    """The request may already have started a turn. Never retry it blindly."""


class AppServer:
    """One short-lived, local connection, with one outstanding request at a time."""

    def __init__(self, reader: BinaryIO, writer: BinaryIO):
        self.reader = reader
        self.writer = writer
        self.request_id = 0

    def initialize(self) -> None:
        key = base64.b64encode(os.urandom(16))
        self.writer.write(
            b"GET / HTTP/1.1\r\nHost: localhost\r\nUpgrade: websocket\r\n"
            b"Connection: Upgrade\r\nSec-WebSocket-Version: 13\r\n"
            b"Sec-WebSocket-Key: " + key + b"\r\n\r\n"
        )
        self.writer.flush()
        status = self.reader.readline(1024).split()
        if not status:
            raise Offline("No response from the local App Server")
        if status[1:2] != [b"101"]:
            raise OSError("App Server WebSocket upgrade failed")
        headers = http.client.parse_headers(self.reader)
        expected = base64.b64encode(hashlib.sha1(key + _WEBSOCKET_GUID).digest()).decode()
        if headers.get("Sec-WebSocket-Accept") != expected:
            raise OSError("Invalid App Server handshake")
        self.call("initialize", {"clientInfo": {"name": "codex_async", "version": __version__}})
        self._send(1, b'{"method":"initialized","params":{}}')

    def _send(self, opcode: int, data: bytes) -> None:
        # RFC 6455 requires client masking even for local WebSocket connections.
        size = len(data)
        if size < 126:
            length = bytes([128 | size])
        elif size <= 65535:
            length = b"\xfe" + struct.pack("!H", size)
        else:
            length = b"\xff" + struct.pack("!Q", size)
        mask = os.urandom(4)
        masked = bytes(b ^ mask[i % 4] for i, b in enumerate(data))
        self.writer.write(bytes([128 | opcode]) + length + mask + masked)
        self.writer.flush()

    def _read(self, size: int) -> bytes:
        data = self.reader.read(size)
        if len(data) != size:
            raise OSError("App Server disconnected")
        return data

    def _receive(self) -> dict[str, Any]:
        data = bytearray()
        while True:
            flags, size = self._read(2)
            opcode = flags & 15
            if flags & 112 or size & 128 or opcode == 8:
                raise OSError("Invalid or closed App Server stream")
            if size in (126, 127):
                size = int.from_bytes(self._read(2 if size == 126 else 8), "big")
            if size > _MAX_MESSAGE - len(data):
                raise OSError("App Server response too large")
            body = self._read(size)
            if opcode == 9:
                self._send(10, body)
                continue
            if opcode == 10:
                continue
            if opcode not in (0, 1):
                raise OSError("Unexpected App Server message type")
            data.extend(body)
            if flags & 128:
                return json.loads(data)

    def call(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        self.request_id += 1
        request = {"method": method, "id": self.request_id, "params": params}
        self._send(1, json.dumps(request, ensure_ascii=False).encode())
        while True:
            response = self._receive()
            if response.get("id") != self.request_id or "method" in response:
                continue
            if "error" in response:
                raise Rejected(f"{method} rejected: {response['error'].get('code')}")
            return response["result"]

    def deliver(self, thread_id: str, message: str) -> str:
        # Resume only when needed. A live Desktop turn may already own the thread.
        params: dict[str, Any] = {"limit": 100}
        while True:
            page = self.call("thread/loaded/list", params)
            if thread_id in page["data"]:
                break
            if not page.get("nextCursor"):
                self.call("thread/resume", {"threadId": thread_id, "excludeTurns": True})
                break
            params["cursor"] = page["nextCursor"]

        try:
            response = self.call(
                "turn/start",
                {
                    "threadId": thread_id,
                    "input": [],
                    "toolOutput": {
                        "namespace": "codex_async",
                        "name": "task_notification",
                        "output": message,
                    },
                },
            )
            return response["turn"]["id"]
        except Rejected:
            raise
        except Exception as exc:
            raise Unconfirmed(f"turn/start acknowledgement lost ({type(exc).__name__})") from exc


@contextmanager
def _proxy(codex_bin: str, codex_home: str | None, timeout: float) -> Iterator[AppServer]:
    """Let the native CLI locate its control socket, including on Windows."""
    env = dict(os.environ, CODEX_HOME=str(get_codex_home(codex_home)))
    with subprocess.Popen(
        build_codex_argv(codex_bin, "app-server", "proxy"),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        env=env,
        creationflags=CREATE_NO_WINDOW if is_windows() else 0,
    ) as proxy:
        assert proxy.stdout is not None and proxy.stdin is not None
        timer = threading.Timer(timeout, proxy.kill)
        timer.start()
        try:
            client = AppServer(proxy.stdout, proxy.stdin)
            client.initialize()
            yield client
        finally:
            timer.cancel()
            proxy.kill()


def _start_local(codex_bin: str, codex_home: str | None) -> None:
    """Recreate the local-only listener after shutdown/reboot, without a startup service."""
    home = get_codex_home(codex_home)
    env = dict(os.environ, CODEX_HOME=str(home))
    for key in ("CODEX_THREAD_ID", "CODEX_SESSION_ID", "CODEX_TOOL_CALL_ID"):
        env.pop(key, None)
    spawn_detached_process(
        build_codex_argv(codex_bin, "app-server", "--listen", "unix://"),
        cwd=str(home.parent),
        env=env,
        log_path=home / "codex-async" / "logs" / "app-server.log",
    )


@contextmanager
def connect(
    codex_bin: str, codex_home: str | None, timeout: float = 12.0, *, autostart: bool = False,
) -> Iterator[AppServer]:
    # Retry only the initial connection. Never replay a submitted turn on a lost acknowledgement.
    with ExitStack() as stack:
        try:
            client = stack.enter_context(_proxy(codex_bin, codex_home, timeout))
        except (Offline, BrokenPipeError):
            if not autostart:
                raise
            _start_local(codex_bin, codex_home)
            delays = (0.3, 0.8, 2.0)
            for attempt, delay in enumerate(delays, 1):
                time.sleep(delay)
                try:
                    client = stack.enter_context(_proxy(codex_bin, codex_home, timeout))
                    break
                except (Offline, BrokenPipeError):
                    if attempt == len(delays):
                        raise
        yield client
