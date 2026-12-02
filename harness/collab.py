#!/usr/bin/env python3
"""The collab CLI: the only writer of the collab logs and the state.

  AGENT=<claude|codex|antigravity> ACTION=<action> python3 AgentsPlayground/harness/collab.py

Actions (settings in environment variables, an entry body on stdin):
  status                              lead, slot, agents, claims
  start                               register a hookless session or return
  post    KIND= SUBJECT= [HASH=] [END=1 LEAD_TO=]   append an entry to your log for today
  ack     [OBJECTIONS=]               acknowledge the current RULES.md version
  slot    OP=claim|release|give [TO=] the build and measurement slot (rule 3.2)
  claim   PATHS='a;b' [TO=]           claim files or folders (the lead assigns: rule 3.1)
  release PATHS='a;b' | ALL=1 [FROM=] give claims back
  lead    OP=take|give [TO=]          the lead role (rules 1.1-1.4)
  verify                              check that no log was edited behind the CLI
Stan's terminal may add OWNER=1 to skip the role checks (agents cannot: their hooks refuse it).
"""
import hashlib
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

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


def post(state, agent, owner):
    kind = env("KIND").upper()
    subject = env("SUBJECT")
    text = body()
    if kind == "ACK":
        raise Refused("use ACTION=ack")
    if kind in ("CLAIM", "STATUS", "DONE", "QUESTION", "FINDINGS", "COMMIT") and not text.strip():
        raise Refused(f"a {kind} entry needs a body on stdin (rule 2.3)")
    if kind == "FINDINGS" and not __import__("re").search(r"\S+:\d+", text):
        raise Refused("FINDINGS need a file:line for each finding (rule 2.3)")
    if kind == "QUESTION" and not any(n.lower() in (subject + text).lower() for n in [*settings.AGENTS, "stan"]):
        raise Refused("a QUESTION names who should answer (rule 2.3)")
    if kind == "COMMIT":
        text = commit_lines(state, agent) + "\n\n" + text.strip()
    if kind == "HANDOFF" and env("END") == "1":
        was_lead = state["lead"] == agent
        target = env("LEAD_TO")
        if target and (not was_lead or target == agent or target not in settings.AGENTS):
            raise Refused("LEAD_TO= hands your own lead to another agent; you are not the lead or named yourself")
        header = st.end_session(state, agent, subject or "session end", automatic=False)
        if target:
            state["lead"] = target
        if text.strip():
            st.append(state, agent, "STATUS", "handoff notes", text)
        return header
    return st.append(state, agent, kind, subject, text)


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


def ack(state, agent, owner):
    version = st.rules_version()
    state["acks"][agent] = version
    objections = env("OBJECTIONS") or "No objections."
    return st.append(state, agent, "ACK", f"rules v{version}", objections)


def slot(state, agent, owner):
    op, to = env("OP"), env("TO")
    holder = state["slot"]
    lead = state["lead"] == agent or owner
    if op == "claim":
        if holder == agent:
            return "you already hold the build slot"
        if holder and st.alive(state, holder) and not owner:
            raise Refused(f"the build slot is held by {holder}")
        if not lead:
            raise Refused(f"only the lead ({state['lead']}) takes or hands out the build slot (rule 3.2)")
        state["slot"] = agent
        return st.append(state, agent, "CLAIM", "build slot", f"Previous holder: {holder or 'none'}.")
    if op == "release":
        if holder != agent and not (lead and (not holder or not st.alive(state, holder))) and not owner:
            raise Refused(f"the build slot is held by {holder or 'nobody'}, not you")
        state["slot"] = None
        return st.append(state, agent, "HANDOFF", "build released", f"Holder was {holder or 'nobody'}.")
    if op == "give":
        if to not in settings.AGENTS:
            raise Refused("TO= names an agent")
        if not lead:
            raise Refused("only the lead hands out the build slot (rule 3.2)")
        if holder and holder not in (agent, to) and st.alive(state, holder) and not owner:
            raise Refused(f"the build slot is held by {holder}; it releases first")
        state["slot"] = to
        return st.append(state, agent, "HANDOFF", f"build slot to {settings.AGENTS[to]}", f"Previous holder: {holder or 'none'}.")
    raise Refused("OP=claim|release|give")


def paths():
    raw = env("PATHS").replace("\n", ";")
    out = []
    for item in filter(None, (p.strip() for p in raw.split(";"))):
        path = st.norm(os.path.join(settings.ROOT, item) if not os.path.isabs(item) else item)
        if not any(path == st.norm(r) or path.startswith(st.norm(r) + "/") for r in settings.CLAIM_ROOTS):
            raise Refused(f"{item} is outside the configured claimable folders")
        out.append(path)
    if not out:
        raise Refused("PATHS='a;b' lists files or folders, relative to the workspace")
    return out


def claim(state, agent, owner):
    to = env("TO") or agent
    if to not in settings.AGENTS:
        raise Refused("TO= names an agent")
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
    return st.append(state, agent, "CLAIM", f"files for {settings.AGENTS[to]}", f"{names}.")


def release(state, agent, owner):
    whose = env("FROM") or agent
    if whose != agent and state["lead"] != agent and not owner:
        raise Refused("only the lead releases another agent's claims")
    gone = st.release_claims(state, whose, None if env("ALL") == "1" else set(paths()))
    if not gone:
        return "nothing to release"
    return st.append(state, agent, "STATUS", f"released files of {settings.AGENTS[whose]}",
                     ", ".join(st.short(p) for p in gone) + ".")


def activate_session(state, agent):
    """Refresh an explicitly started session while holding the state lock."""
    session = env("CODEX_THREAD_ID") if agent == "codex" else None
    info = state["agents"].setdefault(agent, {})
    if st.usage_paused(info):
        raise Refused("this agent signed off at its usage limit; wait for its reset")
    if st.session_conflicts(info, session):
        raise Refused("another session is active for this agent")
    was_active = st.alive(state, agent)
    if not was_active:
        info.pop("pid", None)
    st.heartbeat(state, agent, session)
    return was_active


def start(state, agent, owner):
    if activate_session(state, agent):
        return "session already active"
    return st.append(state, agent, "STATUS", "session active (CLI)",
                     "Registered an active session explicitly.")


def lead(state, agent, owner):
    op, to = env("OP"), env("TO")
    current = state["lead"]
    if op == "take":
        if current and current != agent and st.alive(state, current) and not owner:
            raise Refused(f"{current} leads and is active; it hands the lead over (rule 1.4)")
        was_active = activate_session(state, agent)
        if current == agent:
            if not was_active:
                return st.append(state, agent, "STATUS", "lead session active (CLI)",
                                 "Registered an active session explicitly.")
            return "you are the lead"
        state["lead"] = agent
        return st.append(state, agent, "CLAIM", "lead", f"Previous lead: {current or 'none'} (inactive or gone).")
    if op == "give":
        if to not in settings.AGENTS:
            raise Refused("TO= names an agent")
        if current != agent and not owner:
            raise Refused("only the lead hands the lead over")
        state["lead"] = to
        return st.append(state, agent, "HANDOFF", f"lead handed to {settings.AGENTS[to]}", "")
    raise Refused("OP=take|give")


def status(state, agent, owner):
    lines = [f"RULES.md v{st.rules_version()}; lead {state['lead'] or 'none'}; build slot {state['slot'] or 'free'}"]
    for name in settings.AGENTS:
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
        lines.append(f"  {name}: {activity}, seen {age}, "
                     f"ack v{state['acks'].get(name, 0)}, unannounced commits {state['pending_commits'].get(name) or 'none'}")
    for path, holder in sorted(state["claims"].items()):
        lines.append(f"  claim {holder}: {st.short(path)}")
    return "\n".join(lines)


def verify(state, agent, owner):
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
            st.append(state, agent, "STATUS", "accepted changed logs", ", ".join(accepted) + ".")
        return "accepted: " + (", ".join(accepted) or "nothing changed")
    problems = []
    for name, digest in state.get("log_hashes", {}).items():
        path = settings.COLLAB / name
        if not path.exists():
            problems.append(f"{name} is gone")
        elif hashlib.sha256(path.read_bytes()).hexdigest() != digest:
            problems.append(f"{name} changed outside the CLI")
    return "logs match the CLI's record" if not problems else "TAMPERED: " + "; ".join(problems)


def trace(state, agent, owner):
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


ACTIONS = {"post": post, "ack": ack, "slot": slot, "claim": claim, "release": release, "lead": lead,
           "status": status, "start": start, "verify": verify, "trace": trace}


def main():
    if "--help" in sys.argv[1:]:
        print(__doc__.strip())
        return 0
    agent, action = env("AGENT"), env("ACTION", "status")
    # OWNER is Stan's: it counts only in a terminal that no agent runs.
    agent_shell = any(os.environ.get(k) for k in ("COLLAB_AGENT", "CLAUDECODE", "CODEX_THREAD_ID", "CODEX_TOOL_CALL_ID"))
    owner = env("OWNER") == "1" and not agent_shell
    if action in ("post", "ack"):
        read_body()
    if agent not in settings.AGENTS:
        print(f"AGENT= one of {', '.join(settings.AGENTS)}", file=sys.stderr)
        return 2
    if action not in ACTIONS:
        print(__doc__, file=sys.stderr)
        return 2
    try:
        with st.locked() as state:
            session = env("CODEX_THREAD_ID") if agent == "codex" else None
            info = state["agents"].get(agent, {})
            explicit_start = action == "start" or (action == "lead" and env("OP") == "take")
            if not explicit_start and info.get("status") != "ended":
                st.heartbeat(state, agent, session)
            result = ACTIONS[action](state, agent, owner)
    except Refused as error:
        print(f"refused: {error}", file=sys.stderr)
        return 1
    print(result)
    return 0


if __name__ == "__main__":
    sys.exit(main())
