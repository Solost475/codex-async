"""Run a pre-authorized sequence as one supervised process tree."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Any

from . import progress
from .paths import sanitize_ansi
from .store import TaskStore
from .wakeup import flush_thread_wakeups


def validate(spec: Any) -> list[dict]:
    stages = spec.get("steps") if isinstance(spec, dict) else spec
    if not isinstance(stages, list) or not stages:
        raise ValueError("Expected a non-empty array of stages.")
    for index, stage in enumerate(stages, 1):
        if not isinstance(stage, dict) or set(stage) - {"title", "cmd", "verify", "ask"}:
            raise ValueError(f"Stage {index}: use title, cmd or ask, and optional verify.")
        if ("cmd" in stage) == ("ask" in stage):
            raise ValueError(f"Stage {index} needs exactly one of cmd or ask.")
        for key in ("title", "ask") if "ask" in stage else ("title",):
            text = stage.get(key)
            if not isinstance(text, str) or not sanitize_ansi(text).strip():
                raise ValueError(f"Stage {index} needs a non-empty {key}.")
            stage[key] = " ".join(sanitize_ansi(text).split())
        for key in ("cmd", "verify"):
            if key in stage:
                argv = stage[key]
                if (
                    not isinstance(argv, list)
                    or not argv
                    or not all(isinstance(arg, str) and "\0" not in arg for arg in argv)
                    or not argv[0].strip()
                ):
                    raise ValueError(f"Stage {index}: {key} must be a non-empty argv array.")
    return stages


def _transition(store: TaskStore, task: dict, index: int, *, state: str, question: str = "") -> int:
    task_id = task["task_id"]
    with store.transaction() as conn:
        row = progress.for_job(conn, task_id)
        steps = json.loads(row["steps_json"])
        active = conn.execute(
            "SELECT cancel_requested, status FROM tasks WHERE task_id=?", (task_id,)
        ).fetchone()
        if active["cancel_requested"] or active["status"] not in ("starting", "running"):
            raise RuntimeError("Pipeline stopped")
        if state == "done":
            steps[index]["status"] = "done"
            steps[index + 1]["status"] = "in_progress"
        else:
            steps[index]["status"] = state
        if question:
            steps[index]["ask"] = question
        else:
            steps[index].pop("ask", None)
        revision = progress.snapshot(conn, row["plan_id"], row["thread_id"], steps)
        if question and task["wakeup_enabled"]:
            store._add_event(conn, task, "task_input", revision=revision)
        elif state == "in_progress":
            conn.execute(
                "UPDATE wakeup_events SET status='dropped' WHERE task_id=? "
                "AND event_type='task_input' AND status IN ('pending','failed')",
                (task_id,),
            )
    progress.refresh_report(store, row["plan_id"])
    return revision


def _ask(store: TaskStore, task: dict, index: int, question: str) -> None:
    revision = _transition(store, task, index, state="waiting_for_user", question=question)
    if task["wakeup_enabled"]:
        flush_thread_wakeups(
            store,
            store.db_path.parent,
            thread_id=task["thread_id"],
            codex_home=task["codex_home"],
            codex_bin=task["codex_bin"],
            debounce_sec=0,
        )
    # A duplicate confirmation for a previous stage cannot open a later gate.
    for line in sys.stdin:
        if line.strip() == str(revision):
            _transition(store, task, index, state="in_progress")
            return
    raise RuntimeError("Confirmation channel closed")


def run(store: TaskStore, task_id: str) -> int:
    task = store.get_task(task_id)
    stages = json.loads(task["command_json"])
    for index, stage in enumerate(stages):
        if "ask" in stage:
            _ask(store, task, index, stage["ask"])
        for action in ("cmd", "verify"):
            if action not in stage:
                continue
            if store.get_task(task_id)["cancel_requested"]:
                return 1
            print(f"[{index + 1}/{len(stages)}] {action}", flush=True)
            # Inherit the worker's process group/Windows Job Object. Only the
            # pipeline can read the confirmation channel.
            result = subprocess.run(
                stage[action], cwd=task["cwd"], stdin=subprocess.DEVNULL, check=False
            )
            if result.returncode:
                return result.returncode
        if index + 1 < len(stages):
            _transition(store, task, index, state="done")
    # The supervisor commits the last check mark together with the final event.
    return 0


if __name__ == "__main__":
    raise SystemExit(run(TaskStore(Path(sys.argv[1])), sys.argv[2]))
