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


def pre_commit(who, checkout):
    import stamp
    check = stamp.check(checkout)
    if check:
        return check
    names = subprocess.run(["git", "diff", "--cached", "--name-only", "-z"], capture_output=True,
                           text=True).stdout.split("\0")
    state = st.read()
    refused = []
    for name in filter(None, names):
        path = checkout / name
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
    identity = settings.shell_identity()
    if identity is None:
        return 0
    checkout, board = settings.checkout_for(os.getcwd())
    if board is None and os.environ.get("GIT_DIR"):
        # Git's pre-push runs from the Git directory in bare repositories.
        board = next((item for item in settings.BOARDS.values()
                      if item.common_dir and settings.path_key(os.environ["GIT_DIR"]) == settings.path_key(item.common_dir)),
                     None)
    if board is None:
        return 0
    settings.select_board(board)
    hook = os.environ.get("HOOK", "")
    if hook == "pre-push":
        print("Collab rules (4.1): agents never push; Stan pushes himself.", file=sys.stderr)
        return 1
    if hook == "pre-commit":
        who = st.bound_agent(st.read(), *identity)
        if not who:
            print("Collab rules: no participant is bound to this native session on this board.", file=sys.stderr)
            return 1
        return pre_commit(who, checkout)
    return 0


if __name__ == "__main__":
    sys.exit(main())
