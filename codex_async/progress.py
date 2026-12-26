"""Plan snapshots and the local, replace-in-place progress report."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import tempfile
import time
import warnings
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .handoff import NAMES as WAIT_NAMES
from .proc import is_pid_alive

if TYPE_CHECKING:
    from .store import TaskStore

MARKERS = {
    "done": "✅",
    "in_progress": "🔄",
    "pending": "⏳",
    "waiting_for_user": "⏸️",
    "waiting_for_login": "⏸️",
    "failed": "❌",
    "cancelled": "⏹️",
    "killed": "⏹️",
    "orphaned": "⚠️",
    "supervisor_lost": "⚠️",
    "ready_for_review": "🔍",
}


def current(conn: sqlite3.Connection, thread_id: str) -> sqlite3.Row | None:
    # A late update from an older pipeline must not replace a newer objective.
    return conn.execute(
        """
        SELECT * FROM plan_snapshots WHERE plan_id=(
            SELECT plan_id FROM plan_snapshots WHERE thread_id=?
            GROUP BY plan_id ORDER BY MIN(revision) DESC LIMIT 1
        ) ORDER BY revision DESC LIMIT 1
        """,
        (thread_id,),
    ).fetchone()


def for_job(conn: sqlite3.Connection, job_id: str) -> sqlite3.Row | None:
    return conn.execute(
        """
        SELECT p.* FROM plan_members m JOIN plan_snapshots s USING(revision)
        JOIN plan_snapshots p ON p.plan_id=s.plan_id
        WHERE m.job_id=COALESCE((SELECT batch_id FROM tasks WHERE task_id=?), ?)
        ORDER BY p.revision DESC LIMIT 1
        """,
        (job_id, job_id),
    ).fetchone()


def managed(conn: sqlite3.Connection, plan_id: str) -> bool:
    return (
        conn.execute(
            "SELECT 1 FROM plan_members m JOIN tasks t ON t.task_id=m.job_id "
            "JOIN plan_snapshots s USING(revision) WHERE s.plan_id=? AND t.kind='pipeline'",
            (plan_id,),
        ).fetchone()
        is not None
    )


def snapshot(conn: sqlite3.Connection, plan_id: str, thread_id: str, steps: list[dict]) -> int:
    result = conn.execute(
        "INSERT INTO plan_snapshots(plan_id,thread_id,steps_json,created_at) VALUES(?,?,?,?)",
        (plan_id, thread_id, json.dumps(steps, ensure_ascii=False), time.time()),
    )
    return result.lastrowid


def jobs(conn: sqlite3.Connection, plan_id: str) -> list[dict[str, Any]]:
    # Keep command text, prompts and logs out of plan history. A batch binds once,
    # before any child can finish, and all its children inherit the same revision.
    rows = conn.execute(
        """
        SELECT s.revision, t.task_id, t.batch_id, t.kind, t.name, t.status,
               t.exit_code, t.created_at, t.started_at, t.finished_at, t.consumed_by,
               t.supervisor_pid, t.child_pid, t.sync_active,
               CASE WHEN b.wake_mode='all' THEN b.wakeup_status
                    ELSE t.wakeup_status END AS wakeup_status
        FROM plan_snapshots s JOIN plan_members m ON m.revision=s.revision
        JOIN tasks t ON t.task_id=m.job_id OR t.batch_id=m.job_id
        LEFT JOIN batches b ON b.batch_id=t.batch_id
        WHERE s.plan_id=? ORDER BY t.created_at, t.rowid
        """,
        (plan_id,),
    )
    return [dict(row) for row in rows]


def report_path(db_path: Path, plan_id: str) -> Path:
    return db_path.parent / "plans" / f"{plan_id}.md"


def stage_lines(steps: list[dict], limit: int | None = None) -> list[str]:
    count = sum(step["status"] == "done" for step in steps)
    lines = [f"{count}/{len(steps)} steps"]
    start = max(0, min(count - 1, len(steps) - limit)) if limit else 0
    if start:
        lines.append(f"... {start} earlier")
    visible = steps[start : start + limit] if limit else steps
    for step in visible:
        label = step["title"]
        if limit and len(label) > 80:
            label = label[:77] + "..."
        lines.append(f"- {MARKERS[step['status']]} {label}")
        if step.get("ask"):
            lines.append(f"  {step['ask']}")
    hidden = len(steps) - start - len(visible)
    if hidden:
        lines.append(f"... {hidden} more")
    return lines


def current_path(db_path: Path, thread_id: str) -> Path:
    # A thread can start another plan. Keep the same link without using arbitrary IDs as paths.
    key = hashlib.sha256(thread_id.encode()).hexdigest()[:24]
    return db_path.parent / "plans" / "current" / f"{key}.md"


def _state(steps: list[dict], active: list[dict], recent: list[dict]) -> str:
    if any(s["status"] == "waiting_for_user" for s in steps):
        return "waiting_for_user"
    if any(s["status"] in ("failed", "cancelled") for s in steps):
        return "blocked"
    if active:
        if all(t["kind"] == "login" for t in active):
            return "waiting_for_login"
        if all(t["kind"] in WAIT_NAMES for t in active):
            return "waiting_for_user"
        if all(t["kind"] == "agent" for t in active):
            return "waiting_for_subagents"
        return "waiting_for_tasks"
    if all(s["status"] == "done" for s in steps):
        return "fully_idle"
    if not recent:
        return "in_progress"
    # A successful sibling cannot mask a failure. A later retry can return to review.
    latest = recent[-1]
    for job in recent:
        concurrent = (job["finished_at"] or job["created_at"]) >= latest["created_at"]
        same_batch = latest["batch_id"] and job["batch_id"] == latest["batch_id"]
        if (concurrent or same_batch) and job["status"] != "completed":
            return "blocked"
    return "ready_for_review"


def overview(db_path: Path, row: sqlite3.Row, tasks: list[dict]) -> dict[str, Any]:
    """Share one view between the checklist, CLI and card. Exit alone never accepts a step."""
    steps = json.loads(row["steps_json"])
    active = [t for t in tasks if t["status"] in ("starting", "running")]
    recent = [
        t
        for t in tasks
        if t["kind"] == "pipeline"
        or t["revision"] == row["revision"]
        or (t["finished_at"] and t["finished_at"] >= row["created_at"])
    ]
    state = _state(steps, active, recent)
    problems = [t for t in recent if t["status"] in ("failed", "orphaned", "killed")]
    health = state
    if any(t["supervisor_pid"] and not is_pid_alive(t["supervisor_pid"]) for t in active):
        health = "supervisor_lost"
    elif state == "blocked" and problems:
        health = problems[-1]["status"]
    elif state in ("waiting_for_tasks", "waiting_for_subagents"):
        health = "running" if any(t["status"] == "running" for t in active) else "starting"
    delivery = next(
        (
            t["wakeup_status"]
            for t in reversed(recent)
            if t["wakeup_status"] in ("failed", "uncertain", "queued_only")
        ),
        None,
    )
    return {
        "plan_id": row["plan_id"],
        "report_path": str(report_path(db_path, row["plan_id"])),
        "current_report_path": str(current_path(db_path, row["thread_id"])),
        "revision": row["revision"],
        "state": state,
        "health": health,
        "completed": sum(s["status"] == "done" for s in steps),
        "total": len(steps),
        "steps": steps,
        "active_tasks": [t["task_id"] for t in active],
        "started_at": min((t["started_at"] or t["created_at"] for t in active), default=None),
        "updated_at": max(
            [row["created_at"]]
            + [t["finished_at"] or t["started_at"] or t["created_at"] for t in recent]
        ),
        "failed_attempts": len(problems),
        "last_error_exit": problems[-1]["exit_code"] if problems else None,
        "delivery_issue": delivery,
        "delivery_pending": any(
            t["wakeup_status"] == "queued" and not t["sync_active"] for t in recent
        ),
    }


def report_lines(plan: dict, limit: int | None = None) -> list[str]:
    health = plan["health"]
    details = [health]
    if plan["active_tasks"]:
        details.append(f"active={len(plan['active_tasks'])}")
    if plan["failed_attempts"]:
        details.append(f"unsuccessful={plan['failed_attempts']}")
        if plan["last_error_exit"] is not None:
            details.append(f"exit={plan['last_error_exit']}")
    if plan["delivery_issue"]:
        details.append(f"wakeup={plan['delivery_issue']}")
    elif plan["delivery_pending"]:
        details.append("wakeup=pending")
    details.append(time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(plan["updated_at"])))
    steps = plan["steps"]
    if health in MARKERS and health != "in_progress":
        # Only the display changes. The verified checklist and its revision stay intact.
        steps = [dict(s, status=health) if s["status"] == "in_progress" else s for s in steps]
    lines = stage_lines(steps, limit)
    lines.insert(1, " · ".join(details))
    return lines


def refresh_job(store: TaskStore, job_id: str) -> None:
    with store.transaction(read_only=True) as conn:
        row = for_job(conn, job_id)
    if row:
        refresh_report(store, row["plan_id"])


def _replace(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as tmp:
        staged = Path(tmp.name)
    try:
        staged.write_text(content, encoding="utf-8")
        os.replace(staged, path)
    finally:
        staged.unlink(missing_ok=True)


def refresh_report(store: TaskStore, plan_id: str) -> None:
    """Serialize refreshes with edits. A locked preview must not lose a completion event."""
    with store.transaction() as conn:
        row = conn.execute(
            "SELECT * FROM plan_snapshots WHERE plan_id=? ORDER BY revision DESC LIMIT 1",
            (plan_id,),
        ).fetchone()
        plan = overview(store.db_path, row, jobs(conn, plan_id))
        lines = report_lines(plan)
        content = "## " + lines[0] + "\n\n" + lines[1] + "\n\n" + "\n".join(lines[2:]) + "\n"
        paths = [plan["report_path"]]
        if current(conn, row["thread_id"])["plan_id"] == plan_id:
            paths.append(plan["current_report_path"])
        for path in paths:
            try:
                _replace(Path(path), content)
            except OSError as exc:
                warnings.warn(f"Could not update progress file ({exc}). Read codex-async steps.")
