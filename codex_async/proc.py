"""Cross-platform detached process spawning, tree termination, and stdin IPC."""

from __future__ import annotations

import base64
import ctypes
import json
import os
import secrets
import signal
import socket
import subprocess
import threading
from pathlib import Path
from typing import Any, Callable, Optional

from .paths import is_windows

# Windows process creation flags
CREATE_NEW_PROCESS_GROUP = 0x00000200
DETACHED_PROCESS = 0x00000008
CREATE_NO_WINDOW = 0x08000000
CREATE_BREAKAWAY_FROM_JOB = 0x01000000

PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
STILL_ACTIVE = 259


def is_pid_alive(pid: Optional[int]) -> bool:
    if not pid or pid <= 0:
        return False
    if is_windows():
        kernel32 = ctypes.windll.kernel32
        kernel32.OpenProcess.restype = ctypes.c_void_p
        handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
        if not handle:
            return False
        try:
            code = ctypes.c_ulong(0)
            ok = kernel32.GetExitCodeProcess(ctypes.c_void_p(handle), ctypes.byref(code))
            return bool(ok and code.value == STILL_ACTIVE)
        finally:
            kernel32.CloseHandle(ctypes.c_void_p(handle))
    else:
        try:
            os.kill(int(pid), 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        except OSError:
            return False
        # Treat Linux zombie processes as dead
        stat_path = Path(f"/proc/{int(pid)}/stat")
        if stat_path.exists():
            try:
                content = stat_path.read_text(encoding="utf-8", errors="ignore")
                rparen = content.rfind(")")
                if rparen != -1:
                    fields = content[rparen + 2 :].split()
                    if fields and fields[0] == "Z":
                        return False
            except OSError:
                pass
        return True


class WindowsJobObject:
    """Minimal Win32 Job Object wrapper for clean child process-tree termination."""

    def __init__(self) -> None:
        self.handle = None
        if not is_windows():
            return
        try:
            kernel32 = ctypes.windll.kernel32
            kernel32.CreateJobObjectW.restype = ctypes.c_void_p
            h = kernel32.CreateJobObjectW(None, None)
            if h:
                self.handle = h
        except Exception:
            self.handle = None

    def assign(self, process_handle: int) -> bool:
        if not is_windows() or not self.handle:
            return False
        try:
            kernel32 = ctypes.windll.kernel32
            kernel32.AssignProcessToJobObject.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
            kernel32.AssignProcessToJobObject.restype = ctypes.c_int
            return bool(kernel32.AssignProcessToJobObject(self.handle, process_handle))
        except Exception:
            return False

    def terminate(self, exit_code: int = 1) -> bool:
        if not is_windows() or not self.handle:
            return False
        try:
            kernel32 = ctypes.windll.kernel32
            kernel32.TerminateJobObject.argtypes = [ctypes.c_void_p, ctypes.c_uint]
            kernel32.TerminateJobObject.restype = ctypes.c_int
            return bool(kernel32.TerminateJobObject(self.handle, exit_code))
        except Exception:
            return False

    def close(self) -> None:
        if is_windows() and self.handle:
            try:
                kernel32 = ctypes.windll.kernel32
                kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
                kernel32.CloseHandle(self.handle)
            except Exception:
                pass
            self.handle = None


def spawn_detached_process(
    argv: list[str],
    *,
    cwd: str,
    env: dict[str, str],
    log_path: Path,
) -> int:
    """Spawn a detached background supervisor that survives parent shell/turn exit."""
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with log_path.open("ab") as log_f:
        if is_windows():
            base_flags = DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP | CREATE_NO_WINDOW
            try:
                proc = subprocess.Popen(
                    argv,
                    cwd=cwd,
                    env=env,
                    stdin=subprocess.DEVNULL,
                    stdout=log_f,
                    stderr=subprocess.STDOUT,
                    creationflags=base_flags | CREATE_BREAKAWAY_FROM_JOB,
                    close_fds=True,
                )
            except OSError:
                proc = subprocess.Popen(
                    argv,
                    cwd=cwd,
                    env=env,
                    stdin=subprocess.DEVNULL,
                    stdout=log_f,
                    stderr=subprocess.STDOUT,
                    creationflags=base_flags,
                    close_fds=True,
                )
            return int(proc.pid)

        proc = subprocess.Popen(
            argv,
            cwd=cwd,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=log_f,
            stderr=subprocess.STDOUT,
            start_new_session=True,
            close_fds=True,
        )
        return int(proc.pid)


def terminate_process_tree(
    pid: Optional[int],
    *,
    pgid: Optional[int] = None,
    grace_sec: float = 3.0,
    force: bool = False,
    job_obj: Optional[WindowsJobObject] = None,
    exited: Optional[threading.Event] = None,
) -> bool:
    """Gracefully then forcefully terminate a process and all its descendants."""
    if not pid and not pgid and not job_obj:
        return False

    if is_windows():
        if not force and pid and is_pid_alive(pid):
            try:
                os.kill(int(pid), signal.CTRL_BREAK_EVENT)
            except Exception:
                pass
            (exited or threading.Event()).wait(max(0.0, grace_sec))

        if job_obj is not None:
            job_obj.terminate(1)

        if pid and is_pid_alive(pid):
            try:
                subprocess.run(
                    ["taskkill", "/PID", str(int(pid)), "/T", "/F"],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=10,
                    creationflags=CREATE_NO_WINDOW,
                )
            except Exception:
                pass
        return not is_pid_alive(pid) if pid else True

    # POSIX: target entire process group (-pgid) so Ray/vLLM/subshell trees exit cleanly
    target_pgid = pgid or pid
    if not force:
        try:
            os.killpg(int(target_pgid), signal.SIGTERM)
        except ProcessLookupError:
            return True
        except PermissionError:
            if pid:
                try:
                    os.kill(int(pid), signal.SIGTERM)
                except OSError:
                    pass
        # The supervisor reaps the leader. Remaining workers may still need SIGKILL.
        (exited or threading.Event()).wait(max(0.0, grace_sec))

    try:
        os.killpg(int(target_pgid), signal.SIGKILL)
    except ProcessLookupError:
        return True
    except PermissionError:
        if pid:
            try:
                os.kill(int(pid), signal.SIGKILL)
            except OSError:
                pass
    return not is_pid_alive(pid) if pid else True


def channel_path(task_dir: Path, name: str) -> Path:
    path = task_dir / f"{name}.sock"
    # macOS limits sun_path to 104 bytes, including the terminator.
    if is_windows() or len(os.fsencode(path)) >= 104:
        return task_dir / f"{name}.json"
    return path


class ControlServer:
    """Lightweight owner-only IPC server for send-input and graceful control."""

    def __init__(
        self,
        task_dir: Path,
        handler: Callable[[dict[str, Any]], dict[str, Any]],
        name: str = "control",
    ) -> None:
        self.task_dir = Path(task_dir)
        self.handler = handler
        self._stop = threading.Event()
        self._sock: Optional[socket.socket] = None
        self._thread: Optional[threading.Thread] = None
        self._token = secrets.token_hex(24)
        self.control_path = channel_path(self.task_dir, name)

    def start(self) -> Path:
        self.task_dir.mkdir(parents=True, exist_ok=True)
        if self.control_path.suffix == ".json":
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            sock.bind(("127.0.0.1", 0))
            sock.listen(8)
            port = sock.getsockname()[1]
            self._sock = sock
            descriptor = os.open(self.control_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(descriptor, "w", encoding="utf-8") as target:
                json.dump({"host": "127.0.0.1", "port": port, "token": self._token}, target)
        else:
            if self.control_path.exists():
                try:
                    self.control_path.unlink()
                except OSError:
                    pass
            sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            sock.bind(str(self.control_path))
            os.chmod(self.control_path, 0o600)
            sock.listen(8)
            self._sock = sock

        self._thread = threading.Thread(target=self._serve_loop, daemon=True)
        self._thread.start()
        return self.control_path

    def _serve_loop(self) -> None:
        listener = self._sock
        assert listener is not None
        while not self._stop.is_set():
            try:
                conn, _ = listener.accept()
            except OSError:
                break
            try:
                conn.settimeout(5.0)
                buf = bytearray()
                while len(buf) < 1024 * 1024:
                    chunk = conn.recv(4096)
                    if not chunk:
                        break
                    buf.extend(chunk)
                    if b"\n" in chunk:
                        break
                line = buf.split(b"\n", 1)[0].decode("utf-8", errors="replace")
                req = json.loads(line) if line else {}
                if self.control_path.suffix == ".json" and req.get("token") != self._token:
                    resp = {"ok": False, "error": "unauthorized"}
                else:
                    resp = self.handler(req)
                conn.sendall((json.dumps(resp) + "\n").encode("utf-8"))
            except Exception as exc:
                try:
                    conn.sendall((json.dumps({"ok": False, "error": str(exc)}) + "\n").encode("utf-8"))
                except Exception:
                    pass
            finally:
                try:
                    conn.close()
                except Exception:
                    pass

    def stop(self) -> None:
        self._stop.set()
        if self._sock is not None:
            try:
                self._sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                self._sock.close()
            except Exception:
                pass
            self._sock = None
        if self.control_path.exists():
            try:
                self.control_path.unlink()
            except OSError:
                pass


def send_control_request(
    control_path: Path,
    payload: dict[str, Any],
    timeout: float = 5.0,
) -> dict[str, Any]:
    path = Path(control_path)
    if not path.exists():
        return {"ok": False, "error": "task control channel not available (task may have exited)"}

    req = dict(payload)
    sock: Optional[socket.socket] = None
    try:
        if path.suffix == ".json":
            info = json.loads(path.read_text(encoding="utf-8"))
            req["token"] = info["token"]
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            sock.settimeout(timeout)
            sock.connect((info["host"], int(info["port"])))
        else:
            sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            sock.settimeout(timeout)
            sock.connect(str(path))

        sock.sendall((json.dumps(req) + "\n").encode("utf-8"))
        buf = bytearray()
        while len(buf) < 1024 * 1024:
            chunk = sock.recv(4096)
            if not chunk:
                break
            buf.extend(chunk)
            if b"\n" in chunk:
                break
        line = buf.split(b"\n", 1)[0].decode("utf-8", errors="replace")
        return json.loads(line) if line else {"ok": False, "error": "empty response"}
    except Exception as exc:
        return {"ok": False, "error": str(exc)}
    finally:
        if sock is not None:
            try:
                sock.close()
            except Exception:
                pass


def encode_input_bytes(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


def decode_input_bytes(b64_text: str) -> bytes:
    return base64.b64decode(b64_text.encode("ascii"))
