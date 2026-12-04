#!/usr/bin/env python3
"""Report Claude Code usage and hand off collab work when a quota reaches 95%."""

import json
import os
import sys
import time
from pathlib import Path

import settings
import state as st

THRESHOLD = 95
NOTICE = ("Collab usage handoff is recorded. Post a status note describing any unfinished "
          "work, finish the turn, and resume collab after the usage window resets.")


def limits(agent, values, now):
    if not isinstance(values, dict):
        return []
    if settings.platform_of(agent) == "claude":
        windows, percent = {"five_hour": "five-hour", "seven_day": "seven-day"}, "used_percentage"
    elif values.get("limit_id") in (None, "codex"):
        windows, percent = {"primary": "five-hour", "secondary": "seven-day"}, "used_percent"
    else:
        return []
    hit = []
    for key, window in windows.items():
        value = values.get(key)
        if not isinstance(value, dict):
            continue
        used, reset = value.get(percent), value.get("resets_at")
        if type(used) in (int, float) and type(reset) in (int, float):
            if THRESHOLD <= used <= 100 and now < reset <= now + 8 * 86400:
                hit.append((reset, window, used))
    return hit


def codex_limits(path):
    """Read the latest quota snapshot from the tail, even during a partial append."""
    if not isinstance(path, str) or not path:
        return None
    try:
        with Path(path).open("rb") as log:
            end = log.seek(0, os.SEEK_END)
            size = min(end, 256 * 1024)
            log.seek(end - size)
            lines = log.read(size).splitlines()
            if size < end:
                lines = lines[1:]
    except (OSError, ValueError):
        return None
    for line in reversed(lines):
        if b'"token_count"' not in line or b'"rate_limits"' not in line:
            continue
        try:
            payload = json.loads(line).get("payload")
        except (ValueError, AttributeError):
            continue
        if isinstance(payload, dict) and payload.get("type") == "token_count":
            values = payload.get("rate_limits")
            if isinstance(values, dict) and values.get("limit_id") in (None, "codex"):
                return values
    return None


def handoff(agent, session, values):
    hit = limits(agent, values, time.time())
    if not hit or not session:
        return False
    reset, window, used = max(hit)
    with st.locked(timeout=1) as state:
        agent = st.bound_agent(state, settings.platform_of(agent), session)
        if agent is None:
            return False
        info = state["agents"].get(agent, {})
        if st.platform_usage_paused(state, agent):
            return True
        if info.get("status") != "active":
            return False
        platform = settings.platform_of(agent)
        peers = [other for other in state["agents"]
                 if settings.platform_of(other) != platform and st.alive(state, other)]
        recipient = max(peers, key=lambda peer: state["agents"][peer].get("last_seen", 0), default=None)
        deadline = time.strftime("%Y-%m-%d %H:%M %Z", time.localtime(reset))
        reason = f"{window} usage at {used:g}%, resets {deadline}"
        for participant, pinfo in list(state["agents"].items()):
            if settings.platform_of(participant) == platform and pinfo.get("status") == "active":
                st.automatic_end(state, participant, reason, recipient=recipient)
        info["usage_handoff"] = {"window": window, "resets_at": reset}
        return True


def handoff_everywhere(agent, session, values):
    """handoff() on every board, since one session can be bound on several; handoff() itself
    skips boards where it is not."""
    handed = False
    for board in settings.BOARDS.values():
        with settings.board_scope(board):
            try:
                handed = handoff(agent, session, values) or handed
            except (OSError, TimeoutError, st.Corrupt):
                continue  # one unreadable board does not stop the handoff on the others
    return handed


def main():
    try:
        data = json.load(sys.stdin)
        if not isinstance(data, dict):
            return
        import policy
        workspace = data.get("workspace")
        cwd = (workspace.get("current_dir") if isinstance(workspace, dict) else None) or data.get("cwd")
        values = data.get("rate_limits")
        if not isinstance(values, dict):
            return
        reading = []
        for key, caption in (("five_hour", "5h"), ("seven_day", "7d")):
            window = values.get(key)
            used = window.get("used_percentage") if isinstance(window, dict) else None
            if type(used) in (int, float) and 0 <= used <= 100:
                reading.append(f"{caption} {used:g}%")
        if reading:
            print(" · ".join(reading))
        if isinstance(cwd, str) and cwd:
            board = settings.resolve_board(cwd=cwd)
            with settings.board_scope(board):
                _, repo_board = settings.checkout_for(cwd)
                in_scope = repo_board == board or any(policy.under(cwd, root) for root in settings.SCOPE_ROOTS)
                if in_scope and handoff_everywhere("claude", data.get("session_id"), values):
                    print("Collab handoff recorded")
    except (OSError, ValueError, TimeoutError, st.Corrupt):
        pass


if __name__ == "__main__":
    main()
