"""State, transport and recovery boundaries without contacting a real Codex thread."""

from __future__ import annotations

import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from codex_async import app_server
from codex_async.paths import get_db_path
from codex_async.steps import read_plan, update_steps, update_with_report
from codex_async.store import TaskStore
from codex_async.wakeup import _deliver, flush_thread_wakeups, format_result


class PlanRuntimeTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.store = TaskStore(get_db_path(self.root))
        self.plan = [
            {"title": "Check data", "status": "in_progress"},
            {"title": "Evaluate", "status": "pending"},
        ]
        self.plan_id = update_steps(self.store, "owner", self.plan, new=True, after=None)

    def task(self, name: str, **kwargs) -> dict:
        return self.store.create_task(
            task_id=name,
            name=name,
            cwd=str(self.root),
            command=["echo", "private argument"],
            shell_mode=False,
            log_path=str(self.root / "output.log"),
            thread_id=kwargs.pop("thread_id", "owner"),
            sync_active=kwargs.pop("sync_active", False),
            **kwargs,
        )

    def test_failure_retry_and_review_are_independent_from_task_exit(self) -> None:
        self.task("first")
        self.assertEqual(read_plan(self.store, thread_id="owner")["state"], "waiting_for_tasks")
        revision = read_plan(self.store, thread_id="owner")["revision"]
        done = [dict(s, status="done") for s in self.plan]
        with self.assertRaisesRegex(ValueError, "active work"):
            update_steps(self.store, "owner", done, new=False, after=revision)
        self.store.record_task_finish("first", exit_code=42)
        self.task("retry", kind="agent")
        self.assertEqual(read_plan(self.store, job_id="retry")["state"], "waiting_for_subagents")
        self.store.record_task_finish("retry", exit_code=0)
        ready = read_plan(self.store, thread_id="owner", history=True)
        self.assertEqual((ready["state"], ready["completed"]), ("ready_for_review", 0))
        self.assertEqual([t["exit_code"] for t in ready["tasks"]], [42, 0])
        self.assertNotIn("private argument", json.dumps(ready))
        update_steps(self.store, "owner", self.plan, new=False, after=revision)
        update_steps(self.store, "owner", done, new=False, after=revision)
        restored = read_plan(TaskStore(self.store.db_path), plan_id=self.plan_id, history=True)
        self.assertEqual(restored["state"], "fully_idle")
        self.assertEqual(len(restored["snapshots"]), 2)
        with self.assertRaisesRegex(ValueError, "Stale"):
            update_steps(self.store, "owner", self.plan, new=False, after=revision)

    def test_late_results_preserve_owner_and_original_plan(self) -> None:
        self.task("late")
        self.task("unrelated", thread_id="other")
        self.assertIsNone(read_plan(self.store, job_id="unrelated"))
        update_steps(
            self.store, "owner", [{"title": "New work", "status": "in_progress"}], new=True, after=None
        )
        self.store.record_task_finish("late", exit_code=0)
        self.assertTrue(read_plan(self.store, job_id="late")["superseded"])
        text = format_result(self.store, self.store.recent_wakeup_events())
        self.assertIn("Check data", text)
        self.assertIn("older plan", text)
        self.assertNotIn("New work", text)
        self.assertIsNone(read_plan(self.store, thread_id="other", plan_id=self.plan_id))

    def test_abandoned_handoff_and_failed_delivery_recover_once(self) -> None:
        self.task("abandoned", sync_active=True)
        self.store.record_task_finish("abandoned", exit_code=0)
        self.store.record_task_finish("abandoned", exit_code=1)
        self.assertEqual(self.store.recover_events("other", lambda pid: False), {})
        self.assertEqual(self.store.recover_events("owner", lambda pid: False), {"pending": 1})

        def flush() -> bool:
            return flush_thread_wakeups(
                self.store,
                self.root,
                thread_id="owner",
                codex_bin=None,
                codex_home=None,
                debounce_sec=0,
            )

        with mock.patch(
            "codex_async.wakeup._deliver",
            side_effect=[
                ("failed", 1, {}, "offline"),
                ("sent", 1, {"transport": "native", "turn_id": "turn2"}, None),
            ],
        ) as send:
            self.assertFalse(flush())
            self.assertEqual(self.store.recover_events("owner", lambda pid: False), {"pending": 1})
            self.assertTrue(flush())
            self.assertEqual(self.store.recover_events("owner", lambda pid: False), {})
            self.assertTrue(flush())
            self.assertEqual(send.call_count, 2)
        plan = read_plan(self.store, plan_id=self.plan_id, history=True)
        self.assertEqual(len(plan["tasks"]), 1)
        self.assertEqual(plan["tasks"][0]["exit_code"], 0)
        self.assertEqual(len(plan["events"]), 1)
        self.assertEqual(plan["events"][0]["attempts"], 2)
        self.assertEqual(plan["events"][0]["receipt"]["turn_id"], "turn2")

    def test_expired_reminder_and_cancelled_delivery_are_suppressed(self) -> None:
        self.task("reminder")
        self.store.mark_task_running("reminder", supervisor_pid=1, child_pid=2)
        self.assertTrue(self.store.enqueue_timeout("reminder", batch=False))
        self.assertFalse(self.store.enqueue_timeout("reminder", batch=False))
        self.store.record_task_finish("reminder", exit_code=0)
        self.task("cancel")
        self.store.request_cancel("cancel")
        self.store.record_task_finish("cancel", exit_code=0)
        with mock.patch("codex_async.wakeup._deliver", return_value=("sent", 1, {}, None)) as send:
            flush_thread_wakeups(
                self.store,
                self.root,
                thread_id="owner",
                codex_bin=None,
                codex_home=None,
                debounce_sec=0,
            )
        self.assertEqual(send.call_count, 1)
        self.assertNotIn("[codex-async reminder]", send.call_args.args[3])
        self.assertEqual(self.store.get_task("cancel")["status"], "killed")

    def test_ambiguous_dispatch_is_never_replayed_by_recovery(self) -> None:
        self.task("unclear")
        self.store.record_task_finish("unclear", exit_code=0)
        self.assertTrue(self.store.try_acquire_wakeup_lease("owner", "worker", 123))
        self.store.claim_pending_wakeups("owner", "worker")
        self.assertEqual(self.store.recover_events("owner", lambda pid: True), {})
        self.assertEqual(self.store.recover_events("owner", lambda pid: False), {"uncertain": 1})
        self.assertEqual(self.store.recover_events("owner", lambda pid: False), {"uncertain": 1})

    def test_verified_steps_are_silent_and_summary_is_once_per_plan(self) -> None:
        def save():
            return update_with_report(self.store, "owner", self.plan, new=False, after=None)[1]

        self.task("preflight")
        self.store.record_task_finish("preflight", exit_code=0)
        self.assertEqual(save(), {"kind": "silent", "lines": []})
        self.plan[0]["status"] = "done"
        self.plan[1]["status"] = "in_progress"
        self.assertEqual(save(), {"kind": "silent", "lines": []})
        self.assertEqual(save()["kind"], "silent")
        self.plan[0]["status"] = "in_progress"
        self.assertEqual(save()["kind"], "silent")
        self.plan[0]["status"] = "done"
        self.assertEqual(save()["kind"], "silent")
        self.plan[1]["status"] = "done"
        self.assertEqual(save(), {"kind": "summary", "lines": ["✅ Check data", "✅ Evaluate"]})
        self.assertEqual(save()["kind"], "silent")

    def test_native_receipt_resolves_before_ack_and_never_transmits_logs(self) -> None:
        (self.root / "output.log").write_text("sensitive marker")
        for name in ("one", "two"):
            self.task(name)
            self.store.record_task_finish(name, exit_code=0)
        self.task("other", thread_id="someone-else")
        self.store.record_task_finish("other", exit_code=0)

        def accept(thread_id, message):
            self.assertEqual(thread_id, "owner")
            self.assertRegex(message, r"^codex-async result [0-9]+$")
            receipt = int(message.split()[-1])
            events = self.store.delivery_events(thread_id, receipt)
            self.assertEqual([e["task_id"] for e in events], ["one", "two"])
            self.assertEqual(self.store.delivery_events("someone-else", receipt), [])
            self.assertNotIn("sensitive marker", format_result(self.store, events))
            self.assertIn("sensitive marker", format_result(self.store, events, details=True))
            return "turn-id"

        with (
            mock.patch.dict(os.environ, {"CODEX_ASYNC_TRANSPORT": "native"}),
            mock.patch("codex_async.wakeup.app_server.connect") as connect,
        ):
            deliver = connect.return_value.__enter__.return_value.deliver
            deliver.side_effect = accept
            self.assertTrue(
                flush_thread_wakeups(
                    self.store,
                    self.root,
                    thread_id="owner",
                    codex_bin="codex",
                    codex_home=None,
                    debounce_sec=0,
                )
            )
            self.assertEqual(deliver.call_count, 1)


class NativeTransportTests(unittest.TestCase):
    def test_tool_output_uses_empty_user_input_and_resumes_only_unloaded_threads(self) -> None:
        for loaded in (True, False):
            with self.subTest(loaded=loaded):
                client = app_server.AppServer(io.BytesIO(), io.BytesIO())
                replies = [{"data": ["thread"] if loaded else []}]
                if not loaded:
                    replies.append({})
                replies.append({"turn": {"id": "accepted"}})
                with mock.patch.object(client, "call", side_effect=replies) as call:
                    self.assertEqual(client.deliver("thread", "result"), "accepted")
                self.assertEqual(call.call_count, 2 if loaded else 3)
                if not loaded:
                    self.assertEqual(call.call_args_list[1].args[0], "thread/resume")
                method, args = call.call_args.args
                self.assertEqual(method, "turn/start")
                self.assertEqual(args["threadId"], "thread")
                self.assertEqual(args["input"], [])
                self.assertEqual(args["toolOutput"]["output"], "result")

    def test_fragmented_result_after_notification_and_ping(self) -> None:
        source = io.BytesIO(b'\x81\x02{}\x89\x01P\x01\x08{"id":1,\x80\x0c"result":{}}')
        client = app_server.AppServer(source, io.BytesIO())
        self.assertEqual(client.call("initialize", {}), {})

    @mock.patch.dict(os.environ, {"CODEX_ASYNC_TRANSPORT": "auto"})
    @mock.patch("codex_async.wakeup.get_daemon_socket_path")
    @mock.patch("codex_async.wakeup.deliver_codex_queue")
    @mock.patch("codex_async.wakeup.app_server.connect")
    def test_fallback_only_before_acceptance(self, connect, queue, socket_path) -> None:
        socket_path.return_value.exists.return_value = True
        client = connect.return_value.__enter__.return_value
        queue.return_value = (True, 1, "warning: failed to resume")
        client.deliver.side_effect = app_server.Rejected("unsupported")
        with tempfile.TemporaryDirectory() as tmp:
            args = ("codex", tmp, "thread", "message", Path(tmp) / "audit.log")
            self.assertEqual(_deliver(*args)[0], "queued_only")
            client.deliver.side_effect = app_server.Unconfirmed("no reply")
            self.assertEqual(_deliver(*args)[0], "uncertain")
            self.assertEqual(queue.call_count, 1)
