"""Exercise the launcher and native Collab identity without a model server."""

import contextlib
import io
import json
import os
import shlex
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from test_fixture import workspace

FIXTURE, BOARD_PATH = workspace()

import opencode_lead
import settings
import state


class OpenCodeLead(unittest.TestCase):
    def setUp(self):
        self.board = settings.BOARDS["hl2-rs"]
        self.board.rules.write_text("Version: 1\n")
        with state.locked() as info:
            info.clear()
            info.update(state.empty())

    def cli(self, agent, action, **env):
        return subprocess.run([sys.executable, str(settings.CLI)], capture_output=True,
                              cwd=self.board.repo, text=True, stdin=subprocess.DEVNULL,
                              env={**os.environ, "AGENT": agent, "ACTION": action, **env}, timeout=5)

    def launch(self, run, check=None):
        argv = ["opencode_lead.py", "--board", "hl2-rs", "--workflow", "eval",
                "--agent", "opencode-test", "--prompt", "Check the lead"]
        with (patch.object(sys, "argv", argv), patch.object(opencode_lead.shutil, "which", return_value="fake-opencode"),
              patch.object(opencode_lead, "check_model", side_effect=check),
              patch.object(opencode_lead, "run_opencode", side_effect=run) as child,
              contextlib.redirect_stderr(io.StringIO()) as diagnostics):
            result = opencode_lead.main()
            return result, diagnostics.getvalue(), child.call_count

    def test_lead_can_use_collab_and_signs_off(self):
        def run(executable, args, cwd, env):
            self.assertEqual(cwd, self.board.repo)
            self.assertIn("lead opencode-test", self.cli("opencode-test", "status").stdout)
            config = json.loads(env["OPENCODE_CONFIG_CONTENT"])
            self.assertEqual(config["enabled_providers"], ["collab-local"])
            self.assertEqual(config["provider"]["collab-local"]["options"]["baseURL"],
                             "http://127.0.0.1:11434/v1")
            self.assertNotIn("OWNER", env)
            allowed = json.loads(env["OPENCODE_PERMISSION"])["bash"]
            cli = shlex.join(["python3", str(settings.CLI)])
            self.assertEqual(allowed[f"ACTION=ack {cli}"], "allow")
            identity = {"COLLAB_OPENCODE_SESSION": env["COLLAB_OPENCODE_SESSION"]}
            shell_tool = subprocess.run(
                [config["shell"], "-c", f"ACTION=status {sys.executable} '{settings.CLI}'"],
                cwd=cwd, env={"PATH": os.defpath, "OWNER": "1"}, capture_output=True, text=True, timeout=5)
            self.assertEqual(shell_tool.returncode, 0, shell_tool.stderr)
            self.assertIn("lead opencode-test", shell_tool.stdout)
            self.assertEqual(self.cli("opencode-test", "ack", **identity).returncode, 0)
            self.assertIn("warning: this native session is opencode", self.cli("codex", "start", **identity).stderr)
            self.assertIn("warning: this native session is bound participant opencode-test",
                          self.cli("opencode-other", "ack", **identity).stderr)
            self.assertEqual(state.read()["sessions"][f"opencode:{identity['COLLAB_OPENCODE_SESSION']}"],
                             "opencode-test")
            return 0

        result, messages, calls = self.launch(run)
        self.assertEqual((result, calls), (0, 1), messages)
        self.assertIn("OpenCode-test (lead): CLAIM", messages)
        self.assertIn("OpenCode-test (lead): HANDOFF", messages)
        info = state.read()
        self.assertIsNone(info["lead"])
        self.assertEqual(info["agents"]["opencode-test"]["status"], "ended")
        self.assertEqual(info["acks"]["opencode-test"], 1)
        logs = list((Path(BOARD_PATH) / "workflows" / "eval").glob("opencode-test-*.md"))
        self.assertEqual(len(logs), 1)
        self.assertIsNotNone(state.LOG_NAME.fullmatch(logs[0].name))

    def dead_pid(self):
        gone = subprocess.Popen([sys.executable, "-c", "pass"])
        gone.wait()
        return gone.pid

    def test_relaunch_after_a_killed_launcher(self):
        take = self.cli("opencode-test", "lead", OP="take", COLLAB_OPENCODE_SESSION="old", WORKFLOW="eval")
        self.assertEqual(take.returncode, 0, take.stderr)
        with state.locked() as info:
            info["agents"]["opencode-test"]["launcher_pid"] = self.dead_pid()
        result, messages, calls = self.launch(lambda *args: 0)
        self.assertEqual((result, calls), (0, 1), messages)
        self.assertIn("previous session gone", messages + "".join(
            p.read_text() for p in (Path(BOARD_PATH) / "workflows" / "eval").glob("opencode-test-*.md")))
        self.assertEqual(state.read()["agents"]["opencode-test"]["status"], "ended")

    def test_live_launcher_stays_alive_past_staleness(self):
        with state.locked() as info:
            info["agents"]["opencode-test"] = {"status": "active", "session": "s", "last_seen": 0,
                                               "launcher_pid": os.getpid()}
            self.assertTrue(state.alive(info, "opencode-test"))
            info["agents"]["opencode-test"]["launcher_pid"] = self.dead_pid()
            self.assertFalse(state.alive(info, "opencode-test"))

    def test_active_lead_is_taken_with_a_warning(self):
        self.assertEqual(self.cli("claude", "lead", OP="take").returncode, 0)
        result, messages, calls = self.launch(lambda *args: 0)
        self.assertEqual((result, calls), (0, 1), messages)
        self.assertIn("Taken from claude while active.", "".join(
            p.read_text() for p in (Path(BOARD_PATH) / "workflows" / "eval").glob("opencode-test-*.md")))

    def test_preflight_failure_leaves_board_alone(self):
        result, messages, calls = self.launch(None, check=ValueError("model missing"))
        self.assertEqual((result, calls), (1, 0))
        self.assertIn("model missing", messages)
        self.assertEqual(state.read()["lead"], "claude")

    def test_timeout_releases_the_role(self):
        def time_out(*args):
            raise subprocess.TimeoutExpired("opencode", 1)

        result, messages, calls = self.launch(time_out)
        self.assertEqual((result, calls), (1, 1))
        self.assertIn("HANDOFF", messages)
        self.assertIsNone(state.read()["lead"])

    def test_unsuccessful_headless_events_override_cli_exit_zero(self):
        text = {"type": "text", "part": {"text": "some output"}}
        stop = {"type": "step_finish", "part": {"reason": "stop"}}
        for detail, events in {
            "tool error": [{"type": "tool_use", "part": {"state": {"metadata": {"exit": 2}}}}, text, stop],
            "finish the turn": [text, {"type": "step_finish", "part": {"reason": "length"}}],
        }.items():
            with self.subTest(detail=detail):
                result = subprocess.CompletedProcess([], 0, "\n".join(map(json.dumps, events)))
                args = SimpleNamespace(prompt="check status", timeout=5)
                with (patch.object(opencode_lead.subprocess, "run", return_value=result),
                      contextlib.redirect_stdout(io.StringIO()), self.assertRaisesRegex(ValueError, detail)):
                    opencode_lead.run_opencode("opencode", args, self.board.repo, {})


if __name__ == "__main__":
    unittest.main()
