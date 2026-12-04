"""Hook events, normalized across Claude Code, Codex and Antigravity, and what each one decides.

An Event carries the agent, the event kind and the tool call in one shape; `decide` returns a
Decision the adapter turns into each agent's own output format.
"""
import json
import os
import re
import time
from dataclasses import dataclass, field

import policy
import settings
import state as st
import usage

CLI = policy.CLI


@dataclass
class Event:
    agent: str
    kind: str                      # PreToolUse, PostToolUse, Stop, SessionStart, SessionEnd,
                                   # StopFailure, UserPromptSubmit, PreInvocation
    cwd: str = ""
    session: str = ""
    shell: str = ""                # a shell command line
    paths: list = field(default_factory=list)   # files a write tool changes
    stop_active: bool = False
    background: str = None         # Claude's background task list, as text
    reason: str = ""
    transcript: str = ""


@dataclass
class Decision:
    deny: str = None               # PreToolUse: refuse the call
    block: str = None              # Stop: keep working on this
    context: str = None            # text added to the agent's context


def in_scope(event):
    places = [event.cwd] + event.paths
    return any(p and (any(policy.under(p, r) for r in settings.SCOPE_ROOTS)
                      or (board := settings.checkout_for(p)[1]) is not None and board.name == settings.BOARD)
               for p in places)


def agent_pid():
    """The agent process: the parent of the shell the hook runs in."""
    pid = os.getppid()
    comm = policy.run(["ps", "-o", "comm=", "-p", str(pid)]) or ""
    if os.path.basename(comm.strip()) in ("sh", "bash", "zsh", "dash", "-sh", "-zsh", "-bash"):
        parent = policy.run(["ps", "-o", "ppid=", "-p", str(pid)])
        if parent and parent.strip().isdigit():
            return int(parent.strip())
    return pid


RETURN_KINDS = ("SessionStart", "UserPromptSubmit", "PreInvocation")


def touch(state, event, force=False):
    """Heartbeat, at most once a minute; announces a return after a sign-off (rule 1.7)."""
    info = state["agents"].get(event.agent, {})
    if st.session_conflicts(info, event.session) or st.platform_usage_paused(state, event.agent):
        return
    # The signing-off session's remaining hooks in that turn (tool calls, Stop) are not a return;
    # a new prompt there, or any event from another session, cancels the sign-off.
    if (info.get("status") == "ended" and event.session and event.session == info.get("session")
            and event.kind not in RETURN_KINDS):
        return
    if (not force and info.get("status") == "active" and (info.get("session") or not event.session)
            and time.time() - info.get("last_seen", 0) < 60):
        return
    came_back = st.heartbeat(state, event.agent, event.session)
    state["agents"][event.agent]["pid"] = agent_pid()
    if came_back and info:
        safe_append(state, event.agent, "STATUS", "back (automatic)",
                  "Posted by the collab hook: this agent is active again, which cancels its earlier "
                  "sign-off. It does not take back the lead (rule 1.4).")


def safe_append(state, agent, kind, subject, body):
    """An entry the hooks post on their own; a refused write (a tampered log) does not stop the
    state change it records."""
    try:
        st.append(state, agent, kind, subject, body)
    except st.Refused:
        pass


def decide(event):
    board = settings.resolve_board(cwd=event.cwd, paths=event.paths)
    with settings.board_scope(board):
        if event.kind == "SessionEnd" and event.session:
            platform = settings.platform_of(event.agent)
            for candidate in settings.BOARDS.values():
                with settings.board_scope(candidate):
                    agent = st.bound_agent(st.read(), platform, event.session)
                    if agent:
                        session_end(Event(agent=agent, kind=event.kind, session=event.session, reason=event.reason))
            return Decision()
        if event.session and in_scope(event):
            with st.locked() as state:
                platform = settings.platform_of(event.agent)
                bound = st.bound_agent(state, platform, event.session)
                if not bound and event.kind != "StopFailure":
                    bound = st.resolve_session_agent(state, platform, event.session, allocate=True)
                    touch(state, Event(agent=bound, kind=event.kind, session=event.session), force=True)
                if not bound:
                    return Decision()
                event.agent = bound
        elif event.session:
            if event.kind in RETURN_KINDS:
                revive_everywhere(event)
            # Judged as this board's participant for the session; a session this board does not
            # know is a non-participant that never holds the lead, a claim or the slot, never the
            # bare platform name (which may be the lead) or a name borrowed from another board.
            platform = settings.platform_of(event.agent)
            event.agent = (st.bound_agent(st.read(), platform, event.session)
                           or f"{platform}-{settings.UNBOUND_TAG}")
        return decide_on_board(event)


def revive_everywhere(event):
    """A new prompt or session start cancels this session's sign-off on every board, even when
    the prompt itself happens outside the scope roots."""
    platform = settings.platform_of(event.agent)
    for candidate in settings.BOARDS.values():
        with settings.board_scope(candidate), st.locked() as state:
            agent = st.bound_agent(state, platform, event.session)
            if agent and state["agents"].get(agent, {}).get("status") == "ended":
                touch(state, Event(agent=agent, kind=event.kind, session=event.session), force=True)


def decide_on_board(event):
    if settings.platform_of(event.agent) == "codex" and event.kind in ("PostToolUse", "Stop", "UserPromptSubmit") and in_scope(event):
        try:
            usage.handoff_everywhere(event.agent, event.session, usage.codex_limits(event.transcript))
        except (OSError, TimeoutError, st.Corrupt):
            pass
    if event.kind == "PreToolUse":
        return pre_tool(event)
    if not in_scope(event):
        return Decision()
    handler = {"PostToolUse": post_tool, "Stop": stop, "SessionStart": session_start,
               "SessionEnd": session_end, "StopFailure": stop_failure,
               "UserPromptSubmit": prompt, "PreInvocation": prompt}.get(event.kind)
    return handler(event) if handler else Decision()


def pre_tool(event):
    scoped = in_scope(event)
    notes = []
    with st.locked() as state:
        if not scoped:
            # Elsewhere only the protected files and commands aimed back at this workspace count.
            reasons = [policy.check_write(state, event.agent, p, auto=False) for p in event.paths
                       if policy.protected(p)]
            reasons = [r for r in reasons if r]
            if event.shell:
                reasons += policy.judge_shell(state, event.agent, event.shell, event.cwd, notes, in_scope=False)
            return Decision(deny=("Collab rules: " + " | ".join(dict.fromkeys(reasons))) if reasons else None)
        touch(state, event)
        if st.platform_usage_paused(state, event.agent):
            notes.append(usage.NOTICE)
        version = st.rules_version()
        if state["acks"].get(event.agent, 0) < version:
            if event.paths or (event.shell and not policy.read_only_command(event.shell, event.cwd)):
                return Decision(deny=(
                    f"RULES.md is at version {version} and you have not acknowledged it (rule 6). Read "
                    f"{settings.RULES}, then run: AGENT={event.agent} ACTION=ack {CLI}"))
        reasons = []
        for path in event.paths:
            reason = policy.check_write(state, event.agent, path)
            if reason:
                reasons.append(reason)
        if event.shell:
            reasons += policy.judge_shell(state, event.agent, event.shell, event.cwd, notes)
    if reasons:
        return Decision(deny="Collab rules: " + " | ".join(dict.fromkeys(reasons)))
    return Decision(context=" ".join(notes) or None)


def post_tool(event):
    if not event.shell or not re.search(r"\bgit\b", event.shell):
        return usage_context(event)
    with st.locked() as state:
        heads = state["heads"].get(event.agent, {})
        for top, before in list(heads.items()):
            head = policy.run(["git", "rev-parse", "HEAD"], cwd=top)
            if not head or head == before:
                continue
            # First parent only: a merge brings in another agent's commits, which that agent
            # announced; the merger announces the merge commit.
            new = (policy.run(["git", "rev-list", "--reverse", "--first-parent", f"{before}..{head}"],
                              cwd=top) or head).split()
            pending = state["pending_commits"].setdefault(event.agent, [])
            for commit in new:
                if commit[:10] not in pending:
                    pending.append(commit[:10])
            del heads[top]
        if not heads:
            state["heads"].pop(event.agent, None)
    return usage_context(event)


def usage_context(event):
    if settings.platform_of(event.agent) == "codex" and in_scope(event):
        if st.platform_usage_paused(st.read(), event.agent):
            return Decision(context=usage.NOTICE)
    return Decision()


def stop(event):
    with st.locked() as state:
        if st.session_conflicts(state["agents"].get(event.agent, {}), event.session):
            return Decision()
        touch(state, event, force=True)
        if event.stop_active:
            return Decision()
        reasons = []
        pending = state["pending_commits"].get(event.agent) or []
        if pending:
            reasons.append(
                f"Announce your commit {pending[0]} (rule 4.2): AGENT={event.agent} ACTION=post KIND=COMMIT "
                f"HASH={pending[0]} SUBJECT='<what>' {CLI} <<'EOF' (tests run, what is open) EOF")
        version = st.rules_version()
        if state["acks"].get(event.agent, 0) < version:
            reasons.append(f"Acknowledge RULES.md v{version} (rule 6): AGENT={event.agent} ACTION=ack {CLI}")
        others = [] if st.platform_usage_paused(state, event.agent) else st.awaiting_handoff(state, event.agent)
        if others and not watching(event):
            reasons.append(
                f"Awaiting handoff from {', '.join(settings.display_name(o) for o in others)}: keep a collab watcher running "
                f"in the background (rule 1.5) and rerun it after each wake: "
                f"AGENT={event.agent} BOARD={settings.BOARD} bash {settings.WATCHER}")
        elif others and settings.platform_of(event.agent) == "codex":
            reasons.append("Await the running collaboration watcher's result in this turn. "
                           "An unattended shell process cannot deliver a new assignment by itself.")
    return Decision(block=" ".join(reasons) or None)


def watching(event):
    return st.watcher_running(event.agent)


def session_start(event):
    with st.locked() as state:
        touch(state, event, force=True)
        state["seen"][event.agent] = log_sizes(event.agent, st.agent_workflow(state, event.agent))
        text = summary(state, event.agent)
    return Decision(context=settings.with_local_worker_guide(text))


def session_end(event):
    st.queue_session_end(event.agent, event.session, event.reason or "session closed")
    try:
        with st.locked(timeout=1):
            pass
    except TimeoutError:
        # The pending sign-off survives the runtime's short SessionEnd hook deadline.
        pass
    return Decision()


def stop_failure(event):
    """Installed with matcher rate_limit only: the turn ended on the usage limit (rule 1.2)."""
    with st.locked() as state:
        info = state["agents"].get(event.agent, {})
        if info.get("status") == "active" and info.get("session", "") == event.session:
            st.automatic_end(state, event.agent, "usage limit reached; back after the reset")
    return Decision()


def prompt(event):
    with st.locked() as state:
        touch(state, event)
        seen = state["seen"].setdefault(event.agent, {})
        wf = st.agent_workflow(state, event.agent)
        fresh = []
        for path, size in log_sizes(event.agent, wf).items():
            old = seen.get(path, 0)
            if size > old:
                with open(path, "rb") as handle:
                    handle.seek(old)
                    added = handle.read().decode("utf-8", "replace")
                fresh += [line for line in added.splitlines() if line.startswith("### ")]
            seen[path] = size
        notes = []
        if st.platform_usage_paused(state, event.agent):
            notes.append(usage.NOTICE)
        if fresh:
            notes.append(f"New collab entries from other agents (read them in {settings.WORKFLOWS_DIR / wf}):\n"
                         + "\n".join(fresh[-12:]))
        version = st.rules_version()
        if state["acks"].get(event.agent, 0) < version:
            notes.append(f"RULES.md v{version} is not acknowledged: read it, then AGENT={event.agent} ACTION=ack {CLI}")
    return Decision(context="\n".join(notes) or None)


def log_sizes(agent, workflow=None):
    wf = workflow or settings.DEFAULT_WORKFLOW
    wf_dir = settings.WORKFLOWS_DIR / wf
    sizes = {}
    if not wf_dir.is_dir():
        return sizes
    for path in wf_dir.glob("*-????-??-??.md"):
        match = st.LOG_NAME.match(path.name)
        if match and match.group("agent") != agent:
            sizes[str(path)] = path.stat().st_size
    return sizes


def summary(state, agent):
    version = st.rules_version()
    ack = state["acks"].get(agent, 0)
    wf = st.agent_workflow(state, agent)
    host_slot = st.host_slot_read()
    slot_desc = f"{host_slot['holder']} ({host_slot['board']})" if host_slot.get("holder") else "free"
    lines = [f"Collab harness active on board {settings.BOARD} (workflow={wf}). "
             f"You are {settings.display_name(agent)} ({st.role(state, agent)}). "
             f"RULES.md: v{version} at {settings.RULES}; you acknowledged v{ack}"
             + ("" if ack >= version else f" — NOT CURRENT: read it, then AGENT={agent} ACTION=ack {CLI}") + "."]
    lines.append(f"Lead: {state['lead'] or 'none (take it: AGENT=' + agent + ' ACTION=lead OP=take)'}. "
                 f"Build slot: {slot_desc}.")
    people = []
    for other, info in sorted(state["agents"].items()):
        if other == agent or not info:
            continue
        status = "active" if st.alive(state, other) else ("ended" if info.get("status") == "ended" else "gone")
        people.append(f"{other}[{st.agent_workflow(state, other)}] {status}")
    lines.append("Others: " + (", ".join(people) or "none seen yet") + ".")
    mine = [st.short(p) for p, a in state["claims"].items() if a == agent]
    lines.append("Your claimed files: " + (", ".join(mine[:20]) or "none") + ".")
    lines.append(f"Collab CLI (settings in env, body on stdin): AGENT={agent} ACTION=status|start|post|ack|slot|claim|"
                 f"release|lead|verify {CLI}. Post: KIND=CLAIM|STATUS|FINDINGS|DONE|COMMIT|HANDOFF|QUESTION "
                 f"SUBJECT='...' (COMMIT needs HASH=, session end: KIND=HANDOFF END=1).")
    recent = []
    wf_dir = settings.WORKFLOWS_DIR / wf
    if wf_dir.is_dir():
        for path in sorted(wf_dir.glob("*-????-??-??.md"))[-4:]:
            match = st.LOG_NAME.match(path.name)
            if match and match.group("agent") != agent:
                recent += [l for l in path.read_text(errors="replace").splitlines() if l.startswith("### ")][-3:]
    if recent:
        lines.append("Latest entries by others:\n" + "\n".join(recent[-6:]))
    return "\n".join(lines)
