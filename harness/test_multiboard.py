#!/usr/bin/env python3
"""Exercise two repos and a linked worktree through the CLI, client, and Git adapters."""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from test_fixture import workspace

FIXTURE, FIRST_BOARD = workspace()

import events
import install
import settings
import state


class MultiBoard(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(dir=FIXTURE.name)
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.a = self.root / "alpha"
        self.b = self.root / "beta"
        self.worktree = self.root / "beta-linked"
        self.logs = self.root / "logs"
        config = self.root / "config.json"
        config.write_text(json.dumps({"boards": {
            "a": {"repo": "alpha", "workspace": "."},
            "b": {"repo": "beta", "workspace": "."},
        }, "default_board": "a"}))
        for repo in (self.a, self.b):
            self.git(repo.parent, "init", "-q", str(repo))
            (repo / "shared.py").write_text("x = 1\n")
            self.git(repo, "add", "shared.py")
            self.git(repo, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                     "commit", "-qm", "seed")
        self.git(self.b, "worktree", "add", "-qb", "linked", str(self.worktree))
        env = patch.dict(os.environ, COLLAB_CONFIG=str(config), COLLAB_DIR=str(self.logs))
        env.start()
        self.addCleanup(self.restore, env)
        settings.reload_registry()
        for name in ("a", "b"):
            board = settings.BOARDS[name]
            board.collab.mkdir(parents=True)
            board.rules.write_text("Version: 1\n")
        self.ok(self.cli(self.a, "claude", "lead", OP="take"))
        self.ok(self.cli(self.b, "codex", "lead", OP="take"))

    def restore(self, env):
        env.stop()
        settings.reload_registry()

    def git(self, cwd, *args):
        return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True)

    def script(self, cwd, name, data="", **env):
        return subprocess.run(
            [sys.executable, str(settings.HARNESS / name)], cwd=cwd,
            env={**os.environ, **env}, input=data, capture_output=True, text=True, timeout=10)

    def cli(self, cwd, agent, action, data="", **env):
        return self.script(cwd, "collab.py", data, AGENT=agent, ACTION=action, **env)

    def ok(self, result):
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout

    @unittest.skipUnless(settings.CASE_FOLD, "needs a case-insensitive file system")
    def test_wrong_case_path_still_routes_to_its_board(self):
        wrong = Path(str(self.b).replace("/beta", "/BETA")) / "shared.py"
        self.assertEqual(settings.checkout_for(wrong)[1].name, "b")
        self.assertEqual(settings.resolve_board(paths=[str(wrong)]).name, "b")

    def test_quota_handoff_covers_every_board_the_session_is_on(self):
        import time
        import usage
        for name in ("a", "b"):
            with settings.board_scope(name), state.locked() as info:
                info["agents"].setdefault("claude", {}).update(status="active", session="sx", workflow="default")
                info.setdefault("sessions", {})["claude:sx"] = "claude"
        values = {"five_hour": {"used_percentage": 95, "resets_at": int(time.time()) + 3600}}
        self.assertTrue(usage.handoff_everywhere("claude", "sx", values))
        for name in ("a", "b"):
            with settings.board_scope(name):
                self.assertEqual(state.read()["agents"]["claude"]["status"], "ended", name)

    def test_stamp_names_the_checkout_it_stamps(self):
        where = lambda cwd: self.ok(self.script(cwd, "stamp.py", ACTION="where", BOARD="")).strip()
        self.assertEqual(where(self.worktree), str(self.worktree))
        self.assertEqual(where(self.b), str(self.b))

    def test_registered_worktrees_share_claims_and_git_hooks(self):
        path = str(self.worktree / "shared.py")
        self.ok(self.cli(self.worktree, "codex", "claim", PATHS=path))
        with settings.board_scope("b"):
            info = state.read()
            self.assertEqual(info["lead"], "codex")
            self.assertEqual(state.claim_owner(info, self.b / "shared.py"), "codex")
            self.assertEqual(state.claim_owner(info, path), "codex")
        self.assertEqual(settings.resolve_board(cwd=self.worktree).name, "b")
        changes = install.plan(False, self.root / "fake-home")
        for repo in (self.a, self.b):
            self.assertIn(repo / ".git" / "hooks" / "pre-commit", {path for path, _, _ in changes})
        self.ok(self.cli(self.b, "codex", "start", CODEX_THREAD_ID="b-session"))
        with settings.board_scope("b"):
            with state.locked() as info:
                state.resolve_session_agent(info, "codex", "b-helper", preferred="codex-2")
        hook_env = {"HOOK": "pre-commit", "CODEX_THREAD_ID": "b-session"}
        (self.worktree / "shared.py").write_text("x = 2\n")
        self.git(self.worktree, "add", "shared.py")
        rejected = self.script(self.worktree, "githook.py", **hook_env)
        self.assertIn("no validation stamp for this checkout", rejected.stderr)
        self.ok(self.script(self.worktree, "stamp.py", ACTION="begin"))
        self.ok(self.script(self.worktree, "stamp.py", ACTION="finish"))
        self.ok(self.script(self.worktree, "githook.py", **hook_env))
        denied = self.script(self.worktree, "githook.py", HOOK="pre-commit",
                             CODEX_THREAD_ID="b-helper", COLLAB_AGENT="codex")
        self.assertIn("claimed by codex", denied.stderr)
        install.apply(changes, "fixture", self.root / "backup")
        committed = subprocess.run(
            ["git", "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "commit", "-qm", "validated"],
            cwd=self.worktree, env={**os.environ, "CODEX_THREAD_ID": "b-session"}, capture_output=True, text=True)
        self.ok(committed)

    def test_cross_board_claim_release_log_and_slot(self):
        src = self.worktree / "shared.py"
        self.ok(self.cli(self.b, "codex", "claim", PATHS=str(src)))
        for action in ("claim", "release"):
            reply = self.cli(self.a, "claude", action, PATHS=str(src))
            self.assertIn("belongs to board b", reply.stderr)
        self.ok(self.cli(self.a, "claude", "ack"))
        for path in (self.logs / "b" / "RULES.md", self.logs / ".host" / "slot.json",
                     self.logs / "b" / "workflows" / "default" / "claude-2026-12-02.md"):
            self.assertNotEqual(self.cli(self.a, "claude", "claim", PATHS=str(path)).returncode, 0)
            result = events.decide(events.Event("claude", "PreToolUse", str(self.a), paths=[str(path)]))
            self.assertIn("outside the active board", result.advice)
        foreign = f"BOARD=b AGENT=claude ACTION=post python3 {settings.CLI}"
        result = events.decide(events.Event("claude", "PreToolUse", str(self.a), shell=foreign))
        self.assertIn("active board (a)", result.advice)
        self.ok(self.cli(self.a, "claude", "slot", OP="claim"))
        taken = self.cli(self.b, "codex", "slot", OP="claim")
        self.ok(taken)
        self.assertIn("warning: the build slot was held by claude on a", taken.stderr)
        self.assertEqual(state.host_slot_read(), {"board": "b", "holder": "codex"})
        codex_log = next((self.logs / "b" / "workflows" / "default").glob("codex-*.md")).read_text()
        self.assertIn("Taken from claude (a) while active.", codex_log)
        self.ok(self.cli(self.a, "claude", "post", KIND="HANDOFF", END="1"))
        self.assertEqual(state.host_slot_read(), {"board": "b", "holder": "codex"})
        self.ok(self.cli(self.b, "codex", "post", KIND="HANDOFF", END="1"))
        self.assertIsNone(state.host_slot_read()["holder"])

    def test_hooks_never_bind_and_late_end_reaches_the_bound_sibling(self):
        with settings.board_scope("a"), state.locked() as info:
            info.clear()
            info.update(state.empty())
        for session in ("alpha", "beta"):
            payload = {"cwd": str(self.a), "session_id": session, "hook_event_name": "SessionStart"}
            self.assertEqual(self.ok(self.script(self.a, "hook.py", json.dumps(payload), AGENT="claude")), "")
        first, second = "claude", "claude-2"
        with settings.board_scope("a"), state.locked() as info:
            self.assertEqual(info.get("sessions", {}), {})
            # Participants opt in; bind them as the CLI's start would.
            for agent, session in ((first, "alpha"), (second, "beta")):
                state.resolve_session_agent(info, "claude", session, preferred=agent)
                state.heartbeat(info, agent, session=session)
            info["lead"] = first
            info["acks"][second] = 1
        self.ok(self.cli(self.a, first, "slot", OP="claim"))
        mismatched = self.cli(self.a, first, "post", KIND="STATUS", SUBJECT="Declared ID",
                              data="fixture", CLAUDECODE="1", COLLAB_SESSION="beta", COLLAB_AGENT=first)
        self.ok(mismatched)
        self.assertIn(f"warning: this native session is bound participant {second}", mismatched.stderr)
        first_log = next((self.logs / "a" / "workflows" / "default").glob(f"{first}-*.md")).read_text()
        self.assertIn("identity note (ACTION=post)", first_log)
        allowed = self.cli(self.a, second, "post", KIND="STATUS", SUBJECT="Exact ID",
                           data="fixture", CLAUDECODE="1", COLLAB_SESSION="beta")
        self.ok(allowed)
        payload = {"cwd": str(self.b), "session_id": "beta", "hook_event_name": "SessionEnd"}
        self.ok(self.script(self.b, "hook.py", json.dumps(payload), AGENT="claude"))
        with settings.board_scope("a"):
            info = state.read()
            self.assertEqual(info["agents"][second]["status"], "ended")
            self.assertEqual(info["agents"][first]["status"], "active")
            self.assertEqual(info["lead"], first)
        self.assertEqual(state.host_slot_read(), {"board": "a", "holder": first})
        with settings.board_scope("b"):
            self.assertEqual(state.read()["lead"], "codex")


if __name__ == "__main__":
    unittest.main()
