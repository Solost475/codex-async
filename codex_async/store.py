"""SQLite WAL state store with atomic transitions for tasks, batches, and wakeup events."""

from __future__ import annotations

import json
import sqlite3
import time
import uuid
from contextlib import closing, contextmanager
from pathlib import Path
from typing import Any, Iterator, Optional

from . import progress
from .handoff import NAMES as WAIT_NAMES
from .proc import is_pid_alive

TERMINAL_TASK_STATUSES = ("completed", "failed", "killed", "orphaned")

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS batches (
    batch_id TEXT PRIMARY KEY,
    name TEXT NOT NULL DEFAULT '',
    thread_id TEXT,
    codex_home TEXT,
    codex_bin TEXT,
    wake_mode TEXT NOT NULL DEFAULT 'all',
    total_count INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'running',
    notify_timeout_sec INTEGER,
    timeout_notified INTEGER NOT NULL DEFAULT 0,
    cancel_requested INTEGER NOT NULL DEFAULT 0,
    wakeup_status TEXT NOT NULL DEFAULT 'pending',
    created_at REAL NOT NULL,
    finished_at REAL
);

CREATE TABLE IF NOT EXISTS tasks (
    task_id TEXT PRIMARY KEY,
    batch_id TEXT,
    kind TEXT NOT NULL DEFAULT 'cmd',
    name TEXT NOT NULL DEFAULT '',
    role TEXT NOT NULL DEFAULT '',
    command_json TEXT NOT NULL,
    shell_mode INTEGER NOT NULL DEFAULT 0,
    cwd TEXT NOT NULL,
    thread_id TEXT,
    codex_home TEXT,
    codex_bin TEXT,
    status TEXT NOT NULL DEFAULT 'starting',
    is_daemon INTEGER NOT NULL DEFAULT 0,
    sync_active INTEGER NOT NULL DEFAULT 1,
    cancel_requested INTEGER NOT NULL DEFAULT 0,
    consumed_by TEXT,
    wakeup_enabled INTEGER NOT NULL DEFAULT 1,
    wakeup_status TEXT NOT NULL DEFAULT 'pending',
    notify_timeout_sec INTEGER,
    timeout_notified INTEGER NOT NULL DEFAULT 0,
    supervisor_pid INTEGER,
    child_pid INTEGER,
    child_pgid INTEGER,
    exit_code INTEGER,
    error_message TEXT,
    log_path TEXT NOT NULL,
    last_message_path TEXT,
    control_path TEXT,
    created_at REAL NOT NULL,
    started_at REAL,
    finished_at REAL
);

CREATE INDEX IF NOT EXISTS idx_tasks_status ON tasks(status);
CREATE INDEX IF NOT EXISTS idx_tasks_batch ON tasks(batch_id);
CREATE INDEX IF NOT EXISTS idx_tasks_thread ON tasks(thread_id);
CREATE INDEX IF NOT EXISTS idx_tasks_created ON tasks(created_at DESC);

CREATE TABLE IF NOT EXISTS plan_snapshots (
    revision INTEGER PRIMARY KEY AUTOINCREMENT,
    plan_id TEXT NOT NULL,
    thread_id TEXT NOT NULL,
    steps_json TEXT NOT NULL,
    created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_plan_thread ON plan_snapshots(thread_id, revision);
CREATE INDEX IF NOT EXISTS idx_plan_history ON plan_snapshots(plan_id, revision);

CREATE TABLE IF NOT EXISTS plan_members (
    job_id TEXT PRIMARY KEY,
    revision INTEGER NOT NULL REFERENCES plan_snapshots(revision)
);
CREATE INDEX IF NOT EXISTS idx_plan_member_revision ON plan_members(revision);

CREATE TABLE IF NOT EXISTS wakeup_events (
    event_id INTEGER PRIMARY KEY AUTOINCREMENT,
    thread_id TEXT NOT NULL,
    codex_home TEXT,
    codex_bin TEXT,
    task_id TEXT,
    batch_id TEXT,
    event_type TEXT NOT NULL,
    payload_json TEXT NOT NULL DEFAULT '{}',
    status TEXT NOT NULL DEFAULT 'pending',
    attempts INTEGER NOT NULL DEFAULT 0,
    last_error TEXT,
    created_at REAL NOT NULL,
    sent_at REAL
);

CREATE INDEX IF NOT EXISTS idx_wakeup_thread_status ON wakeup_events(thread_id, status);

CREATE TABLE IF NOT EXISTS delivery_members (
    event_id INTEGER PRIMARY KEY REFERENCES wakeup_events(event_id),
    receipt_id INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_delivery_receipt ON delivery_members(receipt_id);

CREATE TABLE IF NOT EXISTS wakeup_leases (
    thread_id TEXT PRIMARY KEY,
    owner_token TEXT NOT NULL,
    owner_pid INTEGER NOT NULL,
    expires_at REAL NOT NULL
);
"""


def generate_id(prefix: str) -> str:
    ts = time.strftime("%Y%m%d_%H%M%S", time.localtime())
    short = uuid.uuid4().hex[:6]
    return f"{prefix}_{ts}_{short}"


class TaskStore:
    def __init__(self, db_path: Path):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(
            str(self.db_path),
            timeout=15.0,
            isolation_level=None,
        )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA busy_timeout=15000")
        return conn

    def _init_db(self) -> None:
        with closing(self._connect()) as conn:
            conn.executescript(SCHEMA_SQL)

    @contextmanager
    def transaction(self, *, read_only: bool = False) -> Iterator[sqlite3.Connection]:
        conn = self._connect()
        try:
            conn.execute("BEGIN" if read_only else "BEGIN IMMEDIATE")
            yield conn
            conn.execute("COMMIT")
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except Exception:
                pass
            raise
        finally:
            conn.close()

    @staticmethod
    def _row_to_dict(row: Optional[sqlite3.Row]) -> Optional[dict[str, Any]]:
        if row is None:
            return None
        return dict(row)

    # ---------- Batch operations ----------

    @staticmethod
    def _bind_plan(conn: sqlite3.Connection, thread_id: Optional[str], job_id: str) -> None:
        # Bind at submission, so retries share a step and late exits retain their original plan.
        if not thread_id:
            return
        current = progress.current(conn, thread_id)
        if current and progress.managed(conn, current["plan_id"]):
            return
        if current and any(s["status"] == "in_progress" for s in json.loads(current["steps_json"])):
            conn.execute(
                "INSERT INTO plan_members(job_id, revision) VALUES (?, ?)",
                (job_id, current["revision"]),
            )

    def create_batch(
        self,
        *,
        batch_id: str,
        name: str,
        thread_id: Optional[str],
        codex_home: Optional[str],
        codex_bin: Optional[str],
        wake_mode: str,
        total_count: int,
        notify_timeout_sec: Optional[int],
    ) -> dict[str, Any]:
        now = time.time()
        wakeup_status = "pending" if (wake_mode == "all" and thread_id) else "suppressed_disabled"
        with self.transaction() as conn:
            conn.execute(
                """
                INSERT INTO batches (
                    batch_id, name, thread_id, codex_home, codex_bin,
                    wake_mode, total_count, status, notify_timeout_sec,
                    wakeup_status, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 'running', ?, ?, ?)
                """,
                (
                    batch_id,
                    name,
                    thread_id,
                    codex_home,
                    codex_bin,
                    wake_mode,
                    total_count,
                    notify_timeout_sec,
                    wakeup_status,
                    now,
                ),
            )
            self._bind_plan(conn, thread_id, batch_id)
            row = conn.execute(
                "SELECT * FROM batches WHERE batch_id = ?", (batch_id,)
            ).fetchone()
            return dict(row)

    def get_batch(self, batch_id: str) -> Optional[dict[str, Any]]:
        with closing(self._connect()) as conn:
            row = conn.execute(
                "SELECT * FROM batches WHERE batch_id = ?", (batch_id,)
            ).fetchone()
            return self._row_to_dict(row)

    def list_batch_tasks(self, batch_id: str) -> list[dict[str, Any]]:
        with closing(self._connect()) as conn:
            rows = conn.execute(
                "SELECT * FROM tasks WHERE batch_id = ? ORDER BY created_at ASC",
                (batch_id,),
            ).fetchall()
            return [dict(r) for r in rows]

    def request_cancel_batch(self, batch_id: str) -> list[dict[str, Any]]:
        now = time.time()
        with self.transaction() as conn:
            conn.execute(
                """
                UPDATE batches
                SET cancel_requested = 1,
                    status = CASE WHEN status = 'running' THEN 'killed' ELSE status END,
                    finished_at = COALESCE(finished_at, ?),
                    wakeup_status = CASE WHEN wakeup_status IN ('pending', 'queued') THEN 'suppressed_killed' ELSE wakeup_status END
                WHERE batch_id = ?
                """,
                (now, batch_id),
            )
            conn.execute(
                """
                UPDATE tasks
                SET cancel_requested = 1,
                    wakeup_status = CASE WHEN wakeup_status IN ('pending', 'queued') THEN 'suppressed_killed' ELSE wakeup_status END
                WHERE batch_id = ?
                """,
                (batch_id,),
            )
            conn.execute(
                """
                UPDATE wakeup_events
                SET status = 'dropped'
                WHERE batch_id = ? AND status = 'pending'
                """,
                (batch_id,),
            )
            rows = conn.execute(
                "SELECT * FROM tasks WHERE batch_id = ?", (batch_id,)
            ).fetchall()
            return [dict(r) for r in rows]

    # ---------- Task operations ----------

    def create_task(
        self,
        *,
        task_id: str,
        command: Any,
        shell_mode: bool,
        cwd: str,
        log_path: str,
        kind: str = "cmd",
        name: str = "",
        role: str = "",
        batch_id: Optional[str] = None,
        thread_id: Optional[str] = None,
        codex_home: Optional[str] = None,
        codex_bin: Optional[str] = None,
        is_daemon: bool = False,
        sync_active: bool = True,
        wakeup_enabled: bool = True,
        notify_timeout_sec: Optional[int] = None,
        last_message_path: Optional[str] = None,
        control_path: Optional[str] = None,
    ) -> dict[str, Any]:
        now = time.time()
        if is_daemon:
            wakeup_status = "suppressed_daemon"
        elif not wakeup_enabled or not thread_id:
            wakeup_status = "suppressed_disabled"
        else:
            wakeup_status = "pending"

        with self.transaction() as conn:
            if kind in WAIT_NAMES and thread_id:
                placeholders = ",".join("?" for _ in WAIT_NAMES)
                active = conn.execute(
                    f"SELECT task_id FROM tasks WHERE thread_id=? AND kind IN ({placeholders}) "
                    "AND status IN ('starting','running') AND cancel_requested=0",
                    (thread_id, *WAIT_NAMES),
                ).fetchone()
                if active:
                    raise ValueError(f"User handoff {active['task_id']} is already active for this thread.")
            conn.execute(
                """
                INSERT INTO tasks (
                    task_id, batch_id, kind, name, role, command_json, shell_mode,
                    cwd, thread_id, codex_home, codex_bin, status, is_daemon,
                    sync_active, wakeup_enabled, wakeup_status, notify_timeout_sec,
                    log_path, last_message_path, control_path, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'starting', ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    task_id,
                    batch_id,
                    kind,
                    name,
                    role,
                    json.dumps(command, ensure_ascii=False),
                    1 if shell_mode else 0,
                    cwd,
                    thread_id,
                    codex_home,
                    codex_bin,
                    1 if is_daemon else 0,
                    1 if sync_active else 0,
                    1 if wakeup_enabled else 0,
                    wakeup_status,
                    notify_timeout_sec,
                    log_path,
                    last_message_path,
                    control_path,
                    now,
                ),
            )
            if kind == "pipeline":
                plan_id = generate_id("p")
                steps = [
                    {"title": stage["title"], "status": "in_progress" if index == 0 else "pending"}
                    for index, stage in enumerate(command)
                ]
                revision = progress.snapshot(conn, plan_id, thread_id or task_id, steps)
                conn.execute(
                    "INSERT INTO plan_members(job_id, revision) VALUES (?, ?)", (task_id, revision)
                )
            elif not batch_id and not is_daemon:
                self._bind_plan(conn, thread_id, task_id)
            row = conn.execute(
                "SELECT * FROM tasks WHERE task_id = ?", (task_id,)
            ).fetchone()
            return dict(row)

    def get_task(self, task_id: str) -> Optional[dict[str, Any]]:
        with closing(self._connect()) as conn:
            row = conn.execute(
                "SELECT * FROM tasks WHERE task_id = ?", (task_id,)
            ).fetchone()
            return self._row_to_dict(row)

    def reconcile_task(self, task: dict[str, Any]) -> dict[str, Any]:
        """Require both processes to be gone before recording an unexpected stop."""
        if task["status"] in TERMINAL_TASK_STATUSES:
            return task
        supervisor = task["supervisor_pid"]
        if not supervisor and time.time() - task["created_at"] < 30:
            return task
        if is_pid_alive(supervisor) or is_pid_alive(task["child_pid"]):
            return task
        finished, _ = self.record_task_finish(
            task["task_id"], exit_code=None, orphaned=True,
            error_message="supervisor process exited unexpectedly",
        )
        return finished

    def list_tasks(
        self,
        *,
        status: Optional[str] = None,
        thread_id: Optional[str] = None,
        batch_id: Optional[str] = None,
        limit: int = 30,
        include_finished: bool = True,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if status:
            clauses.append("status = ?")
            params.append(status)
        elif not include_finished:
            clauses.append("status IN ('starting', 'running')")
        if thread_id:
            clauses.append("thread_id = ?")
            params.append(thread_id)
        if batch_id:
            clauses.append("batch_id = ?")
            params.append(batch_id)

        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = f"SELECT * FROM tasks {where} ORDER BY created_at DESC LIMIT ?"
        params.append(limit)
        with closing(self._connect()) as conn:
            rows = conn.execute(sql, params).fetchall()
            return [dict(r) for r in rows]

    def mark_task_running(
        self,
        task_id: str,
        *,
        supervisor_pid: int,
        child_pid: int,
        child_pgid: Optional[int] = None,
        control_path: Optional[str] = None,
    ) -> None:
        now = time.time()
        with self.transaction() as conn:
            conn.execute(
                """
                UPDATE tasks
                SET status = CASE WHEN status = 'starting' THEN 'running' ELSE status END,
                    supervisor_pid = ?,
                    child_pid = ?,
                    child_pgid = ?,
                    control_path = COALESCE(?, control_path),
                    started_at = COALESCE(started_at, ?)
                WHERE task_id = ?
                """,
                (supervisor_pid, child_pid, child_pgid, control_path, now, task_id),
            )
        progress.refresh_job(self, task_id)

    def set_supervisor_pid(self, task_id: str, supervisor_pid: int) -> None:
        with self.transaction() as conn:
            conn.execute(
                "UPDATE tasks SET supervisor_pid = ? WHERE task_id = ?",
                (supervisor_pid, task_id),
            )

    def release_to_async(self, task_id: str) -> bool:
        """Atomically hand task off to async reactive wakeup if still running.
        Returns True if handed off, False if already terminal."""
        with self.transaction() as conn:
            cur = conn.execute(
                """
                UPDATE tasks
                SET sync_active = 0
                WHERE task_id = ? AND status IN ('starting', 'running')
                """,
                (task_id,),
            )
            return cur.rowcount == 1

    def claim_sync_completion(self, task_id: str) -> Optional[dict[str, Any]]:
        """Atomically claim a finished task synchronously so the supervisor suppresses wakeup."""
        with self.transaction() as conn:
            row = conn.execute(
                "SELECT * FROM tasks WHERE task_id = ?", (task_id,)
            ).fetchone()
            if not row or row["status"] not in TERMINAL_TASK_STATUSES:
                return None
            conn.execute(
                """
                UPDATE tasks
                SET sync_active = 0,
                    consumed_by = COALESCE(consumed_by, 'sync'),
                    wakeup_status = CASE
                        WHEN wakeup_status IN ('pending', 'queued') THEN 'suppressed_sync'
                        ELSE wakeup_status
                    END
                WHERE task_id = ?
                """,
                (task_id,),
            )
            conn.execute(
                "UPDATE wakeup_events SET status = 'dropped' WHERE task_id = ? AND status IN ('held', 'pending')",
                (task_id,),
            )
            row = conn.execute(
                "SELECT * FROM tasks WHERE task_id = ?", (task_id,)
            ).fetchone()
            return dict(row)

    def request_cancel(self, task_id: str) -> Optional[dict[str, Any]]:
        """Atomically mark cancel_requested BEFORE sending OS kill signal to guarantee zero ghost wakeups."""
        with self.transaction() as conn:
            row = conn.execute(
                "SELECT * FROM tasks WHERE task_id = ?", (task_id,)
            ).fetchone()
            if not row:
                return None
            conn.execute(
                """
                UPDATE tasks
                SET cancel_requested = 1,
                    wakeup_status = CASE
                        WHEN wakeup_status IN ('pending', 'queued') THEN 'suppressed_killed'
                        ELSE wakeup_status
                    END
                WHERE task_id = ?
                """,
                (task_id,),
            )
            conn.execute(
                """
                UPDATE wakeup_events
                SET status = 'dropped'
                WHERE task_id = ? AND status IN ('held', 'pending')
                """,
                (task_id,),
            )
            row = conn.execute(
                "SELECT * FROM tasks WHERE task_id = ?", (task_id,)
            ).fetchone()
            return dict(row)

    def mark_manual_consumed(self, task_id: str) -> Optional[dict[str, Any]]:
        """If task already exited and wakeup hasn't fired yet, mark consumed to avoid redundant wakeup."""
        with self.transaction() as conn:
            row = conn.execute(
                "SELECT * FROM tasks WHERE task_id = ?", (task_id,)
            ).fetchone()
            if not row:
                return None
            if row["status"] in TERMINAL_TASK_STATUSES and row["consumed_by"] is None:
                conn.execute(
                    """
                    UPDATE tasks
                    SET consumed_by = 'manual',
                        wakeup_status = CASE
                            WHEN wakeup_status IN ('pending', 'queued') THEN 'suppressed_manual'
                            ELSE wakeup_status
                        END
                    WHERE task_id = ?
                    """,
                    (task_id,),
                )
                conn.execute(
                    """
                    UPDATE wakeup_events
                    SET status = 'dropped'
                    WHERE task_id = ? AND status IN ('held', 'pending')
                    """,
                    (task_id,),
                )
                row = conn.execute(
                    "SELECT * FROM tasks WHERE task_id = ?", (task_id,)
                ).fetchone()
            return dict(row)

    def record_task_finish(
        self,
        task_id: str,
        *,
        exit_code: Optional[int],
        error_message: Optional[str] = None,
        orphaned: bool = False,
    ) -> tuple[dict[str, Any], Optional[dict[str, Any]]]:
        """Atomically record task completion and check whether its parent batch just completed.
        Returns (task_dict, ready_batch_dict_or_None)."""
        now = time.time()
        ready_batch: Optional[dict[str, Any]] = None
        with self.transaction() as conn:
            row = conn.execute(
                "SELECT * FROM tasks WHERE task_id = ?", (task_id,)
            ).fetchone()
            if not row:
                raise KeyError(f"Unknown task_id: {task_id}")

            if row["status"] in TERMINAL_TASK_STATUSES:
                return dict(row), None
            cancel_req = bool(row["cancel_requested"])
            if cancel_req:
                new_status = "killed"
                new_wakeup = (
                    "suppressed_killed"
                    if row["wakeup_status"] in ("pending", "queued")
                    else row["wakeup_status"]
                )
            elif exit_code == 0 and not error_message:
                new_status = "completed"
                new_wakeup = row["wakeup_status"]
            else:
                new_status = "orphaned" if orphaned else "failed"
                new_wakeup = row["wakeup_status"]

            if row["kind"] == "pipeline":
                plan = progress.for_job(conn, task_id)
                steps = json.loads(plan["steps_json"])
                stage = next(s for s in steps if s["status"] in ("in_progress", "waiting_for_user"))
                if new_status == "completed":
                    stage["status"] = "done"
                else:
                    stage["status"] = "cancelled" if cancel_req else "failed"
                stage.pop("ask", None)
                progress.snapshot(conn, plan["plan_id"], plan["thread_id"], steps)
            batch_id = row["batch_id"]
            batch_row = None
            if batch_id:
                batch_row = conn.execute(
                    "SELECT * FROM batches WHERE batch_id = ?", (batch_id,)
                ).fetchone()
                if batch_row and batch_row["wake_mode"] == "all" and new_wakeup == "pending":
                    new_wakeup = "suppressed_batch"

            conn.execute(
                """
                UPDATE tasks
                SET status = ?,
                    exit_code = ?,
                    error_message = COALESCE(?, error_message),
                    finished_at = COALESCE(finished_at, ?),
                    wakeup_status = ?
                WHERE task_id = ?
                """,
                (new_status, exit_code, error_message, now, new_wakeup, task_id),
            )

            # A crash after commit must leave both the result and its delivery intent.
            # A sync caller has first refusal until it acknowledges the result over IPC.
            if row["thread_id"] and new_wakeup == "pending":
                self._add_event(conn, row, "task_exit", held=bool(row["sync_active"]))
                conn.execute("UPDATE tasks SET wakeup_status='queued' WHERE task_id=?", (task_id,))
            updated_task = dict(
                conn.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
            )

            # Check if batch barrier just satisfied (atomic: only the final finishing task flips status)
            if batch_id and batch_row and batch_row["status"] == "running":
                unfinished = conn.execute(
                    "SELECT COUNT(*) AS cnt FROM tasks WHERE batch_id = ? AND status IN ('starting', 'running')",
                    (batch_id,),
                ).fetchone()["cnt"]
                created_cnt = conn.execute(
                    "SELECT COUNT(*) AS cnt FROM tasks WHERE batch_id = ?",
                    (batch_id,),
                ).fetchone()["cnt"]
                if unfinished == 0 and created_cnt >= int(batch_row["total_count"]):
                    statuses = [
                        r["status"]
                        for r in conn.execute(
                            "SELECT status FROM tasks WHERE batch_id = ?", (batch_id,)
                        ).fetchall()
                    ]
                    if batch_row["cancel_requested"] or all(s == "killed" for s in statuses):
                        b_status = "killed"
                    elif all(s == "completed" for s in statuses):
                        b_status = "completed"
                    elif any(s == "completed" for s in statuses):
                        b_status = "partial_failed"
                    else:
                        b_status = "failed"

                    cur = conn.execute(
                        """
                        UPDATE batches
                        SET status = ?, finished_at = ?
                        WHERE batch_id = ? AND status = 'running'
                        """,
                        (b_status, now, batch_id),
                    )
                    if cur.rowcount == 1:
                        b_after = dict(
                            conn.execute(
                                "SELECT * FROM batches WHERE batch_id = ?", (batch_id,)
                            ).fetchone()
                        )
                        if (
                            b_after["wake_mode"] == "all"
                            and b_status != "killed"
                            and not b_after["cancel_requested"]
                            and b_after["wakeup_status"] == "pending"
                            and b_after["thread_id"]
                        ):
                            self._add_event(conn, b_after, "batch_done")
                            conn.execute("UPDATE batches SET wakeup_status='queued' WHERE batch_id=?", (batch_id,))
                            ready_batch = b_after

        progress.refresh_job(self, task_id)
        return updated_task, ready_batch

    @staticmethod
    def _add_event(
        conn: sqlite3.Connection, row: sqlite3.Row | dict[str, Any], kind: str, *,
        held: bool = False, revision: int | None = None,
    ) -> None:
        batch = kind.startswith("batch_")
        conn.execute(
            """
            INSERT INTO wakeup_events
                (thread_id, codex_home, codex_bin, task_id, batch_id, event_type, status, created_at, payload_json)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (row["thread_id"], row["codex_home"], row["codex_bin"],
             None if batch else row["task_id"], row["batch_id"] if batch else None,
             kind, "held" if held else "pending", time.time(),
             json.dumps({"revision": revision} if revision is not None else {})),
        )

    def release_unclaimed(self, task_id: str) -> bool:
        """The foreground caller went away without accepting its sync result."""
        with self.transaction() as conn:
            conn.execute("UPDATE tasks SET sync_active=0 WHERE task_id=?", (task_id,))
            return conn.execute(
                "UPDATE wakeup_events SET status='pending' WHERE task_id=? AND status='held'",
                (task_id,),
            ).rowcount == 1

    def enqueue_timeout(self, job_id: str, *, batch: bool) -> bool:
        # Each batch member can fire its own timer. Exactly one wins this transition.
        with self.transaction() as conn:
            if batch:
                changed = conn.execute(
                    "UPDATE batches SET timeout_notified=1 WHERE batch_id=? AND status='running' "
                    "AND wake_mode!='none' AND thread_id IS NOT NULL AND cancel_requested=0 AND timeout_notified=0",
                    (job_id,),
                )
            else:
                changed = conn.execute(
                    "UPDATE tasks SET timeout_notified=1 WHERE task_id=? AND status='running' "
                    "AND (wakeup_enabled=1 OR batch_id IN (SELECT batch_id FROM batches WHERE wake_mode='all')) "
                    "AND is_daemon=0 AND thread_id IS NOT NULL "
                    "AND cancel_requested=0 AND timeout_notified=0",
                    (job_id,),
                )
            if not changed.rowcount:
                return False
            query = "SELECT * FROM batches WHERE batch_id=?" if batch else "SELECT * FROM tasks WHERE task_id=?"
            self._add_event(conn, conn.execute(query, (job_id,)).fetchone(),
                            "batch_timeout" if batch else "task_timeout")
            return True

    @staticmethod
    def _already_reviewed(conn: sqlite3.Connection, event: sqlite3.Row) -> bool:
        """Skip delayed exits after the owner verified this step, including on recovery."""
        if event["event_type"] not in ("task_exit", "batch_done") or event["kind"] == "pipeline":
            return False
        job_id = event["batch_id"] or event["parent_batch"] or event["task_id"]
        submitted = conn.execute(
            "SELECT s.* FROM plan_members m JOIN plan_snapshots s USING(revision) WHERE m.job_id=?",
            (job_id,),
        ).fetchone()
        if not submitted:
            return False
        active = {s["title"] for s in json.loads(submitted["steps_json"]) if s["status"] == "in_progress"}
        for row in conn.execute(
            "SELECT steps_json FROM plan_snapshots WHERE plan_id=? AND revision>? AND created_at>=?",
            (submitted["plan_id"], submitted["revision"], event["created_at"]),
        ):
            steps = json.loads(row["steps_json"])
            done = {s["title"] for s in steps if s["status"] == "done"}
            if all(s["status"] == "done" for s in steps) or (
                active and active <= done and not any(
                    s["title"] in active and s["status"] != "done" for s in steps
                )
            ):
                return True
        return False

    def claim_pending_wakeups(self, thread_id: str, owner_token: str) -> list[dict[str, Any]]:
        """Claim a valid group or hand the thread lease back atomically."""
        with self.transaction() as conn:
            if not conn.execute(
                "UPDATE wakeup_leases SET expires_at=? WHERE thread_id=? AND owner_token=?",
                (time.time() + 150, thread_id, owner_token),
            ).rowcount:
                return []
            rows = conn.execute(
                """
                SELECT e.*, t.status AS task_status, b.status AS batch_status,
                       t.consumed_by, t.kind, t.batch_id AS parent_batch,
                       t.is_daemon, t.cancel_requested AS task_cancelled,
                       b.cancel_requested AS batch_cancelled
                FROM wakeup_events e
                LEFT JOIN tasks t ON t.task_id=e.task_id
                LEFT JOIN batches b ON b.batch_id=e.batch_id
                WHERE e.thread_id=? AND e.status='pending' ORDER BY e.event_id
                """,
                (thread_id,),
            ).fetchall()
            valid = []
            for row in rows:
                state = row["task_status"] if row["task_id"] else row["batch_status"]
                stale = (
                    not state or row["task_cancelled"] or row["batch_cancelled"]
                    or row["is_daemon"] or row["consumed_by"]
                    or (row["event_type"].endswith("_timeout") and state != "running")
                    or (row["event_type"] == "task_input" and state in TERMINAL_TASK_STATUSES)
                )
                if not stale and self._already_reviewed(conn, row):
                    stale = True
                    if row["task_id"]:
                        conn.execute(
                            "UPDATE tasks SET wakeup_status='suppressed_reviewed', consumed_by='review' "
                            "WHERE task_id=?", (row["task_id"],),
                        )
                    else:
                        conn.execute(
                            "UPDATE batches SET wakeup_status='suppressed_reviewed' WHERE batch_id=?",
                            (row["batch_id"],),
                        )
                conn.execute(
                    "UPDATE wakeup_events SET status=? WHERE event_id=?",
                    ("dropped" if stale else "processing", row["event_id"]),
                )
                if not stale:
                    valid.append(dict(row))
            if valid:
                # A callback can arrive before the transport acknowledges delivery.
                # Publish the exact group first, excluding interleaved or dropped events.
                conn.executemany(
                    "INSERT OR REPLACE INTO delivery_members(event_id,receipt_id) VALUES(?,?)",
                    [(event["event_id"], valid[0]["event_id"]) for event in valid],
                )
            else:
                # Closing the empty-queue/lease-release race prevents lost late arrivals.
                conn.execute("DELETE FROM wakeup_leases WHERE thread_id=? AND owner_token=?",
                             (thread_id, owner_token))
            return valid

    def delivery_events(self, thread_id: str, receipt_id: int) -> list[dict[str, Any]]:
        """Resolve a receipt inside its originating thread without consuming it."""
        with closing(self._connect()) as conn:
            rows = conn.execute(
                """
                SELECT e.* FROM delivery_members d JOIN wakeup_events e USING(event_id)
                WHERE d.receipt_id=? AND e.thread_id=? ORDER BY e.event_id
                """,
                (receipt_id, thread_id),
            )
            return [dict(row) for row in rows]

    def finalize_wakeup_events(
        self, events: list[dict[str, Any]], *, status: str, attempts: int,
        receipt: dict[str, Any], error: Optional[str] = None,
    ) -> None:
        sent = status in ("sent", "queued_only")
        with self.transaction() as conn:
            for event in events:
                conn.execute(
                    """
                    UPDATE wakeup_events SET status=?, attempts=attempts+?, last_error=?,
                        sent_at=?, payload_json=? WHERE event_id=?
                    """,
                    (status, attempts, error, time.time() if sent else None,
                     json.dumps({**json.loads(event["payload_json"]), **receipt}), event["event_id"]),
                )
                if event["event_type"] == "task_exit":
                    conn.execute(
                        "UPDATE tasks SET wakeup_status=?, consumed_by=CASE WHEN ? THEN "
                        "COALESCE(consumed_by,'wakeup') ELSE consumed_by END WHERE task_id=?",
                        (status, int(sent), event["task_id"]),
                    )
                elif event["event_type"] == "batch_done":
                    conn.execute("UPDATE batches SET wakeup_status=? WHERE batch_id=?",
                                 (status, event["batch_id"]))
        for job in {e["task_id"] or e["batch_id"] for e in events}:
            progress.refresh_job(self, job)

    def recent_wakeup_events(self, limit: int = 10) -> list[dict[str, Any]]:
        with closing(self._connect()) as conn:
            rows = conn.execute(
                "SELECT * FROM wakeup_events ORDER BY event_id DESC LIMIT ?", (limit,)
            ).fetchall()
            return [dict(r) for r in rows]

    def recover_events(self, thread_id: str, is_alive: Any) -> dict[str, int]:
        """Re-arm undelivered events in one thread without re-executing any work."""
        with self.transaction() as conn:
            owner = conn.execute(
                "SELECT owner_pid FROM wakeup_leases WHERE thread_id=?", (thread_id,)
            ).fetchone()
            if not owner or not is_alive(owner["owner_pid"]):
                # The old sender may have died between acceptance and persisting its receipt.
                conn.execute(
                    "UPDATE wakeup_events SET status='uncertain' "
                    "WHERE thread_id=? AND status='processing'", (thread_id,),
                )
            held = conn.execute(
                "SELECT t.task_id,t.supervisor_pid FROM wakeup_events e JOIN tasks t USING(task_id) "
                "WHERE e.thread_id=? AND e.status='held'", (thread_id,),
            ).fetchall()
            for row in held:
                if not is_alive(row["supervisor_pid"]):
                    conn.execute("UPDATE tasks SET sync_active=0 WHERE task_id=?", (row["task_id"],))
                    conn.execute(
                        "UPDATE wakeup_events SET status='pending' WHERE status='held' AND task_id=?",
                        (row["task_id"],),
                    )
            conn.execute(
                "UPDATE wakeup_events SET status='pending' WHERE thread_id=? AND status='failed'",
                (thread_id,),
            )
            return dict(conn.execute(
                "SELECT status,COUNT(*) FROM wakeup_events WHERE thread_id=? "
                "AND status IN ('pending','uncertain','queued_only') GROUP BY status",
                (thread_id,),
            ))

    def latest_pending_wakeup_time(self, thread_id: str) -> Optional[float]:
        with closing(self._connect()) as conn:
            row = conn.execute(
                "SELECT MAX(created_at) AS latest FROM wakeup_events WHERE thread_id = ? AND status = 'pending'",
                (thread_id,),
            ).fetchone()
            return float(row["latest"]) if row and row["latest"] is not None else None

    def try_acquire_wakeup_lease(
        self,
        thread_id: str,
        owner_token: str,
        owner_pid: int,
        ttl_sec: float = 30.0,
        is_pid_alive_fn: Optional[Any] = None,
    ) -> bool:
        now = time.time()
        with self.transaction() as conn:
            row = conn.execute(
                "SELECT owner_token, owner_pid, expires_at FROM wakeup_leases WHERE thread_id = ?",
                (thread_id,),
            ).fetchone()
            if row is not None:
                alive = True
                if is_pid_alive_fn is not None:
                    try:
                        alive = bool(is_pid_alive_fn(int(row["owner_pid"])))
                    except Exception:
                        alive = True
                if row["expires_at"] > now and alive and row["owner_token"] != owner_token:
                    return False
                conn.execute(
                    "UPDATE wakeup_leases SET owner_token = ?, owner_pid = ?, expires_at = ? WHERE thread_id = ?",
                    (owner_token, owner_pid, now + ttl_sec, thread_id),
                )
                return True
            conn.execute(
                "INSERT INTO wakeup_leases (thread_id, owner_token, owner_pid, expires_at) VALUES (?, ?, ?, ?)",
                (thread_id, owner_token, owner_pid, now + ttl_sec),
            )
            return True

    def release_wakeup_lease(self, thread_id: str, owner_token: str) -> None:
        with self.transaction() as conn:
            conn.execute(
                "DELETE FROM wakeup_leases WHERE thread_id = ? AND owner_token = ?",
                (thread_id, owner_token),
            )

    def list_batches(self, limit: int = 20) -> list[dict[str, Any]]:
        with closing(self._connect()) as conn:
            rows = conn.execute(
                "SELECT * FROM batches ORDER BY created_at DESC LIMIT ?", (limit,)
            ).fetchall()
            return [dict(r) for r in rows]
