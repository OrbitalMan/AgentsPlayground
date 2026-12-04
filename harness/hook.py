#!/usr/bin/env python3
"""Hook entry point for every agent: AGENT=claude|codex|antigravity python3 hook.py, payload on stdin.

Reads the agent's own payload shape, asks events.decide, and prints the agent's own output.
If the checker itself fails, gated commands (push, hook bypasses, builds, kills, harness files)
are denied and everything else is allowed, so a bug never freezes reading.
"""
import json
import shlex
import os
import re
import sys
import time
import traceback
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

# A broken registry (collab.local.json) must reach the fallback below, not escape as an import
# error that the agent treats as a non-blocking hook failure.
try:
    import settings  # noqa: E402
    SETTINGS_ERROR = None
except Exception:  # noqa: BLE001 - the fallback decides
    settings = None
    SETTINGS_ERROR = traceback.format_exc()

KNOWN_AGENTS = ("claude", "codex", "antigravity")
ERROR_LOG = os.path.join(os.environ.get("COLLAB_DIR") or os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "collab-logs"), "hook-errors.log")

# What a broken checker still refuses. Harness paths are left out so the lead can fix the checker.
GATED = re.compile(r"\bgit\b|\bgh\b|--no-verify|hookspath|\bcargo\b|build-bevy|launch-bevy|replays|"
                   r"\bkill(all)?\b|\bpkill\b|collab-logs|agent-collab|python[\d.]*\s+-|OWNER=|COLLAB_|CLAUDECODE|CODEX_", re.I)


def normalize(agent, data):
    import events
    if agent == "antigravity":
        call = data.get("toolCall") or {}
        args = call.get("args") or {}
        name = call.get("name", "")
        kind = data.get("hookEventName", "")
        event = events.Event(agent=agent, kind=kind, cwd=data.get("cwd") or "",
                             session=data.get("conversationId", ""),
                             stop_active=bool(data.get("continuationActive")),
                             reason=data.get("terminationReason", ""))
        if name in ("run_command", "send_command_input"):
            event.shell = args.get("CommandLine") or args.get("commandLine") or args.get("Input") or ""
            event.cwd = args.get("Cwd") or args.get("cwd") or event.cwd
        elif re.search(r"write|replace|edit|create|delete|move|rename|patch", name, re.I):
            base = event.cwd or "/"
            event.paths = [v if os.path.isabs(os.path.expanduser(v)) else os.path.join(base, v)
                           for v in args.values() if isinstance(v, str) and ("/" in v or "." in v)
                           and "\n" not in v and len(v) < 1024]
        return event
    tool = data.get("tool_name", "")
    tool_input = data.get("tool_input") or {}
    event = events.Event(agent=agent, kind=data.get("hook_event_name", ""), cwd=data.get("cwd") or "",
                         session=data.get("session_id", ""),
                         transcript=data.get("transcript_path", ""),
                         stop_active=bool(data.get("stop_hook_active")),
                         reason=str(data.get("reason") or data.get("error_type") or data.get("matcher") or
                                    data.get("stop_reason") or ""))
    if "background_tasks" in data:
        event.background = json.dumps(data.get("background_tasks"))
    if tool == "apply_patch":
        patch = tool_input.get("command") or tool_input.get("patch") or tool_input.get("input") or ""
        if isinstance(patch, list):
            patch = "\n".join(patch)
        import policy
        event.paths = [p if os.path.isabs(p) else os.path.join(event.cwd, p) for p in policy.patch_header_paths(patch)]
    elif tool in ("write_stdin",):
        event.shell = tool_input.get("chars") or tool_input.get("input") or ""
    elif tool in ("exec", "functions.exec") and not ("command" in tool_input or "cmd" in tool_input):
        event.shell = code_mode_commands(tool_input)
    elif tool in ("Bash", "Monitor", "exec_command", "shell", "local_shell", "unified_exec", "exec",
                  "functions.exec", "shell_command", "container.exec"):
        command = tool_input.get("command") if "command" in tool_input else tool_input.get("cmd", "")
        if isinstance(command, list):
            command = command[2] if (len(command) >= 3 and os.path.basename(command[0]) in ("bash", "sh", "zsh")
                                     and command[1].startswith("-") and "c" in command[1]) else shlex.join(command)
        event.shell = command or ""
        event.cwd = tool_input.get("workdir") or tool_input.get("cwd") or event.cwd
    elif tool in ("Edit", "Write", "MultiEdit", "NotebookEdit"):
        path = tool_input.get("file_path") or tool_input.get("notebook_path")
        if path:
            event.paths = [path if os.path.isabs(path) else os.path.join(event.cwd, path)]
    return event


JS_CMD = re.compile(r"""\bcmd\s*:\s*(?:(["'])((?:\\.|(?!\1).)*)\1|`([^`]*)`)""", re.S)


def code_mode_commands(tool_input):
    """Codex desktop code mode: a JavaScript program calling tools.exec_command({cmd: ...}).
    Literal commands are joined for judging; a command built at run time is refused as unknown."""
    source = next((v for v in tool_input.values() if isinstance(v, str) and "exec_command" in v), "")
    if not source:
        return ""
    commands = []
    for match in JS_CMD.finditer(source):
        quoted, template = match.group(2), match.group(3)
        text = template if template is not None else quoted
        if template is not None and "${" in template:
            return "eval $codex_command_built_at_run_time"
        commands.append(bytes(text, "utf-8").decode("unicode_escape") if quoted is not None else text)
    calls = len(re.findall(r"\bexec_command\s*\(", source))
    if calls > len(commands):
        return "eval $codex_command_built_at_run_time"
    return "\n".join(commands)


def trace(agent, data):
    """Opt-in (touch .state/trace-on): records event, tool and input field names, never values."""
    if not (settings.STATE_DIR / "trace-on").exists():
        return
    call = data.get("toolCall") or {}
    line = {"t": time.strftime("%H:%M:%S"), "agent": agent,
            "event": data.get("hook_event_name") or data.get("hookEventName"),
            "tool": data.get("tool_name") or call.get("name"),
            "fields": sorted((data.get("tool_input") or call.get("args") or {}).keys())}
    with open(settings.STATE_DIR / "trace.log", "a") as log:
        log.write(json.dumps(line) + "\n")


def emit(agent, kind, decision):
    out = None
    if kind == "PreToolUse":
        if decision.deny:
            if agent == "antigravity":
                out = {"decision": "deny", "reason": decision.deny}
            else:
                out = {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                              "permissionDecisionReason": decision.deny}}
        elif decision.context and agent == "claude":
            out = {"hookSpecificOutput": {"hookEventName": "PreToolUse", "additionalContext": decision.context}}
    elif kind == "Stop":
        if decision.block:
            out = ({"decision": "continue", "reason": decision.block} if agent == "antigravity"
                   else {"decision": "block", "reason": decision.block})
    elif kind in ("SessionStart", "UserPromptSubmit", "PreInvocation", "PostToolUse") and decision.context:
        if agent == "antigravity":
            out = {"injectSteps": [{"systemMessage": {"systemMessage": decision.context}}]}
        else:
            out = {"hookSpecificOutput": {"hookEventName": kind, "additionalContext": decision.context}}
    if out is None and (agent == "antigravity" or (agent == "codex" and kind == "Stop")):
        out = {}
    if out is not None:
        sys.stdout.write(json.dumps(out))


def fallback(agent, data, error):
    """The checker broke: deny what is gated, allow the rest, record the error."""
    try:
        path = settings.STATE_DIR / "errors.log" if settings else ERROR_LOG
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "a") as log:
            log.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {agent}: {error}\n")
    except OSError:
        pass
    kind = data.get("hook_event_name") or data.get("hookEventName") or ""
    text = json.dumps(data.get("tool_input") or (data.get("toolCall") or {}).get("args") or {})
    deny = None
    if kind == "PreToolUse" and GATED.search(text):
        deny = f"Collab hook error ({error.splitlines()[-1][:200]}); gated command refused until it is fixed."
    emit(agent, kind, SimpleNamespace(deny=deny, block=None, context=None))


def main():
    agent = os.environ.get("AGENT", "")
    raw = sys.stdin.read()
    try:
        data = json.loads(raw) if raw.strip() else {}
    except ValueError:
        data = {}
    if agent not in (settings.AGENTS if settings else KNOWN_AGENTS):
        return
    if settings is None:
        fallback(agent, data, SETTINGS_ERROR)
        return
    try:
        import events
        event = normalize(agent, data)
        board = settings.resolve_board(cwd=event.cwd, paths=event.paths)
        with settings.board_scope(board):
            decision = events.decide(event)
            try:
                trace(event.agent, data)
            except OSError:
                pass
            if (agent == "claude" and event.kind == "SessionStart" and event.session
                    and os.environ.get("CLAUDE_ENV_FILE")):
                with open(os.environ["CLAUDE_ENV_FILE"], "a") as env_file:
                    env_file.write(f"export COLLAB_SESSION={shlex.quote(event.session)}\n")
            emit(agent, event.kind, decision)
    except Exception:  # noqa: BLE001 - the fallback decides
        fallback(agent, data, traceback.format_exc())


if __name__ == "__main__":
    main()
