#!/usr/bin/env python3
"""The collab CLI: the only writer of the collab logs and the state.

  AGENT=<platform[-tag]> [BOARD=<board>] [WORKFLOW=<slug>] ACTION=<action> python3 AgentsPlayground/harness/collab.py

Actions (settings in environment variables, an entry body on stdin):
  status                              board, lead, host build slot, participants, claims
  start                               register a session (and optional WORKFLOW=) or return
  post    KIND= SUBJECT= [HASH=] [END=1 LEAD_TO=]   append an entry to your workflow log
  ack     [OBJECTIONS=]               acknowledge the current RULES.md version
  slot    OP=claim|release|give [TO=] the host-wide build and measurement slot (rule 3.2)
  claim   PATHS='a;b' [TO=]           claim files or folders on this board (rule 3.1)
  release PATHS='a;b' | ALL=1 [FROM=] give claims back
  lead    OP=take|give [TO=]          the board lead role (rules 1.1-1.4)
  verify                              check that no log was edited behind the CLI
Stan's terminal may add OWNER=1 to skip the role checks (agents cannot: their hooks refuse it).
"""
import hashlib
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import policy
import settings  # noqa: E402
import state as st  # noqa: E402

Refused = st.Refused


def env(name, default=""):
    return os.environ.get(name, default).strip()


BODY = {"text": ""}


def body():
    return BODY["text"]


def read_body():
    """Read before taking the state lock, so a stdin that never closes blocks nobody else."""
    if not sys.stdin.isatty():
        BODY["text"] = sys.stdin.read(256 * 1024)


def post(state, agent, owner, workflow=None):
    kind = env("KIND").upper()
    subject = env("SUBJECT")
    text = body()
    if kind == "ACK":
        raise Refused("use ACTION=ack")
    if kind in ("CLAIM", "STATUS", "DONE", "QUESTION", "FINDINGS", "COMMIT") and not text.strip():
        raise Refused(f"a {kind} entry needs a body on stdin (rule 2.3)")
    if kind == "FINDINGS" and not __import__("re").search(r"\S+:\d+", text):
        raise Refused("FINDINGS need a file:line for each finding (rule 2.3)")
    if kind == "QUESTION":
        recipients = [*settings.PLATFORMS, *state["agents"].keys(), "stan"]
        haystack = (subject + text).lower()
        if not any(n.lower() in haystack for n in recipients):
            raise Refused("a QUESTION names who should answer (rule 2.3)")
    if kind == "COMMIT":
        text = commit_lines(state, agent) + "\n\n" + text.strip()
    if kind == "HANDOFF" and env("END") == "1":
        was_lead = state["lead"] == agent
        target = env("LEAD_TO")
        if target and (not was_lead or target == agent or not settings.valid_agent(target)):
            raise Refused("LEAD_TO= hands your own lead to another participant; you are not the lead or named yourself")
        header = st.end_session(state, agent, subject or "session end", automatic=False)
        if target:
            state["lead"] = target
        if text.strip():
            st.append(state, agent, "STATUS", "handoff notes", text, workflow=workflow)
        return header
    return st.append(state, agent, kind, subject, text, workflow=workflow)


def commit_lines(state, agent):
    rev = env("HASH")
    if not rev:
        raise Refused("COMMIT needs HASH=<commit> (rule 2.3)")
    full = st.git("rev-parse", "--verify", f"{rev}^{{commit}}")
    if not full:
        raise Refused(f"{rev} is not a commit in {settings.REPO.name}")
    branch = st.git("branch", "--show-current") or "detached"
    title = st.git("log", "-1", "--format=%s", full)
    files = (st.git("show", "--name-only", "--format=", full) or "").split()
    pending = state["pending_commits"].get(agent, [])
    state["pending_commits"][agent] = [p for p in pending if not full.startswith(p)]
    held = {os.path.realpath(settings.REPO / f) for f in files}
    st.release_claims(state, agent, held)
    pushed = "pushed" if st.git("branch", "-r", "--contains", full) else "not pushed"
    return (f"Commit `{full[:8]}` on `{branch}` ({pushed}): {title}\n"
            f"Files: {', '.join(files) or 'none'}. Their claims are released.")


def ack(state, agent, owner, workflow=None):
    version = st.rules_version()
    state["acks"][agent] = version
    objections = env("OBJECTIONS") or "No objections."
    return st.append(state, agent, "ACK", f"rules v{version}", objections, workflow=workflow)


def slot(state, agent, owner, workflow=None):
    op, to = env("OP"), env("TO")
    lead = state["lead"] == agent or owner
    with st.host_slot_locked() as host_slot:
        holder_board, holder = host_slot.get("board"), host_slot.get("holder")
        if op == "claim":
            if holder_board == settings.BOARD and holder == agent:
                return "you already hold the build slot"
            if holder and st.slot_holder_alive(state, host_slot) and not owner:
                where = "" if holder_board == settings.BOARD else f" on {holder_board}"
                raise Refused(f"the build slot is held by {holder}{where}")
            if not lead:
                raise Refused(f"only the lead ({state['lead']}) takes or hands out the build slot (rule 3.2)")
            host_slot["board"] = settings.BOARD
            host_slot["holder"] = agent
            prev = f"{holder} ({holder_board})" if holder else "none"
            return st.append(state, agent, "CLAIM", "build slot", f"Previous holder: {prev}.", workflow=workflow)
        if op == "release":
            mine = holder_board == settings.BOARD and holder == agent
            stale_on_board = lead and (not holder or not st.slot_holder_alive(state, host_slot))
            if not mine and not stale_on_board and not owner:
                where = f" ({holder_board})" if holder_board else ""
                raise Refused(f"the build slot is held by {holder or 'nobody'}{where}, not you")
            prev = f"{holder} ({holder_board})" if holder else "nobody"
            host_slot["board"] = None
            host_slot["holder"] = None
            return st.append(state, agent, "HANDOFF", "build released", f"Holder was {prev}.", workflow=workflow)
        if op == "give":
            if not settings.valid_agent(to):
                raise Refused("TO= names a valid participant")
            if not lead:
                raise Refused("only the lead hands out the build slot (rule 3.2)")
            if holder and not (holder_board == settings.BOARD and holder in (agent, to)) and st.slot_holder_alive(state, host_slot) and not owner:
                where = "" if holder_board == settings.BOARD else f" on {holder_board}"
                raise Refused(f"the build slot is held by {holder}{where}; it releases first")
            prev = f"{holder} ({holder_board})" if holder else "none"
            host_slot["board"] = settings.BOARD
            host_slot["holder"] = to
            return st.append(state, agent, "HANDOFF", f"build slot to {settings.display_name(to)}",
                             f"Previous holder: {prev}.", workflow=workflow)
    raise Refused("OP=claim|release|give")


def paths():
    raw = env("PATHS").replace("\n", ";")
    out = []
    for item in filter(None, (p.strip() for p in raw.split(";"))):
        given = os.path.join(settings.ROOT, item) if not os.path.isabs(item) else item
        if policy.protected(given) == "collab":
            raise Refused(f"{item} is managed collaboration state or logs")
        _, board = settings.checkout_for(given)
        if board is not None and board.name != settings.BOARD:
            raise Refused(f"{item} belongs to board {board.name}")
        path = st.norm(settings.claim_path(given))
        if not any(path == st.norm(r) or path.startswith(st.norm(r) + "/") for r in settings.CLAIM_ROOTS):
            raise Refused(f"{item} is outside the configured claimable folders")
        out.append(path)
    if not out:
        raise Refused("PATHS='a;b' lists files or folders, relative to the workspace")
    return out


def claim(state, agent, owner, workflow=None):
    to = env("TO") or agent
    if not settings.valid_agent(to):
        raise Refused("TO= names a valid participant")
    if state["lead"] != agent and not owner:
        scratch = {st.norm(p) for p in settings.SHARED_SCRATCH}
        if to != agent or not all(p in scratch for p in paths()):
            raise Refused(f"only the lead ({state['lead']}) assigns files (rule 3.1); ask with a QUESTION entry")
    wanted = paths()
    for path in wanted:
        for claimed, holder in state["claims"].items():
            overlap = path == claimed or path.startswith(claimed + "/") or claimed.startswith(path + "/")
            if overlap and holder != to and st.alive(state, holder) and not owner:
                raise Refused(f"{st.short(claimed)} is held by {holder}; it releases first")
    for path in wanted:
        for claimed in [c for c in state["claims"] if c.startswith(path + "/")]:
            del state["claims"][claimed]
        state["claims"][path] = to
    names = ", ".join(st.short(p) for p in wanted)
    return st.append(state, agent, "CLAIM", f"files for {settings.display_name(to)}", f"{names}.", workflow=workflow)


def release(state, agent, owner, workflow=None):
    whose = env("FROM") or agent
    if not settings.valid_agent(whose):
        raise Refused("FROM= names a valid participant")
    if whose != agent and state["lead"] != agent and not owner:
        raise Refused("only the lead releases another participant's claims")
    gone = st.release_claims(state, whose, None if env("ALL") == "1" else set(paths()))
    if not gone:
        return "nothing to release"
    return st.append(state, agent, "STATUS", f"released files of {settings.display_name(whose)}",
                     ", ".join(st.short(p) for p in gone) + ".", workflow=workflow)


def activate_session(state, agent, workflow=None):
    """Refresh an explicitly started session while holding the state lock."""
    platform = settings.platform_of(agent)
    identity = settings.shell_identity()
    session = identity[1] if identity and identity[0] == platform else None
    if st.platform_usage_paused(state, agent):
        raise Refused("this platform signed off at its usage limit; wait for its reset")
    st.resolve_session_agent(state, platform, session, preferred=agent, allocate=False)
    info = state["agents"].setdefault(agent, {})
    was_active = st.alive(state, agent)
    if not was_active:
        info.pop("pid", None)
        info.pop("launcher_pid", None)
    st.heartbeat(state, agent, session=session, workflow=workflow)
    return was_active


def start(state, agent, owner, workflow=None):
    if activate_session(state, agent, workflow=workflow):
        return f"session already active ({agent}, workflow={st.agent_workflow(state, agent)})"
    wf = st.agent_workflow(state, agent)
    return st.append(state, agent, "STATUS", f"session active (CLI, workflow={wf})",
                     f"Registered an active session explicitly as {agent} in workflow {wf}.", workflow=wf)


def lead(state, agent, owner, workflow=None):
    op, to = env("OP"), env("TO")
    current = state["lead"]
    if op == "take":
        if current and current != agent and st.alive(state, current) and not owner:
            raise Refused(f"{current} leads and is active; it hands the lead over (rule 1.4)")
        was_active = activate_session(state, agent, workflow=workflow)
        if current == agent:
            if not was_active:
                return st.append(state, agent, "STATUS", "lead session active (CLI)",
                                 "Registered an active session explicitly.", workflow=workflow)
            return "you are the lead"
        state["lead"] = agent
        return st.append(state, agent, "CLAIM", "lead", f"Previous lead: {current or 'none'} (inactive or gone).",
                         workflow=workflow)
    if op == "give":
        if not settings.valid_agent(to):
            raise Refused("TO= names a valid participant")
        if current != agent and not owner:
            raise Refused("only the lead hands the lead over")
        state["lead"] = to
        return st.append(state, agent, "HANDOFF", f"lead handed to {settings.display_name(to)}", "", workflow=workflow)
    raise Refused("OP=take|give")


def status(state, agent, owner, workflow=None):
    host_slot = st.host_slot_read()
    slot_desc = "free"
    if host_slot.get("holder"):
        slot_desc = f"{host_slot['holder']} ({host_slot.get('board') or settings.BOARD})"
    lines = [f"board {settings.BOARD}; RULES.md v{st.rules_version()}; lead {state['lead'] or 'none'}; build slot {slot_desc}"]
    extras = sorted(
        (set(state["agents"]) | set(state["claims"].values()) | set(state["pending_commits"]) | set(state["acks"]))
        - set(settings.PLATFORMS)
    )
    for name in [*settings.PLATFORMS, *extras]:
        info = state["agents"].get(name, {})
        seen = info.get("last_seen")
        age = f"{int((st.now() - seen) / 60)} min ago" if seen else "never"
        activity = info.get("status", "unknown")
        if activity == "active":
            if st.alive(state, name):
                activity = "alive"
            elif st.departed_after_signoff(state, name):
                activity = "ended (logged handoff)"
            else:
                activity = "awaiting handoff (heartbeat stale or process gone)"
        wf = info.get("workflow", settings.DEFAULT_WORKFLOW)
        lines.append(f"  {name} [{wf}]: {activity}, seen {age}, "
                     f"ack v{state['acks'].get(name, 0)}, unannounced commits {state['pending_commits'].get(name) or 'none'}")
    for path, holder in sorted(state["claims"].items()):
        lines.append(f"  claim {holder}: {st.short(path)}")
    return "\n".join(lines)


def verify(state, agent, owner, workflow=None):
    if env("ACCEPT") == "1":
        if state["lead"] != agent and not owner:
            raise Refused("only the lead accepts a changed log")
        accepted = []
        for name in list(state.get("log_hashes", {})):
            path = settings.COLLAB / name
            if path.exists():
                digest = hashlib.sha256(path.read_bytes()).hexdigest()
                if digest != state["log_hashes"][name]:
                    state["log_hashes"][name] = digest
                    accepted.append(name)
        if accepted:
            st.append(state, agent, "STATUS", "accepted changed logs", ", ".join(accepted) + ".", workflow=workflow)
        return "accepted: " + (", ".join(accepted) or "nothing changed")
    problems = []
    for name, digest in state.get("log_hashes", {}).items():
        path = settings.COLLAB / name
        if not path.exists():
            problems.append(f"{name} is gone")
        elif hashlib.sha256(path.read_bytes()).hexdigest() != digest:
            problems.append(f"{name} changed outside the CLI")
    return "logs match the CLI's record" if not problems else "TAMPERED: " + "; ".join(problems)


def trace(state, agent, owner, workflow=None):
    """OP=on|off: the hooks record event, tool and input field names (never values) in .state/trace.log."""
    if state["lead"] != agent and not owner:
        raise Refused("only the lead turns hook tracing on or off")
    flag = settings.STATE_DIR / "trace-on"
    if env("OP") == "on":
        flag.touch()
    elif env("OP") == "off":
        flag.unlink(missing_ok=True)
    else:
        raise Refused("OP=on|off")
    return f"hook tracing {env('OP')}; log: {settings.STATE_DIR / 'trace.log'}"


def peer_logs(state, agent, workflow=None):
    """Daily logs of other participants in the workflow, newest first, as (path, sha256)."""
    wf = workflow or st.agent_workflow(state, agent)
    wf_dir = settings.WORKFLOWS_DIR / wf
    found = []
    if wf_dir.is_dir():
        for path in wf_dir.glob("*-????-??-??.md"):
            match = st.LOG_NAME.match(path.name)
            if match and match.group("agent") != agent:
                found.append(path)
    found.sort(key=lambda p: (p.stat().st_mtime, p.name), reverse=True)
    return [(p, hashlib.sha256(p.read_bytes()).hexdigest()) for p in found]


def watch_snapshot(state, agent, owner, workflow=None):
    """A digest of what should wake a watcher: peer logs of its workflow, the board's RULES.md,
    and the coordination fields (lead, claims, host build holder). Heartbeats and the
    participant's own log never change it."""
    rules = hashlib.sha256(settings.RULES.read_bytes()).hexdigest() if settings.RULES.is_file() else ""
    snap = {"rules": rules, "lead": state["lead"], "claims": state["claims"],
            "host_slot": st.host_slot_read(),
            "peers": {p.name: digest for p, digest in peer_logs(state, agent, workflow)}}
    return hashlib.sha256(json.dumps(snap, sort_keys=True).encode()).hexdigest()


def watch_report(state, agent, owner, workflow=None):
    slot = st.host_slot_read()
    lines = [f"board {settings.BOARD}; lead {state['lead'] or 'none'}; "
             f"build slot {slot['holder'] + ' (' + str(slot['board']) + ')' if slot.get('holder') else 'free'}"]
    for path, _ in peer_logs(state, agent, workflow)[:3]:
        lines.append(f"\n=== {path.relative_to(settings.COLLAB).as_posix()} ===")
        lines.append("\n".join(path.read_text(errors="replace").splitlines()[-40:]))
    return "\n".join(lines)


def watch_dir(state, agent, owner, workflow=None):
    return str(settings.STATE_DIR)


ACTIONS = {"post": post, "ack": ack, "slot": slot, "claim": claim, "release": release, "lead": lead,
           "status": status, "start": start, "verify": verify, "trace": trace,
           "watch-snapshot": watch_snapshot, "watch-report": watch_report, "watch-dir": watch_dir}
READ_ONLY_ACTIONS = {"status", "watch-snapshot", "watch-report", "watch-dir"}


def main():
    if "--help" in sys.argv[1:]:
        print(__doc__.strip())
        return 0
    agent, action = env("AGENT"), env("ACTION", "status")
    board_name = env("BOARD") or None
    workflow = env("WORKFLOW") or None
    # OWNER is Stan's: it counts only in a terminal that no agent runs.
    identity = settings.shell_identity()
    agent_shell = identity is not None
    owner = env("OWNER") == "1" and not agent_shell
    if action in ("post", "ack"):
        read_body()
    if not settings.valid_agent(agent):
        print(f"AGENT= must be <{'|'.join(settings.PLATFORMS)}>[-<tag>]", file=sys.stderr)
        return 2
    if workflow is not None and not settings.valid_workflow(workflow):
        print(f"WORKFLOW= must match {settings.WORKFLOW_RE.pattern}", file=sys.stderr)
        return 2
    if action not in ACTIONS:
        print(__doc__, file=sys.stderr)
        return 2
    try:
        board = settings.resolve_board(explicit=board_name, cwd=os.getcwd())
    except ValueError as error:
        print(f"refused: {error}", file=sys.stderr)
        return 1
    settings.select_board(board)
    try:
        with st.locked() as state:
            platform = settings.platform_of(agent)
            session = identity[1] if identity and identity[0] == platform else None
            if identity and action not in READ_ONLY_ACTIONS:
                if identity[0] != platform:
                    raise Refused("AGENT must match the native session platform")
                if not session:
                    raise Refused("the native session ID is unavailable")
                bound = st.bound_agent(state, platform, session)
                explicit_start = action == "start" or (action == "lead" and env("OP") == "take")
                if bound != agent and (bound or not explicit_start):
                    raise Refused(f"native session must act as its bound participant ({bound or 'unregistered'})")
            info = state["agents"].get(agent, {})
            explicit_start = action == "start" or (action == "lead" and env("OP") == "take")
            if not explicit_start and info.get("status") != "ended":
                if action not in READ_ONLY_ACTIONS:
                    st.heartbeat(state, agent, session=session, workflow=workflow)
            result = ACTIONS[action](state, agent, owner, workflow=workflow)
    except Refused as error:
        print(f"refused: {error}", file=sys.stderr)
        return 1
    except (TimeoutError, st.Corrupt) as error:
        # Distinct from a refusal: nothing was decided, the state could not be read; retry later.
        print(f"unavailable: {error}", file=sys.stderr)
        return 3
    if action in ("start", "status"):
        result = settings.with_local_worker_guide(result)
    print(result)
    return 0


if __name__ == "__main__":
    sys.exit(main())
