"""Cross-platform automated test suite for codex-async (runs on Windows, Linux, macOS, WSL)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from codex_async.paths import _is_windows_interop_path, get_db_path, read_bounded_log
from codex_async.proc import is_pid_alive
from codex_async.store import TaskStore
from codex_async.wakeup import format_result

FAKE_CODEX_SCRIPT = textwrap.dedent(
    """\
    import json, os, sys, time
    from pathlib import Path

    log_file = Path(os.environ["FAKE_CODEX_LOG"])
    args = sys.argv[1:]
    if not args:
        sys.exit(2)

    sub = args[0]
    if sub == "--version":
        print("codex-cli 0.178.0-mock")
        sys.exit(0)

    if sub == "queue":
        thread = None
        msg = None
        resume = "--resume" in args
        i = 1
        while i < len(args):
            if args[i] == "--thread" and i + 1 < len(args):
                thread = args[i + 1]
                i += 2
            elif args[i] == "--message" and i + 1 < len(args):
                msg = args[i + 1]
                i += 2
            else:
                i += 1
        rec = {
            "cmd": "queue",
            "time": time.time(),
            "thread": thread,
            "resume": resume,
            "message": msg,
            "codex_home": os.environ.get("CODEX_HOME"),
        }
        with log_file.open("a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\\n")
        print("queued ok")
        sys.exit(0)

    if sub == "exec":
        out_file = None
        i = 1
        while i < len(args):
            if args[i] in ("-o", "--output-last-message") and i + 1 < len(args):
                out_file = Path(args[i + 1])
                i += 2
            else:
                i += 1
        prompt = sys.stdin.read()
        # Optional simulated delay embedded in prompt: SLEEP=<sec>
        for token in prompt.split():
            if token.startswith("SLEEP="):
                time.sleep(float(token.split("=", 1)[1]))
        env_thread_leaked = os.environ.get("CODEX_THREAD_ID")
        report = f"SUBAGENT_DONE prompt={prompt.strip()} leaked_thread={env_thread_leaked}"
        if out_file is not None:
            out_file.parent.mkdir(parents=True, exist_ok=True)
            out_file.write_text(report + "\\n", encoding="utf-8")
        print(f"exec log line for: {prompt.strip()}")
        if "FAIL_NOW" in prompt:
            sys.exit(7)
        sys.exit(0)

    sys.exit(1)
    """
)


class CodexAsyncTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="codex_async_test_")
        self.tmp_dir = Path(self._tmp.name)
        self.state_dir = self.tmp_dir / "state"
        self.codex_home = self.tmp_dir / "codex_home"
        self.codex_home.mkdir(parents=True, exist_ok=True)
        self.fake_codex = self.tmp_dir / "fake_codex.py"
        self.fake_codex.write_text(FAKE_CODEX_SCRIPT, encoding="utf-8")
        self.fake_log = self.tmp_dir / "fake_codex_events.jsonl"

    def tearDown(self) -> None:
        # Ensure no lingering background processes keep files open on Windows
        try:
            db = get_db_path(self.state_dir)
            if db.exists():
                store = TaskStore(db)
                for t in store.list_tasks(include_finished=False, limit=50):
                    self.run_cli("kill", t["task_id"], "--force", check=False)
                time.sleep(0.15)
        except Exception:
            pass
        try:
            self._tmp.cleanup()
        except Exception:
            pass

    def run_cli(
        self,
        *args: str,
        thread_id: str = "thread-test-001",
        debounce_sec: float = 0.2,
        check: bool = False,
        stdin_text: str | None = None,
    ) -> subprocess.CompletedProcess[str]:
        env = os.environ.copy()
        env["PYTHONPATH"] = str(REPO_ROOT)
        env["CODEX_HOME"] = str(self.codex_home)
        env["CODEX_ASYNC_HOME"] = str(self.state_dir)
        env["CODEX_THREAD_ID"] = thread_id
        env["CODEX_ASYNC_TRANSPORT"] = "queue"  # The fake Codex process implements the CLI queue.
        env["CODEX_ASYNC_DEBOUNCE_SEC"] = str(debounce_sec)
        env["CODEX_ASYNC_MAX_DEBOUNCE_SEC"] = str(max(debounce_sec * 2.5, 0.5))
        env["FAKE_CODEX_LOG"] = str(self.fake_log)

        cmd = [
            sys.executable,
            "-m",
            "codex_async.cli",
            "--state-dir",
            str(self.state_dir),
            "--codex-home",
            str(self.codex_home),
            "--codex-bin",
            str(self.fake_codex),
            *args,
        ]
        res = subprocess.run(
            cmd,
            input=stdin_text,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
            timeout=30,
        )
        if check and res.returncode != 0:
            self.fail(f"CLI failed ({res.returncode}): {cmd}\nSTDOUT:\n{res.stdout}\nSTDERR:\n{res.stderr}")
        return res

    def receipt_details(self, wakeup: dict) -> str:
        self.assertRegex(wakeup["message"], r"^codex-async result [0-9]+$")
        store = TaskStore(get_db_path(self.state_dir))
        events = store.delivery_events(wakeup["thread"], int(wakeup["message"].split()[-1]))
        self.assertTrue(events)
        return format_result(store, events, details=True)

    def read_wakeups(self) -> list[dict]:
        if not self.fake_log.exists():
            return []
        out = []
        for line in self.fake_log.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line:
                out.append(json.loads(line))
        return out

    def wait_for_wakeups(self, expected: int, timeout: float = 12.0) -> list[dict]:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            events = self.read_wakeups()
            if len(events) >= expected:
                return events
            time.sleep(0.1)
        return self.read_wakeups()

    def wait_for_task_terminal(self, task_id: str, timeout: float = 12.0) -> dict:
        store = TaskStore(get_db_path(self.state_dir))
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            t = store.get_task(task_id)
            if t and t["status"] in ("completed", "failed", "killed", "orphaned"):
                return t
            time.sleep(0.08)
        return store.get_task(task_id) or {}

    # ---------- Tests ----------

    def test_01_sync_fast_command_returns_directly_without_wakeup(self) -> None:
        res = self.run_cli(
            "run",
            "--wait-ms",
            "4000",
            "--json",
            "--",
            sys.executable,
            "-c",
            "print('hello-sync')",
            check=True,
        )
        data = json.loads(res.stdout)
        self.assertEqual(data["mode"], "sync")
        self.assertEqual(data["status"], "completed")
        self.assertEqual(data["exit_code"], 0)
        self.assertIn("hello-sync", data["output"])

        time.sleep(0.6)
        self.assertEqual(self.read_wakeups(), [], "Sync task must NOT trigger async wakeup")
        store = TaskStore(get_db_path(self.state_dir))
        t = store.get_task(data["task_id"])
        self.assertEqual(t["wakeup_status"], "suppressed_sync")

    def test_02_async_success_and_failure_wakeups(self) -> None:
        # Success case
        res = self.run_cli(
            "run",
            "--wait-ms",
            "150",
            "--name",
            "slow-ok",
            "--json",
            "--",
            sys.executable,
            "-c",
            "import time; time.sleep(0.8); print('DONE_OK_MARKER')",
            thread_id="thread-ok",
            check=True,
        )
        data = json.loads(res.stdout)
        self.assertEqual(data["mode"], "async")
        self.assertTrue(data["wakeup_armed"])

        wakeups = self.wait_for_wakeups(1)
        self.assertEqual(len(wakeups), 1)
        self.assertEqual(wakeups[0]["thread"], "thread-ok")
        self.assertTrue(wakeups[0]["resume"])
        self.assertIn(data["task_id"], self.receipt_details(wakeups[0]))
        self.assertIn("exit_code: 0", self.receipt_details(wakeups[0]))
        self.assertIn("DONE_OK_MARKER", self.receipt_details(wakeups[0]))

        # Failure case
        res2 = self.run_cli(
            "run",
            "--wait-ms",
            "0",
            "--name",
            "slow-fail",
            "--json",
            "--",
            sys.executable,
            "-c",
            "import sys, time; time.sleep(0.4); print('BOOM_ERR', file=sys.stderr); sys.exit(42)",
            thread_id="thread-fail",
            check=True,
        )
        data2 = json.loads(res2.stdout)
        wakeups = self.wait_for_wakeups(2)
        self.assertEqual(len(wakeups), 2)
        w2 = wakeups[1]
        self.assertEqual(w2["thread"], "thread-fail")
        self.assertIn(data2["task_id"], self.receipt_details(w2))
        self.assertIn("status: failed | exit_code: 42", self.receipt_details(w2))
        self.assertIn("BOOM_ERR", self.receipt_details(w2))

    def test_03_kill_suppresses_ghost_wakeup_and_kills_child_tree(self) -> None:
        grandchild_pid_file = self.tmp_dir / "grandchild.pid"
        parent_code = (
            "import subprocess, sys, time\n"
            f"p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
            f"open({str(grandchild_pid_file)!r}, 'w').write(str(p.pid))\n"
            "time.sleep(60)\n"
        )
        res = self.run_cli(
            "run",
            "--wait-ms",
            "0",
            "--name",
            "killable-tree",
            "--json",
            "--",
            sys.executable,
            "-c",
            parent_code,
            thread_id="thread-kill",
            check=True,
        )
        task_id = json.loads(res.stdout)["task_id"]

        # Wait for grandchild PID to be written
        deadline = time.monotonic() + 8.0
        while not grandchild_pid_file.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertTrue(grandchild_pid_file.exists(), "Grandchild process did not start")
        gc_pid = int(grandchild_pid_file.read_text(encoding="utf-8").strip())
        self.assertTrue(is_pid_alive(gc_pid))

        kres = self.run_cli("kill", task_id, "--grace-sec", "0.3", "--json", check=True)
        kdata = json.loads(kres.stdout)
        self.assertTrue(kdata["ok"])
        self.assertEqual(kdata["status"], "killed")
        self.assertEqual(kdata["wakeup_status"], "suppressed_killed")

        # Verify grandchild process tree was killed too
        time.sleep(0.3)
        self.assertFalse(is_pid_alive(gc_pid), "Grandchild process should have been terminated with tree")

        # Verify ZERO ghost wakeups arrive
        time.sleep(0.7)
        self.assertEqual(self.read_wakeups(), [], "Killed task must NEVER emit a ghost wakeup")

    def test_04_daemon_mode_never_triggers_wakeup(self) -> None:
        res = self.run_cli(
            "run",
            "--daemon",
            "--name",
            "short-daemon",
            "--json",
            "--",
            sys.executable,
            "-c",
            "import time; print('daemon up', flush=True); time.sleep(0.4)",
            thread_id="thread-daemon",
            check=True,
        )
        data = json.loads(res.stdout)
        self.assertEqual(data["mode"], "daemon")
        self.assertFalse(data["wakeup_armed"])
        t = self.wait_for_task_terminal(data["task_id"])
        self.assertEqual(t["status"], "completed")
        self.assertEqual(t["wakeup_status"], "suppressed_daemon")
        time.sleep(0.6)
        self.assertEqual(self.read_wakeups(), [])

    def test_05_concurrent_completions_coalesce_into_single_wakeup(self) -> None:
        tids = []
        for idx in range(3):
            res = self.run_cli(
                "run",
                "--wait-ms",
                "0",
                "--name",
                f"burst-{idx}",
                "--json",
                "--",
                sys.executable,
                "-c",
                f"import time; time.sleep(0.5); print('BURST_{idx}')",
                thread_id="thread-coalesce",
                debounce_sec=0.8,
                check=True,
            )
            tids.append(json.loads(res.stdout)["task_id"])

        wakeups = self.wait_for_wakeups(1, timeout=12.0)
        time.sleep(1.0)
        wakeups = self.read_wakeups()
        self.assertEqual(len(wakeups), 1, f"Expected 1 coalesced wakeup, got {len(wakeups)}: {wakeups}")
        msg = self.receipt_details(wakeups[0])
        self.assertIn("3 background events coalesced", msg)
        for tid in tids:
            self.assertIn(tid, msg)

    def test_06_log_truncation_and_ansi_stripping(self) -> None:
        noisy_code = (
            "for i in range(4000):\n"
            "    print(f'\\x1b[32mline-{i:04d} ' + 'X'*60 + '\\x1b[0m')\n"
            "print('FINAL_MARKER_9999')\n"
        )
        res = self.run_cli(
            "run",
            "--wait-ms",
            "0",
            "--name",
            "noisy-job",
            "--json",
            "--",
            sys.executable,
            "-c",
            noisy_code,
            thread_id="thread-trunc",
            check=True,
        )
        task_id = json.loads(res.stdout)["task_id"]
        wakeups = self.wait_for_wakeups(1)
        self.assertEqual(len(wakeups), 1)
        msg = self.receipt_details(wakeups[0])
        self.assertLessEqual(len(msg), 2500, "Explicit diagnostic output exceeded context cap")
        receipt = wakeups[0]["message"].split()[-1]
        summary = self.run_cli("result", receipt, thread_id="thread-trunc", check=True)
        self.assertIn(task_id, summary.stdout)
        self.assertNotIn("FINAL_MARKER_9999", summary.stdout)
        self.assertNotIn(str(self.state_dir), summary.stdout)
        self.assertNotIn(str(self.state_dir), wakeups[0]["message"])
        self.assertNotEqual(self.run_cli("result", receipt, thread_id="other").returncode, 0)
        self.assertNotIn("\x1b[", msg, "ANSI escape sequences should be stripped")
        self.assertIn("FINAL_MARKER_9999", msg)

        lres = self.run_cli("logs", task_id, "--tail", "15", "--max-chars", "400", "--json", check=True)
        ldata = json.loads(lres.stdout)
        self.assertTrue(ldata["truncated"])
        self.assertLessEqual(len(ldata["text"]), 420)
        self.assertIn("FINAL_MARKER_9999", ldata["text"])

    def test_07_send_input_delivers_stdin_to_running_task(self) -> None:
        interactive_code = (
            "import sys\n"
            "print('WAITING_FOR_INPUT', flush=True)\n"
            "line = sys.stdin.readline()\n"
            "print('RECEIVED:' + line.strip(), flush=True)\n"
        )
        res = self.run_cli(
            "run",
            "--wait-ms",
            "0",
            "--name",
            "interactive",
            "--json",
            "--",
            sys.executable,
            "-c",
            interactive_code,
            thread_id="thread-stdin",
            check=True,
        )
        task_id = json.loads(res.stdout)["task_id"]
        store = TaskStore(get_db_path(self.state_dir))
        deadline = time.monotonic() + 8.0
        while time.monotonic() < deadline:
            t = store.get_task(task_id)
            if t and t.get("control_path") and Path(t["control_path"]).exists():
                break
            time.sleep(0.05)

        sres = self.run_cli("send-input", task_id, "--text", "confirm-yes", "--newline", "--json", check=True)
        sdata = json.loads(sres.stdout)
        self.assertTrue(sdata["ok"])

        wakeups = self.wait_for_wakeups(1)
        self.assertEqual(len(wakeups), 1)
        self.assertIn("RECEIVED:confirm-yes", self.receipt_details(wakeups[0]))

    def test_08_notify_timeout_reminder_and_exit_wakeup(self) -> None:
        res = self.run_cli(
            "run",
            "--wait-ms",
            "0",
            "--notify-timeout",
            "1",
            "--name",
            "long-reminder",
            "--json",
            "--",
            sys.executable,
            "-c",
            "import time; print('working...', flush=True); time.sleep(2.4); print('all-done', flush=True)",
            thread_id="thread-timeout",
            debounce_sec=0.15,
            check=True,
        )
        task_id = json.loads(res.stdout)["task_id"]
        wakeups = self.wait_for_wakeups(2, timeout=12.0)
        self.assertEqual(len(wakeups), 2, f"Expected reminder + exit wakeup, got {wakeups}")
        self.assertIn("[codex-async reminder]", self.receipt_details(wakeups[0]))
        self.assertIn("working...", self.receipt_details(wakeups[0]))
        self.assertIn(task_id, self.receipt_details(wakeups[0]))
        self.assertIn("[codex-async wakeup]", self.receipt_details(wakeups[1]))
        self.assertIn("all-done", self.receipt_details(wakeups[1]))

    def test_09_manual_status_consumption_suppresses_pending_wakeup(self) -> None:
        res = self.run_cli(
            "run",
            "--wait-ms",
            "0",
            "--name",
            "manual-consume",
            "--json",
            "--",
            sys.executable,
            "-c",
            "import time; time.sleep(0.3); print('quick-async')",
            thread_id="thread-manual",
            debounce_sec=2.0,
            check=True,
        )
        task_id = json.loads(res.stdout)["task_id"]
        t = self.wait_for_task_terminal(task_id)
        self.assertEqual(t["status"], "completed")

        # Inspect status while wakeup is still debouncing -> suppresses duplicate wakeup
        sres = self.run_cli("status", task_id, "--json", check=True)
        sdata = json.loads(sres.stdout)
        self.assertEqual(sdata["consumed_by"], "manual")
        self.assertEqual(sdata["wakeup_status"], "suppressed_manual")

        time.sleep(2.4)
        self.assertEqual(self.read_wakeups(), [], "Manually consumed task should not fire duplicate wakeup")

    def test_10_subagent_dispatch_and_aggregated_batch_wakeup(self) -> None:
        # Single subagent
        ares = self.run_cli(
            "agent",
            "--role",
            "Security Reviewer",
            "--sandbox",
            "read-only",
            "--prompt",
            "Audit auth module",
            "--json",
            thread_id="thread-agent",
            check=True,
        )
        adata = json.loads(ares.stdout)
        self.assertEqual(adata["mode"], "async_subagent")
        wakeups = self.wait_for_wakeups(1)
        self.assertEqual(len(wakeups), 1)
        wmsg = self.receipt_details(wakeups[0])
        self.assertIn("Background subagent finished", wmsg)
        self.assertIn("Security Reviewer", wmsg)
        self.assertIn("SUBAGENT_DONE prompt=Audit auth module leaked_thread=None", wmsg)

        # Mixed parallel batch (2 subagents + 1 command) -> ONE aggregated wakeup
        spec = [
            {"type": "agent", "role": "Worker A", "prompt": "SLEEP=0.2 Check module A"},
            {"type": "agent", "role": "Worker B", "prompt": "SLEEP=0.9 Check module B"},
            {"type": "cmd", "name": "Unit Check", "cmd": [sys.executable, "-c", "import time; time.sleep(0.4); print('CMD_BATCH_OK')"]},
        ]
        bres = self.run_cli(
            "batch",
            "--name",
            "mixed-fanout",
            "--spec",
            "-",
            "--wake-mode",
            "all",
            "--json",
            stdin_text=json.dumps(spec),
            thread_id="thread-batch",
            check=True,
        )
        bdata = json.loads(bres.stdout)
        self.assertEqual(bdata["total_count"], 3)
        batch_id = bdata["batch_id"]

        # Wait for all 3 tasks + aggregated wakeup
        wakeups = self.wait_for_wakeups(2, timeout=14.0)
        time.sleep(0.8)
        wakeups = self.read_wakeups()
        self.assertEqual(len(wakeups), 2, f"Expected exactly 1 batch wakeup (total 2), got {len(wakeups)}")
        bmsg = self.receipt_details(wakeups[1])
        self.assertIn(batch_id, bmsg)
        self.assertIn("3/3 succeeded", bmsg)
        self.assertIn("3/3 steps", bmsg)
        self.assertIn("- [x] Worker A", bmsg)
        snapshot = self.run_cli("steps", batch_id, "--json", check=True)
        progress = json.loads(snapshot.stdout)
        self.assertEqual(progress["completed"], 3)
        self.assertEqual([s["title"] for s in progress["steps"]], ["Worker A", "Worker B", "Unit Check"])
        self.assertIn("Worker A", bmsg)
        self.assertIn("Worker B", bmsg)
        self.assertIn("CMD_BATCH_OK", bmsg)

    def test_11_kill_batch_suppresses_wakeup(self) -> None:
        spec = [
            {"type": "cmd", "name": "hang-1", "cmd": [sys.executable, "-c", "import time; time.sleep(60)"]},
            {"type": "cmd", "name": "hang-2", "cmd": [sys.executable, "-c", "import time; time.sleep(60)"]},
        ]
        bres = self.run_cli(
            "batch",
            "--name",
            "cancel-me",
            "--spec",
            "-",
            "--json",
            stdin_text=json.dumps(spec),
            thread_id="thread-kill-batch",
            check=True,
        )
        batch_id = json.loads(bres.stdout)["batch_id"]
        time.sleep(0.4)
        kres = self.run_cli("kill-batch", batch_id, "--grace-sec", "0.2", "--json", check=True)
        kdata = json.loads(kres.stdout)
        self.assertEqual(len(kdata["killed"]), 2)
        time.sleep(0.7)
        self.assertEqual(self.read_wakeups(), [], "Cancelled batch must NOT wake thread")

    def test_conversation_handoff_resume_and_step_history(self) -> None:
        steps = [{"title": "Prepare", "status": "in_progress"}, {"title": "Check", "status": "pending"}]
        initial = self.run_cli("update-steps", "--new", "--json", stdin_text=json.dumps(steps), check=True)
        first = json.loads(initial.stdout)
        run = self.run_cli(
            "run", "--json", "--wait-ms", "400", "--name", "prepare", "--",
            sys.executable, "-c", "print(input())", check=True,
        )
        task = json.loads(run.stdout)
        self.assertEqual(task["plan"]["state"], "waiting_for_tasks")
        self.assertIn(task["task_id"], task["plan"]["active_tasks"])
        self.run_cli("send-input", task["task_id"], "--text", "READY", "--newline", check=True)
        self.assertEqual(self.wait_for_task_terminal(task["task_id"])["exit_code"], 0)
        progress = json.loads(self.run_cli("steps", "--json", check=True).stdout)
        self.assertEqual(progress["state"], "ready_for_review")
        wakeups = self.wait_for_wakeups(1)
        self.assertEqual(len(wakeups), 1)
        self.assertIn(first["plan_id"], self.receipt_details(wakeups[0]))
        self.assertIn("0/2 steps", self.receipt_details(wakeups[0]))
        self.assertIn("READY", self.receipt_details(wakeups[0]))

        # Only the resuming agent can accept the result and advance the plan.
        steps[0]["status"] = "done"
        steps[1]["status"] = "in_progress"
        advance = self.run_cli("update-steps", "--after", str(first["revision"]), stdin_text=json.dumps(steps), check=True)
        self.assertTrue(advance.stdout.strip().endswith("silent"))
        second = self.run_cli("run", "--json", "--", sys.executable, "-c", "print('OK')", check=True)
        self.assertEqual(json.loads(second.stdout)["mode"], "sync")
        steps[1]["status"] = "done"
        completed = self.run_cli("update-steps", "--json", stdin_text=json.dumps(steps), check=True)
        self.assertEqual(json.loads(completed.stdout)["report"], {"kind": "summary", "lines": ["✅ Prepare", "✅ Check"]})
        repeated = self.run_cli("update-steps", "--json", stdin_text=json.dumps(steps), check=True)
        self.assertEqual(json.loads(repeated.stdout)["report"], {"kind": "silent", "lines": []})
        final = json.loads(self.run_cli("steps", "--history", "--json", check=True).stdout)
        self.assertEqual((final["state"], final["completed"]), ("fully_idle", 2))
        self.assertEqual([t["consumed_by"] for t in final["tasks"]], ["wakeup", "sync"])
        self.assertEqual(len(final["snapshots"]), 3)
        self.assertEqual(len(self.read_wakeups()), 1)

    def test_disabled_reminders_and_invalid_batch_leave_no_pending_work(self) -> None:
        result = self.run_cli(
            "run", "--no-wake", "--json", "--wait-ms", "0", "--notify-timeout", "1",
            "--", sys.executable, "-c", "import time; time.sleep(1.6)", check=True,
        )
        task = self.wait_for_task_terminal(json.loads(result.stdout)["task_id"])
        self.assertFalse(task["timeout_notified"])
        bad = self.run_cli("batch", "--spec", "-", stdin_text=json.dumps([{"shell": "echo test"}, {}]))
        self.assertNotEqual(bad.returncode, 0)
        store = TaskStore(get_db_path(self.state_dir))
        self.assertEqual(store.list_tasks(include_finished=False), [])
        self.assertEqual(self.read_wakeups(), [])

    def test_user_file_wait_ignores_old_and_empty_files_and_detects_atomic_save(self) -> None:
        path = self.tmp_dir / "private-document.csv"
        path.write_text("old version", encoding="utf-8")
        self.run_cli("update-steps", "--new", stdin_text=json.dumps([
            {"title": "Save the export", "status": "in_progress"}
        ]), check=True)
        result = self.run_cli("wait-for", "--file", str(path), "--json", "--timeout", "10", check=True)
        job = json.loads(result.stdout)
        self.assertEqual(job["plan"]["state"], "waiting_for_user")
        self.assertTrue(job["wakeup_armed"])
        self.assertEqual(self.run_cli("wait-for", "--pid", str(os.getpid())).returncode, 1)
        self.assertFalse(self.read_wakeups())
        path.write_bytes(b"")
        time.sleep(0.65)
        self.assertEqual(json.loads(self.run_cli("status", job["task_id"], "--json").stdout)["status"], "running")
        path.with_suffix(".part").write_text("private file contents", encoding="utf-8")
        path.with_suffix(".part").replace(path)
        events = self.wait_for_wakeups(1)
        self.assertEqual(len(events), 1)
        self.assertIn("File save", self.receipt_details(events[0]))
        self.assertIn("ready_for_review", self.receipt_details(events[0]))
        task = self.wait_for_task_terminal(job["task_id"])
        self.assertEqual(task["exit_code"], 0)
        for private in (path.name, "private file contents"):
            self.assertNotIn(private, result.stdout + json.dumps(events) + json.dumps(task))

    def test_user_wait_times_out_on_an_unchanged_file(self) -> None:
        path = self.tmp_dir / "already-there"
        path.write_text("existing", encoding="utf-8")
        job = json.loads(self.run_cli(
            "wait-for", "--file", str(path), "--timeout", "1", "--json", check=True
        ).stdout)
        (self.tmp_dir / "unrelated").write_text("other", encoding="utf-8")
        self.assertIn("Wait expired", self.receipt_details(self.wait_for_wakeups(1)[0]))
        self.assertEqual(self.wait_for_task_terminal(job["task_id"])["exit_code"], 2)

    def test_cancel_observation_then_wait_for_process_exit(self) -> None:
        with subprocess.Popen([sys.executable, "-c", "input()"], stdin=subprocess.PIPE) as child:
            try:
                args = ("wait-for", "--pid", str(child.pid), "--json", "--timeout", "10")
                first = json.loads(self.run_cli(*args, check=True).stdout)
                self.run_cli("kill", first["task_id"], "--force", check=True)
                self.assertIsNone(child.poll())
                second = json.loads(self.run_cli(*args, check=True).stdout)
                child.communicate(b"exit\n", timeout=5)
                events = self.wait_for_wakeups(1)
                self.assertEqual(len(events), 1)
                self.assertIn(second["task_id"], self.receipt_details(events[0]))
                self.assertNotIn(first["task_id"], self.receipt_details(events[0]))
                self.assertIn("Verify its outcome", self.receipt_details(events[0]))
            finally:
                if child.poll() is None:
                    child.kill()

    def start_pipeline(self, stages: list[dict]) -> dict:
        launched = self.run_cli(
            "pipeline", "--spec", "-", "--json", "--cwd", str(self.tmp_dir),
            stdin_text=json.dumps(stages), check=True,
        )
        return json.loads(launched.stdout)

    def test_pipeline_six_stages_advance_with_one_notification(self) -> None:
        stages = []
        for i in range(6):
            command = (
                "from pathlib import Path; "
                "p=Path('count'); "
                f"assert (int(p.read_text()) if p.exists() else 0)=={i}; "
                f"p.write_text('{i + 1}')"
            )
            stages.append({
                "title": f"Stage {i + 1}",
                "cmd": [sys.executable, "-c", command],
                "verify": [sys.executable, "-c", f"assert open('count').read()=='{i + 1}'"],
            })
        job = self.start_pipeline(stages)
        events = self.wait_for_wakeups(1)
        self.assertEqual(len(events), 1)
        plan = json.loads(self.run_cli("steps", job["task_id"], "--history", "--json", check=True).stdout)
        self.assertEqual(plan["state"], "fully_idle")
        self.assertEqual([event["event_type"] for event in plan["events"]], ["task_exit"])
        self.assertEqual([sum(s["status"] == "done" for s in r["steps"]) for r in plan["snapshots"]],
                         list(range(7)))
        self.assertEqual(plan["snapshots"][2]["steps"][2]["status"], "in_progress")
        report = Path(job["plan"]["report_path"]).read_text(encoding="utf-8")
        self.assertIn("6/6 steps", report)
        self.assertEqual(report.count("✅"), 6)
        self.assertIn("6/6 steps", self.receipt_details(events[0]))
        self.assertEqual((self.tmp_dir / "count").read_text(), "6")

    def test_pipeline_human_gate_pauses_and_rejects_stale_approval(self) -> None:
        job = self.start_pipeline([
            {"title": "Prepare", "cmd": [sys.executable, "-c", "pass"]},
            {"title": "Review", "ask": "Proceed with export?"},
            {"title": "Export", "cmd": [sys.executable, "-c", "open('exported','w').close()"]},
        ])
        notices = self.wait_for_wakeups(1)
        waiting = json.loads(self.run_cli("steps", "--json", check=True).stdout)
        self.assertEqual(waiting["state"], "waiting_for_user")
        self.assertEqual(waiting["completed"], 1)
        self.assertIn("Proceed with export?", self.receipt_details(notices[0]))
        report = Path(waiting["report_path"]).read_text(encoding="utf-8")
        self.assertIn("⏸️ Review", report)
        self.assertIn("⏳ Export", report)
        resume = ["resume", job["task_id"], "--after"]
        self.assertNotEqual(self.run_cli(*resume, str(waiting["revision"] - 1)).returncode, 0)
        self.assertFalse((self.tmp_dir / "exported").exists())
        self.run_cli(*resume, str(waiting["revision"]), check=True)
        self.assertEqual(len(self.wait_for_wakeups(2)), 2)
        final = json.loads(self.run_cli("steps", "--history", "--json", check=True).stdout)
        self.assertEqual([e["event_type"] for e in final["events"]], ["task_input", "task_exit"])
        self.assertEqual(final["completed"], 3)
        self.assertTrue((self.tmp_dir / "exported").exists())

    def test_pipeline_rejected_check_stops_before_next_command(self) -> None:
        job = self.start_pipeline([
            {"title": "Prepare", "cmd": [sys.executable, "-c", "pass"]},
            {"title": "Verify", "cmd": [sys.executable, "-c", "pass"],
             "verify": [sys.executable, "-c", "raise SystemExit(7)"]},
            {"title": "Publish", "cmd": [sys.executable, "-c", "open('publish','w').close()"]},
        ])
        task = self.wait_for_task_terminal(job["task_id"])
        self.assertEqual(task["exit_code"], 7)
        plan = json.loads(self.run_cli("steps", "--json", check=True).stdout)
        self.assertEqual([s["status"] for s in plan["steps"]], ["done", "failed", "pending"])
        self.assertEqual(plan["state"], "blocked")
        self.assertFalse((self.tmp_dir / "publish").exists())
        self.assertEqual(len(self.wait_for_wakeups(1)), 1)

    def test_advance_silently_updates_the_report_and_activates_the_next_step(self) -> None:
        steps = [{"title": "First", "status": "in_progress"}, {"title": "Next", "status": "pending"}]
        original = json.loads(self.run_cli(
            "update-steps", "--new", "--json", stdin_text=json.dumps(steps), check=True
        ).stdout)
        accept = ["advance", "--after", str(original["revision"]), "--json"]
        current = json.loads(self.run_cli(*accept, check=True).stdout)
        self.assertEqual(current["report"], {"kind": "silent", "lines": []})
        self.assertEqual(current["steps"][1]["status"], "in_progress")
        report = Path(original["report_path"]).read_text(encoding="utf-8")
        self.assertIn("✅ First", report)
        self.assertIn("🔄 Next", report)
        self.assertNotEqual(self.run_cli(*accept).returncode, 0)
        result = json.loads(self.run_cli("advance", "--after", str(current["revision"]), "--json", check=True).stdout)
        self.assertEqual(result["report"]["kind"], "summary")
        self.assertFalse(self.read_wakeups())

    def test_12_wsl_interop_filter_and_bounded_reader(self) -> None:
        self.assertTrue(_is_windows_interop_path("/mnt/c/Users/foo/AppData/Roaming/npm/codex"))
        self.assertTrue(_is_windows_interop_path("/mnt/d/tools/codex.exe"))
        self.assertFalse(_is_windows_interop_path("/home/alice/.nvm/versions/node/v24/bin/codex"))
        self.assertFalse(_is_windows_interop_path("/opt/homebrew/bin/codex"))

        big = self.tmp_dir / "big.log"
        big.write_text("\n".join(f"row-{i}" for i in range(5000)) + "\n", encoding="utf-8")
        res = read_bounded_log(big, tail_lines=5, max_chars=200)
        self.assertTrue(res["truncated"])
        self.assertIn("row-4999", res["text"])
        self.assertNotIn("row-0\n", res["text"])


if __name__ == "__main__":
    unittest.main()
