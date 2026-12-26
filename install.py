#!/usr/bin/env python3
"""Zero-dependency cross-platform installer/uninstaller for codex-async (Linux, macOS, WSL, Windows)."""

from __future__ import annotations

import argparse
import os
import shutil
import stat
import subprocess
import sys
from pathlib import Path

from codex_async.integration import configure_card, install_skill, instructions_path, uninstall_skill
from codex_async.paths import get_state_dir

REPO_ROOT = Path(__file__).resolve().parent
PKG_SRC = REPO_ROOT / "codex_async"


def _is_windows() -> bool:
    return os.name == "nt"


def _get_codex_home(override: str | None) -> Path:
    raw = override or os.environ.get("CODEX_HOME")
    if raw:
        return Path(raw).expanduser().resolve()
    return (Path.home() / ".codex").resolve()


def _default_bin_dir() -> Path:
    return (Path.home() / ".local" / "bin").resolve()


def _install_local(
    codex_home: Path, bin_dir: Path, python_exe: str, *, guidance: bool = True, card: bool = True,
) -> int:
    app_root = codex_home / "codex-async" / "app"
    pkg_dst = app_root / "codex_async"
    if pkg_dst.exists():
        shutil.rmtree(pkg_dst)
    app_root.mkdir(parents=True, exist_ok=True)
    shutil.copytree(
        PKG_SRC,
        pkg_dst,
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "*.pyo"),
    )

    bin_dir.mkdir(parents=True, exist_ok=True)
    if _is_windows():
        cmd_path = bin_dir / "codex-async.cmd"
        cmd_body = (
            "@echo off\r\n"
            "setlocal\r\n"
            f'set "PYTHONPATH={app_root};%PYTHONPATH%"\r\n'
            f'"{python_exe}" -m codex_async.cli %*\r\n'
            "exit /b %ERRORLEVEL%\r\n"
        )
        cmd_path.write_text(cmd_body, encoding="utf-8")
        launcher_desc = str(cmd_path)
    else:
        sh_path = bin_dir / "codex-async"
        sh_body = (
            "#!/usr/bin/env sh\n"
            f'export PYTHONPATH="{app_root}${{PYTHONPATH:+:$PYTHONPATH}}"\n'
            f'exec "{python_exe}" -m codex_async.cli "$@"\n'
        )
        sh_path.write_text(sh_body, encoding="utf-8")
        sh_path.chmod(sh_path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
        launcher_desc = str(sh_path)

    skill_dst = install_skill(codex_home, guidance=guidance)
    configure_card(
        codex_home, enabled=card, script=pkg_dst / "card.py", python=python_exe,
        state_dir=get_state_dir(codex_home=str(codex_home)),
    )

    print(f"[codex-async] Installed package -> {pkg_dst}")
    print(f"[codex-async] Installed CLI     -> {launcher_desc}")
    print(f"[codex-async] Installed Skill   -> {skill_dst}")

    if guidance:
        print(f"[codex-async] Default handoff guidance for new sessions -> {instructions_path(codex_home)}")

    path_entries = [os.path.normcase(os.path.normpath(p)) for p in os.environ.get("PATH", "").split(os.pathsep) if p]
    if os.path.normcase(os.path.normpath(str(bin_dir))) not in path_entries:
        print(f"\n[note] `{bin_dir}` is not currently in your PATH.")
        if _is_windows():
            print(f'       Add it with PowerShell: [Environment]::SetEnvironmentVariable("Path", "$env:Path;{bin_dir}", "User")')
        else:
            print(f'       Add it to ~/.bashrc or ~/.zshrc: export PATH="{bin_dir}:$PATH"')

    print("\nRunning `codex-async doctor`...", flush=True)
    env = os.environ.copy()
    env["PYTHONPATH"] = str(app_root) + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    env["CODEX_HOME"] = str(codex_home)
    subprocess.run([python_exe, "-m", "codex_async.cli", "doctor"], env=env, check=False)
    return 0


def _uninstall_local(codex_home: Path, bin_dir: Path, purge: bool) -> int:
    app_root = codex_home / "codex-async" / "app"
    uninstall_skill(codex_home)
    launchers = [bin_dir / "codex-async.cmd", bin_dir / "codex-async"]

    for p in launchers:
        if p.exists():
            p.unlink()
            print(f"[codex-async] Removed launcher -> {p}")
    if app_root.exists():
        shutil.rmtree(app_root)
        print(f"[codex-async] Removed package  -> {app_root}")
    if purge:
        state_root = codex_home / "codex-async"
        if state_root.exists():
            shutil.rmtree(state_root)
            print(f"[codex-async] Purged state     -> {state_root}")
    return 0


def _win_to_wsl_path(path: Path) -> str:
    s = str(path.resolve())
    if len(s) >= 2 and s[1] == ":":
        drive = s[0].lower()
        rest = s[2:].replace("\\", "/")
        return f"/mnt/{drive}{rest}"
    return s.replace("\\", "/")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Install or uninstall codex-async locally (and optionally in WSL).")
    parser.add_argument("--codex-home", default=None, help="Override CODEX_HOME (default: ~/.codex)")
    parser.add_argument("--bin-dir", default=None, help="Directory for CLI launcher (default: ~/.local/bin)")
    parser.add_argument("--python", default=sys.executable, help="Python 3.10+ interpreter to bind into launcher")
    parser.add_argument("--uninstall", action="store_true", help="Uninstall codex-async")
    parser.add_argument("--no-guidance", action="store_true", help="Install the CLI and skill without the user-level handoff preference")
    parser.add_argument("--no-card", action="store_true", help="Skip the local MCP progress card")
    parser.add_argument("--purge", action="store_true", help="With --uninstall, also delete task history & logs")
    parser.add_argument("--wsl", action="store_true", help="On Windows, also run installer inside default WSL distro")
    parser.add_argument("--wsl-distro", default=None, help="Specific WSL distro name for --wsl")
    args = parser.parse_args(argv)

    if sys.version_info < (3, 10):
        print("Error: codex-async requires Python 3.10 or newer.", file=sys.stderr)
        return 1

    codex_home = _get_codex_home(args.codex_home)
    bin_dir = Path(args.bin_dir).expanduser().resolve() if args.bin_dir else _default_bin_dir()

    rc = (
        _uninstall_local(codex_home, bin_dir, purge=args.purge)
        if args.uninstall
        else _install_local(codex_home, bin_dir, python_exe=args.python,
                            guidance=not args.no_guidance, card=not args.no_card)
    )

    if args.wsl and _is_windows():
        import shlex

        wsl_script = _win_to_wsl_path(Path(__file__))
        wsl_cmd = ["wsl"]
        if args.wsl_distro:
            wsl_cmd.extend(["-d", args.wsl_distro])
        inner = ["python3", wsl_script]
        if args.uninstall:
            inner.append("--uninstall")
        if args.purge:
            inner.append("--purge")
        if args.no_guidance:
            inner.append("--no-guidance")
        if args.no_card:
            inner.append("--no-card")
        inner_shell = " ".join(shlex.quote(part) for part in inner)
        wsl_cmd.extend(["-e", "bash", "-lc", inner_shell])
        print(f"\n[codex-async] Syncing into WSL: {inner_shell}", flush=True)
        res = subprocess.run(wsl_cmd, check=False)
        if res.returncode != 0:
            return res.returncode

    return rc


if __name__ == "__main__":
    raise SystemExit(main())
