#!/usr/bin/env python3
"""Hook entry point for every agent: AGENT=claude|codex|antigravity python3 hook.py, payload on stdin.

Reads the agent's own payload shape, asks events.decide, and prints the agent's own output.
It only guides: it never denies a tool call or blocks a Stop. If the checker itself fails, the
error goes to the error log and the hook prints nothing beyond the empty reply a client expects.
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

# A broken registry (collab.local.json) must reach the fallback below, which logs it.
try:
    import settings  # noqa: E402
    SETTINGS_ERROR = None
except Exception:  # noqa: BLE001 - the fallback decides
    settings = None
    SETTINGS_ERROR = traceback.format_exc()

KNOWN_AGENTS = ("claude", "codex", "antigravity")
ERROR_LOG = os.path.join(os.environ.get("COLLAB_DIR") or os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "collab-logs"), "hook-errors.log")


def normalize(agent, data):
    import events
    if agent == "antigravity":
        call = data.get("toolCall") or {}
        args = call.get("args") or {}
        name = call.get("name", "")
        kind = data.get("hookEventName", "")
        event = events.Event(agent=agent, kind=kind, cwd=data.get("cwd") or "",
                             session=data.get("conversationId", ""),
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
    Literal commands are joined for judging; a command built at run time is judged as unknown."""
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
    """Never a permission decision or a Stop block. Before a call only Claude's PreToolUse has a
    context channel, so Codex and Antigravity PreToolUse advice is not delivered; Stop prints only
    the empty reply Codex and Antigravity expect."""
    out = None
    if kind == "PreToolUse":
        text = "\n".join(filter(None, [decision.advice and "Collab guidance: " + decision.advice,
                                       decision.context]))
        if text and agent == "claude":
            out = {"hookSpecificOutput": {"hookEventName": "PreToolUse", "additionalContext": text}}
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
    """The checker broke: record the error and let the call go ahead."""
    try:
        path = settings.STATE_DIR / "errors.log" if settings else ERROR_LOG
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "a") as log:
            log.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {agent}: {error}\n")
    except OSError:
        pass
    kind = data.get("hook_event_name") or data.get("hookEventName") or ""
    emit(agent, kind, SimpleNamespace(advice=None, context=None))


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
