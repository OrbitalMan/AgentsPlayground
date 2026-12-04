"""Per-board collab state (lead, claims, participants, sessions, acks, log hashes) and host build slot.

Lock ordering invariant: acquire a board lock (`locked()`) BEFORE the host lock (`host_slot_locked()`).
Never acquire a board lock while holding the host lock.
"""
import contextlib
import fcntl
import hashlib
import json
import os
import shutil
import re
import subprocess
import tempfile
import time
from pathlib import Path

import settings

LOG_NAME = re.compile(rf"^(?P<agent>{settings.PARTICIPANT_RE.pattern})-\d{{4}}-\d{{2}}-\d{{2}}\.md$")
HEADER = re.compile(r"^### \d{2}:\d{2} \S+ — (?P<name>[\w-]+) \((?P<role>lead|helper)\): (?P<kind>[A-Z]+)\b")


class Refused(Exception):
    """Malformed input (an unknown kind, a missing subject, a forbidden term); nothing is written."""


# Conflicts the CLI notes instead of refusing; collab.main prints each as "warning: ..." on stderr.
WARNINGS = []


def warn(message):
    WARNINGS.append(message)


def empty():
    return {
        "lead": settings.DEFAULT_LEAD,
        "claims": {},
        "agents": {},
        "sessions": {},
        "acks": {},
        "pending_commits": {},
        "heads": {},
        "seen": {},
        "log_hashes": {},
    }


class Corrupt(Exception):
    """The state file and its backup are unreadable; the hooks then refuse gated work."""


def load():
    path = settings.STATE_DIR / "state.json"
    if not path.exists():
        return empty()
    for candidate in (path, path.with_suffix(".bak")):
        try:
            state = json.loads(candidate.read_text())
            break
        except (OSError, ValueError):
            continue
    else:
        raise Corrupt(f"{path} and its backup are unreadable; Stan restores them")
    for key, value in empty().items():
        state.setdefault(key, value)
    return state


@contextlib.contextmanager
def locked(timeout=None):
    settings.STATE_DIR.mkdir(parents=True, exist_ok=True)
    path = settings.STATE_DIR / "state.json"
    with open(settings.STATE_DIR / "lock", "a") as lock:
        deadline = time.monotonic() + (settings.LOCK_TIMEOUT if timeout is None else timeout)
        while True:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() > deadline:
                    raise TimeoutError("the collab state is locked by another process")
                time.sleep(0.02)
        state = load()
        before = json.dumps(state, sort_keys=True)
        reconciled = reconcile_session_ends(state)
        if reconciled:
            save_if_changed(path, before, state)
            for pending in reconciled:
                pending.unlink(missing_ok=True)
            before = json.dumps(state, sort_keys=True)
        yield state
        save_if_changed(path, before, state)


def save_if_changed(path, before, state):
    if json.dumps(state, sort_keys=True) == before:
        return
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(state, indent=1, sort_keys=True))
    if path.exists():
        backup = path.with_suffix(".bak.tmp")
        shutil.copyfile(path, backup)
        os.replace(backup, path.with_suffix(".bak"))
    os.replace(temporary, path)


# Host-wide build slot -------------------------------------------------------------------------

def empty_slot():
    return {"board": None, "holder": None}


def host_slot_read():
    path = settings.HOST_DIR / "slot.json"
    if not path.exists():
        return empty_slot()
    for candidate in (path, path.with_suffix(".bak")):
        try:
            data = json.loads(candidate.read_text())
            if isinstance(data, dict):
                return {"board": data.get("board"), "holder": data.get("holder")}
        except (OSError, ValueError):
            continue
    return empty_slot()


@contextlib.contextmanager
def host_slot_locked(timeout=None):
    settings.HOST_DIR.mkdir(parents=True, exist_ok=True)
    path = settings.HOST_DIR / "slot.json"
    with open(settings.HOST_DIR / "lock", "a") as lock:
        deadline = time.monotonic() + (settings.LOCK_TIMEOUT if timeout is None else timeout)
        while True:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() > deadline:
                    raise TimeoutError("the host build slot is locked by another process")
                time.sleep(0.02)
        slot = host_slot_read()
        before = json.dumps(slot, sort_keys=True)
        yield slot
        save_if_changed(path, before, slot)


def slot_held_by(slot, board_name, agent):
    return slot.get("board") == board_name and slot.get("holder") == agent


def slot_holder_alive(state, slot):
    board_name, holder = slot.get("board"), slot.get("holder")
    if not board_name or not holder:
        return False
    if board_name == settings.BOARD:
        return alive(state, holder)
    board = settings.BOARDS.get(board_name)
    if not board:
        return False
    with settings.board_scope(board):
        return alive(read(), holder)


def release_host_slot(board_name, agent):
    with host_slot_locked() as slot:
        if slot_held_by(slot, board_name, agent):
            slot["board"] = None
            slot["holder"] = None
            return True
    return False


# Pending session ends -------------------------------------------------------------------------

def queue_session_end(agent, session, reason):
    """Publish the sign-off before waiting for a lock. A later CLI or hook can finish it."""
    settings.STATE_DIR.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=settings.STATE_DIR,
                                     prefix="session-end-", suffix=".tmp", delete=False) as handle:
        pending = Path(handle.name)
        try:
            json.dump({"agent": agent, "session": session, "reason": reason}, handle)
            handle.close()
            pending.replace(pending.with_suffix(".pending"))
        finally:
            pending.unlink(missing_ok=True)


def pending_end_agents():
    agents = set()
    if not settings.STATE_DIR.is_dir():
        return agents
    for pending in settings.STATE_DIR.glob("session-end-*.pending"):
        try:
            event = json.loads(pending.read_text())
            if isinstance(event, dict) and settings.valid_agent(event.get("agent")):
                agents.add(event["agent"])
        except (OSError, ValueError):
            continue
    return agents


def reconcile_session_ends(state):
    processed = []
    for pending in settings.STATE_DIR.glob("session-end-*.pending"):
        try:
            event = json.loads(pending.read_text())
            agent, session, reason = (event[key] for key in ("agent", "session", "reason"))
        except (OSError, ValueError, KeyError, TypeError):
            continue
        if not settings.valid_agent(agent):
            continue
        info = state["agents"].get(agent, {})
        if info.get("status") == "active" and info.get("session", "") == session:
            automatic_end(state, agent, reason)
        processed.append(pending)
    return processed


def read():
    return load()


def rules_version():
    try:
        match = re.search(r"^Version: (\d+)", settings.RULES.read_text(), re.M)
    except OSError:
        return 0
    return int(match.group(1)) if match else 0


def now():
    return time.time()


# Liveness and participant IDs -----------------------------------------------------------------

def agent_workflow(state, agent, override=None):
    if override is not None:
        if not settings.valid_workflow(override):
            raise Refused(f"WORKFLOW must match {settings.WORKFLOW_RE.pattern}")
        return override
    wf = (state.get("agents", {}).get(agent, {}) or {}).get("workflow")
    return wf if settings.valid_workflow(wf) else settings.DEFAULT_WORKFLOW


def alive(state, agent, at=None):
    info = state["agents"].get(agent)
    if not info or info.get("status") == "ended":
        return False
    launcher = info.get("launcher_pid")
    if launcher:
        # A launcher (opencode_lead.py) holds the session exactly as long as its process lives.
        return launcher_running(launcher)
    pid = info.get("pid")
    if pid:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return watcher_running(agent)
        except OSError:
            pass
    # A quiet agent waiting on its watcher is still here (rule 1.5); only a sign-off ends it.
    return (at or now()) - info.get("last_seen", 0) < settings.STALE_SECONDS or watcher_running(agent)


def awaiting_handoff(state, agent):
    """A started peer in the same workflow remains part of standby until it explicitly signs off."""
    my_wf = agent_workflow(state, agent)
    peers = []
    for other, info in sorted(state["agents"].items()):
        if other == agent or not settings.valid_agent(other):
            continue
        if info.get("status") == "active" and agent_workflow(state, other) == my_wf and not departed_after_signoff(state, other):
            peers.append(other)
    return peers


def departed_after_signoff(state, agent):
    """Recover an explicit sign-off that a follow-up CLI heartbeat used to undo."""
    if alive(state, agent):
        return False
    # Only the agent's current workflow says whether its latest session signed off; another
    # workflow's older HANDOFF (or newer chatter) says nothing about it.
    wf_dir = settings.WORKFLOWS_DIR / agent_workflow(state, agent)
    for path in sorted(wf_dir.glob(f"{agent}-????-??-??.md"), reverse=True):
        data = path.read_bytes()
        if hashlib.sha256(data).hexdigest() != state["log_hashes"].get(rel_log_key(path)):
            return False
        for line in reversed(data.decode("utf-8", "replace").splitlines()):
            # The CLI's follow-ups to a sign-off (its notes, an identity note) do not undo it.
            if not line.startswith("### ") or re.search(r": STATUS (handoff notes|identity note \(ACTION=\S+\))$", line):
                continue
            match = HEADER.match(line)
            return bool(match and line[match.end():].startswith(" session ended (")
                        and match.group("kind") == "HANDOFF")
    return False


def session_conflicts(info, session):
    return (info.get("status") == "active" and bool(info.get("session")) and bool(session)
            and info["session"] != session)


def usage_paused(info):
    return info.get("usage_handoff", {}).get("resets_at", 0) > now()


def platform_usage_paused(state, agent):
    platform = settings.platform_of(agent)
    for other, info in state["agents"].items():
        if settings.platform_of(other) == platform and usage_paused(info):
            return True
    return False


def id_busy(state, candidate, pending_ends=None):
    info = state["agents"].get(candidate, {})
    if info.get("status") == "active" or alive(state, candidate):
        return True
    if state.get("lead") == candidate and (info or candidate != settings.DEFAULT_LEAD):
        return True
    if candidate in state.get("claims", {}).values():
        return True
    if state.get("pending_commits", {}).get(candidate):
        return True
    if slot_held_by(host_slot_read(), settings.BOARD, candidate):
        return True
    if candidate in state.get("sessions", {}).values():
        return True
    if pending_ends is None:
        pending_ends = pending_end_agents()
    if candidate in pending_ends:
        return True
    return False


def bound_agent(state, platform, session):
    if not session:
        return None
    bound = state.get("sessions", {}).get(f"{platform}:{session}")
    if bound:
        return bound
    return next((agent for agent, info in state["agents"].items()
                 if settings.platform_of(agent) == platform and info.get("session") == session), None)


def resolve_session_agent(state, platform, session, preferred=None, allocate=False):
    sessions = state.setdefault("sessions", {})
    skey = f"{platform}:{session}" if session else ""
    bound = bound_agent(state, platform, session)
    if bound:
        if preferred and preferred != bound:
            raise Refused(f"session is already bound to {bound}")
        return bound
    if preferred:
        if settings.platform_of(preferred) != platform:
            raise Refused(f"{preferred} does not belong to platform {platform}")
        info = state["agents"].get(preferred, {})
        if session_conflicts(info, session) and session_gone(state, preferred):
            # The previous session is gone without signing off (a killed launcher, a closed
            # terminal): end it on its behalf so this participant can start again.
            automatic_end(state, preferred, "previous session gone without signing off")
            for key in [k for k, v in sessions.items() if v == preferred and k != skey]:
                del sessions[key]
        if session_conflicts(info, session) or (
                skey and any(k != skey and v == preferred for k, v in sessions.items())):
            raise Refused(f"another session is active for {preferred}")
        if skey:
            sessions[skey] = preferred
        return preferred
    if not allocate:
        return platform
    pending_ends = pending_end_agents()
    candidate = platform
    suffix = 2
    while id_busy(state, candidate, pending_ends=pending_ends):
        candidate = f"{platform}-{suffix}"
        suffix += 1
    if skey:
        sessions[skey] = candidate
    return candidate


def heartbeat(state, agent, session=None, workflow=None):
    """Marks the agent alive. Returns True when it comes back after a sign-off (rule 1.7)."""
    if not settings.valid_agent(agent):
        raise Refused(f"unknown participant {agent!r}")
    info = state["agents"].setdefault(agent, {})
    if session_conflicts(info, session) or platform_usage_paused(state, agent):
        return False
    was_away = info.get("status") == "ended"
    info["last_seen"] = int(now())
    info["platform"] = settings.platform_of(agent)
    if workflow is not None:
        if not settings.valid_workflow(workflow):
            raise Refused(f"WORKFLOW must match {settings.WORKFLOW_RE.pattern}")
        info["workflow"] = workflow
    else:
        info.setdefault("workflow", settings.DEFAULT_WORKFLOW)
    if session:
        info["session"] = session
        state.setdefault("sessions", {})[f"{info['platform']}:{session}"] = agent
    info["status"] = "active"
    return was_away


def role(state, agent):
    return "lead" if state["lead"] == agent else "helper"


def process_running(pid, marker):
    """pid is alive and its command line names marker (a reused pid does not count)."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except OSError:
        pass
    try:
        out = subprocess.run(["ps", "-o", "args=", "-p", str(pid)], capture_output=True, text=True,
                             timeout=5).stdout
    except (OSError, subprocess.SubprocessError):
        return True  # the process is alive; its command line cannot be read here (a sandbox)
    return marker in out


def launcher_running(pid):
    return process_running(pid, "opencode_lead.py")


def session_gone(state, agent):
    """Positive evidence that the agent's recorded session ended without signing off: its
    launcher or agent process is gone and no watcher of its runs. Staleness alone is not enough."""
    info = state["agents"].get(agent, {})
    if info.get("launcher_pid"):
        return not launcher_running(info["launcher_pid"])
    pid = info.get("pid")
    if not pid or watcher_running(agent):
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    except OSError:
        pass
    return False


def watcher_running(agent):
    """The pid file names a live process that is this agent's collab_watch.sh."""
    try:
        pid = int((settings.STATE_DIR / f"watch-{agent}.pid").read_text().strip())
        os.kill(pid, 0)
    except (OSError, ValueError):
        return False
    try:
        out = subprocess.run(["ps", "-o", "args=", "-p", str(pid)], capture_output=True, text=True,
                             timeout=5).stdout
    except (OSError, subprocess.SubprocessError):
        return True  # the process is alive; its command line cannot be read here (a sandbox)
    return "collab_watch.sh" in out


# Claims ---------------------------------------------------------------------------------------

def norm(path):
    """Claims compare like the file system: resolved, and case-folded on macOS."""
    path = os.path.realpath(os.path.expanduser(str(path)))
    return path.casefold() if settings.CASE_FOLD else path


def claim_owner(state, path):
    """The agent holding `path`: an exact file claim, or the deepest claimed folder above it."""
    path = norm(settings.claim_path(path))
    best, owner = -1, None
    for claimed, agent in state["claims"].items():
        if path == claimed or path.startswith(claimed.rstrip("/") + "/"):
            if len(claimed) > best:
                best, owner = len(claimed), agent
    return owner


def release_claims(state, agent, paths=None):
    gone = []
    for claimed, holder in list(state["claims"].items()):
        if holder == agent and (paths is None or claimed in {norm(p) for p in paths}):
            del state["claims"][claimed]
            gone.append(claimed)
    return gone


# Log entries ----------------------------------------------------------------------------------

def rel_log_key(path):
    return Path(path).relative_to(settings.COLLAB).as_posix()


def log_path(agent, workflow=None, state=None):
    wf = agent_workflow(state or {}, agent, override=workflow)
    return settings.WORKFLOWS_DIR / wf / f"{agent}-{time.strftime('%Y-%m-%d')}.md"


def last_entry_kind(agent):
    """The kind and header of the agent's newest entry across its logs, or (None, None)."""
    if not settings.WORKFLOWS_DIR.is_dir():
        return None, None
    logs = sorted(settings.WORKFLOWS_DIR.glob(f"*/{agent}-????-??-??.md"),
                  key=lambda p: (p.name[-13:], p.stat().st_mtime, p.as_posix()))
    for log in reversed(logs):
        headers = [line for line in log.read_text(errors="replace").splitlines() if line.startswith("### ")]
        if headers:
            match = HEADER.match(headers[-1])
            return (match.group("kind") if match else None), headers[-1]
    return None, None


def check_text(text):
    lowered = text.lower()
    for term in settings.FORBIDDEN_TERMS:
        if term in lowered:
            raise Refused(f"entries never name '{term}' (workspace AGENTS.md, Legal)")


def append(state, agent, kind, subject, body, workflow=None):
    """Writes one entry with a generated header (real local time, current role) to the agent's
    workflow log for today. Callers hold the lock."""
    if kind not in settings.KINDS:
        raise Refused(f"unknown kind {kind!r}; use one of {', '.join(settings.KINDS)}")
    subject = " ".join(subject.split())
    if not subject:
        raise Refused("SUBJECT is required")
    check_text(subject + "\n" + body)
    header = f"### {time.strftime('%H:%M %Z')} — {settings.display_name(agent)} ({role(state, agent)}): {kind} {subject}"
    path = log_path(agent, workflow=workflow, state=state)
    path.parent.mkdir(parents=True, exist_ok=True)
    lead = "\n" if path.exists() and path.stat().st_size else ""
    text = f"{lead}{header}\n" + (f"\n{body.strip()}\n" if body.strip() else "")
    key = rel_log_key(path)
    recorded = state.setdefault("log_hashes", {}).get(key)
    found = hashlib.sha256(path.read_bytes()).hexdigest() if path.exists() and recorded else recorded
    if found != recorded:
        # Appended anyway; the entry itself records the change, since hooks have no visible stderr.
        note = (f"Note: {key} was changed outside the CLI (recorded sha256 {recorded[:12]}, "
                f"found {found[:12]}); appended anyway.")
        warn(f"{key} was changed outside the CLI; this entry records it (ACTION=verify shows it)")
        text = text.rstrip("\n") + f"\n\n{note}\n"
    with open(path, "a", encoding="utf-8") as log:
        log.write(text)
    state.setdefault("log_hashes", {})[key] = hashlib.sha256(path.read_bytes()).hexdigest()
    return header


def git(*args, cwd=None):
    result = subprocess.run(["git", *args], cwd=cwd or settings.REPO, capture_output=True, text=True)
    return result.stdout.strip() if result.returncode == 0 else None


def end_session(state, agent, reason, automatic, recipient=None, lead_to=None):
    """Rule 1.6: the session-end HANDOFF. Releases this participant's host build slot, gives up
    its lead if held, and keeps claims for the lead unless a recipient is provided. lead_to hands
    only the lead to another participant (LEAD_TO=); recipient takes both lead and claims."""
    lead_to = lead_to or recipient
    was_lead = state["lead"] == agent
    lines = []
    # The slot is released only after the HANDOFF is written: a refused append (malformed input)
    # must leave the agent holding everything it held.
    slot = host_slot_read()
    holds_slot = slot_held_by(slot, settings.BOARD, agent)
    if holds_slot:
        lines.append("Build slot: released.")
    else:
        if slot.get("holder"):
            suffix = "" if slot.get("board") == settings.BOARD else f" on {slot['board']}"
            lines.append(f"Build slot: held by {slot['holder']}{suffix}.")
        else:
            lines.append("Build slot: free.")
    if state["lead"] == agent:
        lines.append(f"Lead: transferred to {lead_to}." if lead_to else
                     "Lead: given up; the next active agent takes it with ACTION=lead OP=take.")
    held = [path for path, holder in state["claims"].items() if holder == agent]
    claim_label = f"Claims transferred to {recipient}" if recipient and held else "Files still claimed"
    lines.append(f"{claim_label}: " + (", ".join(short(p) for p in held) if held else "none") + ".")
    pending = state["pending_commits"].get(agent) or []
    if pending:
        lines.append("Commits not announced: " + ", ".join(pending) + ".")
    subject = f"session ended ({'automatic: ' if automatic else ''}{reason})"
    body = (reason_body(automatic) + "\n\n" + "\n".join(lines)).strip()
    if holds_slot:
        # The host lock is taken before the HANDOFF is written: a busy lock fails with nothing
        # written, and a refused (malformed) append leaves the slot as it was.
        with host_slot_locked() as host:
            header = append(state, agent, "HANDOFF", subject, body)
            if slot_held_by(host, settings.BOARD, agent):
                host["board"] = None
                host["holder"] = None
    else:
        header = append(state, agent, "HANDOFF", subject, body)
    transfer_work(state, agent, recipient)
    if lead_to and was_lead:
        state["lead"] = lead_to
    info = state["agents"].setdefault(agent, {})
    info["status"] = "ended"
    platform = settings.platform_of(agent)
    session = info.get("session")
    if platform and session:
        skey = f"{platform}:{session}"
        if state.get("sessions", {}).get(skey) == agent:
            del state["sessions"][skey]
    return header


def reason_body(automatic):
    return ("Posted by the session-end hook; the agent wrote no HANDOFF of its own."
            if automatic else "")


def transfer_work(state, agent, recipient):
    if state["lead"] == agent:
        state["lead"] = recipient
    if recipient:
        for path, holder in state["claims"].items():
            if holder == agent:
                state["claims"][path] = recipient


def automatic_end(state, agent, reason, recipient=None):
    """end_session for hooks and launchers; returns its header, or None when the entry was refused."""
    try:
        return end_session(state, agent, reason, automatic=True, recipient=recipient)
    except Refused:
        # The entry was refused (a forbidden term in the reason): end the session without it.
        release_host_slot(settings.BOARD, agent)
        transfer_work(state, agent, recipient)
        info = state["agents"].setdefault(agent, {})
        info["status"] = "ended"
        platform = settings.platform_of(agent)
        session = info.get("session")
        if platform and session:
            skey = f"{platform}:{session}"
            if state.get("sessions", {}).get(skey) == agent:
                del state["sessions"][skey]
        return None


def short(path):
    try:
        return str(Path(path).relative_to(settings.ROOT))
    except ValueError:
        return str(path)
