"""Single-use native file and process listeners. The supervisor owns cancellation."""

from __future__ import annotations

import ctypes
import json
import os
import select
import stat
import struct
import sys
import time
from contextlib import closing, contextmanager
from pathlib import Path
from typing import Callable, Iterator

SETTLE = 0.5


def _armed() -> None:
    print("WATCHING", flush=True)


def wait_for_exit(pid: int, timeout: int) -> bool:
    # Hold an OS reference so a reused PID cannot redirect the wait.
    if sys.platform == "win32":
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.OpenProcess.restype = ctypes.c_void_p
        handle = ctypes.c_void_p(kernel.OpenProcess(0x00100000, False, pid))  # SYNCHRONIZE
        if not handle:
            raise OSError("Cannot open process for synchronization")
        try:
            _armed()
            result = kernel.WaitForSingleObject(handle, timeout * 1000)
            if result not in (0, 258):
                raise OSError("Process wait failed")
            return result == 0
        finally:
            kernel.CloseHandle(handle)
    if hasattr(os, "pidfd_open"):
        fd = os.pidfd_open(pid)
        try:
            _armed()
            return bool(select.select([fd], [], [], timeout)[0])
        finally:
            os.close(fd)
    with closing(select.kqueue()) as queue:
        change = select.kevent(
            pid,
            filter=select.KQ_FILTER_PROC,
            flags=select.KQ_EV_ADD | select.KQ_EV_ONESHOT,
            fflags=select.KQ_NOTE_EXIT,
        )
        queue.control([change], 0, 0)
        _armed()
        events = queue.control(None, 1, timeout)
        return any(e.fflags & select.KQ_NOTE_EXIT for e in events)


def _stamp(path: Path) -> tuple[int, ...] | None:
    try:
        current = path.lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(current.st_mode) or current.st_size == 0:
        return None
    return current.st_dev, current.st_ino, current.st_size, current.st_mtime_ns


@contextmanager
def _linux_changes(path: Path) -> Iterator[Callable[[float], bool]]:
    # Watch the parent to survive editor-style write-to-temp followed by rename.
    libc = ctypes.CDLL(None, use_errno=True)
    fd = libc.inotify_init1(os.O_CLOEXEC)
    if fd < 0:
        raise OSError("inotify unavailable")
    try:
        close_write, moved_to = 0x00000008, 0x00000080
        lost = 0x00000400 | 0x00000800 | 0x00004000 | 0x00008000  # self-delete/move, overflow, ignored
        mask = close_write | moved_to | 0x00000400 | 0x00000800
        if libc.inotify_add_watch(fd, os.fsencode(path.parent), mask) < 0:
            raise OSError("Could not watch parent directory")
        name = os.fsencode(path.name)
        header = struct.Struct("iIII")

        def changed(timeout: float) -> bool:
            deadline = time.monotonic() + timeout
            while select.select([fd], [], [], max(0, deadline - time.monotonic()))[0]:
                events = os.read(fd, 65536)
                offset = 0
                matched = False
                while offset < len(events):
                    _, flags, _, length = header.unpack_from(events, offset)
                    if flags & lost:
                        raise OSError("Lost directory watch")
                    offset += header.size
                    if events[offset : offset + length].rstrip(b"\0") == name:
                        matched = True
                    offset += length
                if matched:
                    return True
                if time.monotonic() >= deadline:
                    break
            return False

        yield changed
    finally:
        os.close(fd)


@contextmanager
def _mac_changes(path: Path) -> Iterator[Callable[[float], bool]]:
    with closing(select.kqueue()) as queue:
        fds: list[int] = []

        def subscribe(target: Path) -> None:
            fd = os.open(target, getattr(os, "O_EVTONLY", os.O_RDONLY) | os.O_NOFOLLOW)
            fds.append(fd)
            change = select.kevent(
                fd,
                filter=select.KQ_FILTER_VNODE,
                flags=select.KQ_EV_ADD | select.KQ_EV_CLEAR,
                fflags=select.KQ_NOTE_WRITE | select.KQ_NOTE_DELETE | select.KQ_NOTE_RENAME,
            )
            queue.control([change], 0, 0)

        def follow_file() -> None:
            if len(fds) == 2:
                os.close(fds.pop())
            try:
                if stat.S_ISREG(path.lstat().st_mode):
                    subscribe(path)
            except FileNotFoundError:
                pass

        def changed(timeout: float) -> bool:
            events = queue.control(None, 2, timeout)
            for event in events:
                if event.ident == fds[0] and event.fflags & (
                    select.KQ_NOTE_DELETE | select.KQ_NOTE_RENAME
                ):
                    raise OSError("Parent directory disappeared")
            if events:
                follow_file()
            return bool(events)

        try:
            subscribe(path.parent)
            follow_file()
            yield changed
        finally:
            for fd in fds:
                os.close(fd)


@contextmanager
def _windows_changes(path: Path) -> Iterator[Callable[[float], bool]]:
    # Reports are published by atomic rename. Re-arm before checking the selected file.
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.FindFirstChangeNotificationW.restype = ctypes.c_void_p
    handle = kernel.FindFirstChangeNotificationW(str(path.parent), False, 1)
    if handle in (None, ctypes.c_void_p(-1).value):
        raise ctypes.WinError(ctypes.get_last_error())
    handle = ctypes.c_void_p(handle)

    def changed(timeout: float) -> bool:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            remaining = max(1, int((deadline - time.monotonic()) * 1000))
            status = kernel.WaitForSingleObject(handle, min(remaining, 500))
            if status == 258:  # Let the terminal handle Ctrl+C during a long wait.
                continue
            if status != 0 or not kernel.FindNextChangeNotification(handle):
                raise ctypes.WinError(ctypes.get_last_error())
            return True
        return False

    try:
        yield changed
    finally:
        kernel.FindCloseChangeNotification(handle)


def file_changes(path: Path):
    if sys.platform == "win32":
        return _windows_changes(path)
    return _linux_changes(path) if sys.platform.startswith("linux") else _mac_changes(path)


def wait_for_file(path: Path, timeout: int) -> bool:
    with file_changes(path) as changed:
        original = _stamp(path)
        _armed()
        deadline = time.monotonic() + timeout
        candidate = None
        stable_at = deadline
        while True:
            now = time.monotonic()
            if now >= deadline:
                return False
            changed(max(0, min(deadline, stable_at) - now))
            current = _stamp(path)
            now = time.monotonic()
            if now >= deadline:
                return False
            if current is None or current == original:
                candidate, stable_at = None, deadline
            elif current != candidate:
                candidate, stable_at = current, now + SETTLE
            elif now >= stable_at:
                return True


def main() -> int:
    try:
        config = json.load(sys.stdin)
        if config["kind"] == "file":
            ready = wait_for_file(Path(config["path"]), config["timeout"])
        else:
            ready = wait_for_exit(config["pid"], config["timeout"])
    except (OSError, ValueError, AttributeError):
        return 6
    if ready:
        print("READY", flush=True)
        return 0
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
