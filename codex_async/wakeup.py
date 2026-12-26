"""Reactive wakeup delivery, debounce coalescing, batch aggregation, and daemon diagnostics."""

from __future__ import annotations

import http.client
import json
import os
import subprocess
import time
import uuid
from pathlib import Path
from typing import Any, Optional

from . import app_server, handoff
from .paths import (
    build_codex_argv,
    format_duration,
    get_codex_home,
    get_daemon_socket_path,
    is_windows,
    read_bounded_log,
    resolve_codex_bin,
    sanitize_ansi,
    truncate_text,
)
from .proc import CREATE_NO_WINDOW, is_pid_alive
from .steps import batch_steps, checklist, read_plan, render_plan
from .store import TaskStore

DEFAULT_DEBOUNCE_SEC = 2.0
DEFAULT_MAX_DEBOUNCE_SEC = 5.0
SINGLE_WAKEUP_MAX_CHARS = 2400
MERGED_WAKEUP_MAX_CHARS = 3800


def _debounce_config() -> tuple[float, float]:
    try:
        debounce = float(os.environ.get("CODEX_ASYNC_DEBOUNCE_SEC", str(DEFAULT_DEBOUNCE_SEC)))
    except ValueError:
        debounce = DEFAULT_DEBOUNCE_SEC
    try:
        max_debounce = float(
            os.environ.get("CODEX_ASYNC_MAX_DEBOUNCE_SEC", str(DEFAULT_MAX_DEBOUNCE_SEC))
        )
    except ValueError:
        max_debounce = DEFAULT_MAX_DEBOUNCE_SEC
    return max(0.0, debounce), max(debounce, max_debounce)


def _task_duration(task: dict[str, Any]) -> Optional[float]:
    start = task.get("started_at") or task.get("created_at")
    end = task.get("finished_at") or time.time()
    if start is None:
        return None
    return max(0.0, float(end) - float(start))


def _read_agent_excerpt(task: dict[str, Any], max_chars: int = 850) -> str:
    msg_path_raw = task.get("last_message_path")
    if msg_path_raw:
        p = Path(msg_path_raw)
        if p.is_file() and p.stat().st_size > 0:
            raw = p.read_text(encoding="utf-8", errors="replace").strip()
            if raw:
                clean = sanitize_ansi(raw)
                text, _ = truncate_text(clean, max_chars=max_chars, keep="head_tail")
                return text
    log_info = read_bounded_log(Path(task["log_path"]), tail_lines=15, max_chars=max_chars)
    return log_info["text"].strip()


def _format_single_task_event(store: TaskStore, ev: dict[str, Any]) -> str:
    task = store.get_task(ev["task_id"]) if ev.get("task_id") else None
    if not task:
        return f"[codex-async] Event {ev['event_type']} for task {ev.get('task_id')}"

    dur = format_duration(_task_duration(task))
    label = task.get("role") or task.get("name") or task["task_id"]

    if task["kind"] in handoff.NAMES:
        if task["status"] == "completed" and task["exit_code"] == 0:
            action = (
                "Verify the result against the original request before continuing. "
                "A signal alone cannot grant consent or resolve a user decision."
            )
        else:
            action = "Keep this step open. Ask for a manual handoff if it is still needed."
        return "\n".join([
            f"[codex-async wakeup] {handoff.NAMES[task['kind']]} {task['task_id']} ({dur}).",
            handoff.outcome(task["kind"], task["exit_code"]),
            action,
        ])

    if ev["event_type"] == "task_timeout":
        tail = read_bounded_log(Path(task["log_path"]), tail_lines=12, max_chars=900)["text"].strip()
        lines = [
            "[codex-async reminder] Background task is still running past its timeout alert.",
            f"- task_id: {task['task_id']} ({label})",
            f"- kind: {task['kind']} | status: {task['status']} | elapsed: {dur} | timeout_alert: {task.get('notify_timeout_sec')}s",
            f"- cwd: {task['cwd']}",
            f"- log_path: {task['log_path']}",
            f"- next: inspect with `codex-async status {task['task_id']}` or `codex-async logs {task['task_id']}`, send stdin with `codex-async send-input`, or terminate with `codex-async kill {task['task_id']}`.",
        ]
        if tail:
            lines.append("- recent_log_tail:")
            lines.append("```text")
            lines.append(tail)
            lines.append("```")
        msg, _ = truncate_text("\n".join(lines), SINGLE_WAKEUP_MAX_CHARS, keep="head_tail")
        return msg

    # task_exit
    if task["kind"] == "agent":
        excerpt = _read_agent_excerpt(task, max_chars=1100)
        lines = [
            "[codex-async wakeup] Background subagent finished.",
            f"- task_id: {task['task_id']} | role: {label}",
            f"- status: {task['status']} | exit_code: {task['exit_code']} | duration: {dur}",
            f"- last_message_path: {task.get('last_message_path') or '-'}",
            f"- log_path: {task['log_path']}",
        ]
        if task.get("error_message"):
            lines.append(f"- error: {task['error_message']}")
        if excerpt:
            lines.append("- subagent_summary_excerpt:")
            lines.append("```text")
            lines.append(excerpt)
            lines.append("```")
        lines.append(
            "Continue your plan using this result. Read last_message_path or run `codex-async logs` if you need full details."
        )
        msg, _ = truncate_text("\n".join(lines), SINGLE_WAKEUP_MAX_CHARS, keep="head_tail")
        return msg

    tail = read_bounded_log(Path(task["log_path"]), tail_lines=18, max_chars=1000)["text"].strip()
    lines = [
        "[codex-async wakeup] Background task finished.",
        f"- task_id: {task['task_id']}" + (f" ({label})" if label != task["task_id"] else ""),
        f"- status: {task['status']} | exit_code: {task['exit_code']} | duration: {dur}",
        f"- cwd: {task['cwd']}",
        f"- log_path: {task['log_path']}",
    ]
    if task.get("error_message"):
        lines.append(f"- error: {task['error_message']}")
    if tail:
        lines.append("- log_tail:")
        lines.append("```text")
        lines.append(tail)
        lines.append("```")
    lines.append(
        f"Continue your plan now. If you need more output, read `{task['log_path']}` or run `codex-async logs {task['task_id']} --tail 80`."
    )
    msg, _ = truncate_text("\n".join(lines), SINGLE_WAKEUP_MAX_CHARS, keep="head_tail")
    return msg


def _format_batch_event(store: TaskStore, ev: dict[str, Any]) -> str:
    batch_id = ev.get("batch_id")
    batch = store.get_batch(batch_id) if batch_id else None
    tasks = store.list_batch_tasks(batch_id) if batch_id else []
    if not batch:
        return f"[codex-async] Batch event {ev['event_type']} for {batch_id}"

    dur = format_duration((batch.get("finished_at") or time.time()) - float(batch["created_at"]))
    ok_cnt = sum(1 for t in tasks if t["status"] == "completed")
    fail_cnt = sum(1 for t in tasks if t["status"] in ("failed", "orphaned"))
    run_cnt = sum(1 for t in tasks if t["status"] in ("starting", "running"))
    kill_cnt = sum(1 for t in tasks if t["status"] == "killed")

    if ev["event_type"] == "batch_timeout":
        lines = [
            f"[codex-async reminder] Batch `{batch['batch_id']}` ({batch['name'] or 'unnamed'}) exceeded timeout alert ({batch.get('notify_timeout_sec')}s).",
            f"- progress: {ok_cnt} completed, {fail_cnt} failed, {run_cnt} running, {kill_cnt} killed (total {len(tasks)}, elapsed {dur})",
            checklist(batch_steps(tasks), limit=8),
        ]
        for t in tasks:
            label = t.get("role") or t.get("name") or t["task_id"]
            lines.append(
                f"  - {t['task_id']} [{t['kind']}:{label}] status={t['status']} exit={t['exit_code']} log={t['log_path']}"
            )
        lines.append(
            f"Inspect running tasks with `codex-async list --batch {batch['batch_id']}` or cancel via `codex-async kill-batch {batch['batch_id']}`."
        )
        msg, _ = truncate_text("\n".join(lines), MERGED_WAKEUP_MAX_CHARS, keep="head_tail")
        return msg

    lines = [
        f"[codex-async wakeup] Batch `{batch['batch_id']}`"
        + (f" ({batch['name']})" if batch.get("name") else "")
        + f" finished: {batch['status']}",
        f"- summary: {ok_cnt}/{len(tasks)} succeeded, {fail_cnt} failed, {kill_cnt} killed | duration: {dur}",
        checklist(batch_steps(tasks), limit=8),
    ]
    per_item_budget = max(240, min(750, 2400 // max(1, len(tasks))))
    for t in tasks:
        label = t.get("role") or t.get("name") or t["task_id"]
        tdur = format_duration(_task_duration(t))
        lines.append(
            f"\n### {label} (`{t['task_id']}` | {t['kind']} | {t['status']} | exit={t['exit_code']} | {tdur})"
        )
        if t["kind"] == "agent":
            if t.get("last_message_path"):
                lines.append(f"- report: {t['last_message_path']}")
            lines.append(f"- log: {t['log_path']}")
            excerpt = _read_agent_excerpt(t, max_chars=per_item_budget)
        else:
            lines.append(f"- log: {t['log_path']}")
            excerpt = read_bounded_log(Path(t["log_path"]), tail_lines=10, max_chars=per_item_budget)[
                "text"
            ].strip()
        if t.get("error_message"):
            lines.append(f"- error: {t['error_message']}")
        if excerpt:
            lines.append("```text")
            lines.append(excerpt)
            lines.append("```")

    lines.append(
        "\nSynthesize the results above and continue your plan. Read individual report/log paths only where deeper details are needed."
    )
    msg, _ = truncate_text("\n".join(lines), MERGED_WAKEUP_MAX_CHARS, keep="head_tail")
    return msg


def _event_summary(store: TaskStore, events: list[dict[str, Any]]) -> str:
    if len(events) == 1:
        ev = events[0]
        if ev["event_type"] in ("batch_done", "batch_timeout"):
            return _format_batch_event(store, ev)
        return _format_single_task_event(store, ev)

    lines = [
        f"[codex-async wakeup] {len(events)} background events coalesced for this thread:",
    ]
    per_budget = max(250, min(700, 2600 // len(events)))
    for idx, ev in enumerate(events, 1):
        if ev["event_type"] in ("batch_done", "batch_timeout"):
            part = _format_batch_event(store, ev)
        else:
            part = _format_single_task_event(store, ev)
        part_cut, _ = truncate_text(part, max_chars=per_budget, keep="head_tail")
        lines.append(f"\n--- Event {idx}/{len(events)} ({ev['event_type']}) ---")
        lines.append(part_cut)

    lines.append(
        "\nReview these coalesced updates and continue your plan. Inspect specific task logs with `codex-async logs <task_id>` if needed."
    )
    msg, _ = truncate_text("\n".join(lines), MERGED_WAKEUP_MAX_CHARS, keep="head_tail")
    return msg


def format_wakeup_message(events: list[dict[str, Any]]) -> str:
    """Keep both native and user-visible queue transports free of task data."""
    return f"codex-async result {int(events[0]['event_id'])}"


def _result_status(store: TaskStore, event: dict[str, Any]) -> str:
    """Return enough information to choose the next check without opening logs."""
    if event["batch_id"]:
        batch = store.get_batch(event["batch_id"])
        if not batch:
            return "Unknown batch"
        tasks = store.list_batch_tasks(batch["batch_id"])
        succeeded = sum(t["status"] == "completed" for t in tasks)
        return f"{batch['batch_id']} {batch['status']} ({succeeded}/{len(tasks)} succeeded)"
    task = store.get_task(event["task_id"])
    if not task:
        return "Unknown task"
    status = f"{task['task_id']} {task['kind']} {task['status']} exit={task['exit_code']}"
    if task["kind"] == "pipeline":
        if event["event_type"] == "task_input":
            plan = read_plan(store, job_id=task["task_id"])
            revision = json.loads(event["payload_json"])["revision"]
            if plan["revision"] != revision or plan["state"] != "waiting_for_user":
                return "This question has been resolved. Skip it."
            return f"{task['task_id']} needs input. Ask the pending question once and await the user."
        if task["status"] == "completed":
            return f"{task['task_id']} all stages verified. Give one final summary."
        return f"{status}. Inspect the blocked step and preserve completed work."
    if task["kind"] in handoff.NAMES:
        status += " " + handoff.outcome(task["kind"], task["exit_code"])
    return status


def format_result(store: TaskStore, events: list[dict[str, Any]], *, details: bool = False) -> str:
    """Retrieve local results on demand. Always recheck the current plan revision."""
    if details:
        summary = _event_summary(store, events)
    else:
        lines = [f"{e['event_type']} {_result_status(store, e)}" for e in events]
        summary, _ = truncate_text("\n".join(lines), max_chars=1300, keep="head_tail")
    plans = {}
    reviewed = True
    for event in events:
        job_id = event.get("batch_id") or event.get("task_id")
        if event.get("task_id"):
            task = store.get_task(job_id)
            if task and task["batch_id"]:
                job_id = task["batch_id"]
        plan = read_plan(store, job_id=job_id)
        if not plan or "submitted_revision" not in plan or plan["state"] != "fully_idle":
            reviewed = False
        if plan:
            plans[plan["plan_id"]] = render_plan(plan, limit=5)
    if reviewed and not details:
        return "This plan was already verified. Ignore this late receipt and end quietly."
    context = "\n".join(plans.values())
    context, _ = truncate_text(context, max_chars=1000, keep="head")
    continuation = (
        "Internal event. Continue silently after checking the outcome and latest instructions. "
        "Update progress silently. Summarize once at the end. "
        "Ask for input only when blocked."
    )
    if not details:
        continuation += f" For diagnostics: {format_wakeup_message(events)} --details"
    limit = SINGLE_WAKEUP_MAX_CHARS if len(events) == 1 and not events[0].get("batch_id") else MERGED_WAKEUP_MAX_CHARS
    summary, _ = truncate_text(summary, max_chars=limit - len(context) - len(continuation) - 4, keep="head")
    return "\n".join(part for part in (summary, context, continuation) if part)


def deliver_codex_queue(
    *,
    codex_bin: Optional[str],
    codex_home: Optional[str],
    thread_id: str,
    message: str,
    max_attempts: int = 3,
    audit_log_path: Optional[Path] = None,
) -> tuple[bool, int, Optional[str]]:
    """Invoke `codex queue --resume --thread <id> --message <msg>` with retry/backoff."""
    resolved = resolve_codex_bin(explicit=codex_bin, codex_home=codex_home)
    if not resolved:
        return False, 1, "could not locate native codex CLI binary"

    env = os.environ.copy()
    if codex_home:
        env["CODEX_HOME"] = codex_home
    # Ensure sibling node dir is in PATH if resolved is a script wrapper
    bin_dir = str(Path(resolved).parent)
    if bin_dir not in env.get("PATH", "").split(os.pathsep):
        env["PATH"] = bin_dir + os.pathsep + env.get("PATH", "")

    effective_msg = message
    if is_windows() and resolved.lower().endswith((".cmd", ".bat")):
        # cmd.exe batch wrappers truncate arguments at literal newlines
        effective_msg = " | ".join(line.strip() for line in message.splitlines() if line.strip())

    cmd = build_codex_argv(
        resolved, "queue", "--resume", "--thread", thread_id, "--message", effective_msg
    )
    backoffs = (0.0, 1.0, 3.0, 6.0)
    last_err: Optional[str] = None
    attempts = 0

    for attempt in range(1, max_attempts + 1):
        attempts = attempt
        if attempt > 1:
            time.sleep(backoffs[min(attempt - 1, len(backoffs) - 1)])
        try:
            kwargs: dict[str, Any] = {
                "stdin": subprocess.DEVNULL,
                "stdout": subprocess.PIPE,
                "stderr": subprocess.PIPE,
                "text": True,
                "encoding": "utf-8",
                "errors": "replace",
                "env": env,
                "timeout": 30,
            }
            if is_windows():
                kwargs["creationflags"] = CREATE_NO_WINDOW
            res = subprocess.run(cmd, **kwargs)
            combined = ((res.stdout or "") + "\n" + (res.stderr or "")).strip()
            _append_wakeup_log(
                audit_log_path,
                f"attempt={attempt} rc={res.returncode} bin={resolved} thread={thread_id} out={combined[:500]!r}",
            )
            if res.returncode == 0:
                return True, attempts, combined or None
            last_err = f"exit={res.returncode}: {combined[:400]}"
        except subprocess.TimeoutExpired as exc:
            raise app_server.Unconfirmed("queue acknowledgement timed out") from exc
        except Exception as exc:
            last_err = f"{type(exc).__name__}: {exc}"
            _append_wakeup_log(
                audit_log_path,
                f"attempt={attempt} exception={last_err} bin={resolved} thread={thread_id}",
            )

    return False, attempts, last_err


def _append_wakeup_log(path: Optional[Path], line: str) -> None:
    if not path:
        return
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        ts = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime())
        with path.open("a", encoding="utf-8") as f:
            f.write(f"[{ts}] {line}\n")
    except OSError:
        pass


def _deliver(
    codex_bin: Optional[str], codex_home: Optional[str], thread_id: str,
    message: str, audit_log: Path,
) -> tuple[str, int, dict[str, Any], Optional[str]]:
    """Text queue delivery is opt-in: it creates a user message even on a failed resume."""
    resolved = resolve_codex_bin(explicit=codex_bin, codex_home=codex_home)
    mode = os.environ.get("CODEX_ASYNC_TRANSPORT", "auto")
    if mode not in ("auto", "native", "queue"):
        return "failed", 0, {}, "Invalid CODEX_ASYNC_TRANSPORT"
    if not resolved:
        return "failed", 0, {}, "Codex CLI unavailable"
    if mode != "queue":
        try:
            with app_server.connect(resolved, codex_home, autostart=mode == "auto") as client:
                turn_id = client.deliver(thread_id, message)
            return "sent", 1, {"transport": "native", "turn_id": turn_id}, None
        except app_server.Unconfirmed as exc:
            return "uncertain", 1, {"transport": "native"}, str(exc)
        except (OSError, ValueError, KeyError, http.client.HTTPException, app_server.Rejected) as exc:
            reason = f"App Server unavailable: {exc}"
            _append_wakeup_log(audit_log, reason)
            return "failed", 1, {"transport": "native"}, reason
    try:
        ok, attempts, detail = deliver_codex_queue(
            codex_bin=resolved, codex_home=codex_home, thread_id=thread_id,
            message=message, audit_log_path=audit_log,
        )
    except app_server.Unconfirmed as exc:
        return "uncertain", 1, {"transport": "queue"}, str(exc)
    if not ok:
        return "failed", attempts, {"transport": "queue"}, detail
    # codex queue can exit 0 with a warning when the resume portion failed.
    output = (detail or "").lower()
    if "resume" in output and any(word in output for word in ("warn", "fail", "could not")):
        return "queued_only", attempts, {"transport": "queue"}, detail
    return "sent", attempts, {"transport": "queue"}, None


def flush_thread_wakeups(
    store: TaskStore,
    state_dir: Path,
    *,
    thread_id: str,
    codex_home: Optional[str],
    codex_bin: Optional[str],
    debounce_sec: Optional[float] = None,
) -> bool:
    """Coordinate debounce & single-flight delivery of pending wakeup events for `thread_id`.
    If another worker already owns the lease for this thread, return cleanly so it merges our event."""
    owner_token = uuid.uuid4().hex
    owner_pid = os.getpid()
    if not store.try_acquire_wakeup_lease(
        thread_id, owner_token, owner_pid, ttl_sec=150.0, is_pid_alive_fn=is_pid_alive
    ):
        # Another worker is actively debouncing & will claim and deliver our pending event.
        return True

    default_deb, max_deb = _debounce_config()
    deb = default_deb if debounce_sec is None else max(0.0, debounce_sec)
    max_wait = max(deb, max_deb)
    audit_log = state_dir / "logs" / "wakeup.log"

    try:
        # Sleep only until a real quiet-window deadline. An arrival can extend
        # that deadline, but there is no fixed-interval database check.
        deadline = time.monotonic() + max_wait
        delay = deb
        while delay > 0:
            time.sleep(delay)
            latest = store.latest_pending_wakeup_time(thread_id)
            if latest is None:
                break
            delay = min(deadline - time.monotonic(), latest + deb - time.time())

        delivered_any = True
        while True:
            events = store.claim_pending_wakeups(thread_id, owner_token)
            if not events:
                break
            message = format_wakeup_message(events)
            status, attempts, receipt, error = _deliver(
                events[0]["codex_bin"] or codex_bin, events[0]["codex_home"] or codex_home,
                thread_id, message, audit_log,
            )
            store.finalize_wakeup_events(
                events, status=status, attempts=attempts, receipt=receipt, error=error,
            )
            _append_wakeup_log(
                audit_log,
                f"thread={thread_id} events={[e['event_id'] for e in events]} status={status} receipt={receipt}",
            )
            if status != "sent":
                delivered_any = False
        return delivered_any
    finally:
        store.release_wakeup_lease(thread_id, owner_token)


def probe_daemon_status(
    codex_bin: Optional[str] = None,
    codex_home: Optional[str] = None,
) -> dict[str, Any]:
    """Check whether the local `codex app-server daemon` is reachable."""
    resolved = resolve_codex_bin(explicit=codex_bin, codex_home=codex_home)
    sock = get_daemon_socket_path(codex_home)
    info: dict[str, Any] = {
        "codex_bin": resolved,
        "codex_home": str(get_codex_home(codex_home)),
        "socket_path": str(sock),
        "socket_exists": sock.exists() or sock.is_symlink(),
        "daemon_running": False,
        "details": None,
        "error": None,
    }
    if not resolved:
        info["error"] = "codex CLI binary not found"
        return info

    env = os.environ.copy()
    if codex_home:
        env["CODEX_HOME"] = str(get_codex_home(codex_home))
    bin_dir = str(Path(resolved).parent)
    if bin_dir not in env.get("PATH", "").split(os.pathsep):
        env["PATH"] = bin_dir + os.pathsep + env.get("PATH", "")

    try:
        kwargs: dict[str, Any] = {
            "stdin": subprocess.DEVNULL,
            "stdout": subprocess.PIPE,
            "stderr": subprocess.PIPE,
            "text": True,
            "encoding": "utf-8",
            "errors": "replace",
            "env": env,
            "timeout": 8,
        }
        if is_windows():
            kwargs["creationflags"] = CREATE_NO_WINDOW
        res = subprocess.run([resolved, "app-server", "daemon", "version"], **kwargs)
        out = (res.stdout or "").strip()
        err = (res.stderr or "").strip()
        if res.returncode == 0 and out:
            try:
                parsed = json.loads(out)
                info["details"] = parsed
                info["daemon_running"] = parsed.get("status") == "running"
            except json.JSONDecodeError:
                info["details"] = out
                info["daemon_running"] = True
        else:
            info["error"] = (err or out or f"exit {res.returncode}")[:300]
    except Exception as exc:
        info["error"] = str(exc)
    return info
