#!/usr/bin/env python3
"""Evaluate past workspace shell calls against the collaboration policy without running them.

Optional settings: REPLAY_LIMIT (unique calls per agent, 0 for all), REPLAY_DATE (YYYY-MM-DD),
REPLAY_LABEL (an optional report filename suffix), BOARD, WORKFLOW.
Only fixed vocabulary, counts and redacted command shapes go in the report.
"""

import hashlib
import json
import os
import re
import shlex
import sys
import tempfile
import time
from collections import Counter, defaultdict
from datetime import date, datetime
from pathlib import Path

PLAYGROUND = Path(__file__).resolve().parent
HARNESS = PLAYGROUND / "harness"
SENSITIVE = re.compile(r"token|password|secret|Authorization|api[_-]?key", re.I)
SAFE_WORDS = frozenset("""
    bash sh zsh python python3 git gh cargo rg sed awk cat ls head tail find xargs jq
    pwd date wc stat env sort uniq diff ps pgrep mkdir chmod printf test read
    add commit push status diff log show branch fetch rev-parse ls-files worktree
    check test build version --version --help --short --oneline --locked --release
    --porcelain --no-verify --all -A -m -p -n -l -a -C -c -lc -sb -r -i -- &&
    || ; | > >>
""".split())


def read_records(path):
    with path.open(encoding="utf-8", errors="replace") as source:
        for line in source:
            try:
                record = json.loads(line)
            except ValueError:
                continue
            if isinstance(record, dict):
                yield record


def workspace_cwd(value, default=None):
    if not isinstance(value, str) or not value:
        return default
    path = Path(value)
    path = path.resolve() if path.is_absolute() else (Path(default or REPO) / path).resolve()
    return str(path) if path.is_relative_to(ROOT) else None


def claude_calls(path):
    for record in read_records(path):
        if record.get("type") != "assistant":
            continue
        content = record.get("message", {}).get("content")
        for item in content if isinstance(content, list) else ():
            if item.get("type") == "tool_use" and item.get("name") == "Bash":
                args = item.get("input", {})
                cwd = workspace_cwd(args.get("cwd") or record.get("cwd"), str(REPO))
                if cwd:
                    yield cwd, args.get("command")


def shell_text(command):
    if isinstance(command, list) and all(isinstance(part, str) for part in command):
        if (len(command) >= 3 and Path(command[0]).name in {"bash", "sh", "zsh"}
                and re.fullmatch(r"-[a-z]*c[a-z]*", command[1])):
            return command[2]
        return shlex.join(command)
    return command if isinstance(command, str) else None


def codex_calls(path):
    session_cwd = turn_cwd = None
    for record in read_records(path):
        payload = record.get("payload")
        if not isinstance(payload, dict):
            continue
        kind = record.get("type")
        if kind == "session_meta":
            session_cwd = turn_cwd = workspace_cwd(payload.get("cwd"))
            if session_cwd is None:
                return
        elif kind == "turn_context":
            turn_cwd = workspace_cwd(payload.get("cwd"), session_cwd)
        elif turn_cwd and kind == "event_msg" and payload.get("type") == "item_completed":
            item = payload.get("item", {})
            if item.get("type") == "CommandExecution":
                cwd = workspace_cwd(item.get("cwd"), turn_cwd)
                if cwd:
                    yield cwd, shell_text(item.get("command"))
        elif turn_cwd and kind == "response_item" and payload.get("type") == "function_call":
            if str(payload.get("name", "")).rsplit(".", 1)[-1] not in {"shell", "exec_command"}:
                continue
            try:
                args = json.loads(payload.get("arguments", "{}"))
            except (TypeError, ValueError):
                continue
            if isinstance(args, dict):
                cwd = workspace_cwd(args.get("workdir") or args.get("cwd"), turn_cwd)
                if cwd:
                    yield cwd, shell_text(args.get("cmd") or args.get("command"))


def command_shape(command):
    try:
        lexer = shlex.shlex(command, posix=True, punctuation_chars=True)
        lexer.whitespace_split = True
        lexer.commenters = ""
        parts = list(lexer)
    except ValueError:
        return "[unparseable command redacted]"
    return " ".join(part if part in SAFE_WORDS else "[…]" for part in parts)[:200]


def reason_family(reason):
    reason = reason.casefold()
    families = {
        "Inline Python (workspace rule)": ("no inline python",),
        "Inline interpreter policy": ("that writes files or runs commands",),
        "Dynamic path policy": ("cannot resolve", "computed path", "dynamic path", "dynamic write"),
        "File ownership (rule 3.1)": ("rule 3.1", "claims one of", "holds files claimed"),
        "Build ownership (rule 3.2)": ("build slot", "replay suite is already"),
        "Git push policy": ("never push", "push is forbidden"),
        "Git staging policy": ("stage only", "git add -a", "automatic staging"),
        "Git hook policy": ("bypass", "hookspath", "git hooks"),
        "Opaque shell or command": ("cannot see", "cannot read", "not supported", "unresolved", "opaque",
                                    "subcommand is a variable", "write the command out plainly"),
        "Validation requirements": ("validation", "stamp"),
        "Protected files": ("harness", "read-only", "protected"),
    }
    for family, markers in families.items():
        if any(marker in reason for marker in markers):
            return family
    return "Other denial"


def seed(st):
    with st.locked() as snapshot:
        snapshot.clear()
        snapshot.update(st.empty())
        snapshot["lead"] = "claude"
        snapshot["slot"] = "claude"
        for agent in ("claude", "codex"):
            snapshot["acks"][agent] = 4
            snapshot["agents"][agent] = {"status": "active", "last_seen": int(time.time())}


def replay(agent, files, calls, events, st, limit):
    counts = Counter()
    groups = defaultdict(Counter)
    examples = defaultdict(list)
    seen = set()
    for path in files:
        for cwd, command in calls(path):
            if not isinstance(command, str) or not command.strip():
                continue
            if SENSITIVE.search(command):
                counts["sensitive skipped"] += 1
                continue
            if (cwd, command) in seen:
                counts["duplicates skipped"] += 1
                continue
            if limit and len(seen) >= limit:
                return counts, groups, examples
            seen.add((cwd, command))
            seed(st)
            try:
                decision = events.decide(events.Event(agent=agent, kind="PreToolUse", cwd=cwd, shell=command))
            except Exception as error:
                # A checker crash is a separate result. Its message can contain transcript data.
                prefix = type(error).__name__
                family = "Checker exception"
                counts["checker errors"] += 1
            else:
                if not decision.deny:
                    counts["allowed"] += 1
                    continue
                # Classify the first reason, which also supplies the grouping key.
                first_reason = decision.deny.split(" | ", 1)[0]
                prefix = first_reason[:60]
                family = reason_family(first_reason)
                counts["denied"] += 1
            groups[family][prefix] += 1
            sample = examples[(family, prefix)]
            if len(sample) < 5:
                shape = command_shape(command)
                if shape not in sample:
                    sample.append(shape)
    return counts, groups, examples


def report_agent(agent, result):
    counts, groups, examples = result
    yield f"## {agent.title()}\n"
    yield " | ".join(f"{label}: {counts[label]}" for label in (
        "allowed", "denied", "checker errors", "sensitive skipped", "duplicates skipped")) + "\n"
    for family, prefixes in sorted(groups.items()):
        yield f"### {family} ({prefixes.total()})\n"
        for prefix, count in prefixes.most_common():
            fingerprint = hashlib.sha256(prefix.encode()).hexdigest()[:12]
            yield f"- {fingerprint} · {count}"
            for example in examples[(family, prefix)]:
                yield f"  - `{example}`"
        yield ""


def main():
    if "--help" in sys.argv[1:]:
        print(__doc__.strip())
        return
    global ROOT, REPO
    limit = int(os.environ.get("REPLAY_LIMIT", "0"))
    if limit < 0:
        raise SystemExit("REPLAY_LIMIT must be nonnegative.")
    today = datetime.now().astimezone().date()
    report_day = date.fromisoformat(os.environ.get("REPLAY_DATE", today.isoformat()))
    label = os.environ.get("REPLAY_LABEL", "")
    if label and not re.fullmatch(r"[a-z0-9-]+", label):
        raise SystemExit("REPLAY_LABEL must use lowercase letters, digits, or hyphens.")
    sys.dont_write_bytecode = True
    sys.path.insert(0, str(HARNESS))
    report_root = Path(os.environ.get("COLLAB_DIR") or PLAYGROUND / "collab-logs")
    workflow = os.environ.get("WORKFLOW") or "default"
    board_name = os.environ.get("BOARD") or None
    with tempfile.TemporaryDirectory(prefix="collab-history-") as folder:
        os.environ["COLLAB_DIR"] = folder
        import events
        import settings
        import state as st
        board = settings.resolve_board(explicit=board_name, cwd=os.getcwd())
        settings.select_board(board)
        if not settings.valid_workflow(workflow):
            raise SystemExit("WORKFLOW must be a lowercase workflow slug.")
        ROOT, REPO = settings.ROOT, settings.REPO

        settings.RULES.parent.mkdir(parents=True, exist_ok=True)
        settings.RULES.write_text("# Replay fixture\n\nVersion: 4 (test)\n", encoding="utf-8")
        claude_dir = Path.home() / ".claude" / "projects" / str(REPO).replace("/", "-")
        codex_dir = Path.home() / ".codex" / "sessions"
        lines = [
            "# Collaboration policy replay of past shell calls\n",
            "The simulated lead and build owner is Claude. Each unique call and working-directory pair starts from an empty claim table. Claims and build settings at the time of the original call are unknown. No historical shell command is executed. Reason groups use a fingerprint of the first 60 characters. Command examples show only fixed vocabulary.\n",
        ]
        for agent, paths, extract in (
            ("claude", sorted(claude_dir.glob("*.jsonl"), key=lambda path: path.stat().st_mtime, reverse=True), claude_calls),
            ("codex", sorted(codex_dir.rglob("rollout-*.jsonl"), reverse=True), codex_calls),
        ):
            lines.extend(report_agent(agent, replay(agent, paths, extract, events, st, limit)))
    suffix = f"-{label}" if label else ""
    report = report_root / board.name / "workflows" / workflow / "artifacts" / "codex" / f"codex-replay-{report_day}{suffix}.md"
    report.parent.mkdir(parents=True, exist_ok=True)
    report.write_text("\n".join(lines), encoding="utf-8")
    print(report)


if __name__ == "__main__":
    main()
