#!/usr/bin/env python3
"""Validation stamps (rule 4.1: commit only validated work).

  ACTION=begin   (validate.sh, before the checks) fingerprints the current working tree
  ACTION=finish  (validate.sh, after they pass) keeps the fingerprint as the stamp if the tree did
                 not change meanwhile
  ACTION=check   (pre-commit, agents only) every staged non-doc file must be exactly what was
                 validated, on the same HEAD
  ACTION=where   prints the checkout these act on: the caller's, else the board's primary one

A fingerprint is HEAD plus the blob of every non-doc file that differs from HEAD.
"""
import hashlib
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import settings  # noqa: E402


def stamp_path(checkout, kind):
    key = hashlib.sha256(os.fsencode(checkout)).hexdigest()[:16]
    return settings.STATE_DIR / f"validate-{key}-{kind}.json"


def git(checkout, *args, stdin=None):
    result = subprocess.run(["git", *args], cwd=checkout, input=stdin, capture_output=True, text=True)
    if result.returncode != 0:
        raise SystemExit(f"git {' '.join(args)} failed: {result.stderr.strip()}")
    return result.stdout


def is_doc(path):
    return path.endswith(settings.DOC_SUFFIXES) or os.path.basename(path) in settings.DOC_NAMES


def fingerprint(checkout):
    head = git(checkout, "rev-parse", "HEAD").strip()
    entries = git(checkout, "status", "--porcelain", "-z", "--no-renames", "--untracked-files=all").split("\0")
    changed = sorted({e[3:] for e in entries if len(e) > 3 and not is_doc(e[3:])})
    present = [p for p in changed if os.path.exists(checkout / p)]
    blobs = git(checkout, "hash-object", "--stdin-paths", stdin="\n".join(present) + "\n").split() if present else []
    files = dict(zip(present, blobs))
    files.update({p: "deleted" for p in changed if p not in files})
    return {"head": head, "files": files}


def staged(checkout):
    names = [n for n in git(checkout, "diff", "--cached", "--name-only", "-z", "--no-renames").split("\0") if n]
    out = {}
    for name in names:
        if is_doc(name):
            continue
        line = git(checkout, "ls-files", "-s", "--", name).strip()
        out[name] = line.split()[1] if line else "deleted"
    return out


def write_record(path, value):
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as handle:
        temporary = Path(handle.name)
        try:
            json.dump(value, handle)
            handle.close()
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)


def check(checkout):
    wanted = staged(checkout)
    if not wanted:
        return 0
    try:
        stamp = json.loads(stamp_path(checkout, "stamp").read_text())
    except (OSError, ValueError):
        stamp = {"head": None, "files": {}}
    head = git(checkout, "rev-parse", "HEAD").strip()
    stale = [p for p, blob in wanted.items() if stamp["files"].get(p) != blob]
    if stamp["head"] != head or stale:
        if stamp["head"] is None:
            what = "no validation stamp for this checkout"
        elif stamp["head"] != head:
            what = "HEAD moved since the last validation"
        else:
            what = "not validated as staged: " + ", ".join(stale[:8])
        instructions = ("Run AgentsPlayground/misc_scripts/validate.sh" if settings.HL2_WORKSPACE
                        else "Run your validation checks between stamp.py begin and finish")
        print(f"Collab rules (4.1): commit only validated code; {what}. "
              f"{instructions} after your last code change, then commit.", file=sys.stderr)
        return 1
    return 0


def main():
    if "--help" in sys.argv[1:]:
        print(__doc__.strip())
        return 0
    checkout, board = settings.checkout_for(os.getcwd())
    requested = os.environ.get("BOARD")
    if board is not None and requested and requested != board.name:
        print(f"validate from the requested board's checkout ({requested})", file=sys.stderr)
        return 1
    if board is None:
        board = settings.resolve_board(explicit=requested)
        checkout = board.repo
    settings.select_board(board)
    action = os.environ.get("ACTION", "")
    settings.STATE_DIR.mkdir(parents=True, exist_ok=True)
    if action == "begin":
        write_record(stamp_path(checkout, "pending"), fingerprint(checkout))
        return 0
    if action == "finish":
        try:
            before = json.loads(stamp_path(checkout, "pending").read_text())
        except (OSError, ValueError):
            print("validation stamp: no begin record; no stamp written")
            return 0
        if fingerprint(checkout) != before:
            print("validation stamp: the tree changed during validation; no stamp written")
            return 0
        write_record(stamp_path(checkout, "stamp"), before)
        stamp_path(checkout, "pending").unlink(missing_ok=True)
        print(f"validation stamp: {len(before['files'])} changed file(s) on {before['head'][:8]}")
        return 0
    if action == "check":
        return check(checkout)
    if action == "where":
        print(checkout)
        return 0
    print(__doc__, file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
