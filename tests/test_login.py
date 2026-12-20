"""Login handoff tests. Browser data stays outside persisted task state."""

from __future__ import annotations

import ctypes
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from codex_async import cli, handoff
from codex_async.paths import get_db_path
from codex_async.steps import read_plan, update_steps
from codex_async.store import TaskStore
from codex_async.wakeup import format_wakeup_message


class LoginTests(unittest.TestCase):
    def setUp(self) -> None:
        self.parser = cli.build_parser()
        self.flags = [
            "wait-login",
            "--url",
            "https://console.example.org/resources",
            "--login-origin",
            "https://login.example.org",
            "--marker",
            "Private dashboard",
            "--marker",
            "资源管理",
            "--timeout",
            "30",
        ]
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.root = Path(root.name)
        self.store = TaskStore(get_db_path(self.root))
        self.settings = handoff.settings(self.parser.parse_args(self.flags))

    def test_validate_destinations_and_timeout(self) -> None:
        self.assertEqual(self.settings["markers"], ["Private dashboard", "资源管理"])
        for flag, value in (
            ("--url", "https://example.org/callback?code=private"),
            ("--url", "https://example.org/#token"),
            ("--url", "https://user:password@example.org"),
            ("--url", "http://example.org/home"),
            ("--login-origin", "https://example.org/not-an-origin"),
            ("--marker", "  "),
            ("--timeout", "0"),
            ("--timeout", "999999"),
        ):
            with self.subTest(value=value), self.assertRaises(ValueError):
                handoff.settings(self.parser.parse_args([*self.flags, flag, value]))

    def _task(self, owner: str, task_id: str) -> None:
        self.store.create_task(
            task_id=task_id,
            thread_id=owner,
            kind="login",
            name="Browser sign-in",
            command=["wait-login"],
            cwd=str(self.root),
            log_path=str(self.root / "log"),
            shell_mode=False,
            sync_active=False,
        )

    def test_general_observers_require_an_unambiguous_target(self) -> None:
        for flags in (
            [],
            ["--pid", "0"],
            ["--pid", "22", "--file", "export.csv"],
            ["--file", str(self.root)],
            ["--window", "123"],
            ["--marker", "Done"],
            ["--url", "https://example.org/app?code=secret", "--marker", "Done"],
            ["--from-origin", "https://example.org", "--window", "456", "--marker", "Done"],
        ):
            with self.subTest(flags=flags), self.assertRaises(ValueError):
                handoff.settings(self.parser.parse_args(["wait-for", *flags]))

        for target, value, kind in (
            ("--url", "https://example.org/app", "page"),
            ("--window", "7", "window"),
        ):
            options = self.parser.parse_args(["wait-for", target, value, "--marker", "Saved"])
            self.assertEqual(handoff.settings(options)["kind"], kind)

    def test_one_wait_per_thread_and_no_success_on_timeout(self) -> None:
        update_steps(
            self.store,
            "owner",
            [{"title": "Review resources", "status": "in_progress"}],
            new=True,
            after=None,
        )
        self._task("owner", "first")
        with self.assertRaisesRegex(ValueError, "already active"):
            self._task("owner", "duplicate")
        self._task("another-thread", "separate")
        self.assertEqual(read_plan(self.store, thread_id="owner")["state"], "waiting_for_login")
        self.store.record_task_finish("first", exit_code=2)
        events = self.store.recent_wakeup_events()
        self.assertEqual([e["thread_id"] for e in events], ["owner"])
        message = format_wakeup_message(self.store, events)
        self.assertIn("Login wait expired", message)
        self.assertNotIn("controls appeared", message)
        self.assertEqual(read_plan(self.store, thread_id="owner")["completed"], 0)
        self._task("owner", "retry")
        self.store.request_cancel("retry")
        self.store.record_task_finish("retry", exit_code=0)
        self.assertEqual(len(self.store.recent_wakeup_events()), 1)

    def test_ready_event_is_bounded_and_delivered_once(self) -> None:
        self._task("owner", "once")
        (self.root / "log").write_text("private browser data", encoding="utf-8")
        for _ in range(2):
            self.store.record_task_finish("once", exit_code=0)
        events = self.store.recent_wakeup_events()
        self.assertEqual(len(events), 1)
        message = format_wakeup_message(self.store, events)
        self.assertIn("Verify the account", message)
        self.assertNotIn("private browser data", message)

    def test_only_explicit_ready_signal_can_succeed(self) -> None:
        for output, rc, expected, calls in (
            ("READY", 0, 0, []),
            ("WATCHING\nREADY", 0, 0, ["started"]),
            ("WATCHING", 2, 2, ["started"]),
            ("", 0, 6, []),
            ("READY", 6, 6, []),
        ):
            with self.subTest(output=output, rc=rc):
                proc = subprocess.Popen(
                    [
                        sys.executable,
                        "-c",
                        "import json,sys; assert json.load(sys.stdin)['markers'][1]=='资源管理'; "
                        "print(sys.argv[1]); sys.exit(int(sys.argv[2]))",
                        output,
                        str(rc),
                    ],
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                )
                with (
                    proc,
                    mock.patch(
                        "codex_async.handoff.send_control_request",
                        return_value={"ok": True, "settings": self.settings},
                    ) as control,
                ):
                    self.assertEqual(handoff.wait_for_signal(proc, self.root, self.settings), expected)
                    self.assertEqual([call.args[1]["action"] for call in control.call_args_list], calls)

    @unittest.skipUnless(os.name == "nt", "Windows UI Automation")
    def test_windows_no_matching_window_returns_inline(self) -> None:
        check = subprocess.run(
            [
                sys.executable,
                "-m",
                "codex_async.cli",
                "--state-dir",
                str(self.root),
                *self.flags,
                "--no-wake",
                "--window",
                "4294967295",
                "--json",
            ],
            capture_output=True,
            check=False,
            timeout=20,
        )
        self.assertEqual(check.returncode, 3, check.stderr)
        result = json.loads(check.stdout)
        self.assertEqual(result["mode"], "sync")
        task = self.store.get_task(result["task_id"])
        # The detached supervisor closes its log just after the synchronous reply.
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.OpenProcess.restype = ctypes.c_void_p
        handle = ctypes.c_void_p(kernel.OpenProcess(0x00100000, False, task["supervisor_pid"]))
        if handle:
            try:
                self.assertEqual(kernel.WaitForSingleObject(handle, 5000), 0)
            finally:
                kernel.CloseHandle(handle)
        for private in ("example.org", "资源管理", "Private dashboard"):
            self.assertNotIn(private, json.dumps([task, result], ensure_ascii=False))
        self.assertFalse(self.store.recent_wakeup_events())
