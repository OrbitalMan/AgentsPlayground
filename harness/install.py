#!/usr/bin/env python3
"""Installs agent hooks and Git hooks for the configured repository.

  python3 harness/install.py              lists what would change
  CONFIRM=1 python3 harness/install.py    writes it, keeping backups under local/hook-backups/
  REMOVE=1 [CONFIRM=1] ...                                takes the collab entries out again

Only collab hooks and the collab usage status line are managed.
"""
import json
import os
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import settings  # noqa: E402

HOOK = settings.HARNESS / "hook.py"
HOME = Path.home()
LEGACY_HARNESS = settings.PLAYGROUND / "collab"
LEGACY_PREFIX_RULES = (
    '# Collab rules: agents never push (Stan, 2026-11-29). Prefix rules only; the hooks do the rest.\n'
    'prefix_rule(pattern=["git", "push"], decision="forbidden",\n'
    '            justification="Agents never push; Stan pushes himself.",\n'
    '            match=[["git", "push", "origin", "main"]], not_match=[["git", "status"]])\n'
)
SHELL_HEADER = "#!/usr/bin/env bash\n"
HOOK_BLOCK = re.compile(
    r"^# collab-begin(?: \((?:created|AgentsPlayground/(?:collab|harness)/install\.py)\))?\n"
    r".*?^# collab-end\n", re.M | re.S)
LEGACY_PUSH = (
    SHELL_HEADER
    + "# Local only (not part of the repository): agents never push (collab rule 4.1);\n"
    + "# Stan's own pushes pass. Installed by the workspace collab harness.\n"
    + 'GUARD="$(git rev-parse --show-toplevel)/../AgentsPlayground/collab/githook.py"\n'
    + '[ -f "$GUARD" ] || exit 0\nHOOK=pre-push exec python3 "$GUARD"\n'
)


def interpreter():
    """An absolute Python 3.10+ for Git hooks. GUI Git clients (SourceTree, Fork) run hooks with a
    minimal PATH where `python3` is the system 3.9, which cannot import the harness. The stable
    PATH link (e.g. /opt/homebrew/bin/python3) is kept when it is this interpreter, so upgrades
    of the versioned path do not break the hooks."""
    found = shutil.which("python3")
    if found and os.path.realpath(found) == os.path.realpath(sys.executable):
        return found
    return sys.executable


def cmd(agent):
    return f"AGENT={agent} python3 {shlex.quote(str(HOOK))}"


def handler(agent, timeout=20):
    return {"type": "command", "command": cmd(agent), "timeout": timeout}


def claude_hooks():
    h = handler("claude")
    return {
        "PreToolUse": [{"matcher": "Bash|Edit|Write|MultiEdit|NotebookEdit|Monitor", "hooks": [h]}],
        "PostToolUse": [{"matcher": "Bash", "hooks": [h]}],
        "Stop": [{"hooks": [h]}],
        "SessionStart": [{"hooks": [h]}],
        "SessionEnd": [{"hooks": [handler("claude", 10)]}],
        "StopFailure": [{"matcher": "rate_limit", "hooks": [h]}],
        "UserPromptSubmit": [{"hooks": [h]}],
    }


def codex_hooks():
    h = handler("codex")
    return {
        # Every tool: the desktop app's shell is `exec` (code mode), not Bash.
        "PreToolUse": [{"matcher": ".*", "hooks": [h]}],
        "PostToolUse": [{"matcher": ".*", "hooks": [h]}],
        "Stop": [{"hooks": [h]}],
        "SessionStart": [{"hooks": [h]}],
        "SessionEnd": [{"hooks": [handler("codex", 3)]}],
        "UserPromptSubmit": [{"hooks": [h]}],
    }


def antigravity_hooks():
    h = handler("antigravity")
    return {"collab": {
        "PreToolUse": [{"matcher": "*", "hooks": [h]}],
        "PostToolUse": [{"matcher": "run_command", "hooks": [h]}],
        "SessionStart": [h],
        "PreInvocation": [h],
        "Stop": [h],
    }}


def ours(entry):
    if not isinstance(entry, dict):
        return False
    command = entry.get("command")
    if not isinstance(command, str):
        return False
    try:
        args = shlex.split(command)
    except ValueError:
        return False
    return (len(args) == 3 and args[0] in {f"AGENT={agent}" for agent in settings.AGENTS}
            and args[1] == "python3" and Path(args[2]) in (HOOK, LEGACY_HARNESS / "hook.py"))


def merge_event_lists(existing, wanted, remove):
    out = dict(existing)
    for event in dict.fromkeys([*existing, *wanted]):
        kept = []
        for entry in existing.get(event, []):
            if ours(entry):
                continue
            handlers = entry.get("hooks") if isinstance(entry, dict) else None
            if isinstance(handlers, list):
                remaining = [handler for handler in handlers if not ours(handler)]
                if handlers and not remaining:
                    continue
                entry = {**entry, "hooks": remaining}
            kept.append(entry)
        if not remove:
            kept.extend(wanted.get(event, []))
        if kept or (event in existing and not existing[event]):
            out[event] = kept
        else:
            out.pop(event, None)
    return out


def read_json(path):
    try:
        data = json.loads(path.read_text()) if path.exists() else {}
    except ValueError as error:
        raise SystemExit(f"{path} is not valid JSON; fix it by hand first") from error
    if not isinstance(data, dict):
        raise SystemExit(f"{path}: expected a JSON object")
    return data


def usage_statusline(data, remove):
    entry = data.get("statusLine")
    wanted = {"type": "command", "command": f"python3 {shlex.quote(str(settings.HARNESS / 'usage.py'))}"}
    legacy = {"type": "command", "command": f"python3 {shlex.quote(str(LEGACY_HARNESS / 'usage.py'))}"}
    if remove:
        if entry in (wanted, legacy):
            data.pop("statusLine")
    elif "statusLine" not in data or entry == legacy:
        data["statusLine"] = wanted


def config_change(path, key, wanted, remove, statusline=False):
    data = read_json(path)
    original = dict(data)
    existing = data.get(key, {})
    if not isinstance(existing, dict):
        raise SystemExit(f"{path}: expected an object at {key}")
    merged = merge_event_lists(existing, wanted, remove)
    if merged != existing:
        if merged:
            data[key] = merged
        else:
            data.pop(key, None)
    if statusline:
        usage_statusline(data, remove)
    return (path, json.dumps(data, indent=2) + "\n", None) if data != original else None


def hook_change(path, remove):
    old = path.read_text() if path.exists() else None
    created = old is None or old == LEGACY_PUSH or (
        old is not None and old.startswith(SHELL_HEADER + "# collab-begin (created)\n"))
    if created:
        base = HOOK_BLOCK.sub("", old, count=1) if old and old != LEGACY_PUSH else SHELL_HEADER
    else:
        base = HOOK_BLOCK.sub("", old, count=1)
    if remove:
        replacement = None if created and base == SHELL_HEADER else base
    else:
        header, newline, body = base.partition("\n")
        if not newline or not re.fullmatch(r"#!\s*(?:/usr/bin/env\s+|/\S*/)(?:bash|sh|zsh|dash|ksh)(?:\s.*)?", header):
            raise SystemExit(f"{path}: existing hook uses an unfamiliar interpreter")
        if old is not None and not os.access(path, os.X_OK):
            raise SystemExit(f"{path}: existing hook is disabled")
        marker = " (created)" if created else ""
        guard = shlex.quote(str(settings.HARNESS / "githook.py"))
        python = shlex.quote(interpreter())
        block = f"# collab-begin{marker}\nHOOK={path.name} {python} {guard} || exit $?\n# collab-end\n"
        replacement = header + newline + block + body
    return (path, replacement, 0o755) if replacement != old else None


def git_hook_dir(board):
    if board.common_dir is None:
        raise SystemExit(f"{board.repo}: board requires a Git checkout")
    hooks = board.common_dir / "hooks"
    configured = subprocess.check_output(
        ["git", "rev-parse", "--path-format=absolute", "--git-path", "hooks"],
        cwd=board.repo, text=True).strip()
    if Path(configured).resolve() != hooks.resolve():
        raise SystemExit(f"{board.repo} uses a custom Git hook path. Integrate the hooks there explicitly.")
    return hooks


def plan(remove, home=None, hooks=None):
    home = HOME if home is None else home
    hook_dirs = [hooks] if hooks is not None else [git_hook_dir(board) for board in settings.BOARDS.values()]
    changes = [
        config_change(home / ".claude" / "settings.json", "hooks", claude_hooks(), remove, statusline=True),
        config_change(home / ".codex" / "hooks.json", "hooks", codex_hooks(), remove),
        config_change(home / ".gemini" / "config" / "hooks.json", "collab", antigravity_hooks()["collab"], remove),
    ]
    path = home / ".codex" / "rules" / "collab.rules"
    existing = path.read_text() if path.exists() else None
    # Clean up the old global rule on explicit removal. New installs enforce Git policy through
    # the workspace-scoped adapter and the repository hook.
    if remove and existing == LEGACY_PREFIX_RULES:
        changes.append((path, None, None))
    for directory in hook_dirs:
        changes.extend(hook_change(directory / name, remove) for name in ("pre-commit", "pre-push"))
    planned = [change for change in changes if change is not None]
    for path, _, _ in planned:
        if path.is_symlink() or path.resolve() != path.absolute():
            raise SystemExit(f"{path}: refusing to change a symlinked destination")
    return planned


def apply(changes, stamp, backup_root=None):
    # Back up every existing destination before changing any of them.
    backup_root = settings.HOOK_BACKUPS if backup_root is None else backup_root
    for path, _, _ in changes:
        if path.exists():
            backup = backup_root / stamp / path.relative_to(path.anchor)
            backup.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            shutil.copy2(path, backup)
    for path, new, default_mode in changes:
        if new is None:
            path.unlink(missing_ok=True)
            continue
        mode = stat.S_IMODE(path.stat().st_mode) if path.exists() else default_mode or 0o600
        path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as output:
            temporary = Path(output.name)
            try:
                output.write(new)
                output.close()
                temporary.chmod(mode)
                temporary.replace(path)
            finally:
                temporary.unlink(missing_ok=True)


def main():
    if "--help" in sys.argv[1:]:
        print(__doc__.strip())
        return
    remove, confirm = os.environ.get("REMOVE") == "1", os.environ.get("CONFIRM") == "1"
    changes = plan(remove)
    for path, new, _ in changes:
        verb = "Remove" if new is None else "Update" if path.exists() else "Create"
        print(f"{verb} {path}")
    if confirm:
        apply(changes, f"{time.strftime('%Y%m%d-%H%M%S')}-{time.time_ns()}")
    if not confirm:
        print("\n(dry run: set CONFIRM=1 to write)")


if __name__ == "__main__":
    main()
