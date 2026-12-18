"""Cross-platform path, native Codex binary resolution, and bounded log reading."""

from __future__ import annotations

import glob
import os
import platform
import re
import shutil
from pathlib import Path
from typing import Optional

_ANSI_RE = re.compile(
    r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\)|[@-Z\\-_])"
)
_SEMVER_RE = re.compile(r"(\d+)\.(\d+)\.(\d+)")


def is_windows() -> bool:
    return os.name == "nt"


def is_wsl() -> bool:
    if is_windows():
        return False
    if os.environ.get("WSL_DISTRO_NAME") or os.environ.get("WSL_INTEROP"):
        return True
    try:
        return "microsoft" in platform.release().lower()
    except Exception:
        return False


def get_codex_home(override: Optional[str] = None) -> Path:
    raw = override or os.environ.get("CODEX_HOME")
    if raw:
        return Path(raw).expanduser().resolve()
    return (Path.home() / ".codex").resolve()


def get_state_dir(
    override: Optional[str] = None,
    codex_home: Optional[str] = None,
) -> Path:
    raw = override or os.environ.get("CODEX_ASYNC_HOME")
    if raw:
        root = Path(raw).expanduser().resolve()
    else:
        root = get_codex_home(codex_home) / "codex-async"
    root.mkdir(parents=True, exist_ok=True)
    (root / "tasks").mkdir(parents=True, exist_ok=True)
    (root / "locks").mkdir(parents=True, exist_ok=True)
    (root / "logs").mkdir(parents=True, exist_ok=True)
    return root


def get_db_path(state_dir: Path) -> Path:
    return state_dir / "state.sqlite"


def get_daemon_socket_path(codex_home: Optional[str] = None) -> Path:
    return get_codex_home(codex_home) / "app-server-control" / "app-server-control.sock"


def _semver_key(path_str: str) -> tuple[int, int, int, str]:
    matches = _SEMVER_RE.findall(path_str)
    if matches:
        major, minor, patch = matches[-1]
        return (int(major), int(minor), int(patch), path_str)
    return (0, 0, 0, path_str)


def _is_windows_interop_path(path_str: str) -> bool:
    low = path_str.lower()
    if low.startswith("/mnt/") and len(low) > 6 and low[6] == "/":
        return True
    return low.endswith((".exe", ".cmd", ".bat", ".ps1"))


def _resolve_npm_native_codex(candidate: Path) -> Optional[Path]:
    """Resolve an npm codex shim/cmd to its underlying native Rust binary if present."""
    try:
        resolved = candidate.resolve()
    except Exception:
        resolved = candidate

    if is_windows():
        if resolved.suffix.lower() == ".exe" and resolved.is_file():
            return resolved
        # Look for sibling node_modules\@openai\codex\node_modules\@openai\codex-win32-*\vendor\*\{bin,codex}\codex.exe
        parent = candidate.parent
        patterns = [
            str(parent / "node_modules" / "@openai" / "codex" / "node_modules" / "@openai" / "codex-win32-*" / "vendor" / "*" / "bin" / "codex.exe"),
            str(parent / "node_modules" / "@openai" / "codex" / "node_modules" / "@openai" / "codex-win32-*" / "vendor" / "*" / "codex" / "codex.exe"),
            str(parent / "node_modules" / "@openai" / "codex" / "vendor" / "*" / "bin" / "codex.exe"),
            str(parent / "node_modules" / "@openai" / "codex" / "vendor" / "*" / "codex" / "codex.exe"),
        ]
        for pat in patterns:
            hits = sorted(glob.glob(pat), key=_semver_key, reverse=True)
            for h in hits:
                p = Path(h)
                if p.is_file():
                    return p
        return None

    # POSIX: if candidate is already an ELF binary (not a JS/shell script), return it.
    if resolved.is_file() and os.access(resolved, os.X_OK):
        try:
            with resolved.open("rb") as f:
                magic = f.read(4)
            if magic == b"\x7fELF" or magic in (
                b"\xcf\xfa\xed\xfe",
                b"\xfe\xed\xfa\xcf",
                b"\xca\xfe\xba\xbe",
            ):
                return resolved
        except OSError:
            pass

    # If npm bin shim (e.g. ~/.nvm/versions/node/vX/bin/codex), find bundled native binary.
    bases = [candidate.parent, candidate.parent.parent, resolved.parent, resolved.parent.parent]
    seen: set[str] = set()
    for base in bases:
        bstr = str(base)
        if bstr in seen:
            continue
        seen.add(bstr)
        for pat in (
            str(base / "lib" / "node_modules" / "@openai" / "codex" / "node_modules" / "@openai" / "codex-*" / "vendor" / "*" / "bin" / "codex"),
            str(base / "lib" / "node_modules" / "@openai" / "codex" / "node_modules" / "@openai" / "codex-*" / "vendor" / "*" / "codex" / "codex"),
            str(base / "node_modules" / "@openai" / "codex-*" / "vendor" / "*" / "bin" / "codex"),
            str(base / "node_modules" / "@openai" / "codex-*" / "vendor" / "*" / "codex" / "codex"),
        ):
            hits = sorted(glob.glob(pat), key=_semver_key, reverse=True)
            for h in hits:
                p = Path(h)
                if p.is_file() and os.access(p, os.X_OK) and not _is_windows_interop_path(str(p)):
                    return p
    return None


def resolve_codex_bin(
    explicit: Optional[str] = None,
    codex_home: Optional[str] = None,
) -> Optional[str]:
    """Resolve the native Codex CLI binary for the current OS (avoiding WSL /mnt/c interop and .cmd quoting traps)."""
    if explicit:
        p = Path(explicit).expanduser()
        if p.is_file():
            return str(p.resolve())
        found = shutil.which(explicit)
        if found:
            return found
        return explicit

    home = Path.home()
    chome = get_codex_home(codex_home)

    if is_windows():
        candidates: list[Path] = []
        env_cli = os.environ.get("CODEX_CLI_PATH")
        if env_cli:
            candidates.append(Path(env_cli))
        for name in ("codex.exe", "codex.cmd", "codex"):
            hit = shutil.which(name)
            if hit:
                candidates.append(Path(hit))
        appdata = os.environ.get("APPDATA")
        if appdata:
            candidates.append(Path(appdata) / "npm" / "codex.cmd")

        # Prefer native .exe first (avoids cmd.exe batch quoting/newline mangling!)
        for cand in candidates:
            native = _resolve_npm_native_codex(cand)
            if native and native.is_file():
                return str(native)

        # Fallback: WindowsApps Desktop bundled codex.exe
        winapps = glob.glob(
            r"C:\Program Files\WindowsApps\OpenAI.Codex_*\app\resources\codex.exe"
        )
        for h in sorted(winapps, key=_semver_key, reverse=True):
            if Path(h).is_file():
                return h

        # Final fallback: .cmd wrapper (never extensionless POSIX npm shim on Windows!)
        for cand in candidates:
            if cand.suffix.lower() == ".cmd" and cand.is_file():
                return str(cand)
            if cand.suffix == "" and cand.with_suffix(".cmd").is_file():
                return str(cand.with_suffix(".cmd"))
        return None

    # POSIX (Linux / macOS / WSL)
    candidates_posix: list[Path] = []
    env_cli = os.environ.get("CODEX_CLI_PATH")
    if env_cli and not _is_windows_interop_path(env_cli):
        candidates_posix.append(Path(env_cli))

    which_codex = shutil.which("codex")
    if which_codex and not _is_windows_interop_path(which_codex):
        candidates_posix.append(Path(which_codex))

    # Search nvm/fnm/volta/mise/asdf native binaries (critical in non-interactive shells!)
    search_globs = [
        str(home / ".nvm" / "versions" / "node" / "*" / "lib" / "node_modules" / "@openai" / "codex" / "node_modules" / "@openai" / "codex-*" / "vendor" / "*" / "bin" / "codex"),
        str(home / ".nvm" / "versions" / "node" / "*" / "bin" / "codex"),
        str(home / ".local" / "share" / "fnm" / "node-versions" / "*" / "installation" / "bin" / "codex"),
        str(home / ".fnm" / "node-versions" / "*" / "installation" / "bin" / "codex"),
        str(home / ".volta" / "bin" / "codex"),
        str(home / ".local" / "share" / "mise" / "installs" / "node" / "*" / "bin" / "codex"),
        str(home / ".asdf" / "installs" / "nodejs" / "*" / "bin" / "codex"),
        str(home / ".npm-global" / "bin" / "codex"),
    ]
    for pat in search_globs:
        for h in sorted(glob.glob(pat), key=_semver_key, reverse=True):
            candidates_posix.append(Path(h))

    # Standard native paths (Linux + macOS Homebrew / Desktop app)
    for std in (
        home / ".local" / "bin" / "codex",
        Path("/opt/homebrew/bin/codex"),
        Path("/usr/local/bin/codex"),
        Path("/usr/bin/codex"),
        Path("/Applications/Codex.app/Contents/Resources/codex"),
        chome / "packages" / "app-server-daemon" / "current" / "bin" / "codex",
    ):
        candidates_posix.append(std)

    daemon_releases = glob.glob(
        str(chome / "packages" / "app-server-daemon" / "releases" / "*" / "codex")
    )
    for h in sorted(daemon_releases, key=_semver_key, reverse=True):
        candidates_posix.append(Path(h))

    # Pass 1: strongly prefer true native ELF/Mach-O binary (zero node/PATH dependency)
    for cand in candidates_posix:
        if _is_windows_interop_path(str(cand)):
            continue
        native = _resolve_npm_native_codex(cand)
        if native and native.is_file() and os.access(native, os.X_OK):
            return str(native)

    # Pass 2: accept any executable non-interop script (e.g. npm bin wrapper)
    for cand in candidates_posix:
        if _is_windows_interop_path(str(cand)):
            continue
        if cand.is_file() and os.access(cand, os.X_OK):
            return str(cand)

    return None


def sanitize_ansi(text: str) -> str:
    return _ANSI_RE.sub("", text)


def truncate_text(text: str, max_chars: int, keep: str = "tail") -> tuple[str, bool]:
    if max_chars <= 0 or len(text) <= max_chars:
        return text, False
    marker = "\n...[truncated]...\n"
    budget = max(32, max_chars - len(marker))
    if keep == "head":
        return text[:budget].rstrip() + marker, True
    if keep == "head_tail":
        head_n = budget // 3
        tail_n = budget - head_n
        return text[:head_n].rstrip() + marker + text[-tail_n:].lstrip(), True
    return marker + text[-budget:].lstrip(), True


def read_bounded_log(
    path: Path,
    tail_lines: int = 30,
    head_lines: int = 0,
    max_chars: int = 2000,
    byte_offset: Optional[int] = None,
    strip_ansi: bool = True,
) -> dict:
    """Efficiently read bounded head/tail/offset slices from arbitrarily large log files."""
    if not path.exists():
        return {"text": "", "size_bytes": 0, "truncated": False}

    size = path.stat().st_size
    if size == 0:
        return {"text": "", "size_bytes": 0, "truncated": False}

    truncated = False
    if byte_offset is not None:
        start = max(0, min(byte_offset, size))
        read_limit = max(max_chars * 4, 8192)
        with path.open("rb") as f:
            f.seek(start)
            raw = f.read(read_limit)
        truncated = (start + len(raw)) < size
        text = raw.decode("utf-8", errors="replace")
    elif head_lines > 0 and tail_lines <= 0:
        read_limit = max(max_chars * 4, 65536)
        with path.open("rb") as f:
            raw = f.read(read_limit)
        text = raw.decode("utf-8", errors="replace")
        lines = text.splitlines()
        if len(lines) > head_lines or len(raw) < size:
            truncated = True
        text = "\n".join(lines[:head_lines])
    else:
        # Read from tail up to 128 KB so huge training logs never exhaust memory
        window = min(size, max(max_chars * 8, 131072))
        with path.open("rb") as f:
            f.seek(size - window)
            raw = f.read(window)
        if window < size:
            truncated = True
        text = raw.decode("utf-8", errors="replace")
        if window < size:
            nl = text.find("\n")
            if nl != -1:
                text = text[nl + 1 :]
        lines = text.splitlines()
        if tail_lines > 0 and len(lines) > tail_lines:
            lines = lines[-tail_lines:]
            truncated = True
        text = "\n".join(lines)

    if strip_ansi:
        text = sanitize_ansi(text)

    keep_mode = "head" if (head_lines > 0 and tail_lines <= 0) else "tail"
    text, did_trunc = truncate_text(text, max_chars=max_chars, keep=keep_mode)
    return {
        "text": text,
        "size_bytes": size,
        "truncated": truncated or did_trunc,
    }


def build_codex_argv(resolved_bin: str, *args: str) -> list[str]:
    """Build argv for invoking codex (or a .py mock binary in cross-platform tests)."""
    if resolved_bin.lower().endswith(".py"):
        import sys

        return [sys.executable, resolved_bin, *args]
    return [resolved_bin, *args]


def format_duration(seconds: Optional[float]) -> str:
    if seconds is None:
        return "-"
    s = max(0.0, float(seconds))
    if s < 60:
        return f"{s:.1f}s"
    m, rem = divmod(int(s), 60)
    if m < 60:
        return f"{m}m{rem:02d}s"
    h, m = divmod(m, 60)
    return f"{h}h{m:02d}m{rem:02d}s"
