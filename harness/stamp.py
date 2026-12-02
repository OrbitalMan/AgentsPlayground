#!/usr/bin/env python3
"""Validation stamps (rule 4.1: commit only validated work).

  ACTION=begin   (validate.sh, before the checks) fingerprints the hl2-rs working tree
  ACTION=finish  (validate.sh, after they pass) keeps the fingerprint as the stamp if the tree did
                 not change meanwhile
  ACTION=check   (pre-commit, agents only) every staged non-doc file must be exactly what was
                 validated, on the same HEAD

A fingerprint is HEAD plus the blob of every non-doc file that differs from HEAD.
"""
import json
import os
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import settings  # noqa: E402

def pending_path():
    return settings.STATE_DIR / "validate-pending.json"


def stamp_path():
    return settings.STATE_DIR / "validate-stamp.json"


def git(*args, stdin=None):
    result = subprocess.run(["git", *args], cwd=settings.REPO, input=stdin, capture_output=True, text=True)
    if result.returncode != 0:
        raise SystemExit(f"git {' '.join(args)} failed: {result.stderr.strip()}")
    return result.stdout


def is_doc(path):
    return path.endswith(settings.DOC_SUFFIXES) or os.path.basename(path) in settings.DOC_NAMES


def fingerprint():
    head = git("rev-parse", "HEAD").strip()
    entries = git("status", "--porcelain", "-z", "--no-renames", "--untracked-files=all").split("\0")
    changed = sorted({e[3:] for e in entries if len(e) > 3 and not is_doc(e[3:])})
    present = [p for p in changed if os.path.exists(settings.REPO / p)]
    blobs = git("hash-object", "--stdin-paths", stdin="\n".join(present) + "\n").split() if present else []
    files = dict(zip(present, blobs))
    files.update({p: "deleted" for p in changed if p not in files})
    return {"head": head, "files": files}


def staged():
    names = [n for n in git("diff", "--cached", "--name-only", "-z", "--no-renames").split("\0") if n]
    out = {}
    for name in names:
        if is_doc(name):
            continue
        line = git("ls-files", "-s", "--", name).strip()
        out[name] = line.split()[1] if line else "deleted"
    return out


def main():
    if "--help" in sys.argv[1:]:
        print(__doc__.strip())
        return 0
    board = settings.resolve_board(explicit=os.environ.get("BOARD") or None, cwd=os.getcwd())
    settings.select_board(board)
    action = os.environ.get("ACTION", "")
    settings.STATE_DIR.mkdir(parents=True, exist_ok=True)
    if action == "begin":
        pending_path().write_text(json.dumps(fingerprint()))
        return 0
    if action == "finish":
        try:
            before = json.loads(pending_path().read_text())
        except (OSError, ValueError):
            print("validation stamp: no begin record; no stamp written")
            return 0
        if fingerprint() != before:
            print("validation stamp: the tree changed during validation; no stamp written")
            return 0
        stamp_path().write_text(json.dumps(before))
        pending_path().unlink(missing_ok=True)
        print(f"validation stamp: {len(before['files'])} changed file(s) on {before['head'][:8]}")
        return 0
    if action == "check":
        wanted = staged()
        if not wanted:
            return 0
        try:
            stamp = json.loads(stamp_path().read_text())
        except (OSError, ValueError):
            stamp = {"head": None, "files": {}}
        head = git("rev-parse", "HEAD").strip()
        stale = [p for p, blob in wanted.items() if stamp["files"].get(p) != blob]
        if stamp["head"] != head or stale:
            what = "HEAD moved since the last validation" if stamp["head"] != head else \
                "not validated as staged: " + ", ".join(stale[:8])
            instructions = ("Run AgentsPlayground/misc_scripts/validate.sh" if settings.HL2_WORKSPACE
                            else "Run your validation checks between stamp.py begin and finish")
            print(f"Collab rules (4.1): commit only validated code; {what}. "
                  f"{instructions} after your last code change, then commit.", file=sys.stderr)
            return 1
        return 0
    print(__doc__, file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
