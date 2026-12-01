"""The collab state file (lead, build slot, claims, acknowledgements, liveness) and the log writer.

Every change goes through `locked()`, which holds an exclusive lock on the state for the whole
read-modify-write, so the CLI, the hooks and the git hooks of several agents never interleave.
"""
import contextlib
import hashlib
import fcntl
import json
import os
import re
import subprocess
import tempfile
import time
from pathlib import Path

import settings

LOG_NAME = re.compile(r"^(?P<agent>[a-z]+)-\d{4}-\d{2}-\d{2}\.md$")
HEADER = re.compile(r"^### \d{2}:\d{2} \S+ — (?P<name>\w+) \((?P<role>lead|helper)\): (?P<kind>[A-Z]+)\b")


class Refused(Exception):
    """A request the rules do not allow; the message says what to do instead."""


def empty():
    return {"lead": settings.DEFAULT_LEAD, "slot": None, "claims": {}, "agents": {}, "acks": {},
            "pending_commits": {}, "heads": {}, "seen": {}, "log_hashes": {}}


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
        os.replace(path, path.with_suffix(".bak"))
    os.replace(temporary, path)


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


def reconcile_session_ends(state):
    processed = []
    for pending in settings.STATE_DIR.glob("session-end-*.pending"):
        try:
            event = json.loads(pending.read_text())
            agent, session, reason = (event[key] for key in ("agent", "session", "reason"))
        except (OSError, ValueError, KeyError, TypeError):
            continue
        if agent not in settings.AGENTS:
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


# Liveness -------------------------------------------------------------------------------------

def alive(state, agent, at=None):
    info = state["agents"].get(agent)
    if not info or info.get("status") == "ended":
        return False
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
    """A started peer remains part of standby until it explicitly signs off."""
    return [other for other in settings.AGENTS if other != agent
            and state["agents"].get(other, {}).get("status") == "active"
            and not departed_after_signoff(state, other)]


def departed_after_signoff(state, agent):
    """Recover an explicit sign-off that a follow-up CLI heartbeat used to undo."""
    if alive(state, agent):
        return False
    for path in sorted(settings.COLLAB.glob(f"{agent}-????-??-??.md"), reverse=True):
        data = path.read_bytes()
        if hashlib.sha256(data).hexdigest() != state["log_hashes"].get(path.name):
            return False
        for line in reversed(data.decode("utf-8", "replace").splitlines()):
            if not line.startswith("### ") or line.endswith(": STATUS handoff notes"):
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


def heartbeat(state, agent, session=None):
    """Marks the agent alive. Returns True when it comes back after a sign-off (rule 1.7)."""
    info = state["agents"].setdefault(agent, {})
    if session_conflicts(info, session) or usage_paused(info):
        return False
    was_away = info.get("status") == "ended"
    info["last_seen"] = int(now())
    if session:
        info["session"] = session
    info["status"] = "active"
    return was_away


def role(state, agent):
    return "lead" if state["lead"] == agent else "helper"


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
    path = norm(path)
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

def log_path(agent):
    return settings.COLLAB / f"{agent}-{time.strftime('%Y-%m-%d')}.md"


def last_entry_kind(agent):
    """The kind and header of the agent's newest entry across its logs, or (None, None)."""
    logs = sorted(settings.COLLAB.glob(f"{agent}-????-??-??.md"))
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


def append(state, agent, kind, subject, body):
    """Writes one entry with a generated header (real local time, current role) to the agent's
    own log for today. Callers hold the lock."""
    if kind not in settings.KINDS:
        raise Refused(f"unknown kind {kind!r}; use one of {', '.join(settings.KINDS)}")
    subject = " ".join(subject.split())
    if not subject:
        raise Refused("SUBJECT is required")
    check_text(subject + "\n" + body)
    header = f"### {time.strftime('%H:%M %Z')} — {settings.AGENTS[agent]} ({role(state, agent)}): {kind} {subject}"
    path = log_path(agent)
    lead = "\n" if path.exists() and path.stat().st_size else ""
    text = f"{lead}{header}\n" + (f"\n{body.strip()}\n" if body.strip() else "")
    settings.COLLAB.mkdir(parents=True, exist_ok=True)
    recorded = state.setdefault("log_hashes", {}).get(path.name)
    if path.exists() and recorded and hashlib.sha256(path.read_bytes()).hexdigest() != recorded:
        raise Refused(f"{path.name} was changed outside the CLI; the lead checks it (ACTION=verify) and "
                      f"accepts it with ACTION=verify ACCEPT=1")
    with open(path, "a", encoding="utf-8") as log:
        log.write(text)
    state.setdefault("log_hashes", {})[path.name] = hashlib.sha256(path.read_bytes()).hexdigest()
    return header


def git(*args, cwd=None):
    result = subprocess.run(["git", *args], cwd=cwd or settings.REPO, capture_output=True, text=True)
    return result.stdout.strip() if result.returncode == 0 else None


def end_session(state, agent, reason, automatic, recipient=None):
    """Rule 1.6: the session-end HANDOFF. Releases the build slot, gives up the lead, keeps the
    claims for the lead to reassign unless a recipient is provided."""
    lines = []
    if state["slot"] == agent:
        state["slot"] = None
        lines.append("Build slot: released.")
    else:
        lines.append(f"Build slot: {'held by ' + state['slot'] if state['slot'] else 'free'}.")
    if state["lead"] == agent:
        lines.append(f"Lead: transferred to {recipient}." if recipient else
                     "Lead: given up; the next active agent takes it with ACTION=lead OP=take.")
    held = [path for path, holder in state["claims"].items() if holder == agent]
    claim_label = f"Claims transferred to {recipient}" if recipient and held else "Files still claimed"
    lines.append(f"{claim_label}: " + (", ".join(short(p) for p in held) if held else "none") + ".")
    pending = state["pending_commits"].get(agent) or []
    if pending:
        lines.append("Commits not announced: " + ", ".join(pending) + ".")
    subject = f"session ended ({'automatic: ' if automatic else ''}{reason})"
    header = append(state, agent, "HANDOFF", subject, (reason_body(automatic) + "\n\n" + "\n".join(lines)).strip())
    transfer_work(state, agent, recipient)
    state["agents"].setdefault(agent, {})["status"] = "ended"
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
    try:
        end_session(state, agent, reason, automatic=True, recipient=recipient)
    except Refused:
        # If the log was changed outside the CLI, release the state without overwriting it.
        if state["slot"] == agent:
            state["slot"] = None
        transfer_work(state, agent, recipient)
        state["agents"].setdefault(agent, {})["status"] = "ended"


def short(path):
    try:
        return str(Path(path).relative_to(settings.ROOT))
    except ValueError:
        return str(path)
