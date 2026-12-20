"""Arm one private completion signal before handing a step to the user."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from .paths import is_windows, is_wsl
from .proc import send_control_request

NAMES = {
    "login": "Browser sign-in",
    "page": "Browser page change",
    "window": "Desktop window change",
    "file": "File save",
    "process": "Process exit",
}


def add_parser(sub: argparse._SubParsersAction) -> None:
    login = sub.add_parser("wait-login", help="Resume when a signed-in browser view appears")
    login.add_argument("--login-origin", help="Origin of the login page, if different from --url")

    wait = sub.add_parser("wait-for", help="Resume on a file, process, browser or desktop event")
    wait.add_argument("--file", help="Wait for a new or updated nonempty regular file")
    wait.add_argument("--pid", type=int, help="Wait for an existing local process to exit")
    wait.add_argument("--from-origin", dest="login_origin", help="Starting origin before navigation")

    for cmd in (login, wait):
        cmd.add_argument(
            "--url", required=cmd is login, help="Expected HTTPS URL without query or fragment"
        )
        cmd.add_argument(
            "--marker",
            action="append",
            required=cmd is login,
            help="Exact visible control name (repeat to require all)",
        )
        cmd.add_argument(
            "--browser", choices=("chrome", "msedge"), help="Browser for --url (default: chrome)"
        )
        cmd.add_argument("--window", type=int, help="Native Windows window handle")
        cmd.add_argument(
            "--timeout", type=int, default=900, help="Stop waiting after N seconds (default: 900)"
        )
        cmd.add_argument("--thread", help="Thread to resume (default: CODEX_THREAD_ID)")
        cmd.add_argument("--no-wake", action="store_true", help="Record the result locally only")
        cmd.add_argument("--json", action="store_true")
        cmd.set_defaults(
            daemon=False,
            notify_timeout=None,
            batch=None,
            cwd=None,
            name="",
            wait_ms=0,
            max_chars=500,
            file=None,
            pid=None,
        )


def _validate_url(value: str, *, origin: bool = False) -> None:
    if any(c.isspace() or ord(c) < 32 for c in value) or any(c in value for c in "\\?#@"):
        raise ValueError("Use a clean URL without credentials, query parameters or fragments.")
    url = urlsplit(value)
    local = url.hostname in ("localhost", "127.0.0.1", "::1")
    if not url.hostname or not (url.scheme == "https" or (local and url.scheme == "http")):
        raise ValueError("Expected an HTTPS URL (HTTP only on loopback).")
    if url.port == 0 or (origin and url.path not in ("", "/")):
        raise ValueError("Check the port and supply only scheme and host for the starting origin.")


def settings(args: argparse.Namespace) -> dict[str, Any]:
    if not 1 <= args.timeout <= 86400:
        raise ValueError("--timeout must be between 1 and 86400 seconds.")
    if args.file is not None or args.pid is not None:
        if (args.file is not None and args.pid is not None) or any(
            v is not None for v in (args.url, args.window, args.browser, args.marker, args.login_origin)
        ):
            raise ValueError("Choose one completion signal per wait.")
        if args.pid is not None:
            if not 0 < args.pid <= 0x7FFFFFFF:
                raise ValueError("Invalid process ID.")
            return {"kind": "process", "pid": args.pid, "timeout": args.timeout}
        path = Path(args.file).expanduser().absolute()
        if not path.parent.is_dir() or path.is_symlink() or (path.exists() and not path.is_file()):
            raise ValueError("Choose a regular file in an existing directory.")
        path = path.parent.resolve() / path.name
        return {"kind": "file", "path": str(path), "timeout": args.timeout}

    if args.window is not None and not 0 < args.window <= 0xFFFFFFFF:
        raise ValueError("Invalid window handle.")
    if not args.marker or any(
        not s.strip() or len(s) > 160 or not s.isprintable() for s in args.marker
    ):
        raise ValueError("Use at least one short, non-empty public --marker for a page or window.")
    if args.url:
        _validate_url(args.url)
        parsed = urlsplit(args.url)
        origin = args.login_origin or f"{parsed.scheme}://{parsed.netloc}"
        _validate_url(origin, origin=True)
        kind = "login" if args.subcommand == "wait-login" else "page"
    else:
        if not args.window or args.login_origin or args.browser:
            raise ValueError("Supply --url for a browser or --window for a desktop control.")
        origin = None
        kind = "window"
    return {
        "kind": kind,
        "origin": origin,
        "target": args.url,
        "markers": args.marker,
        "browser": args.browser or "chrome",
        "window": args.window or 0,
        "timeout": args.timeout,
    }


# Only static bootstrap code is exposed on the observer's command line.
_BOOTSTRAP = r"""$ErrorActionPreference = "Stop"
try {
    $p = [Console]::In.ReadToEnd() | ConvertFrom-Json
    if ($p.kind -eq 'file') {
        Add-Type -TypeDefinition $p.source
        $status = [FileWatcher]::Wait($p.path, $p.timeout)
    } else {
        Add-Type -AssemblyName UIAutomationClient, UIAutomationTypes, WindowsBase
        Add-Type -TypeDefinition $p.source -ReferencedAssemblies UIAutomationClient, UIAutomationTypes, WindowsBase, System.Core
        $watch = [LoginWatcher]::new($p.origin, $p.target, [string[]]$p.markers)
        $status = $watch.Wait($p.browser, $p.window, $p.timeout, ($p.kind -eq 'login'))
    }
    if ($status -eq 0) { [Console]::WriteLine("READY") }
    exit $status
} catch {
    exit 6
}"""


def _windows_file(config: dict[str, Any]) -> bool:
    # Windows-side writes to a mounted drive need Windows filesystem events.
    path = Path(config["path"])
    return is_windows() or (
        is_wsl()
        and len(path.parts) > 2
        and path.parts[1] == "mnt"
        and len(path.parts[2]) == 1
        and path.parts[2].isalpha()
    )


def command(config: dict[str, Any]) -> list[str]:
    if config["kind"] == "process" or (config["kind"] == "file" and not _windows_file(config)):
        return [sys.executable, "-m", "codex_async.local_events"]
    if is_windows():
        exe = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    elif is_wsl():
        exe = Path(
            shutil.which("powershell.exe")
            or "/mnt/c/Windows/System32/WindowsPowerShell/v1.0/powershell.exe"
        )
    else:
        raise RuntimeError("Browser and window signals require a Windows desktop.")
    if not exe.is_file():
        raise RuntimeError("Windows PowerShell is unavailable.")
    return [str(exe), "-NoProfile", "-NonInteractive", "-Mta", "-Command", _BOOTSTRAP]


def wait_for_signal(proc: subprocess.Popen[bytes], channel: Path, config: dict[str, Any]) -> int:
    """Keep the target in private IPC. Logs and SQLite only record the signal kind."""
    config = config.copy()
    if config["kind"] in ("login", "page", "window"):
        config["source"] = Path(__file__).with_name("LoginWatcher.cs").read_text(encoding="utf-8")
    elif config["kind"] == "file" and _windows_file(config):
        if not is_windows():
            config["path"] = subprocess.check_output(
                ["wslpath", "-w", config["path"]], text=True
            ).strip()
        config["source"] = Path(__file__).with_name("FileWatcher.cs").read_text(encoding="utf-8")
    assert proc.stdin is not None and proc.stdout is not None
    with proc.stdin:
        proc.stdin.write(json.dumps(config, ensure_ascii=True).encode("ascii"))
    with proc.stdout:
        signal = proc.stdout.readline().strip()
        if signal == b"WATCHING":
            send_control_request(channel, {"action": "started"})
            watchdog = threading.Timer(config["timeout"] + 5, proc.kill)
            watchdog.start()
            try:
                signal = proc.stdout.readline().strip()
            finally:
                watchdog.cancel()
    code = proc.wait()
    if code == 0 and signal != b"READY":
        return 6
    return code


def outcome(kind: str, code: int | None) -> str:
    if code == 0:
        return {
            "login": "Target page and signed-in controls appeared. Verify the account and session before continuing.",
            "page": "The original tab now shows the requested page and controls.",
            "window": "The selected window now shows the requested controls.",
            "file": "The specified file was created or updated and settled. Verify the saved artifact.",
            "process": "The watched process exited. Verify its outcome before continuing.",
        }[kind]
    if code == 2:
        return (
            "Login wait expired. The signed-in page was not confirmed."
            if kind == "login"
            else "Wait expired before the requested signal."
        )
    return {
        3: "No matching browser tab or window.",
        4: "Several windows match. Specify --window or select a single matching tab.",
        5: "The watched target closed or disappeared.",
        7: "The control was already present. Verify the current state or choose a new marker.",
    }.get(code, "Observation unavailable. Check the result manually.")
