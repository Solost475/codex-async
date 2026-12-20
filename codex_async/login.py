"""Wait for a public post-login page signal from a Windows browser."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import threading
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from .paths import is_windows, is_wsl
from .proc import send_control_request


def add_parser(sub: argparse._SubParsersAction) -> None:
    cmd = sub.add_parser("wait-login", help="Wake the thread when a signed-in browser view appears")
    cmd.add_argument(
        "--url", required=True, help="Expected HTTPS landing URL without query or fragment"
    )
    cmd.add_argument("--login-origin", help="Origin of the login page, if different from --url")
    cmd.add_argument(
        "--marker",
        action="append",
        required=True,
        help="Exact visible accessible name unique to the signed-in page (repeat for all)",
    )
    cmd.add_argument("--browser", choices=("chrome", "msedge"), default="chrome")
    cmd.add_argument(
        "--window", type=int, help="Limit binding to a specific native browser window handle"
    )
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
        name="Browser sign-in",
        wait_ms=0,
        max_chars=500,
    )


def _validate_url(value: str, *, origin: bool = False) -> None:
    if any(c.isspace() or ord(c) < 32 for c in value) or any(c in value for c in "\\?#@"):
        raise ValueError("Use a clean URL without credentials, query parameters or fragments.")
    url = urlsplit(value)
    local = url.hostname in ("localhost", "127.0.0.1", "::1")
    if not url.hostname or not (url.scheme == "https" or (local and url.scheme == "http")):
        raise ValueError("Expected an HTTPS URL (HTTP only on loopback).")
    if url.port == 0 or (origin and url.path not in ("", "/")):
        raise ValueError("Check the port and supply only scheme and host for --login-origin.")


def settings(args: argparse.Namespace) -> dict[str, Any]:
    _validate_url(args.url)
    parsed = urlsplit(args.url)
    origin = args.login_origin or f"{parsed.scheme}://{parsed.netloc}"
    _validate_url(origin, origin=True)
    if not 1 <= args.timeout <= 86400:
        raise ValueError("--timeout must be between 1 and 86400 seconds.")
    if args.window is not None and not 0 < args.window <= 0xFFFFFFFF:
        raise ValueError("Invalid window handle.")
    if any(not label.strip() or len(label) > 160 or not label.isprintable() for label in args.marker):
        raise ValueError("Use a short, non-empty public label for each --marker.")
    return {
        "origin": origin,
        "target": args.url,
        "markers": args.marker,
        "browser": args.browser,
        "window": args.window or 0,
        "timeout": args.timeout,
    }


# Keep browser-specific inputs in the private handoff and process stdin, out of
# shell command lines, the task database, log tails and model notifications.
_BOOTSTRAP = r"""$ErrorActionPreference = "Stop"
try {
    Add-Type -AssemblyName UIAutomationClient, UIAutomationTypes, WindowsBase
    $p = [Console]::In.ReadToEnd() | ConvertFrom-Json
    Add-Type -TypeDefinition $p.source -ReferencedAssemblies UIAutomationClient, UIAutomationTypes, WindowsBase, System.Core
    $watch = [LoginWatcher]::new($p.origin, $p.target, [string[]]$p.markers)
    $status = $watch.Wait($p.browser, $p.window, $p.timeout)
    if ($status -eq 0) { [Console]::WriteLine("READY") }
    exit $status
} catch {
    exit 6
}"""


def command() -> list[str]:
    if is_windows():
        exe = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    elif is_wsl():
        exe = Path(
            shutil.which("powershell.exe")
            or "/mnt/c/Windows/System32/WindowsPowerShell/v1.0/powershell.exe"
        )
    else:
        raise RuntimeError("wait-login requires a Windows desktop with Chrome or Edge.")
    if not exe.is_file():
        raise RuntimeError("Windows PowerShell is unavailable.")
    return [str(exe), "-NoProfile", "-NonInteractive", "-Mta", "-Command", _BOOTSTRAP]


def wait_for_page(proc: subprocess.Popen[bytes], handoff: Path) -> int:
    setup = send_control_request(handoff, {"action": "login_setup"})
    if not setup.get("ok"):
        raise RuntimeError("Login handoff closed before setup.")
    config = setup["settings"]
    source = Path(__file__).with_name("LoginWatcher.cs").read_text(encoding="utf-8")
    assert proc.stdin is not None and proc.stdout is not None
    with proc.stdin:
        proc.stdin.write(json.dumps(dict(config, source=source), ensure_ascii=True).encode("ascii"))
    # A page that is already ready can complete synchronously. Release the
    # foreground caller only once the original browser tab is subscribed.
    with proc.stdout:
        signal = proc.stdout.readline().strip()
        if signal == b"WATCHING":
            send_control_request(handoff, {"action": "started"})
            # Bound a hung accessibility provider as well as the normal UIA deadline.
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


def outcome(code: int | None) -> str:
    return {
        0: "Target page and signed-in controls appeared. Verify the account and session before continuing.",
        2: "Login wait expired. The signed-in page was not confirmed.",
        3: "No matching selected tab. Select the sign-in tab and check the login origin.",
        4: "Several windows match. Specify --window or select a single matching tab.",
        5: "The watched browser window closed.",
    }.get(code, "Browser observation unavailable. Check the session manually.")
