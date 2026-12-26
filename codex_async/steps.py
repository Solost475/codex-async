"""Conversation plans, immutable submission links and read-only progress views."""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

from . import local_events, progress
from .paths import format_duration, sanitize_ansi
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
        jobs = progress.jobs(conn, plan_id)
        result = progress.overview(store.db_path, current, jobs)
        result["superseded"] = newest["plan_id"] != plan_id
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


def inspect_plan(store: TaskStore, **selection: Any) -> dict[str, Any] | None:
    """Check process liveness without consuming a result. Backfill pre-upgrade reports."""
    plan = read_plan(store, **selection)
    if not plan:
        return None
    if plan["active_tasks"]:
        for task_id in plan["active_tasks"]:
            store.reconcile_task(store.get_task(task_id))
        plan = read_plan(store, **selection)
    if not Path(plan["report_path"]).exists() or (
        not plan["superseded"] and not Path(plan["current_report_path"]).exists()
    ):
        progress.refresh_report(store, plan["plan_id"])
    return plan


def wait_for_change(store: TaskStore, plan: dict, timeout: float | None = None) -> dict:
    """Subscribe before re-reading to cover updates between frames, including rapid exits."""
    path = Path(plan["report_path"])
    deadline = time.monotonic() + timeout if timeout is not None else None
    with local_events.file_changes(path) as changed:
        while True:
            current = inspect_plan(store, plan_id=plan["plan_id"])
            if current != plan:
                return current
            # A crashed supervisor cannot publish its own exit. Check its PID on lease expiry.
            remaining = deadline - time.monotonic() if deadline is not None else 30
            if remaining <= 0:
                return current
            changed(min(remaining, 30))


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
    elapsed = ""
    if plan["started_at"]:
        elapsed = " | " + format_duration(time.time() - plan["started_at"])
    lines = [
        f"{plan['plan_id']} r{plan['revision']} | {plan['state']}{elapsed}",
        *progress.report_lines(plan, limit=limit),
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
