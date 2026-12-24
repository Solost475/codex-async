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

from . import handoff as user_wait
from .paths import get_db_path, is_windows
from .proc import (
    CREATE_NEW_PROCESS_GROUP,
    CREATE_NO_WINDOW,
    ControlServer,
    WindowsJobObject,
    channel_path,
    decode_input_bytes,
    send_control_request,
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
            # Make short progress lines visible to reminders before the pipe fills.
            chunk = src.read1(4096)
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
    observing = task["kind"] in user_wait.NAMES
    pipeline = task["kind"] == "pipeline"

    log_path = Path(task["log_path"])
    task_dir = log_path.parent
    task_dir.mkdir(parents=True, exist_ok=True)
    log_lock = threading.Lock()
    stdin_lock = threading.Lock()
    job_obj = WindowsJobObject() if is_windows() else None
    proc: Optional[subprocess.Popen[bytes]] = None
    child_pgid: Optional[int] = None
    control_server: Optional[ControlServer] = None
    handoff = channel_path(task_dir, "handoff")
    timers: list[threading.Timer] = []
    exited = threading.Event()
    recorded = threading.Event()

    def remind(job: dict[str, Any], batch: bool) -> None:
        job_id = job["batch_id"] if batch else job["task_id"]
        if store.enqueue_timeout(job_id, batch=batch):
            flush_thread_wakeups(
                store, state_dir, thread_id=job["thread_id"],
                codex_home=job["codex_home"], codex_bin=job["codex_bin"], debounce_sec=0.2,
            )

    def schedule(job: dict[str, Any], delay: float, *, batch: bool) -> None:
        timer = threading.Timer(max(0, delay), remind, args=(job, batch))
        timers.append(timer)
        timer.start()

    def handle_control(req: dict[str, Any]) -> dict[str, Any]:
        action = req.get("action")
        if pipeline and action in ("send_input", "eof"):
            return {"ok": False, "error": "Use resume with the waiting revision."}
        if pipeline and action == "resume":
            if proc is None or proc.stdin is None:
                return {"ok": False}
            with stdin_lock:
                proc.stdin.write(f"{int(req['revision'])}\n".encode("ascii"))
                proc.stdin.flush()
            return {"ok": True}
        if observing and action in ("send_input", "eof"):
            return {"ok": False, "error": "Complete the action in the original application."}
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
                    exited=exited,
                )
            return {"ok": recorded.wait(2.0)}
        return {"ok": False, "error": f"unknown action: {action}"}

    exit_code: Optional[int] = None
    error_message: Optional[str] = None

    with log_path.open("ab") as log_f:
        try:
            control_server = ControlServer(task_dir, handle_control)
            ctrl_path = control_server.start()

            if pipeline:
                command = [sys.executable, "-m", "codex_async.pipeline", str(store.db_path), task_id]
            elif observing:
                setup = send_control_request(handoff, {"action": "wait_setup"})
                if not setup.get("ok") or setup["settings"]["kind"] != task["kind"]:
                    raise RuntimeError("Observation handoff closed before setup.")
                config = setup["settings"]
                command = user_wait.command(config)
            else:
                command = json.loads(task["command_json"])
            shell_mode = bool(task["shell_mode"])
            cwd = str(state_dir) if pipeline else task["cwd"]
            env = _build_child_env(task)

            popen_kwargs: dict[str, Any] = {
                "cwd": cwd,
                "env": env,
                "stdin": subprocess.PIPE,
                "stdout": subprocess.PIPE,
                "stderr": subprocess.DEVNULL if observing else subprocess.STDOUT,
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

            if observing:
                exit_code = user_wait.wait_for_signal(proc, handoff, config)
                _write_marker(log_f, log_lock, user_wait.outcome(task["kind"], exit_code))
            else:
                # For subagent tasks, feed the prompt and close stdin.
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

                reply = send_control_request(handoff, {"action": "started"})
                current = store.get_task(task_id)
                if current and current["cancel_requested"]:
                    # Cancellation can race the initial registration of the control socket.
                    terminate_process_tree(proc.pid, pgid=child_pgid, force=True, job_obj=job_obj)
                else:
                    batch = store.get_batch(task["batch_id"]) if task["batch_id"] else None
                    timeout = task["notify_timeout_sec"]
                    reminders = task["wakeup_enabled"] or (batch and batch["wake_mode"] == "all")
                    if reminders and not task["is_daemon"] and timeout and timeout > 0:
                        # The alert window begins after the synchronous command budget.
                        remaining = max(0.0, reply.get("deadline", 0) - time.monotonic())
                        schedule(task, remaining + timeout, batch=False)
                    if batch and batch["wake_mode"] != "none" and (batch["notify_timeout_sec"] or 0) > 0:
                        schedule(batch, batch["created_at"] + batch["notify_timeout_sec"] - time.time(), batch=True)

                # A blocking OS wait leaves stdin, cancellation, and one-shot timers independent.
                exit_code = proc.wait()
                exited.set()
                for timer in timers:
                    timer.cancel()
                reader.join(timeout=5.0)
        except Exception as exc:
            if proc is not None and proc.poll() is None:
                terminate_process_tree(proc.pid, pgid=child_pgid, force=True, job_obj=job_obj)
                proc.wait()
            error_message = f"{type(exc).__name__}: {exc}"
            exit_code = -1
            _write_marker(log_f, log_lock, f"supervisor error: {error_message}")
        finally:
            for timer in timers:
                timer.cancel()
            exited.set()

    # Record completion atomically and detect if parent batch just finished
    finished_task, ready_batch = store.record_task_finish(
        task_id, exit_code=exit_code, error_message=error_message
    )

    recorded.set()
    if control_server is not None:
        control_server.stop()
    if job_obj is not None:
        job_obj.close()
    if finished_task["sync_active"]:
        send_control_request(handoff, {"action": "finished"})
        if not store.release_unclaimed(task_id):
            return 0
    if ready_batch or finished_task["wakeup_status"] == "queued":
        owner = ready_batch or finished_task
        flush_thread_wakeups(
            store, state_dir, thread_id=owner["thread_id"],
            codex_home=owner["codex_home"], codex_bin=owner["codex_bin"],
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
