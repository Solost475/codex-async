"""Test both public installation paths against a fresh, isolated Codex home."""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from codex_async import integration

ROOT = Path(__file__).resolve().parents[1]


class InstallationTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.home = self.root / "user settings"
        self.home.mkdir()
        self.instructions = self.home / "AGENTS.md"
        self.skill = self.home / "skills" / "codex-async" / "SKILL.md"
        self.project = self.root / "separate project"
        self.project.mkdir()
        self.bin_dir = self.root / "bin"

    def install(self, *args: str) -> None:
        subprocess.run(
            [
                sys.executable,
                str(ROOT / "install.py"),
                "--codex-home",
                str(self.home),
                "--bin-dir",
                str(self.bin_dir),
                *args,
            ],
            cwd=self.project,
            check=True,
            capture_output=True,
            timeout=30,
        )

    def skill_command(self, action: str, *args: str) -> dict:
        result = subprocess.run(
            [
                sys.executable,
                "-m",
                "codex_async.cli",
                "--codex-home",
                str(self.home),
                action,
                *args,
                "--json",
            ],
            cwd=ROOT,
            check=True,
            capture_output=True,
            timeout=20,
        )
        return json.loads(result.stdout)

    def test_clean_install_reaches_an_unrelated_project(self) -> None:
        self.install()
        self.assertIn(integration.GUIDANCE, self.instructions.read_bytes())
        self.assertIn("wait-for --file", self.skill.read_text(encoding="utf-8"))
        self.assertFalse((self.project / "AGENTS.md").exists())
        launcher = self.bin_dir / ("codex-async.cmd" if os.name == "nt" else "codex-async")
        for command in ("wait-for", "wait-login"):
            result = subprocess.run(
                [str(launcher), "--codex-home", str(self.home), command, "--help"],
                cwd=self.project,
                capture_output=True,
                check=True,
                timeout=10,
            )
            self.assertIn(command, result.stdout.decode())
        self.install("--uninstall")
        self.assertFalse(self.instructions.exists())
        self.assertFalse(self.skill.exists())

    def test_installed_card_serves_the_inline_resource_in_isolated_mode(self) -> None:
        self.install()
        script = self.home / "codex-async" / "app" / "codex_async" / "card.py"
        def call(method: str, params: dict) -> dict:
            query = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
            proc = subprocess.run(
                [sys.executable, "-I", str(script), str(self.home / "codex-async")],
                input=(json.dumps(query) + "\n").encode(), cwd=self.project,
                capture_output=True, check=True, timeout=10,
            )
            return json.loads(proc.stdout)["result"]

        show, wait = call("tools/list", {})["tools"]
        self.assertEqual(wait["_meta"]["ui"]["visibility"], ["app"])
        uri = show["_meta"]["ui"]["resourceUri"]
        resource = call("resources/read", {"uri": uri})["contents"][0]
        self.assertEqual(resource["mimeType"], "text/html;profile=mcp-app")
        self.assertIn("ui/notifications/tool-result", resource["text"])
        self.assertIn("await_progress", resource["text"])
        self.assertNotIn("ui/message", resource["text"])

    def test_reinstall_and_remove_preserve_existing_instructions(self) -> None:
        for original in (b"", b"Existing rules", b"# Preferences\r\n\r\nDo this.\r\n"):
            with self.subTest(original=original):
                self.instructions.write_bytes(original)
                integration.install_skill(self.home)
                installed = self.instructions.read_bytes()
                integration.install_skill(self.home)
                self.assertEqual(installed, self.instructions.read_bytes())
                self.assertEqual(installed.count(integration.START), 1)
                integration.uninstall_skill(self.home)
                self.assertEqual(self.instructions.read_bytes(), original)

    def test_package_command_respects_override_and_opt_out(self) -> None:
        override = self.home / "AGENTS.override.md"
        override.write_text("personal rules", encoding="utf-8")
        self.instructions.write_text("base", encoding="utf-8")
        info = self.skill_command("install-skill")
        self.assertEqual(Path(info["guidance_path"]), override.resolve())
        self.assertEqual(self.instructions.read_text(), "base")
        report = self.skill_command("doctor")
        self.assertTrue(report["skill_installed"])
        self.assertTrue(report["handoff_guidance"])
        self.skill_command("install-skill", "--no-guidance")
        self.assertEqual(override.read_text(), "personal rules")
        self.assertTrue(self.skill.exists())
        self.assertFalse(integration.guidance_installed(self.home))
        self.skill_command("uninstall-skill")
        self.assertFalse(self.skill.exists())

    def test_opt_out_and_user_edits_survive_uninstall(self) -> None:
        self.install("--no-guidance")
        self.assertTrue(self.skill.exists())
        self.assertFalse(self.instructions.exists())
        self.install()
        self.instructions.write_text(
            "# Personal preference\n" + self.instructions.read_text(encoding="utf-8"), encoding="utf-8"
        )
        self.install("--uninstall")
        self.assertEqual(self.instructions.read_text(), "# Personal preference\n")

    def test_upgrade_quiet_reporting_preserves_existing_rules(self) -> None:
        existing = b"User defaults\r\n"
        old = integration.LEGACY_GUIDANCE.replace(b"\n", b"\r\n")
        self.instructions.write_bytes(existing + b"\r\n\r\n" + old)
        self.skill_command("install-skill")
        self.skill_command("install-skill")
        updated = self.instructions.read_bytes()
        self.assertEqual(updated.count(integration.START), 1)
        self.assertIn(b"internal receipt", updated)
        self.assertIn("✅".encode(), updated)
        self.skill_command("uninstall-skill")
        self.assertEqual(self.instructions.read_bytes(), existing)

    def test_upgrade_silently_advances_instead_of_announcing_every_stage(self) -> None:
        self.instructions.write_bytes(integration.PREVIOUS_GUIDANCE)
        self.skill_command("install-skill")
        updated = self.instructions.read_text(encoding="utf-8")
        self.assertIn("Advance automatically", updated)
        self.assertNotIn("report only newly verified milestones", updated)
        self.assertIn("codex-async pipeline", self.skill.read_text(encoding="utf-8"))

    def test_upgrade_adds_one_card_instruction_and_preserves_custom_server(self) -> None:
        self.instructions.write_bytes(integration.GUIDANCE_06)
        custom = b'[mcp_servers.codex_async]\ncommand = "custom"\n'
        config = self.home / "config.toml"
        config.write_bytes(custom)
        self.install()
        self.assertEqual(self.instructions.read_bytes().count(b"show_progress"), 1)
        self.install("--uninstall")
        self.assertEqual(config.read_bytes(), custom)
