"""Install the Codex skill and a small, reversible user-level handoff preference."""

from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import warnings
from pathlib import Path

from .paths import build_codex_argv, resolve_codex_bin

SKILL = Path(__file__).parent / "skill_template" / "SKILL.md"
START = b"<!-- codex-async:handoff -->"
END = b"<!-- /codex-async:handoff -->"
LEGACY_GUIDANCE = b"\n".join(
    (
        START,
        b"Before asking the user to reply when a manual step is done, use the codex-async skill "
        b"to watch for a reliable completion signal when available. Verify the result in the "
        b"original conversation. Ask directly if the signal is unavailable or a decision or "
        b"explicit approval is required.",
        END,
        b"",
    )
)
PREVIOUS_REPORTING = (
    "Treat codex-async result NUMBER as an internal receipt. Run that command once in "
    "the original thread and continue silently. Skip launch, waiting and receipt replies. "
    "For codex-async work, report only newly verified milestones, one short line each "
    "prefixed with ✅. Give one summary after all requested results are verified."
)
PREVIOUS_GUIDANCE = LEGACY_GUIDANCE.replace(END, PREVIOUS_REPORTING.encode() + b"\n" + END)
REPORTING_06 = (
    "Treat codex-async result NUMBER as an internal receipt. Run it once in the original thread. "
    "Use the codex-async skill for multi-stage work. Advance automatically after verification, "
    "update the local ✅ checklist silently, and notify the user only when their input is needed. "
    "Answer direct questions. Give one summary when the full objective is complete."
)
GUIDANCE_06 = LEGACY_GUIDANCE.replace(END, REPORTING_06.encode() + b"\n" + END)
REPORTING = (
    "Treat codex-async result NUMBER as an internal receipt. Run it once in the original thread. "
    "Use the codex-async skill for long or multi-stage work. Show the live ✅ checklist once with "
    "codex_async.show_progress when available. Advance automatically after verification. "
    "Keep the same checklist, skip progress messages and interrupt only for required user input. "
    "Answer direct questions. Give one summary when the full objective is complete."
)
GUIDANCE = LEGACY_GUIDANCE.replace(END, REPORTING.encode() + b"\n" + END)


def instructions_path(home: Path) -> Path:
    override = home / "AGENTS.override.md"
    if override.is_file() and override.read_bytes().strip():
        return override
    return home / "AGENTS.md"


def _block(data: bytes) -> bytes:
    # A file created by the installer starts with the block. For existing files
    # include our own separator so uninstall restores even an empty file exactly.
    newline = b"\r\n" if b"\r\n" in data else b"\n"
    return GUIDANCE.replace(b"\n", newline)


def guidance_installed(home: Path) -> bool:
    path = instructions_path(home)
    if not path.is_file():
        return False
    data = path.read_bytes()
    return _block(data) in data


def _set_guidance(path: Path, enabled: bool) -> None:
    if path.is_symlink():
        if enabled:
            raise ValueError(f"Linked instruction file {path}. Use --no-guidance for skill-only setup.")
        return
    exists = path.exists()
    data = path.read_bytes() if exists else b""
    block = _block(data)
    newline = b"\r\n" if b"\r\n" in data else b"\n"
    prior = (g.replace(b"\n", newline) for g in (GUIDANCE_06, PREVIOUS_GUIDANCE, LEGACY_GUIDANCE))
    legacy = next((g for g in prior if g in data), None)
    separator = newline * 2
    if enabled:
        if block in data:
            return
        if legacy:
            replacement = data.replace(legacy, block, 1)
        elif START in data or END in data:
            raise ValueError(
                f"Customized codex-async instructions in {path}. Review them before reinstalling."
            )
        else:
            replacement = data + (separator if exists else b"") + block
    elif block in data or legacy:
        if block not in data:
            block = legacy
        if data == block:
            path.unlink()
            return
        inserted = separator + block if separator + block in data else block
        replacement = data.replace(inserted, b"", 1)
    else:
        return

    # Stage next to the file for atomic replacement. Preserve user edits and mode.
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as temp:
        staged = Path(temp.name)
    try:
        staged.write_bytes(replacement)
        if exists:
            staged.chmod(stat.S_IMODE(path.stat().st_mode))
        if path.exists() != exists or (exists and path.read_bytes() != data):
            raise RuntimeError(f"Instructions changed during setup. Please retry: {path}")
        os.replace(staged, path)
    finally:
        staged.unlink(missing_ok=True)


def _remove_guidance(home: Path) -> None:
    # The user may have switched override files since the original installation.
    for filename in ("AGENTS.md", "AGENTS.override.md"):
        _set_guidance(home / filename, False)


def card_registered(home: Path) -> bool:
    config = home / "config.toml"
    return config.exists() and b"[mcp_servers.codex_async]" in config.read_bytes()


def configure_card(
    home: Path, *, enabled: bool, script: Path | None = None, python: str = sys.executable,
    state_dir: Path | None = None,
) -> bool:
    """Use Codex's config writer and only replace or remove our own registration."""
    marker = home / "codex-async" / "progress-server.json"
    if not enabled and not marker.exists():
        return False
    cli = resolve_codex_bin(codex_home=str(home))
    if not cli:
        warnings.warn("Codex CLI unavailable. Reinstall once Codex is available to register the card.")
        return False

    def mcp(*args: str) -> str:
        completed = subprocess.run(
            build_codex_argv(cli, "mcp", *args), cwd=home, env=dict(os.environ, CODEX_HOME=str(home)),
            capture_output=True, stdin=subprocess.DEVNULL, timeout=10, check=True, encoding="utf-8",
        )
        return completed.stdout

    try:
        config = home / "config.toml"
        current = None
        if config.is_file() and b"codex_async" in config.read_bytes():
            current = json.loads(mcp("get", "codex_async", "--json"))
        if current and (not marker.exists() or current != json.loads(marker.read_text(encoding="utf-8"))):
            warnings.warn("Preserving an existing or edited codex_async MCP registration.")
            return False
        if not enabled:
            if current:
                mcp("remove", "codex_async")
            marker.unlink(missing_ok=True)
            return False
        entry = script or Path(__file__).with_name("card.py")
        args = ["-I", str(entry.resolve()), str(state_dir or home / "codex-async")]
        if current and current["transport"]["command"] == python and current["transport"]["args"] == args:
            return True
        mcp("add", "codex_async", "--", python, *args)
        registration = json.loads(mcp("get", "codex_async", "--json"))
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text(json.dumps(registration), encoding="utf-8")
        return True
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        warnings.warn(f"Could not configure the local progress card ({type(exc).__name__}).")
        return False


def install_skill(home: Path, *, guidance: bool = True) -> Path:
    dest = home / "skills" / "codex-async" / "SKILL.md"
    dest.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(SKILL, dest)
    if guidance:
        _set_guidance(instructions_path(home), True)
    else:
        _remove_guidance(home)
    return dest


def uninstall_skill(home: Path) -> None:
    configure_card(home, enabled=False)
    _remove_guidance(home)
    dest = home / "skills" / "codex-async" / "SKILL.md"
    if dest.is_file() and not dest.is_symlink() and dest.read_bytes() == SKILL.read_bytes():
        dest.unlink()
        if not any(dest.parent.iterdir()):
            dest.parent.rmdir()
