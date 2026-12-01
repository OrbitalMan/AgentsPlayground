#!/usr/bin/env python3
"""Git-side backstop for the collab rules, for every agent whatever its own hooks do.

  HOOK=pre-commit python3 githook.py   validated code only; only your own or unassigned files
  HOOK=pre-push   python3 githook.py   agents never push (Stan's decision, 2026-11-29)

Stan's own commits and pushes pass: only sessions that look like an agent are checked.
"""
import os
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import settings  # noqa: E402
import state as st  # noqa: E402


def agent():
    name = os.environ.get("COLLAB_AGENT", "")
    if name in settings.AGENTS:
        return name
    if os.environ.get("CLAUDECODE"):
        return "claude"
    if os.environ.get("CODEX_THREAD_ID") or os.environ.get("CODEX_TOOL_CALL_ID"):
        return "codex"
    if any(key.startswith(("ANTIGRAVITY", "AGY_")) for key in os.environ):
        return "antigravity"
    return None


def toplevel():
    out = subprocess.run(["git", "rev-parse", "--show-toplevel"], capture_output=True, text=True)
    return os.path.realpath(out.stdout.strip()) if out.returncode == 0 else ""


def pre_commit(who):
    if toplevel() != os.path.realpath(settings.REPO):
        return 0
    check = subprocess.run([sys.executable, os.path.join(os.path.dirname(__file__), "stamp.py")],
                           env={**os.environ, "ACTION": "check"})
    if check.returncode:
        return check.returncode
    names = subprocess.run(["git", "diff", "--cached", "--name-only", "-z"], capture_output=True,
                           text=True).stdout.split("\0")
    state = st.read()
    refused = []
    for name in filter(None, names):
        path = os.path.realpath(settings.REPO / name)
        owner = st.claim_owner(state, path)
        if owner and owner != who:
            refused.append(f"{name} (claimed by {owner})")
        elif not owner and state["lead"] != who:
            refused.append(f"{name} (not assigned to you)")
    if refused:
        print("Collab rules (3.1, 4.3): stage only your own files: " + ", ".join(refused[:10]), file=sys.stderr)
        return 1
    return 0


def main():
    who = agent()
    if who is None:
        return 0
    hook = os.environ.get("HOOK", "")
    if hook == "pre-push":
        print("Collab rules (4.1): agents never push; Stan pushes himself.", file=sys.stderr)
        return 1
    if hook == "pre-commit":
        return pre_commit(who)
    return 0


if __name__ == "__main__":
    sys.exit(main())
