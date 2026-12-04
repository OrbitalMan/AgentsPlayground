#!/usr/bin/env python3
"""Tests for the collab harness: every rule and the bypass forms, against a temporary collab folder.
Rules arrive as guidance: pre() returns the advice a call gets, None when it gets none.

  python3 AgentsPlayground/harness/test_collab.py
"""
import io
import json
import os
import shlex
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from test_fixture import workspace  # noqa: E402

FIXTURE, TMP = workspace()

import events  # noqa: E402
import hook  # noqa: E402
import install  # noqa: E402
import policy  # noqa: E402
import settings  # noqa: E402
import shell  # noqa: E402
import state as st  # noqa: E402
import usage  # noqa: E402

REPO = str(settings.REPO)
HERE = os.path.dirname(os.path.abspath(__file__))


def reset(lead="claude", version=4, acks=None, alive=("claude", "codex")):
    for name in os.listdir(TMP):
        path = os.path.join(TMP, name)
        if os.path.isfile(path):
            os.remove(path)
    if os.path.isdir(os.path.join(TMP, ".state")):
        for name in os.listdir(os.path.join(TMP, ".state")):
            os.remove(os.path.join(TMP, ".state", name))
    for wf_dir in settings.WORKFLOWS_DIR.glob("*") if settings.WORKFLOWS_DIR.is_dir() else []:
        if wf_dir.is_dir():
            for child in wf_dir.rglob("*"):
                if child.is_file():
                    child.unlink()
    for path in (settings.HOST_DIR / "slot.json", settings.HOST_DIR / "slot.bak"):
        path.unlink(missing_ok=True)
    with open(os.path.join(TMP, "RULES.md"), "w") as rules:
        rules.write(f"# Rules\n\nVersion: {version} (test)\n")
    with st.locked() as state:
        state.clear()
        state.update(st.empty())
        state["lead"] = lead
        state["acks"] = dict(acks or {a: version for a in settings.AGENTS})
        for agent in alive:
            state["agents"][agent] = {
                "status": "active",
                "last_seen": int(time.time()),
                "platform": settings.platform_of(agent),
                "workflow": settings.DEFAULT_WORKFLOW,
            }


def set_host_slot(holder, board=None):
    with st.host_slot_locked() as slot:
        slot["board"] = (board or settings.BOARD) if holder else None
        slot["holder"] = holder


def pre(agent="claude", command=None, paths=(), cwd=REPO):
    event = events.Event(agent=agent, kind="PreToolUse", cwd=cwd, shell=command or "", paths=list(paths))
    return events.decide(event).advice


class CliLiveness(unittest.TestCase):
    def setUp(self):
        reset(lead=None, alive=())
        with st.locked() as state:
            st.end_session(state, "antigravity", "done", automatic=False)

    def cli(self, agent, action, input="", **options):
        env = {**os.environ, "AGENT": agent, "ACTION": action, "CODEX_THREAD_ID": "", **options}
        return subprocess.run([sys.executable, str(settings.CLI)], env=env, input=input,
                              text=True, capture_output=True)

    def test_lead_to_handoff_logs_the_transfer(self):
        self.assertEqual(self.cli("antigravity", "lead", OP="take").returncode, 0)
        result = self.cli("antigravity", "post", KIND="HANDOFF", END="1", LEAD_TO="claude", SUBJECT="done")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(st.read()["lead"], "claude")
        log = st.log_path("antigravity").read_text()
        self.assertIn("Lead: transferred to claude.", log)
        self.assertNotIn("Lead: given up", log.split("session ended (done)")[-1])

    def test_start_reopens_session_without_changed_roles(self):
        result = self.cli("antigravity", "start")
        self.assertEqual(result.returncode, 0, result.stderr)
        state = st.read()
        self.assertTrue(st.alive(state, "antigravity"))
        self.assertIsNone(state["lead"])
        self.assertIsNone(st.host_slot_read()["holder"])

    def test_lead_take_from_an_active_lead_warns_and_records(self):
        result = self.cli("antigravity", "lead", OP="take")
        self.assertEqual(result.returncode, 0, result.stderr)
        result = self.cli("antigravity", "slot", OP="claim")
        self.assertEqual(result.returncode, 0, result.stderr)
        result = self.cli("codex", "lead", OP="take")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("warning: antigravity leads and is active", result.stderr)
        self.assertIn("Taken from antigravity while active.", st.log_path("codex").read_text())
        state = st.read()
        self.assertTrue(st.alive(state, "antigravity"))
        self.assertEqual(state["lead"], "codex")
        self.assertEqual(st.host_slot_read()["holder"], "antigravity")

    def test_start_clears_a_usage_pause(self):
        for action in ("start", "lead"):
            with self.subTest(action=action):
                with st.locked() as state:
                    state["agents"]["antigravity"]["usage_handoff"] = {"resets_at": time.time() + 3600}
                result = self.cli("antigravity", action, OP="take")
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn("warning: this platform signed off at its usage limit", result.stderr)
                self.assertIn("Usage pause cleared (antigravity).", st.log_path("antigravity").read_text())
                info = st.read()["agents"]["antigravity"]
                self.assertEqual(info["status"], "active")
                self.assertNotIn("usage_handoff", info)
        self.assertEqual(st.read()["lead"], "antigravity")

    def test_lead_take_with_conflicting_session_binds_nothing(self):
        with st.locked() as state:
            st.heartbeat(state, "codex", "original")
        result = self.cli("codex", "lead", OP="take", CODEX_THREAD_ID="other")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("warning: another session is active for codex", result.stderr)
        self.assertIn("Session not bound: another session is active for codex.", st.log_path("codex").read_text())
        state = st.read()
        self.assertEqual(state["agents"]["codex"]["session"], "original")
        self.assertNotIn("codex:other", state["sessions"])
        self.assertEqual(state["lead"], "codex")

    def test_identity_mismatch_acts_as_declared_agent_and_records(self):
        with st.locked() as state:
            st.heartbeat(state, "claude", "s-claude")
        result = self.cli("codex", "post", KIND="STATUS", SUBJECT="note", CLAUDECODE="1",
                          COLLAB_SESSION="", CLAUDE_CODE_SESSION_ID="s-claude", input="body")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("warning: this native session is claude", result.stderr)
        log = st.log_path("codex").read_text()
        self.assertIn("Codex (helper): STATUS note", log)
        self.assertIn("identity note (ACTION=post)", log)
        self.assertEqual(st.read()["sessions"].get("claude:s-claude"), "claude")

    def test_claude_identity_falls_back_to_the_session_id(self):
        with mock.patch.dict(os.environ, {"CLAUDECODE": "1", "CLAUDE_CODE_SESSION_ID": "x"}):
            os.environ.pop("COLLAB_SESSION", None)
            self.assertEqual(settings.shell_identity(), ("claude", "x"))
            os.environ["COLLAB_SESSION"] = "declared"
            self.assertEqual(settings.shell_identity(), ("claude", "declared"))
        self.assertNotIn("COLLAB_SESSION", os.environ)

    def test_claude_start_binds_its_session_id(self):
        result = self.cli("claude-ui", "start", CLAUDECODE="1", CLAUDE_CODE_SESSION_ID="native-1")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stderr, "")
        self.assertEqual(st.read()["sessions"]["claude:native-1"], "claude-ui")

    def test_status_and_watch_run_without_agent(self):
        for action in ("status", "watch-snapshot", "watch-report", "watch-dir"):
            result = self.cli("", action)
            self.assertEqual(result.returncode, 0, (action, result.stderr))
        self.assertEqual(self.cli("", "post", KIND="STATUS", SUBJECT="x").returncode, 2)
        self.assertEqual(self.cli("bogus!", "status").returncode, 2)

    def test_helper_conflicts_warn_and_record(self):
        target = os.path.join(REPO, "crates", "held.rs")
        with st.locked() as state:
            state["lead"] = "claude"
            st.heartbeat(state, "claude")
            state["claims"][st.norm(target)] = "claude"
        set_host_slot("claude")
        claim =self.cli("codex", "claim", PATHS=target)
        self.assertEqual(claim.returncode, 0, claim.stderr)
        self.assertIn("warning: only the lead (claude) assigns files", claim.stderr)
        self.assertIn("held.rs was held by claude, who is active", claim.stderr)
        self.assertEqual(st.read()["claims"][st.norm(target)], "codex")
        self.assertIn("taken from claude.", st.log_path("codex").read_text())
        release = self.cli("codex", "release", ALL="1", FROM="claude")
        self.assertEqual(release.returncode, 0, release.stderr)
        slot = self.cli("codex", "slot", OP="claim")
        self.assertEqual(slot.returncode, 0, slot.stderr)
        self.assertIn("warning: only the lead (claude) takes or hands out the build slot", slot.stderr)
        self.assertEqual(st.host_slot_read()["holder"], "codex")
        self.assertIn("Taken by a helper; lead: claude.", st.log_path("codex").read_text())
        with st.log_path("codex").open("a") as handle:
            handle.write("tampered\n")
        accept = self.cli("codex", "verify", ACCEPT="1")
        self.assertEqual(accept.returncode, 0, accept.stderr)
        self.assertIn("warning: only the lead (claude) accepts a changed log", accept.stderr)
        self.assertIn("Accepted by a helper; lead: claude.", st.log_path("codex").read_text())
        give = self.cli("codex", "lead", OP="give", TO="codex")
        self.assertEqual(give.returncode, 0, give.stderr)
        self.assertIn("Handed over by a helper; lead was claude.", st.log_path("codex").read_text())
        self.assertEqual(st.read()["lead"], "codex")

    def test_claim_inside_a_folder_claim_carves_it_out(self):
        folder, inner, sibling = (os.path.join(REPO, "crates", *p) for p in ((), ("a.rs",), ("b.rs",)))
        with st.locked() as state:
            st.heartbeat(state, "claude")
            state["claims"][st.norm(folder)] = "claude"
        result = self.cli("codex", "claim", PATHS=inner)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("crates was held by claude, who is active", result.stderr)
        state = st.read()
        self.assertEqual(st.claim_owner(state, inner), "codex")
        self.assertEqual(st.claim_owner(state, sibling), "claude")
        self.assertRegex(st.log_path("codex").read_text(), r"a\.rs carved out of claude's claim on \S*crates\.")

    def test_identity_note_after_signoff_keeps_the_signoff(self):
        with st.locked() as state:
            st.heartbeat(state, "claude", "s-claude")
            st.heartbeat(state, "claude-2", "s-other")
        result = self.cli("claude", "post", KIND="HANDOFF", END="1", SUBJECT="done",
                          CLAUDECODE="1", CLAUDE_CODE_SESSION_ID="s-other")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("bound participant claude-2", result.stderr)
        self.assertIn("identity note (ACTION=post)", st.log_path("claude").read_text().splitlines()[-3])
        with st.locked() as state:
            state["agents"]["claude"].update(status="active", last_seen=0)
            self.assertTrue(st.departed_after_signoff(state, "claude"))
            self.assertNotIn("claude", st.awaiting_handoff(state, "claude-2"))
        self.assertIn("claude [default]: ended (logged handoff)", self.cli("", "status").stdout)

    def test_post_lint_warns_and_keeps_the_entry(self):
        findings = self.cli("codex", "post", KIND="FINDINGS", SUBJECT="review", input="no location here")
        self.assertEqual(findings.returncode, 0, findings.stderr)
        self.assertIn("warning: FINDINGS need a file:line", findings.stderr)
        question = self.cli("codex", "post", KIND="QUESTION", SUBJECT="which one?", input="pick one")
        self.assertEqual(question.returncode, 0, question.stderr)
        self.assertIn("warning: a QUESTION names who should answer", question.stderr)
        log = st.log_path("codex").read_text()
        self.assertIn("no location here", log)
        self.assertIn("pick one", log)
        self.assertEqual(self.cli("codex", "post", KIND="STATUS", SUBJECT="x", input="").returncode, 1)
        self.assertEqual(self.cli("codex", "post", KIND="DONE", SUBJECT="", input="body").returncode, 1)


class Usage(unittest.TestCase):
    def setUp(self):
        reset()
        self.reset_at = int(time.time()) + 3600
        self.values = {"five_hour": {"used_percentage": 95, "resets_at": self.reset_at}}
        with st.locked() as state:
            state["agents"]["claude"]["session"] = "claude-session"
            state["agents"]["codex"]["session"] = "codex-session"
            state["claims"]["plan.json"] = "claude"
        set_host_slot("claude")

    def test_claude_status_line_handoff_and_reset(self):
        data = {"session_id": "claude-session", "cwd": REPO, "rate_limits": self.values}
        for _ in range(2):
            result = subprocess.run([sys.executable, str(settings.HARNESS / "usage.py")],
                                    input=json.dumps(data), text=True, capture_output=True, check=True)
            self.assertIn("5h 95%", result.stdout)
        state = st.read()
        self.assertEqual(state["lead"], "codex")
        self.assertIsNone(st.host_slot_read()["holder"])
        self.assertEqual(state["claims"]["plan.json"], "codex")
        self.assertEqual(state["agents"]["claude"]["status"], "ended")
        self.assertEqual(st.log_path("claude").read_text().count(": HANDOFF "), 1)
        event = events.Event("claude", "UserPromptSubmit", REPO, "claude-session")
        self.assertIn(usage.NOTICE, events.decide(event).context)
        self.assertEqual(st.read()["agents"]["claude"]["status"], "ended")
        with mock.patch.object(st, "now", return_value=self.reset_at + 1):
            events.decide(event)
        self.assertEqual(st.read()["agents"]["claude"]["status"], "active")
        self.assertEqual(st.read()["lead"], "codex")

    def test_codex_uses_latest_complete_quota_snapshot(self):
        def line(percentage):
            return json.dumps({"type": "event_msg", "payload": {
                "type": "token_count", "rate_limits": {"limit_id": "codex", "primary": {
                    "used_percent": percentage, "resets_at": self.reset_at}}}}) + "\n"
        transcript = Path(TMP) / "transcript.jsonl"
        transcript.write_text(line(99) + line(94) + '{"type":"token_count","rate_limits":')
        payload = {"cwd": REPO, "session_id": "codex-session",
                   "hook_event_name": "PostToolUse", "transcript_path": str(transcript)}
        event = hook.normalize("codex", payload)
        self.assertIsNone(events.decide(event).context)
        self.assertEqual(st.read()["agents"]["codex"]["status"], "active")
        transcript.write_text(line(95))
        self.assertIn(usage.NOTICE, events.decide(event).context)
        self.assertEqual(st.read()["agents"]["codex"]["status"], "ended")
        self.assertEqual(st.host_slot_read()["holder"], "claude")

    def test_no_peer_keeps_claims_and_frees_lead(self):
        with st.locked() as state:
            state["agents"]["codex"]["status"] = "ended"
        self.assertFalse(usage.handoff("claude", "different-session", self.values))
        self.assertTrue(usage.handoff("claude", "claude-session", self.values))
        state = st.read()
        self.assertIsNone(state["lead"])
        self.assertIsNone(st.host_slot_read()["holder"])
        self.assertEqual(state["claims"]["plan.json"], "claude")

    def test_installer_leaves_existing_claude_status_line(self):
        data = {"statusLine": {"type": "command", "command": "my-status"}}
        install.usage_statusline(data, False)
        install.usage_statusline(data, True)
        self.assertEqual(data["statusLine"]["command"], "my-status")

    def test_cli_status_does_not_undo_signoff(self):
        with st.locked() as state:
            st.end_session(state, "claude", "done", automatic=False)
        result = subprocess.run([sys.executable, str(settings.HARNESS / "collab.py")],
                                env={**os.environ, "AGENT": "claude", "ACTION": "status"},
                                text=True, capture_output=True, check=True)
        self.assertIn("claude [default]: ended", result.stdout)
        self.assertEqual(st.read()["agents"]["claude"]["status"], "ended")

    def test_departed_peer_handoff_survives_old_cli_heartbeat(self):
        with st.locked() as state:
            st.end_session(state, "claude", "done", automatic=False)
            st.append(state, "claude", "STATUS", "handoff notes", "All work handed off.")
            info = state["agents"]["claude"]
            info.update(status="active", last_seen=0)
            self.assertNotIn("claude", st.awaiting_handoff(state, "codex"))
            st.append(state, "claude", "STATUS", "back (automatic)", "A new session started.")
            self.assertIn("claude", st.awaiting_handoff(state, "codex"))

    def test_same_turn_hooks_do_not_undo_signoff(self):
        with st.locked() as state:
            state["agents"]["codex"].update(status="active", session="s-codex")
            state.setdefault("sessions", {})["codex:s-codex"] = "codex"
            st.end_session(state, "codex", "done", automatic=False)
        for kind in ("PreToolUse", "PostToolUse", "Stop"):
            events.decide(events.Event("codex", kind, REPO, "s-codex", shell="true"))
            state = st.read()
            self.assertEqual(state["agents"]["codex"]["status"], "ended", kind)
            self.assertNotIn("codex", st.awaiting_handoff(state, "claude"), kind)
        events.decide(events.Event("codex", "UserPromptSubmit", REPO, "s-codex"))
        self.assertEqual(st.read()["agents"]["codex"]["status"], "active")

    def test_out_of_scope_session_keeps_its_own_identity(self):
        with st.locked() as state:
            state["lead"] = "claude"
            state["agents"]["claude"].update(status="active", session="s1")
            state["agents"]["claude-2"] = {"status": "active", "session": "s2", "workflow": "default"}
            state.setdefault("sessions", {}).update({"claude:s1": "claude", "claude:s2": "claude-2"})
            state["acks"]["claude-2"] = state["acks"].get("claude", 0)
        outside = tempfile.mkdtemp()
        command = f"git -C {shlex.quote(REPO)} checkout -b x"
        decision = events.decide(events.Event("claude", "PreToolUse", outside, "s2", shell=command))
        self.assertIn("lead", decision.advice or "")
        for session in ("s1", "never-bound"):
            decision = events.decide(events.Event("claude", "PreToolUse", outside, session, shell=command))
            self.assertIsNone(decision.advice, session)

    def test_busy_host_lock_writes_no_handoff(self):
        import fcntl
        set_host_slot("claude")
        with st.locked() as state:
            st.append(state, "claude", "STATUS", "a", "one")
        before = st.log_path("claude").read_text()
        with open(settings.HOST_DIR / "lock", "a") as lock, mock.patch.object(settings, "LOCK_TIMEOUT", 0.2):
            fcntl.flock(lock, fcntl.LOCK_EX)
            with self.assertRaises(TimeoutError):
                with st.locked() as state:
                    st.end_session(state, "claude", "done", automatic=False)
        self.assertEqual(st.log_path("claude").read_text(), before)
        with st.locked() as state:
            st.end_session(state, "claude", "done", automatic=False)
        self.assertIsNone(st.host_slot_read()["holder"])

    def test_quiet_live_session_is_not_ended_by_another(self):
        with st.locked() as state:
            state["agents"]["codex"].update(status="active", session="s1", pid=os.getpid(), last_seen=0)
            state.setdefault("sessions", {})["codex:s1"] = "codex"
            with self.assertRaises(st.Refused):
                st.resolve_session_agent(state, "codex", "s2", preferred="codex")
            self.assertEqual(state["agents"]["codex"]["status"], "active")

    def test_reused_launcher_pid_is_not_a_launcher(self):
        other = subprocess.Popen(["sleep", "30"])
        self.addCleanup(other.kill)
        with st.locked() as state:
            state["agents"]["codex"].update(status="active", launcher_pid=other.pid, last_seen=0)
            self.assertFalse(st.alive(state, "codex"))

    def test_out_of_scope_prompt_cancels_signoff(self):
        with st.locked() as state:
            state["agents"]["codex"].update(status="active", session="s-codex")
            state.setdefault("sessions", {})["codex:s-codex"] = "codex"
            st.end_session(state, "codex", "done", automatic=False)
        events.decide(events.Event("codex", "UserPromptSubmit", tempfile.mkdtemp(), "s-codex"))
        self.assertEqual(st.read()["agents"]["codex"]["status"], "active")

    def test_signoff_on_a_changed_log_records_it(self):
        set_host_slot("claude")
        with st.locked() as state:
            st.append(state, "claude", "STATUS", "a", "one")
        with open(st.log_path("claude"), "a") as handle:
            handle.write("forged\n")
        st.WARNINGS.clear()
        with st.locked() as state:
            st.end_session(state, "claude", "done", automatic=False)
        self.assertIsNone(st.host_slot_read()["holder"])
        self.assertTrue(any("changed outside the CLI" in w for w in st.WARNINGS))
        log = st.log_path("claude").read_text()
        self.assertIn("forged", log)
        self.assertRegex(log, r"session ended \(done\)[\s\S]*changed outside the CLI \(recorded sha256 [0-9a-f]{12}, found [0-9a-f]{12}\); appended anyway")

    def test_old_handoff_in_another_workflow_is_not_a_signoff(self):
        with st.locked() as state:
            st.heartbeat(state, "codex", workflow="zeta")
            st.end_session(state, "codex", "done", automatic=False)
            st.heartbeat(state, "codex", workflow="alpha")
            st.append(state, "codex", "STATUS", "working", "Still on it.")
            state["agents"]["codex"].update(last_seen=0, pid=None)
            self.assertFalse(st.departed_after_signoff(state, "codex"))
            st.end_session(state, "codex", "done", automatic=False)
            state["agents"]["codex"].update(status="active", last_seen=0, pid=None)
            self.assertTrue(st.departed_after_signoff(state, "codex"))


class Shell(unittest.TestCase):
    def test_chains_wrappers_and_nested_scripts(self):
        segs = shell.parse("cd /tmp && FOO=1 nohup env A=b timeout 5 git push; bash -lc 'git status'", REPO)
        self.assertEqual([s.argv[:2] for s in segs], [["cd", "/tmp"], ["git", "push"], ["bash", "-lc"], ["git", "status"]])
        self.assertEqual(segs[1].cwd, "/tmp")

    def test_heredoc_body_is_data_unless_fed_to_a_shell(self):
        segs = shell.parse("python3 x.py <<'EOF'\ngit push\nEOF\necho done", REPO)
        self.assertEqual([s.prog for s in segs], ["python3", "echo"])
        segs = shell.parse("bash <<EOF\ngit push\nEOF", REPO)
        self.assertIn(["git", "push"], [s.argv for s in segs])

    def test_quoted_newlines_stay_one_command(self):
        segs = shell.parse('git commit -m "a\n\nb"', REPO)
        self.assertEqual(len(segs), 1)

    def test_substitutions_and_redirects(self):
        segs = shell.parse("echo $(git push) > out.txt 2>&1", REPO)
        self.assertIn(["git", "push"], [s.argv for s in segs])
        self.assertEqual(segs[-1].writes, [os.path.join(REPO, "out.txt")])


class Git(unittest.TestCase):
    def setUp(self):
        reset()

    def test_advised_alias_call_records_its_commit_head(self):
        if not policy.run(["git", "rev-parse", "HEAD"], cwd=REPO):
            subprocess.run(["git", "-C", REPO, "-c", "user.name=t", "-c", "user.email=t@t", "-c",
                            "core.hooksPath=/dev/null", "commit", "-q", "--allow-empty", "-m", "base"], check=True)
        subprocess.run(["git", "-C", REPO, "config", "alias.ci", "!git commit"], check=True)
        self.addCleanup(subprocess.run, ["git", "-C", REPO, "config", "--unset", "alias.ci"])
        with st.locked() as state:
            self.assertTrue(policy.judge_shell(state, "claude-2", "git ci -m x && git checkout -b q", REPO, []))
            self.assertTrue(state["heads"].get("claude-2"))

    def test_advised_call_records_its_commit_head(self):
        if not policy.run(["git", "rev-parse", "HEAD"], cwd=REPO):
            subprocess.run(["git", "-C", REPO, "-c", "user.name=t", "-c", "user.email=t@t", "-c",
                            "core.hooksPath=/dev/null", "commit", "-q", "--allow-empty", "-m", "base"], check=True)
        with st.locked() as state:
            # The push is advised against, but the call runs, so its commit still needs announcing.
            self.assertTrue(policy.judge_shell(state, "claude", "git commit -m a && git push", REPO, []))
            self.assertTrue(state["heads"].get("claude"))

    def test_push_forms_are_refused(self):
        for command in ["git push", "git -C . push origin main", "/usr/bin/git push", "git -c x=y push",
                        "cd .. && git -C hl2-rs push", "bash -c 'git push'", "eval git push",
                        "echo $(git push)", "gh pr create --fill", "git subtree push --prefix x o m"]:
            self.assertIn("never push", pre(command=command) or "", command)

    def test_hook_bypasses(self):
        for command in ["git commit --no-verify -m x", "git commit -nm x", "git commit -anm x",
                        "git -c core.hooksPath=/dev/null commit -m x", "git config core.hooksPath /tmp",
                        "git --config-env=core.hooksPath=X commit -m x", "git config alias.ci 'commit -n'"]:
            self.assertIsNotNone(pre(command=command), command)
        self.assertIsNone(pre(command="git commit -m 'run -n later'"))
        self.assertIsNone(pre(command="git config --get core.hooksPath"))

    def test_staging_everything_is_refused(self):
        for command in ["git add -A", "git add .", "git add -u", "git add --all", "git commit -a -m x",
                        "git commit -am x", "git add ':/'", "git add 'crates/*'"]:
            self.assertIsNotNone(pre(command=command), command)

    def test_shared_checkout_destroyers(self):
        for command in ["git stash", "git stash push", "git stash clear", "git reset --hard",
                        "git clean -fd"]:
            self.assertIsNotNone(pre(command=command), command)
        self.assertIsNone(pre(command="git stash list"))
        self.assertIsNone(pre(command="git reset HEAD~1"))

    def test_helpers_do_not_merge_or_switch_the_shared_checkout(self):
        for command in ["git merge x", "git rebase main", "git pull", "git switch main", "git checkout -b x"]:
            self.assertIn("lead", pre("codex", command) or "", command)
        self.assertIsNone(pre("claude", "git merge --no-ff x"))

    def test_other_repositories_are_free(self):
        self.assertIsNone(pre(command="git push", cwd=tempfile.gettempdir()))


class Files(unittest.TestCase):
    def setUp(self):
        reset()

    def test_lead_auto_claims_and_others_are_refused(self):
        path = os.path.join(REPO, "crates", "x.rs")
        self.assertIsNone(pre("claude", paths=[path]))
        self.assertEqual(st.read()["claims"][st.norm(path)], "claude")
        self.assertIn("claimed by claude", pre("codex", paths=[path]))
        self.assertIn("claimed by claude", pre("codex", command=f"sed -i '' s/a/b/ {path}"))
        self.assertIn("claimed by claude", pre("codex", command=f"echo x >> {path}"))
        self.assertIn("claimed by claude", pre("codex", command=f"git add {path}"))

    def test_helper_needs_an_assignment(self):
        path = os.path.join(REPO, "docs", "new.md")
        self.assertIn("not assigned", pre("codex", paths=[path]))
        with st.locked() as state:
            state["claims"][st.norm(path)] = "codex"
        self.assertIsNone(pre("codex", paths=[path]))

    def test_folder_claims_cover_their_files(self):
        folder = os.path.join(REPO, "scripts")
        with st.locked() as state:
            state["claims"][st.norm(folder)] = "codex"
        self.assertIsNone(pre("codex", paths=[os.path.join(folder, "a.py")]))
        self.assertIn("claimed by codex", pre("claude", paths=[os.path.join(folder, "a.py")]))

    def test_collab_folder(self):
        self.assertIn("appended only by the CLI", pre("claude", paths=[os.path.join(TMP, "workflows", "default", "claude-2026-11-29.md")]))
        self.assertIn("appended only by the CLI", pre("codex", command=f"echo x >> {TMP}/workflows/default/codex-2026-11-29.md"))
        self.assertIn("only the lead", pre("codex", paths=[os.path.join(TMP, "RULES.md")]))
        self.assertIsNone(pre("claude", paths=[os.path.join(TMP, "RULES.md")]))
        self.assertIn("CLI", pre("claude", paths=[os.path.join(TMP, ".state", "state.json")]))
        self.assertIsNone(pre("codex", paths=[os.path.join(TMP, "workflows", "default", "artifacts", "codex", "evidence.log")]))
        self.assertIsNone(pre("codex", paths=[os.path.join(TMP, "codex-evidence.log")]))
        self.assertIsNotNone(pre("codex", paths=[os.path.join(TMP, "claude-evidence.log")]))
        self.assertIsNotNone(pre("claude", paths=[os.path.join(TMP, "claude-docs-evidence.log")]))

    def test_harness_and_game_files(self):
        self.assertIn("harness", pre("codex", paths=[os.path.join(HERE, "policy.py")]))
        self.assertIn("harness", pre("codex", paths=[os.path.expanduser("~/.claude/settings.json")],
                                     cwd=tempfile.gettempdir()))
        game = os.path.expanduser("~/Library/Application Support/Steam/steamapps/common/Half-Life 2/hl2/x.txt")
        self.assertIn("read-only", pre("claude", paths=[game]))
        self.assertIn("read-only", pre("claude", command=f"touch '{game}'"))


class Slot(unittest.TestCase):
    def setUp(self):
        reset()

    def test_lead_takes_a_free_slot_and_helpers_ask(self):
        self.assertIsNone(pre("claude", "cargo test -p hl2-ui"))
        self.assertEqual(st.host_slot_read()["holder"], "claude")
        self.assertIn("held by claude", pre("codex", "cargo build"))
        set_host_slot(None)
        self.assertIn("only the lead", pre("codex", "cd hl2-rs && cargo check"))

    def test_scripts_that_build_are_gated(self):
        set_host_slot("claude")
        for command in ["bash ../AgentsPlayground/misc_scripts/validate.sh", "./launch-bevy.sh",
                        "python3 scripts/checks/replays.py", "NO_BUILD=1 bash scripts/checks/validate.sh",
                        "sh -c 'cargo fmt'"]:
            self.assertIn("build slot", pre("codex", command) or "", command)
        self.assertIsNone(pre("codex", "cat launch-bevy.sh"))
        self.assertIsNone(pre("codex", "grep cargo scripts/build-bevy.sh"))

    def test_kill_the_game(self):
        self.assertIn("running game", pre("claude", "pkill hl2-bevy"))
        self.assertIn("running game", pre("claude", "killall -9 hl2-bevy"))


class Misc(unittest.TestCase):
    def setUp(self):
        reset()

    def test_inline_python(self):
        self.assertIn("inline Python", pre("claude", "python3 -c 'print(1)'"))
        self.assertIn("inline Python", pre("claude", "python3 - <<'EOF'\nprint(1)\nEOF"))
        self.assertIsNone(pre("claude", "python3 -m unittest -q"))

    def test_cli_identity(self):
        cli = settings.CLI
        self.assertIn("as yourself", pre("codex", f"AGENT=claude ACTION=status python3 {cli}"))
        self.assertIn("Stan", pre("codex", f"OWNER=1 AGENT=codex ACTION=lead OP=take python3 {cli}"))
        self.assertIsNone(pre("codex", f"AGENT=codex ACTION=status python3 {cli}"))
        self.assertIn("own watcher", pre("codex", f"AGENT=claude bash {settings.WATCHER}"))
        self.assertIsNone(pre("codex", f"AGENT=codex bash {settings.WATCHER}"))

    def test_unacknowledged_rules_allow_only_reading(self):
        reset(acks={"claude": 3, "codex": 4, "antigravity": 4})
        self.assertIn("acknowledged", pre("claude", "touch x"))
        self.assertIsNone(pre("claude", f"cat {TMP}/RULES.md"))
        self.assertIsNone(pre("claude", f"AGENT=claude ACTION=ack python3 {settings.CLI}"))

    def test_prompt_reminds_of_commit_ack_and_watcher(self):
        with st.locked() as state:
            state["pending_commits"]["claude"] = ["abc1234567"]
            state["acks"]["claude"] = 3
        self.assertEqual(events.decide(events.Event(agent="claude", kind="Stop", cwd=REPO)), events.Decision())
        for kind in ("UserPromptSubmit", "SessionStart"):
            context = events.decide(events.Event(agent="claude", kind=kind, cwd=REPO)).context
            self.assertIn("abc1234567", context, kind)
            self.assertIn("ACTION=ack", context, kind)
            self.assertIn("watcher", context, kind)
        fake = subprocess.Popen(["bash", "-c", "exec -a collab_watch.sh sleep 30"])
        try:
            (settings.STATE_DIR / "watch-claude.pid").write_text(str(fake.pid))
            time.sleep(0.2)
            watching = events.decide(events.Event(agent="claude", kind="UserPromptSubmit", cwd=REPO))
            self.assertNotIn("watcher", watching.context)
        finally:
            fake.kill()
            fake.wait()

    def test_session_end_posts_handoff_and_releases(self):
        set_host_slot("claude")
        events.decide(events.Event(agent="claude", kind="SessionEnd", cwd=REPO, reason="other"))
        snapshot = st.read()
        self.assertIsNone(st.host_slot_read()["holder"])
        self.assertIsNone(snapshot["lead"])
        self.assertEqual(snapshot["agents"]["claude"]["status"], "ended")
        self.assertEqual(st.last_entry_kind("claude")[0], "HANDOFF")
        # Coming back announces itself and does not take the lead back.
        pre("claude", "ls")
        self.assertEqual(st.read()["agents"]["claude"]["status"], "active")
        self.assertIsNone(st.read()["lead"])
        self.assertEqual(st.last_entry_kind("claude")[0], "STATUS")

    def test_cli_post_and_verify(self):
        env = {**os.environ, "AGENT": "codex", "ACTION": "post", "KIND": "STATUS", "SUBJECT": "hello"}
        run = subprocess.run([sys.executable, str(settings.CLI)], input="body", env=env, capture_output=True, text=True)
        self.assertEqual(run.returncode, 0, run.stderr)
        log = st.log_path("codex").read_text()
        self.assertRegex(log, r"^### \d\d:\d\d \S+ — Codex \(helper\): STATUS hello\n\nbody\n$")
        env["ACTION"] = "verify"
        self.assertIn("match", subprocess.run([sys.executable, str(settings.CLI)], env=env, capture_output=True,
                                              text=True).stdout)
        with open(st.log_path("codex"), "a") as handle:
            handle.write("forged\n")
        self.assertIn("TAMPERED", subprocess.run([sys.executable, str(settings.CLI)], env=env, capture_output=True,
                                                 text=True).stdout)
        env.update(ACTION="post", KIND="FINDINGS", SUBJECT="x")
        bad = subprocess.run([sys.executable, str(settings.CLI)], input="no location", env=env,
                             capture_output=True, text=True)
        self.assertIn("file:line", bad.stderr)
        env.update(KIND="STATUS", SUBJECT="mentions hl2-decompiled")
        self.assertIn("never name", subprocess.run([sys.executable, str(settings.CLI)], input="b", env=env,
                                                   capture_output=True, text=True).stderr)

    def test_lead_rules(self):
        env = {**os.environ, "AGENT": "codex", "ACTION": "lead", "OP": "take"}
        run = subprocess.run([sys.executable, str(settings.CLI)], env=env, input="", capture_output=True, text=True)
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertIn("warning: claude leads and is active", run.stderr)
        self.assertEqual(st.read()["lead"], "codex")
        self.assertIn("Taken from claude while active.", st.log_path("codex").read_text())
        with st.locked() as state:
            state["lead"] = "claude"
            state["agents"]["claude"]["status"] = "ended"
        run = subprocess.run([sys.executable, str(settings.CLI)], env=env, input="", capture_output=True, text=True)
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertNotIn("warning", run.stderr)
        self.assertEqual(st.read()["lead"], "codex")


class Adapters(unittest.TestCase):
    def setUp(self):
        reset()

    def run_hook(self, agent, payload):
        env = {**os.environ, "AGENT": agent}
        out = subprocess.run([sys.executable, os.path.join(HERE, "hook.py")], input=json.dumps(payload), env=env,
                             capture_output=True, text=True)
        self.assertEqual(out.returncode, 0, out.stderr)
        return json.loads(out.stdout) if out.stdout.strip() else None

    def test_claude_codex_antigravity_guidance_shapes(self):
        claude = self.run_hook("claude", {"hook_event_name": "PreToolUse", "cwd": REPO, "tool_name": "Bash",
                                          "tool_input": {"command": "git push"}})
        self.assertEqual(list(claude["hookSpecificOutput"]), ["hookEventName", "additionalContext"])
        self.assertTrue(claude["hookSpecificOutput"]["additionalContext"].startswith("Collab guidance: "))
        self.assertIn("never push", claude["hookSpecificOutput"]["additionalContext"])
        # Codex and Antigravity have no pre-call context channel: their advice is not delivered.
        patch = "*** Begin Patch\n*** Update File: crates/x.rs\n@@\n-a\n+b\n*** End Patch"
        codex = self.run_hook("codex", {"hook_event_name": "PreToolUse", "cwd": REPO, "tool_name": "apply_patch",
                                        "tool_input": {"command": patch}})
        self.assertIsNone(codex)
        agy = self.run_hook("antigravity", {"hookEventName": "PreToolUse", "cwd": REPO,
                                            "toolCall": {"name": "run_command", "args": {"CommandLine": "git push"}}})
        self.assertEqual(agy, {})
        with st.locked() as state:
            state["pending_commits"]["claude"] = ["abc1234567"]
        self.assertIsNone(self.run_hook("claude", {"hook_event_name": "Stop", "cwd": REPO}))
        self.assertEqual(self.run_hook("antigravity", {"hookEventName": "Stop", "cwd": REPO}), {})
        allowed = self.run_hook("antigravity", {"hookEventName": "PreToolUse", "cwd": REPO,
                                                "toolCall": {"name": "run_command", "args": {"CommandLine": "ls"}}})
        self.assertEqual(allowed, {})
        self.assertEqual(self.run_hook("codex", {"hook_event_name": "Stop", "cwd": "/tmp"}), {})

    def test_crash_lets_every_call_through(self):
        out = io.StringIO()
        with mock.patch.object(sys, "stdout", out):
            hook.fallback("claude", {"hook_event_name": "PreToolUse", "tool_input": {"command": "git push"}}, "boom")
            hook.fallback("claude", {"hook_event_name": "Stop"}, "boom")
        self.assertEqual(out.getvalue(), "")
        self.assertIn("boom", (settings.STATE_DIR / "errors.log").read_text())

    def test_session_end_survives_an_unavailable_lock(self):
        set_host_slot("codex")
        with st.locked() as state:
            state["agents"]["codex"]["session"] = "current"
        with mock.patch.object(st, "locked", side_effect=TimeoutError):
            events.decide(events.Event(agent="codex", kind="SessionEnd", cwd=REPO, session="current"))
        self.assertEqual(st.host_slot_read()["holder"], "codex")
        with st.locked() as state:
            self.assertIsNone(st.host_slot_read()["holder"])
            self.assertEqual(state["agents"]["codex"]["status"], "ended")
        self.assertEqual(st.last_entry_kind("codex")[0], "HANDOFF")
        self.assertFalse(list(settings.STATE_DIR.glob("session-end-*.pending")))

    def test_late_session_end_does_not_end_a_newer_session(self):
        with st.locked() as state:
            state["agents"]["codex"]["session"] = "new"
        set_host_slot("codex")
        events.decide(events.Event(agent="codex", kind="SessionEnd", cwd=REPO, session="old"))
        self.assertEqual(st.host_slot_read()["holder"], "codex")
        self.assertEqual(st.read()["agents"]["codex"]["status"], "active")

    def test_second_codex_session_cannot_release_desktop_lead(self):
        with st.locked() as state:
            state["lead"] = "codex"
            state["agents"]["codex"]["session"] = "desktop"
        set_host_slot("codex")
        events.decide(events.Event(agent="codex", kind="SessionStart", cwd=REPO, session="cli"))
        events.decide(events.Event(agent="codex", kind="SessionEnd", cwd=REPO, session="cli"))
        snapshot = st.read()
        self.assertEqual((snapshot["lead"], st.host_slot_read()["holder"]), ("codex", "codex"))
        self.assertEqual(snapshot["agents"]["codex"]["session"], "desktop")
        events.decide(events.Event(agent="codex", kind="SessionEnd", cwd=REPO, session="desktop"))
        snapshot = st.read()
        self.assertEqual((snapshot["lead"], st.host_slot_read()["holder"]), (None, None))

    def test_unregistered_session_end_does_not_release_lead(self):
        events.decide(events.Event(agent="claude", kind="SessionEnd", cwd=REPO, session="unregistered"))
        self.assertEqual(st.read()["lead"], "claude")

    def test_expired_heartbeat_does_not_replace_peer_handoff(self):
        with st.locked() as state:
            state["agents"]["codex"]["last_seen"] = int(time.time()) - settings.STALE_SECONDS - 1
        prompt = events.Event(agent="claude", kind="UserPromptSubmit", cwd=REPO)
        self.assertIn("Awaiting handoff from Codex", events.decide(prompt).context)
        events.decide(events.Event(agent="codex", kind="SessionEnd", cwd=REPO))
        self.assertNotIn("Awaiting handoff", events.decide(prompt).context or "")

    def test_codex_prompt_reminds_to_await_its_running_watcher(self):
        with mock.patch.object(st, "watcher_running", return_value=True):
            decision = events.decide(events.Event(agent="codex", kind="UserPromptSubmit", cwd=REPO))
        self.assertIn("Await the running", decision.context)

    def test_session_end_releases_workspace_session_after_cwd_change(self):
        with st.locked() as state:
            state["agents"]["codex"]["session"] = "workspace"
        set_host_slot("codex")
        events.decide(events.Event(agent="codex", kind="SessionEnd", cwd="/tmp", session="unrelated"))
        self.assertEqual(st.host_slot_read()["holder"], "codex")
        events.decide(events.Event(agent="codex", kind="SessionEnd", cwd="/tmp", session="workspace"))
        self.assertIsNone(st.host_slot_read()["holder"])


class NoLeak(unittest.TestCase):
    """Hooks never enroll anyone: a session no board bound, and an event outside the workspace,
    leave every collab file as it was and take no lock."""

    def setUp(self):
        reset()
        for lock in (settings.STATE_DIR / "lock", settings.HOST_DIR / "lock"):
            lock.unlink(missing_ok=True)

    def files(self):
        root = Path(os.environ["COLLAB_DIR"])
        return {str(p): p.read_bytes() for p in root.rglob("*") if p.is_file()}

    def assert_untouched(self, events_):
        before = self.files()
        for event in events_:
            self.assertEqual(events.decide(event), events.Decision(), (event.kind, event.shell))
        self.assertEqual(self.files(), before)
        self.assertFalse((settings.STATE_DIR / "lock").exists())
        self.assertFalse((settings.HOST_DIR / "lock").exists())

    def test_unbound_session_in_scope(self):
        write = os.path.join(REPO, "crates", "unbound.rs")
        self.assert_untouched([
            events.Event("claude", "PreToolUse", REPO, "stranger", paths=[write]),
            events.Event("claude", "PreToolUse", REPO, "stranger", shell="git push && cargo build"),
            events.Event("codex", "PostToolUse", REPO, "stranger", shell="git commit -m x"),
            events.Event("claude", "SessionStart", REPO, "stranger"),
            events.Event("claude", "UserPromptSubmit", REPO, "stranger"),
            events.Event("codex", "Stop", REPO, "stranger"),
            events.Event("codex", "StopFailure", REPO, "stranger"),
            events.Event("claude", "SessionEnd", REPO, "stranger"),
        ])
        self.assertIsNone(st.bound_agent(st.read(), "claude", "stranger"))

    def test_out_of_scope_event(self):
        outside = tempfile.mkdtemp()
        self.assert_untouched([
            events.Event("claude", "PreToolUse", outside, shell="ls -la && git status"),
            events.Event("claude", "PreToolUse", outside, "stranger", paths=[os.path.join(outside, "a.txt")]),
            events.Event("claude", "UserPromptSubmit", outside, "stranger"),
            events.Event("codex", "Stop", outside),
        ])


class Installer(unittest.TestCase):
    def test_install_reinstall_remove_preserves_existing_hooks(self):
        with tempfile.TemporaryDirectory() as directory:
            fixture = Path(directory).resolve()
            hooks = fixture / "hooks"
            hooks.mkdir()
            hook_path = hooks / "pre-push"
            original = "#!/bin/sh\n# Existing hook\nexit 0\n"
            hook_path.write_text(original)
            hook_path.chmod(0o750)
            existing = {"type": "command", "command": "printf retained"}
            legacy_hook = {**install.handler("claude"), "command": "AGENT=claude python3 " +
                           shlex.quote(str(install.LEGACY_HARNESS / "hook.py"))}
            legacy_status = {"type": "command", "command": "python3 " +
                             shlex.quote(str(install.LEGACY_HARNESS / "usage.py"))}
            config = fixture / ".claude" / "settings.json"
            config.parent.mkdir()
            config.write_text(json.dumps({"other": True, "statusLine": legacy_status, "hooks": {"PreToolUse": [
                {"matcher": "Bash", "hooks": [existing, legacy_hook]}
            ]}}))
            backups = fixture / "backups"
            install.apply(install.plan(False, fixture, hooks), "test-install", backups)
            self.assertNotIn(str(install.LEGACY_HARNESS) + "/", config.read_text())
            self.assertEqual(install.plan(False, fixture, hooks), [])
            self.assertIn(original.splitlines()[1], hook_path.read_text())
            self.assertEqual(hook_path.stat().st_mode & 0o777, 0o750)
            backup = backups / "test-install" / hook_path.relative_to(hook_path.anchor)
            self.assertEqual(backup.read_text(), original)
            install.apply(install.plan(True, fixture, hooks), "test-removal", backups)
            self.assertEqual(install.plan(True, fixture, hooks), [])
            self.assertEqual(hook_path.read_text(), original)
            self.assertFalse((hooks / "pre-commit").exists())
            self.assertEqual(json.loads(config.read_text()), {"other": True, "hooks": {"PreToolUse": [
                {"matcher": "Bash", "hooks": [existing]}
            ]}})

    def test_removal_preserves_unrecognized_prefix_rules(self):
        with tempfile.TemporaryDirectory() as directory:
            fixture = Path(directory).resolve()
            rules = fixture / ".codex" / "rules" / "collab.rules"
            rules.parent.mkdir(parents=True)
            rules.write_text("# local custom rules\n")
            self.assertEqual(install.plan(True, fixture, fixture / "hooks"), [])
            install.apply(install.plan(False, fixture, fixture / "hooks"), "test-rules", fixture / "backups")
            self.assertEqual(rules.read_text(), "# local custom rules\n")

    def test_installed_push_guard_runs_before_existing_hook(self):
        with tempfile.TemporaryDirectory() as directory:
            fixture = Path(directory).resolve()
            guard = fixture / "githook.py"
            guard.write_text("import os\nraise SystemExit(int(os.environ['FIXTURE_EXIT']))\n")
            hooks = fixture / "hooks"
            hooks.mkdir()
            path = hooks / "pre-push"
            path.write_text("#!/bin/sh\nIFS= read -r ref\nprintf '%s %s\\n' \"$1\" \"$ref\"\n")
            path.chmod(0o755)
            with mock.patch.object(settings, "HARNESS", fixture):
                install.apply(install.plan(False, fixture, hooks), "test-guard", fixture / "backups")
            for code, stdout in ((0, "remote ref\n"), (1, "")):
                with self.subTest(code=code):
                    result = subprocess.run([str(path), "remote"], input="ref\n", text=True,
                                            env={**os.environ, "FIXTURE_EXIT": str(code)}, capture_output=True)
                    self.assertEqual((result.returncode, result.stdout), (code, stdout))


class MultiParticipants(unittest.TestCase):
    def setUp(self):
        reset(lead="claude", alive=())

    def cli(self, agent, action, stdin_text="", **options):
        env = {**os.environ, "AGENT": agent, "ACTION": action,
               "CODEX_THREAD_ID": "", **options}
        return subprocess.run([sys.executable, str(settings.CLI)], env=env,
                              input=stdin_text, text=True, capture_output=True)

    def test_six_concurrent_chats_independent_logs_claims_and_headers(self):
        participants = [
            ("antigravity", "physics"),
            ("antigravity-docs", "docs"),
            ("codex", "physics"),
            ("claude", "ui"),
            ("claude-audio", "audio"),
            ("claude-tests", "tests"),
        ]
        for agent, wf in participants:
            self.assertEqual(self.cli(agent, "ack", WORKFLOW=wf).returncode, 0)
            res = self.cli(agent, "start", WORKFLOW=wf)
            self.assertEqual(res.returncode, 0, res.stderr)
        # Lead assigns disjoint files across sibling participants on the same platform.
        f1 = os.path.join(REPO, "crates", "a.rs")
        f2 = os.path.join(REPO, "crates", "b.rs")
        self.assertEqual(self.cli("claude", "claim", PATHS=f1, TO="antigravity-docs").returncode, 0)
        self.assertEqual(self.cli("claude", "claim", PATHS=f2, TO="claude-audio").returncode, 0)
        self.assertIsNone(pre("antigravity-docs", paths=[f1]))
        self.assertIn("claimed by antigravity-docs", pre("antigravity", paths=[f1]))
        self.assertIsNone(pre("claude-audio", paths=[f2]))
        self.assertIn("claimed by claude-audio", pre("claude-tests", paths=[f2]))
        # Sibling helper posts with its own header, never mislabeled (lead).
        post = self.cli("claude-audio", "post", stdin_text="Audio work.",
                        KIND="STATUS", SUBJECT="Progress", WORKFLOW="audio")
        self.assertEqual(post.returncode, 0, post.stderr)
        self.assertIn("Claude-audio (helper)", post.stdout)
        log = st.log_path("claude-audio", workflow="audio")
        self.assertTrue(log.is_file())
        self.assertIn("Claude-audio (helper)", log.read_text())
        # Ending one sibling leaves the others active.
        end = self.cli("claude-audio", "post", stdin_text="", KIND="HANDOFF", END="1", SUBJECT="done")
        self.assertEqual(end.returncode, 0, end.stderr)
        state = st.read()
        self.assertEqual(state["agents"]["claude-audio"]["status"], "ended")
        self.assertEqual(state["agents"]["claude-tests"]["status"], "active")
        self.assertEqual(state["lead"], "claude")

    def test_workflow_switch_preserves_old_log_hashes_and_verify(self):
        self.assertEqual(self.cli("antigravity-docs", "ack", WORKFLOW="alpha").returncode, 0)
        self.assertEqual(self.cli("antigravity-docs", "start", WORKFLOW="alpha").returncode, 0)
        self.assertEqual(self.cli("antigravity-docs", "post", stdin_text="Note 1",
                                  KIND="STATUS", SUBJECT="alpha work").returncode, 0)
        old_log = st.log_path("antigravity-docs", workflow="alpha")
        self.assertEqual(self.cli("antigravity-docs", "start", WORKFLOW="beta").returncode, 0)
        self.assertEqual(self.cli("antigravity-docs", "post", stdin_text="Note 2",
                                  KIND="STATUS", SUBJECT="beta work").returncode, 0)
        self.assertIn("match", self.cli("antigravity-docs", "verify").stdout)
        with old_log.open("a", encoding="utf-8") as handle:
            handle.write("tampered\n")
        out = self.cli("antigravity-docs", "verify").stdout
        self.assertIn("TAMPERED", out)
        self.assertIn("workflows/alpha/", out)

    def test_never_recycles_id_with_claims_pending_commits_or_slot(self):
        with st.locked() as state:
            state["agents"]["claude"] = {"status": "ended", "workflow": "default"}
            state["claims"][st.norm(os.path.join(REPO, "crates", "held.rs"))] = "claude"
            state["agents"]["claude-2"] = {"status": "ended", "workflow": "default"}
            state["pending_commits"]["claude-2"] = ["deadbeef00"]
            chosen = st.resolve_session_agent(state, "claude", "sess-3", allocate=True)
        self.assertEqual(chosen, "claude-3")
        with st.locked() as state:
            state["agents"]["claude-3"] = {"status": "ended", "workflow": "default"}
        set_host_slot("claude-3")
        with st.locked() as state:
            chosen2 = st.resolve_session_agent(state, "claude", "sess-4", allocate=True)
        self.assertEqual(chosen2, "claude-4")


class Watching(unittest.TestCase):
    def setUp(self):
        reset(lead="claude", alive=())
        for agent, wf in (("antigravity", "physics"), ("antigravity-docs", "physics"),
                          ("codex", "physics"), ("claude", "ui")):
            with st.locked() as state:
                st.heartbeat(state, agent, workflow=wf)

    def run_cli(self, agent, action, stdin_text="", **options):
        env = {**os.environ, "AGENT": agent, "ACTION": action, "CODEX_THREAD_ID": "", **options}
        return subprocess.run([sys.executable, str(settings.CLI)], env=env, input=stdin_text,
                              text=True, capture_output=True)

    def snapshot(self, agent="antigravity", **options):
        result = self.run_cli(agent, "watch-snapshot", **options)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout.strip()

    def post(self, agent, wf, subject="note"):
        result = self.run_cli(agent, "post", "body", KIND="STATUS", SUBJECT=subject, WORKFLOW=wf)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_snapshot_ignores_heartbeats_own_log_and_artifacts(self):
        before = self.snapshot()
        with st.locked() as state:
            st.heartbeat(state, "codex")
        self.post("antigravity", "physics")
        artifacts = settings.WORKFLOWS_DIR / "physics" / "artifacts" / "codex"
        artifacts.mkdir(parents=True)
        (artifacts / "capture.png").write_bytes(b"png")
        (settings.WORKFLOWS_DIR / "physics" / ".DS_Store").write_bytes(b"x")
        self.assertEqual(self.snapshot(), before)

    def test_snapshot_changes_on_sibling_peer_rules_lead_claims_and_host_slot(self):
        seen = [self.snapshot()]
        self.post("antigravity-docs", "physics")
        seen.append(self.snapshot())
        with open(settings.RULES, "a") as rules:
            rules.write("\nchanged\n")
        seen.append(self.snapshot())
        with st.locked() as state:
            state["claims"][st.norm(os.path.join(REPO, "x.rs"))] = "claude"
        seen.append(self.snapshot())
        with st.locked() as state:
            state["lead"] = "codex"
        seen.append(self.snapshot())
        set_host_slot("codex")
        seen.append(self.snapshot())
        self.assertEqual(len(set(seen)), len(seen))

    def test_snapshot_ignores_other_workflow_logs_but_not_their_coordination(self):
        before = self.snapshot()
        self.post("claude", "ui")
        self.assertEqual(self.snapshot(), before)
        set_host_slot("claude")
        self.assertNotEqual(self.snapshot(), before)

    def test_standby_is_scoped_to_the_workflow(self):
        with st.locked() as state:
            self.assertEqual(st.awaiting_handoff(state, "antigravity"), ["antigravity-docs", "codex"])
            self.assertEqual(st.awaiting_handoff(state, "claude"), [])
        decision = events.decide(events.Event(agent="claude", kind="UserPromptSubmit", cwd=REPO))
        self.assertNotIn("Awaiting handoff", decision.context or "")

    def test_watcher_script_runs_and_registers_its_pid(self):
        env = {**os.environ, "AGENT": "antigravity", "WORKFLOW": "physics", "INTERVAL": "1", "MAX": "2"}
        result = subprocess.run(["bash", str(settings.WATCHER)], env=env, text=True,
                                capture_output=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("No collaboration changes", result.stdout)
        self.assertFalse((settings.STATE_DIR / "watch-antigravity.pid").exists())
        bad = subprocess.run(["bash", str(settings.WATCHER)], env={**env, "AGENT": "bogus"},
                             text=True, capture_output=True)
        self.assertEqual(bad.returncode, 2)

    def test_watcher_max_counts_full_intervals(self):
        env = {**os.environ, "AGENT": "codex", "INTERVAL": "1", "MAX": "2"}
        began = time.monotonic()
        result = subprocess.run(["bash", str(settings.WATCHER)], env=env, text=True,
                                capture_output=True, timeout=60)
        self.assertIn("No collaboration changes in 2 seconds", result.stdout, result.stderr)
        self.assertGreaterEqual(time.monotonic() - began, 2)

    def test_watcher_does_not_wake_on_unreadable_state(self):
        env = {**os.environ, "AGENT": "codex", "INTERVAL": "1", "MAX": "4", "FAIL_LIMIT": "3"}
        start = subprocess.Popen(["bash", str(settings.WATCHER)], env=env, text=True,
                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        time.sleep(0.5)  # let it take its first snapshot, then make every later one fail
        (settings.STATE_DIR / "state.json").write_text("{broken")
        (settings.STATE_DIR / "state.bak").write_text("{broken")
        out, err = start.communicate(timeout=60)
        self.assertNotIn("Collaboration changed", out)
        self.assertEqual(start.returncode, 3, err)
        self.assertIn("could not be read", err)


if __name__ == "__main__":
    unittest.main()
