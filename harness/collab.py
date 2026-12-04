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
  verify  [ACCEPT=1]                  check that no log was edited behind the CLI
status and watch-* run without AGENT=.

The CLI guides and records; it never refuses a role or ownership conflict. A conflict (another
holder, a non-lead acting for the lead, a session bound to another participant) prints
"warning: ..." on stderr, the action proceeds and its log entry says what it overrode.
Exit codes: 0 done (warnings included), 1 or 2 malformed input, 3 state unavailable.
"""
import hashlib
import json
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import policy
import settings  # noqa: E402
import state as st  # noqa: E402

Refused = st.Refused
warn = st.warn


def env(name, default=""):
    return os.environ.get(name, default).strip()


BODY = {"text": ""}


def body():
    return BODY["text"]


def read_body():
    """Read before taking the state lock, so a stdin that never closes blocks nobody else."""
    if not sys.stdin.isatty():
        BODY["text"] = sys.stdin.read(256 * 1024)


def post(state, agent, workflow=None):
    kind = env("KIND").upper()
    subject = env("SUBJECT")
    text = body()
    if kind == "ACK":
        raise Refused("use ACTION=ack")
    if kind in ("CLAIM", "STATUS", "DONE", "QUESTION", "FINDINGS", "COMMIT") and not text.strip():
        raise Refused(f"a {kind} entry needs a body on stdin (rule 2.3)")
    if kind == "FINDINGS" and not re.search(r"\S+:\d+", text):
        warn("FINDINGS need a file:line for each finding (rule 2.3); posted as written")
    if kind == "QUESTION":
        recipients = [*settings.PLATFORMS, *state["agents"].keys(), "stan"]
        haystack = (subject + text).lower()
        if not any(n.lower() in haystack for n in recipients):
            warn("a QUESTION names who should answer (rule 2.3); posted as written")
    if kind == "COMMIT":
        text = commit_lines(state, agent) + "\n\n" + text.strip()
    if kind == "HANDOFF" and env("END") == "1":
        was_lead = state["lead"] == agent
        target = env("LEAD_TO")
        if target and (target == agent or not settings.valid_agent(target)):
            raise Refused("LEAD_TO= names another valid participant")
        if target and not was_lead:
            warn(f"LEAD_TO= hands over your own lead; you are not the lead ({state['lead'] or 'none'}), so it is ignored")
            target = ""
        header = st.end_session(state, agent, subject or "session end", automatic=False, lead_to=target or None)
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


def ack(state, agent, workflow=None):
    version = st.rules_version()
    state["acks"][agent] = version
    objections = env("OBJECTIONS") or "No objections."
    return st.append(state, agent, "ACK", f"rules v{version}", objections, workflow=workflow)


def slot(state, agent, workflow=None):
    op, to = env("OP"), env("TO")
    if op not in ("claim", "release", "give"):
        raise Refused("OP=claim|release|give")
    if op == "give" and not settings.valid_agent(to):
        raise Refused("TO= names a valid participant")
    notes = []
    if op != "release" and state["lead"] != agent:
        warn(f"only the lead ({state['lead'] or 'none'}) takes or hands out the build slot (rule 3.2)")
        notes.append(f"Taken by a helper; lead: {state['lead'] or 'none'}.")
    with st.host_slot_locked() as host_slot:
        holder_board, holder = host_slot.get("board"), host_slot.get("holder")
        prev = f"{holder} ({holder_board})" if holder else "none"
        mine = holder_board == settings.BOARD and holder == agent
        if op == "claim" and mine:
            return "you already hold the build slot"
        busy = (holder and not (holder_board == settings.BOARD and holder in (agent, to))
                and st.slot_holder_alive(state, host_slot))
        if busy:
            where = "" if holder_board == settings.BOARD else f" on {holder_board}"
            done = "released anyway" if op == "release" else "builds will contend"
            warn(f"the build slot was held by {holder}{where}, who is active; {done}")
            notes.append(f"{'Released' if op == 'release' else 'Taken'} from {prev} while active.")
        if op == "claim":
            host_slot["board"], host_slot["holder"] = settings.BOARD, agent
            body = " ".join([f"Previous holder: {prev}.", *notes])
            return st.append(state, agent, "CLAIM", "build slot", body, workflow=workflow)
        if op == "release":
            host_slot["board"], host_slot["holder"] = None, None
            body = " ".join([f"Holder was {prev if holder else 'nobody'}.", *notes])
            return st.append(state, agent, "HANDOFF", "build released", body, workflow=workflow)
        host_slot["board"], host_slot["holder"] = settings.BOARD, to
        body = " ".join([f"Previous holder: {prev}.", *notes])
        return st.append(state, agent, "HANDOFF", f"build slot to {settings.display_name(to)}", body, workflow=workflow)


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


def claim(state, agent, workflow=None):
    to = env("TO") or agent
    if not settings.valid_agent(to):
        raise Refused("TO= names a valid participant")
    wanted = paths()
    notes = []
    if state["lead"] != agent:
        scratch = {st.norm(p) for p in settings.SHARED_SCRATCH}
        if to != agent or not all(p in scratch for p in wanted):
            warn(f"only the lead ({state['lead'] or 'none'}) assigns files (rule 3.1); claimed anyway")
            notes.append(f"Assigned by a helper; lead: {state['lead'] or 'none'}.")
    for path in wanted:
        for claimed, holder in list(state["claims"].items()):
            inside = path == claimed or claimed.startswith(path + "/")
            if holder == to or not (inside or path.startswith(claimed + "/")):
                continue
            if st.alive(state, holder):
                warn(f"{st.short(claimed)} was held by {holder}, who is active; coordinate on the board")
            if inside:
                notes.append(f"{st.short(claimed)} taken from {holder}.")
                del state["claims"][claimed]
            else:
                # A folder claim above keeps the rest of the folder; the deeper claim wins here.
                notes.append(f"{st.short(path)} carved out of {holder}'s claim on {st.short(claimed)}.")
    for path in wanted:
        for claimed in [c for c in state["claims"] if c.startswith(path + "/")]:
            del state["claims"][claimed]
        state["claims"][path] = to
    names = ", ".join(st.short(p) for p in wanted)
    return st.append(state, agent, "CLAIM", f"files for {settings.display_name(to)}",
                     " ".join([f"{names}.", *notes]), workflow=workflow)


def release(state, agent, workflow=None):
    whose = env("FROM") or agent
    if not settings.valid_agent(whose):
        raise Refused("FROM= names a valid participant")
    note = ""
    if whose != agent and state["lead"] != agent:
        warn(f"only the lead releases another participant's claims; released {whose}'s anyway")
        note = f" Released by a helper; lead: {state['lead'] or 'none'}."
    gone = st.release_claims(state, whose, None if env("ALL") == "1" else set(paths()))
    if not gone:
        return "nothing to release"
    return st.append(state, agent, "STATUS", f"released files of {settings.display_name(whose)}",
                     ", ".join(st.short(p) for p in gone) + "." + note, workflow=workflow)


def activate_session(state, agent, session, workflow=None):
    """Refresh an explicitly started session while holding the state lock. Returns whether it
    was already active and the notes its log entry records."""
    platform = settings.platform_of(agent)
    notes = []
    paused = [name for name, info in state["agents"].items()
              if settings.platform_of(name) == platform and st.usage_paused(info)]
    for name in paused:
        state["agents"][name].pop("usage_handoff", None)
    if paused:
        warn("this platform signed off at its usage limit; starting clears that pause")
        notes.append(f"Usage pause cleared ({', '.join(paused)}).")
    if session:
        try:
            st.resolve_session_agent(state, platform, session, preferred=agent, allocate=False)
        except Refused as conflict:
            warn(f"{conflict}; acting as {agent} without binding this session")
            notes.append(f"Session not bound: {conflict}.")
            session = None
    info = state["agents"].setdefault(agent, {})
    was_active = st.alive(state, agent)
    if not was_active:
        info.pop("pid", None)
        info.pop("launcher_pid", None)
    st.heartbeat(state, agent, session=session, workflow=workflow)
    return was_active, notes


def start(state, agent, workflow=None, session=None):
    was_active, notes = activate_session(state, agent, session, workflow=workflow)
    wf = st.agent_workflow(state, agent)
    if was_active and not notes:
        return f"session already active ({agent}, workflow={wf})"
    return st.append(state, agent, "STATUS", f"session active (CLI, workflow={wf})",
                     " ".join([f"Registered an active session explicitly as {agent} in workflow {wf}.", *notes]),
                     workflow=wf)


def lead(state, agent, workflow=None, session=None):
    op, to = env("OP"), env("TO")
    current = state["lead"]
    if op == "take":
        was_active, notes = activate_session(state, agent, session, workflow=workflow)
        if current == agent:
            if not was_active or notes:
                return st.append(state, agent, "STATUS", "lead session active (CLI)",
                                 " ".join(["Registered an active session explicitly.", *notes]), workflow=workflow)
            return "you are the lead"
        if current and st.alive(state, current):
            warn(f"{current} leads and is active; the lead is taken anyway, so tell {current} on the board (rule 1.4)")
            previous = f"Taken from {current} while active."
        else:
            previous = f"Previous lead: {current or 'none'} (inactive or gone)."
        state["lead"] = agent
        return st.append(state, agent, "CLAIM", "lead", " ".join([previous, *notes]), workflow=workflow)
    if op == "give":
        if not settings.valid_agent(to):
            raise Refused("TO= names a valid participant")
        note = ""
        if current != agent:
            warn(f"only the lead ({current or 'none'}) hands the lead over; handed over anyway")
            note = f"Handed over by a helper; lead was {current or 'none'}."
        state["lead"] = to
        return st.append(state, agent, "HANDOFF", f"lead handed to {settings.display_name(to)}", note, workflow=workflow)
    raise Refused("OP=take|give")


def status(state, agent, workflow=None):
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


def verify(state, agent, workflow=None):
    if env("ACCEPT") == "1":
        note = ""
        if state["lead"] != agent:
            warn(f"only the lead ({state['lead'] or 'none'}) accepts a changed log; accepted anyway")
            note = f" Accepted by a helper; lead: {state['lead'] or 'none'}."
        accepted = []
        for name in list(state.get("log_hashes", {})):
            path = settings.COLLAB / name
            if path.exists():
                digest = hashlib.sha256(path.read_bytes()).hexdigest()
                if digest != state["log_hashes"][name]:
                    state["log_hashes"][name] = digest
                    accepted.append(name)
        if accepted:
            st.append(state, agent, "STATUS", "accepted changed logs", ", ".join(accepted) + "." + note,
                      workflow=workflow)
        return "accepted: " + (", ".join(accepted) or "nothing changed")
    problems = []
    for name, digest in state.get("log_hashes", {}).items():
        path = settings.COLLAB / name
        if not path.exists():
            problems.append(f"{name} is gone")
        elif hashlib.sha256(path.read_bytes()).hexdigest() != digest:
            problems.append(f"{name} changed outside the CLI")
    return "logs match the CLI's record" if not problems else "TAMPERED: " + "; ".join(problems)


def trace(state, agent, workflow=None):
    """OP=on|off: the hooks record event, tool and input field names (never values) in .state/trace.log."""
    if state["lead"] != agent:
        warn(f"the lead ({state['lead'] or 'none'}) usually turns hook tracing on or off; done anyway")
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


def watch_snapshot(state, agent, workflow=None):
    """A digest of what should wake a watcher: peer logs of its workflow, the board's RULES.md,
    and the coordination fields (lead, claims, host build holder). Heartbeats and the
    participant's own log never change it."""
    rules = hashlib.sha256(settings.RULES.read_bytes()).hexdigest() if settings.RULES.is_file() else ""
    snap = {"rules": rules, "lead": state["lead"], "claims": state["claims"],
            "host_slot": st.host_slot_read(),
            "peers": {p.name: digest for p, digest in peer_logs(state, agent, workflow)}}
    return hashlib.sha256(json.dumps(snap, sort_keys=True).encode()).hexdigest()


def watch_report(state, agent, workflow=None):
    slot = st.host_slot_read()
    lines = [f"board {settings.BOARD}; lead {state['lead'] or 'none'}; "
             f"build slot {slot['holder'] + ' (' + str(slot['board']) + ')' if slot.get('holder') else 'free'}"]
    for path, _ in peer_logs(state, agent, workflow)[:3]:
        lines.append(f"\n=== {path.relative_to(settings.COLLAB).as_posix()} ===")
        lines.append("\n".join(path.read_text(errors="replace").splitlines()[-40:]))
    return "\n".join(lines)


def watch_dir(state, agent, workflow=None):
    return str(settings.STATE_DIR)


ACTIONS = {"post": post, "ack": ack, "slot": slot, "claim": claim, "release": release, "lead": lead,
           "status": status, "start": start, "verify": verify, "trace": trace,
           "watch-snapshot": watch_snapshot, "watch-report": watch_report, "watch-dir": watch_dir}
READ_ONLY_ACTIONS = {"status", "watch-snapshot", "watch-report", "watch-dir"}


def native_session(state, agent, explicit_start):
    """The native session ID to bind, or None. A session of another platform, or one bound to
    another participant, acts as the declared AGENT with a warning and binds nothing. Only an
    explicit start binds a new session (participants opt in)."""
    identity = settings.shell_identity()
    if not identity:
        return None
    platform, session = identity
    if platform != settings.platform_of(agent):
        warn(f"this native session is {platform}, not {agent}'s platform; acting as the declared AGENT={agent}")
        return None
    if not session:
        return None
    bound = st.bound_agent(state, platform, session)
    if bound and bound != agent:
        warn(f"this native session is bound participant {bound}; acting as the declared AGENT={agent}")
        return None
    return session if bound or explicit_start else None


def run(state, agent, action, workflow):
    if action in READ_ONLY_ACTIONS:
        return ACTIONS[action](state, agent, workflow=workflow)
    explicit_start = action == "start" or (action == "lead" and env("OP") == "take")
    session = native_session(state, agent, explicit_start)
    mismatch = list(st.WARNINGS)
    if explicit_start:
        result = ACTIONS[action](state, agent, workflow=workflow, session=session)
    else:
        if state["agents"].get(agent, {}).get("status") != "ended":
            st.heartbeat(state, agent, session=session, workflow=workflow)
        result = ACTIONS[action](state, agent, workflow=workflow)
    if mismatch:
        st.append(state, agent, "STATUS", f"identity note (ACTION={action})", " ".join(mismatch), workflow=workflow)
    return result


def main():
    if "--help" in sys.argv[1:]:
        print(__doc__.strip())
        return 0
    agent, action = env("AGENT"), env("ACTION", "status")
    board_name = env("BOARD") or None
    workflow = env("WORKFLOW") or None
    if action in ("post", "ack"):
        read_body()
    if (agent or action not in READ_ONLY_ACTIONS) and not settings.valid_agent(agent):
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
    st.WARNINGS.clear()
    try:
        with st.locked() as state:
            result = run(state, agent, action, workflow)
    except Refused as error:
        print(f"refused: {error}", file=sys.stderr)
        return 1
    except (TimeoutError, st.Corrupt) as error:
        # Distinct from malformed input: nothing was decided, the state could not be read; retry later.
        print(f"unavailable: {error}", file=sys.stderr)
        return 3
    finally:
        for message in st.WARNINGS:
            print(f"warning: {message}", file=sys.stderr)
    if action in ("start", "status"):
        result = settings.with_local_worker_guide(result)
    print(result)
    return 0


if __name__ == "__main__":
    sys.exit(main())
