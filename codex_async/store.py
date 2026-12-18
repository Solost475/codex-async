"""SQLite WAL state store with atomic transitions for tasks, batches, and wakeup events."""

from __future__ import annotations

import json
import sqlite3
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator, Optional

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
        with self._connect() as conn:
            conn.executescript(SCHEMA_SQL)

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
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
            row = conn.execute(
                "SELECT * FROM batches WHERE batch_id = ?", (batch_id,)
            ).fetchone()
            return dict(row)

    def get_batch(self, batch_id: str) -> Optional[dict[str, Any]]:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM batches WHERE batch_id = ?", (batch_id,)
            ).fetchone()
            return self._row_to_dict(row)

    def list_batch_tasks(self, batch_id: str) -> list[dict[str, Any]]:
        with self._connect() as conn:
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
            row = conn.execute(
                "SELECT * FROM tasks WHERE task_id = ?", (task_id,)
            ).fetchone()
            return dict(row)

    def get_task(self, task_id: str) -> Optional[dict[str, Any]]:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM tasks WHERE task_id = ?", (task_id,)
            ).fetchone()
            return self._row_to_dict(row)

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
        with self._connect() as conn:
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
                "UPDATE wakeup_events SET status = 'dropped' WHERE task_id = ? AND status = 'pending'",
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
                WHERE task_id = ? AND status = 'pending'
                """,
                (task_id,),
            )
            row = conn.execute(
                "SELECT * FROM tasks WHERE task_id = ?", (task_id,)
            ).fetchone()
            return dict(row)

    def mark_killed_final(self, task_id: str) -> None:
        now = time.time()
        with self.transaction() as conn:
            conn.execute(
                """
                UPDATE tasks
                SET status = 'killed',
                    cancel_requested = 1,
                    sync_active = 0,
                    finished_at = COALESCE(finished_at, ?),
                    wakeup_status = CASE
                        WHEN wakeup_status IN ('pending', 'queued') THEN 'suppressed_killed'
                        ELSE wakeup_status
                    END
                WHERE task_id = ?
                """,
                (now, task_id),
            )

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
                    WHERE task_id = ? AND status = 'pending'
                    """,
                    (task_id,),
                )
                row = conn.execute(
                    "SELECT * FROM tasks WHERE task_id = ?", (task_id,)
                ).fetchone()
            return dict(row)

    def mark_orphaned(self, task_id: str, reason: str = "supervisor process exited unexpectedly") -> None:
        now = time.time()
        with self.transaction() as conn:
            conn.execute(
                """
                UPDATE tasks
                SET status = 'orphaned',
                    error_message = COALESCE(error_message, ?),
                    finished_at = COALESCE(finished_at, ?)
                WHERE task_id = ? AND status IN ('starting', 'running')
                """,
                (reason, now, task_id),
            )

    def record_task_finish(
        self,
        task_id: str,
        *,
        exit_code: Optional[int],
        error_message: Optional[str] = None,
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
                new_status = "failed"
                new_wakeup = row["wakeup_status"]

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
                            and not b_after["cancel_requested"]
                            and b_after["wakeup_status"] == "pending"
                            and b_after["thread_id"]
                        ):
                            ready_batch = b_after

        return updated_task, ready_batch

    def mark_timeout_notified(self, task_id: str) -> bool:
        with self.transaction() as conn:
            cur = conn.execute(
                """
                UPDATE tasks
                SET timeout_notified = 1
                WHERE task_id = ? AND status = 'running' AND cancel_requested = 0 AND is_daemon = 0 AND timeout_notified = 0
                """,
                (task_id,),
            )
            return cur.rowcount == 1

    def mark_batch_timeout_notified(self, batch_id: str) -> bool:
        with self.transaction() as conn:
            cur = conn.execute(
                """
                UPDATE batches
                SET timeout_notified = 1
                WHERE batch_id = ? AND status = 'running' AND cancel_requested = 0 AND timeout_notified = 0
                """,
                (batch_id,),
            )
            return cur.rowcount == 1

    # ---------- Wakeup event queue ----------

    def enqueue_wakeup_event(
        self,
        *,
        thread_id: str,
        codex_home: Optional[str],
        codex_bin: Optional[str],
        event_type: str,
        task_id: Optional[str] = None,
        batch_id: Optional[str] = None,
        payload: Optional[dict[str, Any]] = None,
    ) -> Optional[int]:
        now = time.time()
        with self.transaction() as conn:
            if task_id and event_type == "task_exit":
                row = conn.execute(
                    "SELECT cancel_requested, is_daemon, consumed_by, wakeup_status FROM tasks WHERE task_id = ?",
                    (task_id,),
                ).fetchone()
                if (
                    not row
                    or row["cancel_requested"]
                    or row["is_daemon"]
                    or row["consumed_by"] is not None
                    or row["wakeup_status"] != "pending"
                ):
                    return None
                conn.execute(
                    "UPDATE tasks SET wakeup_status = 'queued' WHERE task_id = ?",
                    (task_id,),
                )
            elif batch_id and event_type == "batch_done":
                brow = conn.execute(
                    "SELECT cancel_requested, wakeup_status FROM batches WHERE batch_id = ?",
                    (batch_id,),
                ).fetchone()
                if not brow or brow["cancel_requested"] or brow["wakeup_status"] != "pending":
                    return None
                conn.execute(
                    "UPDATE batches SET wakeup_status = 'queued' WHERE batch_id = ?",
                    (batch_id,),
                )

            cur = conn.execute(
                """
                INSERT INTO wakeup_events (
                    thread_id, codex_home, codex_bin, task_id, batch_id,
                    event_type, payload_json, status, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 'pending', ?)
                """,
                (
                    thread_id,
                    codex_home,
                    codex_bin,
                    task_id,
                    batch_id,
                    event_type,
                    json.dumps(payload or {}, ensure_ascii=False),
                    now,
                ),
            )
            return int(cur.lastrowid)

    def claim_pending_wakeups(self, thread_id: str) -> list[dict[str, Any]]:
        """Atomically claim all still-valid pending wakeup events for a thread."""
        with self.transaction() as conn:
            rows = conn.execute(
                """
                SELECT * FROM wakeup_events
                WHERE thread_id = ? AND status = 'pending'
                ORDER BY created_at ASC, event_id ASC
                """,
                (thread_id,),
            ).fetchall()
            valid: list[dict[str, Any]] = []
            for r in rows:
                ev = dict(r)
                # Double-check anti-ghost / anti-dup against latest task/batch state
                if ev["task_id"] and ev["event_type"] == "task_exit":
                    trow = conn.execute(
                        "SELECT cancel_requested, is_daemon, consumed_by FROM tasks WHERE task_id = ?",
                        (ev["task_id"],),
                    ).fetchone()
                    if not trow or trow["cancel_requested"] or trow["is_daemon"] or trow["consumed_by"] is not None:
                        conn.execute(
                            "UPDATE wakeup_events SET status = 'dropped' WHERE event_id = ?",
                            (ev["event_id"],),
                        )
                        continue
                if ev["batch_id"] and ev["event_type"] == "batch_done":
                    brow = conn.execute(
                        "SELECT cancel_requested FROM batches WHERE batch_id = ?",
                        (ev["batch_id"],),
                    ).fetchone()
                    if not brow or brow["cancel_requested"]:
                        conn.execute(
                            "UPDATE wakeup_events SET status = 'dropped' WHERE event_id = ?",
                            (ev["event_id"],),
                        )
                        continue
                conn.execute(
                    "UPDATE wakeup_events SET status = 'processing' WHERE event_id = ?",
                    (ev["event_id"],),
                )
                valid.append(ev)
            return valid

    def finalize_wakeup_events(
        self,
        events: list[dict[str, Any]],
        *,
        success: bool,
        attempts: int,
        error: Optional[str] = None,
    ) -> None:
        now = time.time()
        ev_status = "sent" if success else "failed"
        with self.transaction() as conn:
            for ev in events:
                conn.execute(
                    """
                    UPDATE wakeup_events
                    SET status = ?, attempts = ?, last_error = ?, sent_at = ?
                    WHERE event_id = ?
                    """,
                    (ev_status, attempts, error, now if success else None, ev["event_id"]),
                )
                if ev["task_id"] and ev["event_type"] == "task_exit":
                    conn.execute(
                        """
                        UPDATE tasks
                        SET wakeup_status = ?,
                            consumed_by = CASE WHEN ? THEN COALESCE(consumed_by, 'wakeup') ELSE consumed_by END
                        WHERE task_id = ?
                        """,
                        (ev_status, 1 if success else 0, ev["task_id"]),
                    )
                if ev["batch_id"] and ev["event_type"] == "batch_done":
                    conn.execute(
                        "UPDATE batches SET wakeup_status = ? WHERE batch_id = ?",
                        (ev_status, ev["batch_id"]),
                    )

    def recent_wakeup_events(self, limit: int = 10) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM wakeup_events ORDER BY event_id DESC LIMIT ?", (limit,)
            ).fetchall()
            return [dict(r) for r in rows]

    def latest_pending_wakeup_time(self, thread_id: str) -> Optional[float]:
        with self._connect() as conn:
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

    def renew_wakeup_lease(self, thread_id: str, owner_token: str, ttl_sec: float = 30.0) -> None:
        now = time.time()
        with self.transaction() as conn:
            conn.execute(
                "UPDATE wakeup_leases SET expires_at = ? WHERE thread_id = ? AND owner_token = ?",
                (now + ttl_sec, thread_id, owner_token),
            )

    def release_wakeup_lease(self, thread_id: str, owner_token: str) -> None:
        with self.transaction() as conn:
            conn.execute(
                "DELETE FROM wakeup_leases WHERE thread_id = ? AND owner_token = ?",
                (thread_id, owner_token),
            )

    def list_batches(self, limit: int = 20) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM batches ORDER BY created_at DESC LIMIT ?", (limit,)
            ).fetchall()
            return [dict(r) for r in rows]
