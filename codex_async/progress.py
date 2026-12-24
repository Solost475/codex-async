"""Plan snapshots and the local, replace-in-place progress report."""

from __future__ import annotations

import json
import os
import sqlite3
import tempfile
import time
import warnings
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .store import TaskStore

MARKERS = {
    "done": "✅",
    "in_progress": "🔄",
    "pending": "⏳",
    "waiting_for_user": "⏸️",
    "failed": "❌",
    "cancelled": "⏹️",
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


def for_job(conn: sqlite3.Connection, job_id: str) -> sqlite3.Row:
    return conn.execute(
        """
        SELECT p.* FROM plan_members m JOIN plan_snapshots s USING(revision)
        JOIN plan_snapshots p ON p.plan_id=s.plan_id
        WHERE m.job_id=? ORDER BY p.revision DESC LIMIT 1
        """,
        (job_id,),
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
        if step["status"] == "waiting_for_user":
            lines.append(f"  {step['ask']}")
    hidden = len(steps) - start - len(visible)
    if hidden:
        lines.append(f"... {hidden} more")
    return lines


def refresh_report(store: TaskStore, plan_id: str) -> None:
    """A locked Markdown preview cannot undo a committed stage or lose its wakeup."""
    try:
        _write_report(store, plan_id)
    except OSError as exc:
        warnings.warn(
            f"Could not update progress file ({exc}). Read codex-async steps for live progress."
        )


def _write_report(store: TaskStore, plan_id: str) -> None:
    """Serialize refreshes with plan edits and never expose a partially written file."""
    path = report_path(store.db_path, plan_id)
    with store.transaction() as conn:
        row = conn.execute(
            "SELECT steps_json FROM plan_snapshots WHERE plan_id=? ORDER BY revision DESC LIMIT 1",
            (plan_id,),
        ).fetchone()
        lines = stage_lines(json.loads(row["steps_json"]))
        path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as tmp:
            staged = Path(tmp.name)
        try:
            staged.write_text("## " + lines[0] + "\n\n" + "\n".join(lines[1:]) + "\n", encoding="utf-8")
            os.replace(staged, path)
        finally:
            staged.unlink(missing_ok=True)
