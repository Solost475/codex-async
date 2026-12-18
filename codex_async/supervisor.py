"""Detached per-task background supervisor: runs command/subagent, streams logs, handles stdin IPC & wakeups."""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Optional

from .paths import get_db_path, get_state_dir, is_windows
from .proc import (
    CREATE_NEW_PROCESS_GROUP,
    CREATE_NO_WINDOW,
    ControlServer,
    WindowsJobObject,
    decode_input_bytes,
    terminate_process_tree,
)
from .store import TaskStore
from .wakeup import flush_thread_wakeups


def _write_marker(log_f: Any, lock: threading.Lock, text: str) -> None:
    ts = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime())
    data = f"\n[codex-async {ts}] {text}\n".encode("utf-8", errors="replace")
    with lock:
        try:
            log_f.write(data)
            log_f.flush()
        except Exception:
            pass


def _stream_pipe(src: Any, dst: Any, lock: threading.Lock) -> None:
    try:
        while True:
            chunk = src.read(4096)
            if not chunk:
                break
            with lock:
                dst.write(chunk)
                dst.flush()
    except Exception:
        pass


def _build_child_env(task: dict[str, Any]) -> dict[str, str]:
    env = os.environ.copy()
    if task.get("codex_home"):
        env["CODEX_HOME"] = task["codex_home"]
    # For subagents (`codex exec`), unset parent CODEX_THREAD_ID so the subagent does not
    # accidentally collide with the parent thread; our supervisor owns parent wakeup.
    if task.get("kind") == "agent":
        env.pop("CODEX_THREAD_ID", None)
        if task.get("codex_bin"):
            bdir = str(Path(task["codex_bin"]).parent)
            if bdir not in env.get("PATH", "").split(os.pathsep):
                env["PATH"] = bdir + os.pathsep + env.get("PATH", "")
    return env


def run_supervisor(task_id: str, state_dir: Path, prompt_file: Optional[Path] = None) -> int:
    store = TaskStore(get_db_path(state_dir))
    task = store.get_task(task_id)
    if not task:
        return 2

    log_path = Path(task["log_path"])
    task_dir = log_path.parent
    task_dir.mkdir(parents=True, exist_ok=True)
    log_lock = threading.Lock()
    stdin_lock = threading.Lock()
    job_obj = WindowsJobObject() if is_windows() else None
    proc: Optional[subprocess.Popen[bytes]] = None
    child_pgid: Optional[int] = None
    control_server: Optional[ControlServer] = None

    def handle_control(req: dict[str, Any]) -> dict[str, Any]:
        action = req.get("action")
        if action == "ping":
            return {"ok": True, "pid": os.getpid(), "child_pid": proc.pid if proc else None}
        if action == "send_input":
            if proc is None or proc.poll() is not None or proc.stdin is None:
                return {"ok": False, "error": "process stdin is not open"}
            try:
                raw = decode_input_bytes(req.get("data_b64", ""))
                with stdin_lock:
                    proc.stdin.write(raw)
                    proc.stdin.flush()
                if not req.get("secret"):
                    _write_marker(log_f, log_lock, f"stdin delivered ({len(raw)} bytes)")
                else:
                    _write_marker(log_f, log_lock, "stdin delivered (redacted)")
                if req.get("eof"):
                    with stdin_lock:
                        proc.stdin.close()
                return {"ok": True, "bytes_written": len(raw)}
            except Exception as exc:
                return {"ok": False, "error": str(exc)}
        if action == "eof":
            if proc is None or proc.stdin is None:
                return {"ok": False, "error": "process stdin is not open"}
            try:
                with stdin_lock:
                    proc.stdin.close()
                _write_marker(log_f, log_lock, "stdin closed (EOF)")
                return {"ok": True}
            except Exception as exc:
                return {"ok": False, "error": str(exc)}
        if action == "terminate":
            grace = float(req.get("grace_sec", 3.0))
            force = bool(req.get("force", False))
            if proc is not None and proc.poll() is None:
                terminate_process_tree(
                    proc.pid,
                    pgid=child_pgid,
                    grace_sec=grace,
                    force=force,
                    job_obj=job_obj,
                )
            return {"ok": True}
        return {"ok": False, "error": f"unknown action: {action}"}

    exit_code: Optional[int] = None
    error_message: Optional[str] = None

    with log_path.open("ab") as log_f:
        try:
            control_server = ControlServer(task_dir, handle_control)
            ctrl_path = control_server.start()

            command = json.loads(task["command_json"])
            shell_mode = bool(task["shell_mode"])
            cwd = task["cwd"]
            env = _build_child_env(task)

            popen_kwargs: dict[str, Any] = {
                "cwd": cwd,
                "env": env,
                "stdin": subprocess.PIPE,
                "stdout": subprocess.PIPE,
                "stderr": subprocess.STDOUT,
            }
            if shell_mode:
                popen_kwargs["shell"] = True
            if is_windows():
                popen_kwargs["creationflags"] = CREATE_NEW_PROCESS_GROUP | CREATE_NO_WINDOW
            else:
                popen_kwargs["start_new_session"] = True

            proc = subprocess.Popen(command, **popen_kwargs)
            if is_windows() and job_obj is not None:
                try:
                    job_obj.assign(int(proc._handle))  # type: ignore[attr-defined]
                except Exception:
                    pass
            elif not is_windows():
                try:
                    child_pgid = os.getpgid(proc.pid)
                except OSError:
                    child_pgid = proc.pid

            store.mark_task_running(
                task_id,
                supervisor_pid=os.getpid(),
                child_pid=proc.pid,
                child_pgid=child_pgid,
                control_path=str(ctrl_path),
            )

            # For subagent tasks (or finite stdin prompt file), feed prompt & close stdin cleanly
            if prompt_file and prompt_file.is_file() and proc.stdin is not None:
                try:
                    payload = prompt_file.read_bytes()
                    with stdin_lock:
                        proc.stdin.write(payload)
                        proc.stdin.flush()
                        proc.stdin.close()
                except Exception as exc:
                    _write_marker(log_f, log_lock, f"warning feeding prompt stdin: {exc}")

            reader = threading.Thread(
                target=_stream_pipe, args=(proc.stdout, log_f, log_lock), daemon=True
            )
            reader.start()

            # Poll loop: handles notify_timeout_sec (task & batch) + cancel_requested
            start_mono = time.monotonic()
            task_timeout_sec = task.get("notify_timeout_sec")
            batch_id = task.get("batch_id")
            batch_info = store.get_batch(batch_id) if batch_id else None
            batch_timeout_sec = batch_info.get("notify_timeout_sec") if batch_info else None
            batch_created = float(batch_info["created_at"]) if batch_info else time.time()

            while True:
                rc = proc.poll()
                if rc is not None:
                    exit_code = int(rc)
                    break

                # Check if external `kill` requested cancellation
                cur_task = store.get_task(task_id)
                if cur_task and cur_task["cancel_requested"]:
                    _write_marker(log_f, log_lock, "cancel requested; terminating process tree")
                    terminate_process_tree(
                        proc.pid, pgid=child_pgid, grace_sec=2.0, force=False, job_obj=job_obj
                    )
                    try:
                        exit_code = int(proc.wait(timeout=5))
                    except subprocess.TimeoutExpired:
                        terminate_process_tree(
                            proc.pid, pgid=child_pgid, grace_sec=0.0, force=True, job_obj=job_obj
                        )
                        exit_code = -9
                    break

                # Check per-task still-running timeout reminder
                if (
                    task_timeout_sec
                    and int(task_timeout_sec) > 0
                    and (time.monotonic() - start_mono) >= float(task_timeout_sec)
                    and cur_task
                    and not cur_task["timeout_notified"]
                    and not cur_task["is_daemon"]
                    and not cur_task["sync_active"]
                    and cur_task["thread_id"]
                ):
                    if store.mark_timeout_notified(task_id):
                        _write_marker(
                            log_f,
                            log_lock,
                            f"notify_timeout_sec ({task_timeout_sec}s) reached; sending still-running reminder",
                        )
                        ev_id = store.enqueue_wakeup_event(
                            thread_id=cur_task["thread_id"],
                            codex_home=cur_task.get("codex_home"),
                            codex_bin=cur_task.get("codex_bin"),
                            event_type="task_timeout",
                            task_id=task_id,
                        )
                        if ev_id is not None:
                            threading.Thread(
                                target=flush_thread_wakeups,
                                kwargs={
                                    "store": store,
                                    "state_dir": state_dir,
                                    "thread_id": cur_task["thread_id"],
                                    "codex_home": cur_task.get("codex_home"),
                                    "codex_bin": cur_task.get("codex_bin"),
                                    "debounce_sec": 0.2,
                                },
                                daemon=True,
                            ).start()

                # Check batch-level still-running timeout reminder
                if (
                    batch_id
                    and batch_timeout_sec
                    and int(batch_timeout_sec) > 0
                    and (time.time() - batch_created) >= float(batch_timeout_sec)
                ):
                    b_cur = store.get_batch(batch_id)
                    if (
                        b_cur
                        and b_cur["status"] == "running"
                        and not b_cur["timeout_notified"]
                        and not b_cur["cancel_requested"]
                        and b_cur.get("thread_id")
                    ):
                        if store.mark_batch_timeout_notified(batch_id):
                            ev_id = store.enqueue_wakeup_event(
                                thread_id=b_cur["thread_id"],
                                codex_home=b_cur.get("codex_home"),
                                codex_bin=b_cur.get("codex_bin"),
                                event_type="batch_timeout",
                                batch_id=batch_id,
                            )
                            if ev_id is not None:
                                threading.Thread(
                                    target=flush_thread_wakeups,
                                    kwargs={
                                        "store": store,
                                        "state_dir": state_dir,
                                        "thread_id": b_cur["thread_id"],
                                        "codex_home": b_cur.get("codex_home"),
                                        "codex_bin": b_cur.get("codex_bin"),
                                        "debounce_sec": 0.2,
                                    },
                                    daemon=True,
                                ).start()

                time.sleep(0.08)

            reader.join(timeout=5.0)
        except Exception as exc:
            error_message = f"{type(exc).__name__}: {exc}"
            exit_code = -1
            _write_marker(log_f, log_lock, f"supervisor error: {error_message}")
        finally:
            if control_server is not None:
                control_server.stop()
            if job_obj is not None:
                job_obj.close()

    # Record completion atomically and detect if parent batch just finished
    finished_task, ready_batch = store.record_task_finish(
        task_id, exit_code=exit_code, error_message=error_message
    )

    # Race-free sync handoff: if CLI `run --wait-ms` is still waiting synchronously,
    # give it a short window to claim `consumed_by='sync'` before firing async wakeup.
    if finished_task["sync_active"]:
        deadline = time.monotonic() + 1.5
        while time.monotonic() < deadline:
            cur = store.get_task(task_id)
            if not cur or not cur["sync_active"] or cur["consumed_by"] is not None:
                finished_task = cur or finished_task
                break
            time.sleep(0.03)

    # 1. Batch-aggregated wakeup (for wake_mode == 'all')
    if ready_batch and ready_batch.get("thread_id"):
        ev_id = store.enqueue_wakeup_event(
            thread_id=ready_batch["thread_id"],
            codex_home=ready_batch.get("codex_home"),
            codex_bin=ready_batch.get("codex_bin"),
            event_type="batch_done",
            batch_id=ready_batch["batch_id"],
        )
        if ev_id is not None:
            flush_thread_wakeups(
                store,
                state_dir,
                thread_id=ready_batch["thread_id"],
                codex_home=ready_batch.get("codex_home"),
                codex_bin=ready_batch.get("codex_bin"),
            )
        return 0

    # 2. Single-task reactive wakeup (with anti-ghost, anti-daemon, anti-dup guards inside store)
    if (
        finished_task.get("thread_id")
        and not finished_task["is_daemon"]
        and not finished_task["cancel_requested"]
        and finished_task["consumed_by"] is None
        and finished_task["wakeup_status"] == "pending"
    ):
        ev_id = store.enqueue_wakeup_event(
            thread_id=finished_task["thread_id"],
            codex_home=finished_task.get("codex_home"),
            codex_bin=finished_task.get("codex_bin"),
            event_type="task_exit",
            task_id=task_id,
        )
        if ev_id is not None:
            flush_thread_wakeups(
                store,
                state_dir,
                thread_id=finished_task["thread_id"],
                codex_home=finished_task.get("codex_home"),
                codex_bin=finished_task.get("codex_bin"),
            )

    return 0


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="codex-async internal detached task supervisor")
    parser.add_argument("--task-id", required=True)
    parser.add_argument("--state-dir", required=True)
    parser.add_argument("--prompt-file", default=None)
    args = parser.parse_args(argv)
    prompt_path = Path(args.prompt_file) if args.prompt_file else None
    return run_supervisor(args.task_id, Path(args.state_dir), prompt_file=prompt_path)


if __name__ == "__main__":
    raise SystemExit(main())
