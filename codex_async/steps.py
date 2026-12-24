"""Conversation plans, immutable submission links and read-only progress views."""

from __future__ import annotations

import json
import sqlite3
from typing import Any

from . import progress
from .handoff import NAMES as WAIT_NAMES
from .paths import sanitize_ansi
from .store import TaskStore, generate_id


def normalize_steps(spec: Any) -> list[dict[str, str]]:
    if isinstance(spec, dict):
        spec = spec.get("steps")
    if not isinstance(spec, list) or not spec:
        raise ValueError("Expected a non-empty array of {title, status} steps.")
    steps = []
    for item in spec:
        if not isinstance(item, dict) or not isinstance(item.get("title"), str):
            raise ValueError("Each step needs a title.")
        title = " ".join(sanitize_ansi(item["title"]).split())
        if not title or item.get("status") not in ("pending", "in_progress", "done"):
            raise ValueError("Use a non-empty title and pending, in_progress or done.")
        steps.append({"title": title, "status": item["status"]})
    return steps


def _jobs(conn: sqlite3.Connection, plan_id: str) -> list[dict[str, Any]]:
    # Keep command text, prompts and logs out of plan history. A batch binds once,
    # before any child can finish, and all its children inherit the same revision.
    rows = conn.execute(
        """
        SELECT s.revision, t.task_id, t.batch_id, t.kind, t.name, t.status,
               t.exit_code, t.created_at, t.finished_at, t.consumed_by,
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


def update_steps(
    store: TaskStore,
    thread_id: str | None,
    spec: Any,
    *,
    new: bool,
    after: int | None,
) -> str:
    """Replace the complete plan, preserving the original plan-ID API."""
    plan_id, _ = update_with_report(store, thread_id, spec, new=new, after=after)
    return plan_id


def update_with_report(
    store: TaskStore,
    thread_id: str | None,
    spec: Any,
    *,
    new: bool,
    after: int | None,
) -> tuple[str, dict[str, Any]]:
    """Record verified progress quietly and request a summary once per plan."""
    if not thread_id:
        raise ValueError("Set CODEX_THREAD_ID or pass --thread to update a conversation plan.")
    steps = normalize_steps(spec)
    silent = {"kind": "silent", "lines": []}
    with store.transaction() as conn:
        prev = progress.current(conn, thread_id)
        if after is not None and (not prev or after != prev["revision"]):
            raise ValueError("Stale plan revision. Read the latest steps before updating.")
        if new or not prev:
            plan_id = generate_id("p")
        else:
            plan_id = prev["plan_id"]
            if progress.managed(conn, plan_id):
                raise ValueError("The pipeline manages this checklist. Use --new for another plan.")
            old = json.loads(prev["steps_json"])
            if old == steps:
                return plan_id, silent
            accepting = sum(s["status"] == "done" for s in steps) > sum(
                s["status"] == "done" for s in old
            )
            if accepting and not any(s["status"] == "in_progress" for s in steps):
                for step in steps:
                    if step["status"] == "pending":
                        step["status"] = "in_progress"
                        break
            if all(step["status"] == "done" for step in steps):
                active = conn.execute(
                    "SELECT 1 FROM plan_members m JOIN plan_snapshots s USING(revision) "
                    "LEFT JOIN tasks t ON t.task_id=m.job_id "
                    "LEFT JOIN batches b ON b.batch_id=m.job_id "
                    "WHERE s.plan_id=? AND (t.status IN ('starting','running') OR b.status='running')",
                    (plan_id,),
                ).fetchone()
                if active:
                    raise ValueError("Plan still has active work. Wait for the outstanding results.")
        complete = all(s["status"] == "done" for s in steps)
        summarize = complete and not any(
            all(s["status"] == "done" for s in json.loads(row["steps_json"]))
            for row in conn.execute("SELECT steps_json FROM plan_snapshots WHERE plan_id=?", (plan_id,))
        )
        progress.snapshot(conn, plan_id, thread_id, steps)
    progress.refresh_report(store, plan_id)
    if summarize:
        return plan_id, {"kind": "summary", "lines": [f"✅ {s['title']}" for s in steps]}
    return plan_id, silent


def advance(store: TaskStore, thread_id: str, revision: int) -> tuple[str, dict[str, Any]]:
    """Accept the single current step. A stale repeat cannot advance another step."""
    plan = read_plan(store, thread_id=thread_id)
    if not plan or plan["revision"] != revision:
        raise ValueError("Stale plan revision. Read the latest steps before advancing.")
    active = [s for s in plan["steps"] if s["status"] == "in_progress"]
    if plan["active_tasks"] or len(active) != 1:
        raise ValueError("Advance requires one current step and no outstanding jobs.")
    active[0]["status"] = "done"
    return update_with_report(store, thread_id, plan["steps"], new=False, after=revision)


def read_plan(
    store: TaskStore,
    *,
    thread_id: str | None = None,
    plan_id: str | None = None,
    job_id: str | None = None,
    history: bool = False,
) -> dict[str, Any] | None:
    with store.transaction(read_only=True) as conn:
        if job_id:
            link = conn.execute(
                "SELECT s.plan_id, s.revision FROM plan_members m JOIN plan_snapshots s USING(revision) "
                "WHERE m.job_id=?",
                (job_id,),
            ).fetchone()
            if not link:
                return None
            plan_id = link["plan_id"]
        if plan_id:
            current = conn.execute(
                "SELECT * FROM plan_snapshots WHERE plan_id=? ORDER BY revision DESC LIMIT 1",
                (plan_id,),
            ).fetchone()
        else:
            current = progress.current(conn, thread_id)
        if not current or (thread_id and current["thread_id"] != thread_id):
            return None
        plan_id = current["plan_id"]
        newest = progress.current(conn, current["thread_id"])
        jobs = _jobs(conn, plan_id)
        steps = json.loads(current["steps_json"])
        completed = sum(s["status"] == "done" for s in steps)
        active = [t for t in jobs if t["status"] in ("starting", "running")]
        if any(s["status"] == "waiting_for_user" for s in steps):
            state = "waiting_for_user"
        elif any(s["status"] in ("failed", "cancelled") for s in steps):
            state = "blocked"
        elif active and all(t["kind"] == "login" for t in active):
            state = "waiting_for_login"
        elif active and all(t["kind"] in WAIT_NAMES for t in active):
            state = "waiting_for_user"
        elif active:
            state = (
                "waiting_for_subagents"
                if all(t["kind"] == "agent" for t in active)
                else "waiting_for_tasks"
            )
        elif completed == len(steps):
            state = "fully_idle"
        elif any(t["finished_at"] and t["finished_at"] >= current["created_at"] for t in jobs):
            state = "ready_for_review"
        else:
            state = "in_progress"
        result = {
            "plan_id": plan_id,
            "report_path": str(progress.report_path(store.db_path, plan_id)),
            "revision": current["revision"],
            "state": state,
            "completed": completed,
            "total": len(steps),
            "steps": steps,
            "active_tasks": [t["task_id"] for t in active],
            "superseded": newest["plan_id"] != plan_id,
        }
        if job_id and not progress.managed(conn, plan_id):
            result["submitted_revision"] = link["revision"]
        if history:
            result["snapshots"] = [
                {
                    "revision": row["revision"],
                    "steps": json.loads(row["steps_json"]),
                    "created_at": row["created_at"],
                }
                for row in conn.execute(
                    "SELECT * FROM plan_snapshots WHERE plan_id=? ORDER BY revision", (plan_id,)
                )
            ]
            result["tasks"] = jobs
            result["events"] = [
                dict(row)
                for row in conn.execute(
                    """
                    SELECT e.event_id, e.event_type, e.task_id, e.batch_id, e.created_at,
                           e.status, e.attempts, e.sent_at, e.payload_json
                    FROM wakeup_events e LEFT JOIN tasks t ON t.task_id=e.task_id
                    JOIN plan_members m ON m.job_id=COALESCE(e.batch_id,t.batch_id,e.task_id)
                    JOIN plan_snapshots s ON m.revision=s.revision
                    WHERE s.plan_id=? ORDER BY e.event_id
                    """,
                    (plan_id,),
                )
            ]
            for event in result["events"]:
                event["receipt"] = json.loads(event.pop("payload_json"))
        return result


def batch_steps(tasks: list[dict[str, Any]]) -> list[dict[str, str]]:
    return [
        {
            "title": t["role"] or t["name"] or t["task_id"],
            "status": "done" if t["status"] == "completed" else t["status"],
        }
        for t in tasks
    ]


def checklist(steps: list[dict[str, str]], *, limit: int | None = None) -> str:
    count = sum(s["status"] == "done" for s in steps)
    lines = [f"{count}/{len(steps)} steps"]
    start = 0
    if limit and len(steps) > limit:
        focus = next(
            (i for i, s in enumerate(steps) if s["status"] in ("running", "in_progress", "failed")),
            count,
        )
        start = max(0, min(focus - 1, len(steps) - limit))
        if start:
            lines.append(f"... {start} earlier")
    visible = steps[start : start + limit] if limit else steps
    for step in visible:
        state = step["status"]
        label = " ".join(sanitize_ansi(step["title"]).split())
        if limit and len(label) > 80:
            label = label[:77] + "..."
        marker = "[x]" if state == "done" else "[ ]"
        suffix = "" if state in ("done", "pending") else f" ({state})"
        lines.append(f"- {marker} {label}{suffix}")
    hidden = len(steps) - start - len(visible)
    if hidden:
        lines.append(f"... {hidden} more")
    return "\n".join(lines)


def render_plan(plan: dict[str, Any], *, limit: int | None = None) -> str:
    lines = [
        f"{plan['plan_id']} r{plan['revision']} | {plan['state']}",
        *progress.stage_lines(plan["steps"], limit=limit),
    ]
    if plan["superseded"]:
        lines.append(
            "This is an older plan. Preserve the current plan and check relevance before continuing."
        )
    elif plan.get("submitted_revision") and plan["submitted_revision"] != plan["revision"]:
        lines.append(f"Job submitted at r{plan['submitted_revision']}. Check for superseded work.")
    for snapshot in plan.get("snapshots", []):
        lines.append(f"r{snapshot['revision']} " + " / ".join(s["status"] for s in snapshot["steps"]))
        for job in plan["tasks"]:
            if job["revision"] == snapshot["revision"]:
                lines.append(
                    f"  {job['task_id']} {job['status']} exit={job['exit_code']} {job['name']}"
                )
    for event in plan.get("events", []):
        target = event["task_id"] or event["batch_id"]
        lines.append(
            f"  {target} {event['event_type']} {event['status']} {event['receipt'].get('transport', '')}"
        )
    return "\n".join(lines)
