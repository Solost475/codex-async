"""Command-line interface for codex-async."""

from __future__ import annotations

import argparse
import json
import os
import platform
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Optional

from . import __version__, handoff, integration, pipeline, progress
from .paths import (
    format_duration,
    get_codex_home,
    get_db_path,
    get_state_dir,
    is_windows,
    is_wsl,
    read_bounded_log,
)
from .proc import (
    CREATE_NO_WINDOW,
    ControlServer,
    encode_input_bytes,
    is_pid_alive,
    send_control_request,
    terminate_process_tree,
)
from .steps import (
    advance, batch_steps, checklist, inspect_plan, read_plan, render_plan, update_with_report, wait_for_change,
)
from .store import TERMINAL_TASK_STATUSES, TaskStore
from .subagent import (
    create_and_launch_cmd_task,
    launch_batch,
    launch_supervisor_for_task,
    prepare_subagent_task,
)
from .wakeup import flush_thread_wakeups, format_result, probe_daemon_status

_YIELD = (
    "End the turn quietly while waiting. Only interrupt for required user input. "
    "Handle codex-async result receipts internally, without acknowledging them."
)


def _resolve_thread_id(explicit: Optional[str]) -> Optional[str]:
    val = explicit if explicit is not None else os.environ.get("CODEX_THREAD_ID")
    if val is None:
        return None
    val = val.strip()
    return val or None


def _emit(data: Any, as_json: bool, human_text: str) -> None:
    text = json.dumps(data, ensure_ascii=False, indent=2) if as_json else human_text
    try:
        print(text)
    except UnicodeEncodeError:
        # Windows pipes can default to a legacy code page without the green check.
        sys.stdout.buffer.write((text + "\n").encode("utf-8"))


def _attach_plan(store: TaskStore, payload: dict[str, Any], lines: list[str]) -> None:
    plan = read_plan(store, job_id=payload.get("batch_id") or payload["task_id"])
    if plan:
        payload["plan"] = plan
        lines.append(render_plan(plan, limit=6))
        lines.append(f"report_path: {plan['report_path']}")


def _cmd_run(args: argparse.Namespace, store: TaskStore, state_dir: Path) -> int:
    if args.shell and args.command:
        print("Error: specify either --shell or positional command arguments, not both.", file=sys.stderr)
        return 2
    if args.shell:
        command: Any = args.shell
        shell_mode = True
        default_name = args.shell.strip().split()[0] if args.shell.strip() else "shell"
    elif args.command:
        cmd_list = list(args.command)
        if cmd_list and cmd_list[0] == "--":
            cmd_list = cmd_list[1:]
        if not cmd_list:
            print("Error: empty command.", file=sys.stderr)
            return 2
        command = cmd_list
        shell_mode = False
        default_name = " ".join(cmd_list[:2])
    else:
        print("Error: provide a command after `--` or via `--shell`.", file=sys.stderr)
        return 2

    return _submit(args, store, state_dir, command, shell_mode, default_name)


def _cmd_wait(args: argparse.Namespace, store: TaskStore, state_dir: Path) -> int:
    config = handoff.settings(args)
    handoff.command(config)  # Reject unsupported hosts before creating a task.
    if not args.no_wake and not _resolve_thread_id(args.thread):
        raise ValueError(f"{args.subcommand} needs a Codex thread. Use --thread or --no-wake.")
    name = handoff.NAMES[config["kind"]]
    return _submit(args, store, state_dir, [args.subcommand], False, name, config)


def _cmd_pipeline(args: argparse.Namespace, store: TaskStore, state_dir: Path) -> int:
    raw = sys.stdin.read() if args.spec == "-" else Path(args.spec).read_text(encoding="utf-8")
    return _submit(args, store, state_dir, pipeline.validate(json.loads(raw)), False, "pipeline")


def _cmd_resume(args: argparse.Namespace, store: TaskStore, state_dir: Path) -> int:
    task = store.get_task(args.task_id)
    if not task or task["kind"] != "pipeline" or task["status"] != "running":
        raise ValueError("No running pipeline with this ID.")
    if task["thread_id"] and task["thread_id"] != _resolve_thread_id(args.thread):
        raise ValueError("Resume in the original thread.")
    plan = read_plan(store, job_id=args.task_id)
    if plan["revision"] != args.after or plan["state"] != "waiting_for_user":
        raise ValueError("This revision is not awaiting user input.")
    response = send_control_request(Path(task["control_path"]), {"action": "resume", "revision": args.after})
    if not response.get("ok"):
        raise ValueError("Could not resume this stage.")
    _emit(response, args.json, "Resumed. " + _YIELD)
    return 0


def _submit(
    args: argparse.Namespace, store: TaskStore, state_dir: Path, command: str | list[str] | list[dict],
    shell_mode: bool, default_name: str, wait_config: dict[str, Any] | None = None,
) -> int:
    is_daemon = bool(args.daemon)
    wait_ms = 0 if is_daemon else max(0, int(args.wait_ms))
    thread_id = _resolve_thread_id(args.thread)
    wakeup_enabled = (not args.no_wake) and (not is_daemon) and bool(thread_id)
    cwd = args.cwd or os.getcwd()

    kind = wait_config["kind"] if wait_config else "cmd"
    if args.subcommand == "pipeline":
        kind = "pipeline"
    task = create_and_launch_cmd_task(
        store,
        state_dir,
        command=command,
        shell_mode=shell_mode,
        cwd=cwd,
        name=args.name or default_name[:60],
        thread_id=thread_id,
        codex_home=args.codex_home,
        codex_bin=args.codex_bin,
        is_daemon=is_daemon,
        kind=kind,
        sync_active=(wait_ms > 0 or wait_config is not None),
        wakeup_enabled=wakeup_enabled,
        notify_timeout_sec=args.notify_timeout,
        batch_id=args.batch,
        start_now=False,
    )
    task_id = task["task_id"]
    if not is_daemon:
        progress.refresh_job(store, task_id)
    ready = threading.Event()
    finished = threading.Event()
    deadline = time.monotonic() + wait_ms / 1000

    def on_handoff(request: dict[str, Any]) -> dict[str, Any]:
        if request["action"] == "wait_setup" and wait_config:
            return {"ok": True, "settings": wait_config}
        if request["action"] == "finished":
            store.claim_sync_completion(task_id)
            finished.set()
        ready.set()
        return {"ok": True, "deadline": deadline}

    # The supervisor signals readiness and exit over local IPC. SQLite arbitrates
    # completion exactly on the boundary between synchronous and detached delivery.
    listener = ControlServer(Path(task["log_path"]).parent, on_handoff, name="handoff")
    try:
        listener.start()
    except OSError as exc:
        store.record_task_finish(task_id, exit_code=None, error_message=f"Handoff failed: {exc}")
        store.mark_manual_consumed(task_id)
        raise
    try:
        launch_supervisor_for_task(store, state_dir, task)
        if wait_config or wait_ms:
            if wait_config:
                # Return only after the observer binds, or return its immediate result.
                if not ready.wait(15.0):
                    _kill_one_task(store, task_id, grace_sec=0, force=True)
                    raise RuntimeError("Observer setup timed out. Check the target manually.")
            else:
                finished.wait(max(0.0, deadline - time.monotonic()))
            if not store.release_to_async(task_id):
                claimed = store.claim_sync_completion(task_id)
                if claimed:
                    return _print_sync_result(store, claimed, args.json, args.max_chars)
        else:
            ready.wait(0.5)
    finally:
        listener.stop()
    cur = store.get_task(task_id) or task

    mode_desc = (
        "daemon (no completion wakeup)"
        if is_daemon
        else (
            f"background (reactive wakeup armed for thread {thread_id})"
            if wakeup_enabled
            else "background (wakeup disabled; no CODEX_THREAD_ID or --no-wake)"
        )
    )
    payload = {
        "mode": "daemon" if is_daemon else "async",
        "task_id": cur["task_id"],
        "name": cur["name"],
        "status": cur["status"],
        "pid": cur["child_pid"],
        "supervisor_pid": cur["supervisor_pid"],
        "cwd": cur["cwd"],
        "log_path": cur["log_path"],
        "thread_id": cur["thread_id"],
        "wakeup_armed": wakeup_enabled,
        "notify_timeout_sec": cur["notify_timeout_sec"],
    }
    lines = [
        "[ASYNC_DAEMON_STARTED]" if is_daemon else "[ASYNC_TASK_STARTED]",
        f"task_id: {cur['task_id']}",
        f"name: {cur['name']}",
        f"status: {cur['status']} (pid={cur['child_pid']})",
        f"mode: {mode_desc}",
        f"cwd: {cur['cwd']}",
        f"log_path: {cur['log_path']}",
    ]
    if wait_config:
        payload["kind"] = wait_config["kind"]
        payload["timeout_sec"] = wait_config["timeout"]
        lines.append(f"Waiting for the requested signal (timeout {wait_config['timeout']}s).")
    _attach_plan(store, payload, lines)
    if kind == "pipeline":
        payload["kind"] = kind
    if cur["notify_timeout_sec"]:
        lines.append(f"notify_timeout_sec: {cur['notify_timeout_sec']}")
    if is_daemon:
        lines.append(
            f"note: daemon running independently. Use `codex-async logs {cur['task_id']}` to inspect or `codex-async kill {cur['task_id']}` to stop."
        )
    elif wakeup_enabled:
        if wait_config:
            lines.append("Give the user only the instruction needed to complete their action.")
        lines.append(_YIELD)
    _emit(payload, args.json, "\n".join(lines))
    return 0


def _print_sync_result(store: TaskStore, task: dict[str, Any], as_json: bool, max_chars: int) -> int:
    log_info = read_bounded_log(Path(task["log_path"]), tail_lines=120, max_chars=max_chars)
    dur = None
    if task.get("finished_at") and (task.get("started_at") or task.get("created_at")):
        dur = float(task["finished_at"]) - float(task.get("started_at") or task["created_at"])
    payload = {
        "mode": "sync",
        "task_id": task["task_id"],
        "name": task["name"],
        "status": task["status"],
        "exit_code": task["exit_code"],
        "duration_sec": round(dur, 3) if dur is not None else None,
        "log_path": task["log_path"],
        "truncated": log_info["truncated"],
        "output": log_info["text"],
    }
    lines = [
        f"[SYNC_TASK_FINISHED] task_id={task['task_id']} status={task['status']} exit_code={task['exit_code']} duration={format_duration(dur)}",
        f"log_path: {task['log_path']}",
    ]
    _attach_plan(store, payload, lines)
    if log_info["text"].strip():
        lines.append("--- output ---")
        lines.append(log_info["text"])
    if log_info["truncated"]:
        lines.append(f"(output truncated; inspect full file at {task['log_path']})")
    _emit(payload, as_json, "\n".join(lines))
    rc = task.get("exit_code")
    return int(rc) if isinstance(rc, int) else 0


def _cmd_agent(args: argparse.Namespace, store: TaskStore, state_dir: Path) -> int:
    if args.prompt_file:
        prompt = Path(args.prompt_file).read_text(encoding="utf-8")
    elif args.prompt == "-":
        prompt = sys.stdin.read()
    elif args.prompt:
        prompt = args.prompt
    else:
        print("Error: provide `--prompt <text>` or `--prompt-file <path>`.", file=sys.stderr)
        return 2

    prompt = prompt.strip()
    if not prompt:
        print("Error: subagent prompt cannot be empty.", file=sys.stderr)
        return 2

    thread_id = _resolve_thread_id(args.thread)
    wakeup_enabled = (not args.no_wake) and bool(thread_id)
    cwd = args.cwd or os.getcwd()

    task, pfile = prepare_subagent_task(
        store,
        state_dir,
        role=args.role,
        prompt=prompt,
        cwd=cwd,
        sandbox=args.sandbox,
        model=args.model,
        worktree=bool(args.worktree),
        ephemeral=not bool(args.persist_session),
        thread_id=thread_id,
        codex_home=args.codex_home,
        codex_bin=args.codex_bin,
        wakeup_enabled=wakeup_enabled,
        notify_timeout_sec=args.notify_timeout,
        batch_id=args.batch,
    )
    launch_supervisor_for_task(store, state_dir, task, prompt_file=pfile)
    cur = store.get_task(task["task_id"]) or task

    payload = {
        "mode": "async_subagent",
        "task_id": cur["task_id"],
        "role": cur["role"],
        "status": cur["status"],
        "cwd": cur["cwd"],
        "last_message_path": cur["last_message_path"],
        "log_path": cur["log_path"],
        "thread_id": cur["thread_id"],
        "wakeup_armed": wakeup_enabled,
        "notify_timeout_sec": cur["notify_timeout_sec"],
    }
    lines = [
        "[ASYNC_SUBAGENT_STARTED]",
        f"task_id: {cur['task_id']}",
        f"role: {cur['role']}",
        f"cwd: {cur['cwd']}",
        f"last_message_path: {cur['last_message_path']}",
        f"log_path: {cur['log_path']}",
        f"wakeup_armed: {wakeup_enabled} (thread={thread_id or '-'})",
    ]
    _attach_plan(store, payload, lines)
    if wakeup_enabled:
        lines.append(_YIELD)
    _emit(payload, args.json, "\n".join(lines))
    return 0


def _cmd_batch(args: argparse.Namespace, store: TaskStore, state_dir: Path) -> int:
    specs: list[dict[str, Any]] = []
    if args.spec:
        raw = sys.stdin.read() if args.spec == "-" else Path(args.spec).read_text(encoding="utf-8")
        parsed = json.loads(raw)
        if isinstance(parsed, dict) and "tasks" in parsed:
            specs.extend(parsed["tasks"])
        elif isinstance(parsed, list):
            specs.extend(parsed)
        else:
            print("Error: batch spec JSON must be a list or {\"tasks\": [...]}", file=sys.stderr)
            return 2

    if args.cmd:
        for idx, c in enumerate(args.cmd, 1):
            specs.append({"type": "cmd", "name": f"cmd-{idx}", "shell": c})

    if not specs:
        print("Error: pass `--spec <json|->` or repeatable `--cmd \"...\"`.", file=sys.stderr)
        return 2

    thread_id = _resolve_thread_id(args.thread)
    wakeup_enabled = (not args.no_wake) and bool(thread_id)
    batch, tasks = launch_batch(
        store,
        state_dir,
        name=args.name or "batch",
        specs=specs,
        default_cwd=args.cwd or os.getcwd(),
        default_sandbox=args.sandbox,
        default_model=args.model,
        wake_mode=args.wake_mode,
        notify_timeout_sec=args.notify_timeout,
        thread_id=thread_id,
        codex_home=args.codex_home,
        codex_bin=args.codex_bin,
        wakeup_enabled=wakeup_enabled,
    )

    payload = {
        "mode": "async_batch",
        "batch_id": batch["batch_id"],
        "name": batch["name"],
        "wake_mode": batch["wake_mode"],
        "total_count": batch["total_count"],
        "steps": batch_steps(tasks),
        "thread_id": batch["thread_id"],
        "tasks": [
            {
                "task_id": t["task_id"],
                "kind": t["kind"],
                "name": t["role"] or t["name"],
                "log_path": t["log_path"],
                "last_message_path": t["last_message_path"],
            }
            for t in tasks
        ],
    }
    lines = [
        "[ASYNC_BATCH_STARTED]",
        f"batch_id: {batch['batch_id']} ({batch['name']})",
        f"count: {batch['total_count']} | wake_mode: {batch['wake_mode']} | thread: {batch['thread_id'] or '-'}",
        checklist(payload["steps"], limit=8),
    ]
    for t in tasks:
        label = t["role"] or t["name"]
        extra = f" report={t['last_message_path']}" if t["last_message_path"] else ""
        lines.append(f"  - {t['task_id']} [{t['kind']}:{label}] log={t['log_path']}{extra}")
    _attach_plan(store, payload, lines)
    if batch["wake_mode"] != "none":
        lines.append(_YIELD)
    _emit(payload, args.json, "\n".join(lines))
    return 0


def _cmd_list(args: argparse.Namespace, store: TaskStore, state_dir: Path) -> int:
    if args.batches:
        batches = store.list_batches(limit=args.limit)
        if args.json:
            print(json.dumps(batches, ensure_ascii=False, indent=2))
            return 0
        if not batches:
            print("No batches recorded.")
            return 0
        for b in batches:
            dur = format_duration((b["finished_at"] or time.time()) - float(b["created_at"]))
            print(
                f"{b['batch_id']} | {b['status']:<14} | n={b['total_count']} | wake={b['wake_mode']}/{b['wakeup_status']} | {dur:<8} | {b['name']}"
            )
        return 0

    tasks = store.list_tasks(
        status=args.status,
        thread_id=args.thread,
        batch_id=args.batch,
        limit=args.limit,
        include_finished=not args.running,
    )
    tasks = [store.reconcile_task(t) for t in tasks]
    if args.json:
        print(json.dumps(tasks, ensure_ascii=False, indent=2))
        return 0
    if not tasks:
        print("No matching tasks.")
        return 0
    for t in tasks:
        dur = format_duration(
            (t["finished_at"] or time.time()) - float(t["started_at"] or t["created_at"])
        )
        label = t["role"] or t["name"] or "-"
        daemon_tag = " [daemon]" if t["is_daemon"] else ""
        batch_tag = f" [batch:{t['batch_id']}]" if t["batch_id"] else ""
        print(
            f"{t['task_id']} | {t['kind']:<5} | {t['status']:<9} | rc={str(t['exit_code']):<4} | wake={t['wakeup_status']:<17} | {dur:<8} | {label}{daemon_tag}{batch_tag}"
        )
    return 0


def _cmd_recover(args: argparse.Namespace, store: TaskStore, state_dir: Path) -> int:
    thread_id = _resolve_thread_id(args.thread)
    if not thread_id:
        raise ValueError("Recovery requires CODEX_THREAD_ID or --thread.")
    orphaned = []
    for task in store.list_tasks(thread_id=thread_id, include_finished=False, limit=-1):
        if store.reconcile_task(task)["status"] == "orphaned":
            orphaned.append(task["task_id"])
    counts = store.recover_events(thread_id, is_pid_alive)
    pending = counts.get("pending", 0)
    ok = not pending or flush_thread_wakeups(
        store, state_dir, thread_id=thread_id, codex_home=args.codex_home,
        codex_bin=args.codex_bin, debounce_sec=0,
    )
    payload = {
        "thread_id": thread_id, "orphaned": orphaned, "pending_before_dispatch": pending,
        "uncertain": counts.get("uncertain", 0), "queued_only": counts.get("queued_only", 0),
        "dispatch_ok": ok,
    }
    _emit(payload, args.json, " ".join(f"{k}={v}" for k, v in payload.items()))
    return 0 if ok else 1


def _cmd_result(args: argparse.Namespace, store: TaskStore, state_dir: Path) -> int:
    thread = _resolve_thread_id(args.thread)
    if not thread:
        raise ValueError("Use the original Codex thread or pass --thread.")
    events = store.delivery_events(thread, args.receipt)
    if not events:
        raise ValueError("Unknown receipt in this thread. Check the original state directory.")
    printout = format_result(store, events, details=args.details)
    _emit({"receipt": args.receipt, "result": printout}, args.json, printout)
    return 0


def _cmd_update_steps(args: argparse.Namespace, store: TaskStore, state_dir: Path) -> int:
    thread = _resolve_thread_id(args.thread)
    if args.subcommand == "advance":
        if not thread:
            raise ValueError("Use the original thread or pass --thread.")
        plan_id, report = advance(store, thread, args.after)
    else:
        spec = sys.stdin.read() if args.spec == "-" else Path(args.spec).read_text(encoding="utf-8")
        plan_id, report = update_with_report(store, thread, json.loads(spec), new=args.new, after=args.after)
    plan = read_plan(store, plan_id=plan_id)
    plan["report"] = report
    header = f"{plan_id} r{plan['revision']} | {plan['state']} | {report['kind']}"
    _emit(plan, args.json, "\n".join([header, *report["lines"]]))
    return 0


def _watch_plan(store: TaskStore, plan: dict) -> int:
    try:
        while True:
            prefix = "\x1b[2J\x1b[H" if sys.stdout.isatty() else ""
            _emit(plan, False, prefix + render_plan(plan))
            sys.stdout.flush()
            if plan["state"] in ("fully_idle", "blocked") or plan["superseded"]:
                return 0
            plan = wait_for_change(store, plan)
    except KeyboardInterrupt:
        return 130


def _cmd_steps(args: argparse.Namespace, store: TaskStore, state_dir: Path) -> int:
    # A progress snapshot must leave the scheduled completion message intact.
    if args.watch and (args.json or args.history):
        raise ValueError("Use --watch with the human-readable checklist.")
    batch = store.get_batch(args.id) if args.id else None
    task = store.get_task(args.id) if args.id and not batch else None
    if not args.id or args.id.startswith("p_") or (task and task["kind"] == "pipeline"):
        plan = inspect_plan(
            store,
            thread_id=_resolve_thread_id(args.thread) if not task else None,
            plan_id=args.id if not task else None,
            job_id=args.id if task else None,
            history=args.history,
        )
        if not plan:
            print("No matching conversation plan.", file=sys.stderr)
            return 1
        if args.watch:
            return _watch_plan(store, plan)
        _emit(plan, args.json, render_plan(plan))
        return 0
    if args.watch:
        raise ValueError("Use --watch with a conversation plan or pipeline.")
    if not batch and not task:
        print(f"Unknown task or batch {args.id}", file=sys.stderr)
        return 1
    tasks = store.list_batch_tasks(args.id) if batch else [task]
    steps = batch_steps([store.reconcile_task(t) for t in tasks])
    payload = {
        "id": args.id,
        "completed": sum(s["status"] == "done" for s in steps),
        "total": len(steps),
        "steps": steps,
    }
    _emit(payload, args.json, checklist(steps))
    return 0


def _cmd_status(args: argparse.Namespace, store: TaskStore, state_dir: Path) -> int:
    task = store.get_task(args.task_id)
    if not task:
        print(f"Error: unknown task_id `{args.task_id}`", file=sys.stderr)
        return 1
    task = store.reconcile_task(task)
    if not args.no_consume:
        task = store.mark_manual_consumed(args.task_id) or task

    dur = (task["finished_at"] or time.time()) - float(task["started_at"] or task["created_at"])
    log_info = read_bounded_log(
        Path(task["log_path"]), tail_lines=args.tail, max_chars=args.max_chars
    )
    payload = dict(task)
    payload["duration_sec"] = round(max(0.0, dur), 3)
    payload["log_size_bytes"] = log_info["size_bytes"]
    payload["log_truncated"] = log_info["truncated"]
    payload["log_tail"] = log_info["text"]

    lines = [
        f"task_id: {task['task_id']} ({task['role'] or task['name']})",
        f"kind: {task['kind']} | status: {task['status']} | exit_code: {task['exit_code']} | duration: {format_duration(dur)}",
        f"pid: {task['child_pid']} | supervisor_pid: {task['supervisor_pid']} | is_daemon: {bool(task['is_daemon'])}",
        f"wakeup_status: {task['wakeup_status']} | consumed_by: {task['consumed_by']} | thread: {task['thread_id'] or '-'}",
        f"cwd: {task['cwd']}",
        f"log_path: {task['log_path']} ({log_info['size_bytes']} bytes)",
    ]
    _attach_plan(store, payload, lines)
    if task.get("last_message_path"):
        lines.append(f"last_message_path: {task['last_message_path']}")
    if task.get("error_message"):
        lines.append(f"error: {task['error_message']}")
    if log_info["text"].strip():
        lines.append("--- recent log tail ---")
        lines.append(log_info["text"])
    _emit(payload, args.json, "\n".join(lines))
    return 0


def _cmd_logs(args: argparse.Namespace, store: TaskStore, state_dir: Path) -> int:
    task = store.get_task(args.task_id)
    if not task:
        print(f"Error: unknown task_id `{args.task_id}`", file=sys.stderr)
        return 1
    task = store.reconcile_task(task)
    if not args.no_consume:
        store.mark_manual_consumed(args.task_id)

    log_info = read_bounded_log(
        Path(task["log_path"]),
        tail_lines=0 if args.head > 0 else args.tail,
        head_lines=args.head,
        max_chars=args.max_chars,
        byte_offset=args.offset,
    )
    payload = {
        "task_id": task["task_id"],
        "status": task["status"],
        "log_path": task["log_path"],
        **log_info,
    }
    header = f"[logs] task_id={task['task_id']} status={task['status']} size={log_info['size_bytes']}B truncated={log_info['truncated']}"
    _emit(payload, args.json, header + "\n" + log_info["text"])
    return 0


def _cmd_send_input(args: argparse.Namespace, store: TaskStore, state_dir: Path) -> int:
    task = store.get_task(args.task_id)
    if not task:
        print(f"Error: unknown task_id `{args.task_id}`", file=sys.stderr)
        return 1
    task = store.reconcile_task(task)
    if task["status"] not in ("starting", "running"):
        print(f"Error: task `{args.task_id}` is not running (status={task['status']}).", file=sys.stderr)
        return 1
    if not task.get("control_path"):
        print("Error: task control channel not ready yet.", file=sys.stderr)
        return 1

    if args.eof and args.text is None and not args.stdin:
        resp = send_control_request(Path(task["control_path"]), {"action": "eof"})
    else:
        if args.stdin:
            raw = sys.stdin.buffer.read()
        elif args.text is not None:
            txt = args.text
            if args.newline and not txt.endswith("\n"):
                txt += "\n"
            raw = txt.encode("utf-8")
        else:
            print("Error: provide `--text`, `--stdin`, or `--eof`.", file=sys.stderr)
            return 2
        resp = send_control_request(
            Path(task["control_path"]),
            {
                "action": "send_input",
                "data_b64": encode_input_bytes(raw),
                "eof": bool(args.eof),
                "secret": bool(args.secret),
            },
        )

    _emit(resp, args.json, f"send-input -> {resp}")
    return 0 if resp.get("ok") else 1


def _kill_one_task(store: TaskStore, task_id: str, *, grace_sec: float, force: bool) -> dict[str, Any]:
    # Step 1: Atomically mark cancel_requested BEFORE sending any OS signal (anti-ghost wakeup!)
    task = store.request_cancel(task_id)
    if not task:
        return {"task_id": task_id, "ok": False, "error": "not found"}

    if task["status"] in TERMINAL_TASK_STATUSES:
        return {"task_id": task_id, "ok": True, "status": task["status"],
                "wakeup_status": task["wakeup_status"]}

    # Step 2: Ask supervisor cleanly via control channel if responsive
    if task.get("control_path") and Path(task["control_path"]).exists():
        send_control_request(
            Path(task["control_path"]),
            {"action": "terminate", "grace_sec": grace_sec, "force": force},
            timeout=max(3.0, grace_sec + 2.0),
        )

    # Step 3: Directly ensure child process tree is dead even if supervisor was wedged
    if task.get("child_pid") and is_pid_alive(task["child_pid"]):
        terminate_process_tree(
            task["child_pid"],
            pgid=task.get("child_pgid"),
            grace_sec=grace_sec,
            force=force,
        )

    # The IPC handler acknowledges after commit. Reconcile a lost supervisor once.
    cur, batch = store.record_task_finish(task_id, exit_code=None)
    if batch:
        flush_thread_wakeups(store, store.db_path.parent, thread_id=batch["thread_id"],
                             codex_home=batch["codex_home"], codex_bin=batch["codex_bin"])
    return {"task_id": task_id, "ok": True, "status": cur["status"], "wakeup_status": cur["wakeup_status"]}


def _cmd_kill(args: argparse.Namespace, store: TaskStore, state_dir: Path) -> int:
    res = _kill_one_task(store, args.task_id, grace_sec=args.grace_sec, force=args.force)
    _emit(
        res,
        args.json,
        f"[KILLED] task_id={res['task_id']} status={res.get('status')} wakeup={res.get('wakeup_status')} (ghost wakeup suppressed)",
    )
    return 0 if res.get("ok") else 1


def _cmd_kill_batch(args: argparse.Namespace, store: TaskStore, state_dir: Path) -> int:
    tasks = store.request_cancel_batch(args.batch_id)
    if not tasks:
        print(f"Error: unknown or empty batch_id `{args.batch_id}`", file=sys.stderr)
        return 1
    results = [
        _kill_one_task(store, t["task_id"], grace_sec=args.grace_sec, force=args.force)
        for t in tasks
    ]
    payload = {"batch_id": args.batch_id, "killed": results}
    lines = [f"[BATCH_KILLED] batch_id={args.batch_id} ({len(results)} tasks cancelled, wakeup suppressed)"]
    for r in results:
        lines.append(f"  - {r['task_id']}: status={r.get('status')} wakeup={r.get('wakeup_status')}")
    _emit(payload, args.json, "\n".join(lines))
    return 0


def _cmd_install_skill(args: argparse.Namespace, store: TaskStore, state_dir: Path) -> int:
    codex_home = get_codex_home(args.codex_home)
    dst = integration.install_skill(codex_home, guidance=not args.no_guidance)
    card = integration.configure_card(codex_home, enabled=not args.no_card, state_dir=state_dir)
    path = None if args.no_guidance else str(integration.instructions_path(codex_home))
    payload = {"ok": True, "installed_to": str(dst), "guidance_path": path, "progress_card": card}
    _emit(payload, args.json, f"Installed skill at {dst}\nDefault handoff guidance: {path or 'disabled'}")
    return 0


def _cmd_uninstall_skill(args: argparse.Namespace, store: TaskStore, state_dir: Path) -> int:
    integration.uninstall_skill(get_codex_home(args.codex_home))
    _emit({"ok": True}, args.json, "Removed unmodified codex-async skill and handoff guidance.")
    return 0


def _cmd_doctor(args: argparse.Namespace, store: TaskStore, state_dir: Path) -> int:
    codex_home = get_codex_home(args.codex_home)
    daemon = probe_daemon_status(codex_bin=args.codex_bin, codex_home=str(codex_home))
    codex_version = None
    if daemon["codex_bin"]:
        try:
            kwargs: dict[str, Any] = {
                "stdin": subprocess.DEVNULL,
                "stdout": subprocess.PIPE,
                "stderr": subprocess.PIPE,
                "text": True,
                "timeout": 8,
            }
            if is_windows():
                kwargs["creationflags"] = CREATE_NO_WINDOW
            res = subprocess.run([daemon["codex_bin"], "--version"], **kwargs)
            codex_version = (res.stdout or res.stderr or "").strip()
        except Exception as exc:
            codex_version = f"error: {exc}"

    skill_path = codex_home / "skills" / "codex-async" / "SKILL.md"
    recent_wakeups = store.recent_wakeup_events(limit=5)
    info = {
        "version": __version__,
        "platform": platform.platform(),
        "python": sys.version.split()[0],
        "is_windows": is_windows(),
        "is_wsl": is_wsl(),
        "codex_home": str(codex_home),
        "state_dir": str(state_dir),
        "codex_bin": daemon["codex_bin"],
        "codex_version": codex_version,
        "transport": os.environ.get("CODEX_ASYNC_TRANSPORT", "auto"),
        "codex_thread_id_env": os.environ.get("CODEX_THREAD_ID") or None,
        "daemon_running": daemon["daemon_running"],
        "daemon_socket": daemon["socket_path"],
        "daemon_details": daemon["details"],
        "daemon_error": daemon["error"],
        "skill_installed": skill_path.is_file(),
        "progress_card": integration.card_registered(codex_home),
        "skill_path": str(skill_path),
        "handoff_guidance": integration.guidance_installed(codex_home),
        "guidance_path": str(integration.instructions_path(codex_home)),
        "cli_on_path": shutil.which("codex-async"),
        "recent_wakeups": recent_wakeups,
    }
    lines = [
        f"codex-async {__version__} doctor",
        f"- platform:        {info['platform']} (wsl={info['is_wsl']})",
        f"- python:          {info['python']} ({sys.executable})",
        f"- codex_home:      {info['codex_home']}",
        f"- state_dir:       {info['state_dir']}",
        f"- codex_bin:       {info['codex_bin'] or 'NOT FOUND'}",
        f"- codex_version:   {info['codex_version'] or '-'}",
        f"- transport:       {info['transport']}",
        f"- daemon_running:  {info['daemon_running']} (socket={info['daemon_socket']})",
    ]
    if daemon["error"] and not daemon["daemon_running"]:
        lines.append(
            f"  hint: local `codex app-server daemon` is not reachable ({daemon['error']}). "
            "Auto mode tries to start a local listener when a task exits."
        )
    lines.extend(
        [
            f"- CODEX_THREAD_ID: {info['codex_thread_id_env'] or '(unset outside a Codex turn)'}",
            f"- skill_installed: {info['skill_installed']} ({info['skill_path']})",
            f"- progress_card:   {info['progress_card']}",
            f"- handoff_guidance: {info['handoff_guidance']} ({info['guidance_path']})",
            f"- cli_on_path:     {info['cli_on_path'] or 'NOT ON PATH'}",
            f"- recent_wakeups:  {len(recent_wakeups)}",
        ]
    )
    _emit(info, args.json, "\n".join(lines))
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="codex-async",
        description="Antigravity-style async task/subagent supervisor & reactive wakeup CLI for OpenAI Codex.",
    )
    p.add_argument("--version", action="version", version=f"codex-async {__version__}")
    p.add_argument("--state-dir", default=None, help="Override state directory (default: $CODEX_HOME/codex-async)")
    p.add_argument("--codex-home", default=None, help="Override CODEX_HOME")
    p.add_argument("--codex-bin", default=None, help="Override codex CLI binary path")

    sub = p.add_subparsers(dest="subcommand", required=True)

    handoff.add_parser(sub)

    flow = sub.add_parser("pipeline", help="Run ordered stages with one final wakeup")
    flow.add_argument("--spec", required=True, help="Stage JSON file or - for stdin")
    flow.add_argument("--cwd", help="Working directory for all stages")
    flow.add_argument("--name", default="pipeline")
    flow.add_argument("--thread", help="Owner thread (default: CODEX_THREAD_ID)")
    flow.add_argument("--no-wake", action="store_true", help="Run with local progress only")
    flow.add_argument("--json", action="store_true")
    flow.set_defaults(daemon=False, notify_timeout=None, batch=None, wait_ms=0, max_chars=500)

    resume = sub.add_parser("resume", help="Continue a pipeline after the user resolves a question")
    resume.add_argument("task_id")
    resume.add_argument("--after", type=int, required=True, help="Revision awaiting the user's decision")
    resume.add_argument("--thread")
    resume.add_argument("--json", action="store_true")

    accept = sub.add_parser("advance", help="Accept the verified current step and activate the next")
    accept.add_argument("--after", type=int, required=True, help="Expected current plan revision")
    accept.add_argument("--thread")
    accept.add_argument("--json", action="store_true")

    # run
    pr = sub.add_parser("run", help="Run a command with sync-to-async window and reactive wakeup")
    pr.add_argument("--wait-ms", type=int, default=3000, help="Sync wait window in ms before backgrounding (default: 3000; 0=immediate async)")
    pr.add_argument("--notify-timeout", type=int, default=None, help="Send a still-running reminder wakeup after N seconds")
    pr.add_argument("--daemon", action="store_true", help="Long-running daemon mode (dev server/watcher): background immediately, suppress completion wakeup")
    pr.add_argument("--name", default="", help="Human-readable task label")
    pr.add_argument("--cwd", default=None, help="Working directory (default: current directory)")
    pr.add_argument("--shell", default=None, help="Execute command via shell string (supports pipes, &&, env vars)")
    pr.add_argument("--thread", default=None, help="Target Codex thread ID (default: $CODEX_THREAD_ID)")
    pr.add_argument("--batch", default=None, help="Optional batch ID")
    pr.add_argument("--no-wake", action="store_true", help="Disable completion wakeup")
    pr.add_argument("--max-chars", type=int, default=4000, help="Max output chars for sync return")
    pr.add_argument("--json", action="store_true", help="JSON output")
    pr.add_argument("command", nargs=argparse.REMAINDER, help="Command to execute (prefix with `--`)")

    # agent
    pa = sub.add_parser("agent", help="Dispatch a background `codex exec` subagent with reactive wakeup")
    pa.add_argument("--role", required=True, help="Short role label (e.g. 'Code Reviewer')")
    pa.add_argument("--prompt", default=None, help="Task prompt text (or `-` to read from stdin)")
    pa.add_argument("--prompt-file", default=None, help="Path to a file containing the prompt")
    pa.add_argument("--cwd", default=None, help="Working directory")
    pa.add_argument("--sandbox", default="workspace-write", choices=["read-only", "workspace-write", "danger-full-access"])
    pa.add_argument("--model", default=None, help="Optional model override")
    pa.add_argument("--worktree", action="store_true", help="Run subagent in an isolated managed Git worktree")
    pa.add_argument("--persist-session", action="store_true", help="Persist subagent rollout instead of --ephemeral")
    pa.add_argument("--notify-timeout", type=int, default=None, help="Still-running reminder after N seconds")
    pa.add_argument("--thread", default=None, help="Parent thread ID (default: $CODEX_THREAD_ID)")
    pa.add_argument("--batch", default=None, help="Optional batch ID")
    pa.add_argument("--no-wake", action="store_true", help="Disable wakeup")
    pa.add_argument("--json", action="store_true", help="JSON output")

    # batch
    pb = sub.add_parser("batch", help="Fan out multiple parallel tasks/subagents with ONE aggregated wakeup")
    pb.add_argument("--name", default="batch", help="Batch name")
    pb.add_argument("--spec", default=None, help="JSON spec file (or `-` for stdin)")
    pb.add_argument("--cmd", action="append", default=None, help="Repeatable shell command item")
    pb.add_argument("--wake-mode", default="all", choices=["all", "each", "none"], help="Wake once when all finish (`all`, default), per task (`each`), or never (`none`)")
    pb.add_argument("--notify-timeout", type=int, default=None, help="Batch progress reminder after N seconds")
    pb.add_argument("--cwd", default=None, help="Default working directory")
    pb.add_argument("--sandbox", default="workspace-write", choices=["read-only", "workspace-write", "danger-full-access"])
    pb.add_argument("--model", default=None, help="Default model for subagents")
    pb.add_argument("--thread", default=None, help="Parent thread ID (default: $CODEX_THREAD_ID)")
    pb.add_argument("--no-wake", action="store_true", help="Disable wakeup")
    pb.add_argument("--json", action="store_true", help="JSON output")

    # list
    pl = sub.add_parser("list", help="List running and recent tasks (or batches)")
    pl.add_argument("--running", action="store_true", help="Only show active tasks")
    pl.add_argument("--status", default=None, help="Filter by status")
    pl.add_argument("--thread", default=None, help="Filter by thread ID")
    pl.add_argument("--batch", default=None, help="Filter by batch ID")
    pl.add_argument("--batches", action="store_true", help="List batches instead of individual tasks")
    pl.add_argument("--limit", type=int, default=20, help="Max items to show")
    pl.add_argument("--json", action="store_true", help="JSON output")

    recover = sub.add_parser("recover", help="Reconcile supervisors and retry undelivered events for one thread")
    recover.add_argument("--thread", help="Owner thread (default: CODEX_THREAD_ID)")
    recover.add_argument("--json", action="store_true")

    result = sub.add_parser("result", help="Read a local receipt for this conversation")
    result.add_argument("receipt", type=int)
    result.add_argument("--thread", help="Owner thread (default: CODEX_THREAD_ID)")
    result.add_argument("--details", action="store_true", help="Include bounded diagnostics and log excerpts")
    result.add_argument("--json", action="store_true")

    update = sub.add_parser("update-steps", help="Record a full conversation plan snapshot")
    update.add_argument("--spec", default="-", help="JSON file, defaults to stdin")
    update.add_argument("--new", action="store_true", help="Start a separate plan in this thread")
    update.add_argument("--after", type=int, help="Require this snapshot revision before updating")
    update.add_argument("--thread", help="Owner thread (default: CODEX_THREAD_ID)")
    update.add_argument("--json", action="store_true")

    progress = sub.add_parser("steps", help="Read conversation, task or batch progress without consuming wakeups")
    progress.add_argument("id", nargs="?", help="Plan, task or batch ID (default: this thread's plan)")
    progress.add_argument("--thread", help="Owner thread (default: CODEX_THREAD_ID)")
    progress.add_argument("--watch", action="store_true", help="Keep one plan on screen until it finishes")
    progress.add_argument("--history", action="store_true", help="Include plan revisions and task attempts")
    progress.add_argument("--json", action="store_true")

    # status
    ps = sub.add_parser("status", help="Inspect task metadata and bounded log tail")
    ps.add_argument("task_id")
    ps.add_argument("--tail", type=int, default=25, help="Tail lines to display")
    ps.add_argument("--max-chars", type=int, default=2500, help="Max log chars")
    ps.add_argument("--no-consume", action="store_true", help="Do not suppress pending wakeup when inspecting")
    ps.add_argument("--json", action="store_true", help="JSON output")

    # logs
    plg = sub.add_parser("logs", help="Read bounded task logs")
    plg.add_argument("task_id")
    plg.add_argument("--tail", type=int, default=60, help="Tail lines (default: 60)")
    plg.add_argument("--head", type=int, default=0, help="Head lines (if >0, reads from start)")
    plg.add_argument("--offset", type=int, default=None, help="Read from byte offset")
    plg.add_argument("--max-chars", type=int, default=4000, help="Max output chars")
    plg.add_argument("--no-consume", action="store_true", help="Do not suppress pending wakeup")
    plg.add_argument("--json", action="store_true", help="JSON output")

    # send-input
    psi = sub.add_parser("send-input", help="Send stdin bytes to a running background task")
    psi.add_argument("task_id")
    psi.add_argument("--text", default=None, help="Text to write to stdin")
    psi.add_argument("--newline", action="store_true", help="Append newline if missing")
    psi.add_argument("--stdin", action="store_true", help="Read payload from this CLI's stdin")
    psi.add_argument("--eof", action="store_true", help="Close child stdin after writing")
    psi.add_argument("--secret", action="store_true", help="Redact log audit marker")
    psi.add_argument("--json", action="store_true", help="JSON output")

    # kill
    pk = sub.add_parser("kill", help="Terminate a task and its entire process tree (suppresses ghost wakeup)")
    pk.add_argument("task_id")
    pk.add_argument("--grace-sec", type=float, default=3.0, help="Grace period before force kill")
    pk.add_argument("--force", action="store_true", help="Force kill immediately")
    pk.add_argument("--json", action="store_true", help="JSON output")

    # kill-batch
    pkb = sub.add_parser("kill-batch", help="Terminate all tasks in a batch and suppress batch wakeup")
    pkb.add_argument("batch_id")
    pkb.add_argument("--grace-sec", type=float, default=3.0)
    pkb.add_argument("--force", action="store_true")
    pkb.add_argument("--json", action="store_true")

    # doctor
    pd = sub.add_parser("doctor", help="Diagnose codex binary, app-server daemon, skill, and wakeup health")
    pd.add_argument("--json", action="store_true")

    # install-skill
    pis = sub.add_parser("install-skill", help="Install the bundled Codex Skill into $CODEX_HOME/skills/codex-async")
    pis.add_argument("--json", action="store_true")
    pis.add_argument("--no-guidance", action="store_true", help="Install only the skill and remove managed handoff guidance")
    pis.add_argument("--no-card", action="store_true", help="Skip the local MCP progress card")
    remove = sub.add_parser("uninstall-skill", help="Remove the installed skill and managed handoff guidance")
    remove.add_argument("--json", action="store_true")

    return p


def main(argv: Optional[list[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    state_dir = get_state_dir(override=args.state_dir, codex_home=args.codex_home)
    store = TaskStore(get_db_path(state_dir))

    dispatch = {
        "run": _cmd_run,
        "pipeline": _cmd_pipeline,
        "resume": _cmd_resume,
        "advance": _cmd_update_steps,
        "wait-login": _cmd_wait,
        "wait-for": _cmd_wait,
        "agent": _cmd_agent,
        "batch": _cmd_batch,
        "list": _cmd_list,
        "status": _cmd_status,
        "steps": _cmd_steps,
        "update-steps": _cmd_update_steps,
        "recover": _cmd_recover,
        "result": _cmd_result,
        "logs": _cmd_logs,
        "send-input": _cmd_send_input,
        "kill": _cmd_kill,
        "kill-batch": _cmd_kill_batch,
        "doctor": _cmd_doctor,
        "install-skill": _cmd_install_skill,
        "uninstall-skill": _cmd_uninstall_skill,
    }
    try:
        return dispatch[args.subcommand](args, store, state_dir)
    except Exception as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
