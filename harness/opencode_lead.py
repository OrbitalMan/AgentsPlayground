"""Take the Collab lead and launch OpenCode 1.x against a local Ollama model."""

import argparse
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import signal
import subprocess
import sys
from tempfile import TemporaryDirectory
from urllib.request import ProxyHandler, build_opener
from uuid import uuid4

import settings
import state as st


OLLAMA = "http://127.0.0.1:11434"
PROVIDER = "collab-local"
MODEL_TAG = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9._-]*(?:/[a-zA-Z0-9][a-zA-Z0-9._-]*)?(?::[a-zA-Z0-9][a-zA-Z0-9._-]*)?")


def options():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--board", default=os.environ.get("BOARD"))
    parser.add_argument("--workflow", default=os.environ.get("WORKFLOW") or settings.DEFAULT_WORKFLOW)
    parser.add_argument("--agent", default="opencode")
    parser.add_argument("--model", default="gemma4:12b", help="installed local Ollama tag")
    parser.add_argument("--context", type=int, default=8192, help="OpenCode context budget")
    parser.add_argument("--timeout", type=int, default=180, help="headless timeout in seconds")
    parser.add_argument("--prompt", help="run one turn and emit OpenCode JSON events")
    args = parser.parse_args()
    if settings.platform_of(args.agent) != "opencode":
        parser.error("--agent must be opencode or opencode-<tag>")
    if not settings.valid_workflow(args.workflow):
        parser.error("--workflow must be a lowercase slug")
    if not MODEL_TAG.fullmatch(args.model) or "cloud" in args.model.lower():
        parser.error("--model must name an installed local Ollama model")
    if args.context < 4096 or args.timeout < 1:
        parser.error("--context must be at least 4096 and --timeout must be positive")
    return args


def check_model(model):
    # The preflight never sends model data through a proxy.
    opener = build_opener(ProxyHandler({}))
    with opener.open(f"{OLLAMA}/api/tags", timeout=5) as reply:
        models = json.load(reply)["models"]
    target = model if ":" in model else f"{model}:latest"
    if not any(item["name"] == target and item.get("size", 0) > 0 and not item.get("remote_host")
               for item in models):
        raise ValueError(f"{target} is not installed locally. Check `ollama list`.")


def launch_env(args, board, session, directory):
    cli = shlex.join(["python3", str(settings.CLI)])
    identity = {**{key: os.environ[key] for key in ("COLLAB_CONFIG", "COLLAB_DIR") if key in os.environ},
                "AGENT": args.agent, "BOARD": board.name, "WORKFLOW": args.workflow,
                "COLLAB_OPENCODE_SESSION": session}
    # Bind even when the OpenCode shell starts with a filtered environment.
    shell = Path(directory) / "bash"
    exports = "\n".join(f"export {key}={shlex.quote(value)}" for key, value in identity.items())
    shell.write_text(f'#!/bin/sh\n{exports}\nunset OWNER\nexec /bin/bash "$@"\n', encoding="utf-8")
    shell.chmod(0o700)
    permission = {"*": "deny" if args.prompt is not None else "ask",
                  "bash": {"*": "deny" if args.prompt is not None else "ask",
                           f"ACTION=status {cli}": "allow", f"ACTION=ack {cli}": "allow"}}
    config = {
        "model": f"{PROVIDER}/{args.model}",
        "small_model": f"{PROVIDER}/{args.model}",
        "enabled_providers": [PROVIDER],
        "share": "disabled",
        "autoupdate": False,
        "snapshot": False,
        "shell": str(shell),
        "instructions": [str(board.rules)],
        "provider": {
            PROVIDER: {"npm": "@ai-sdk/openai-compatible", "name": "Collab Ollama",
                       "options": {"baseURL": f"{OLLAMA}/v1"},
                       "models": {args.model: {"name": args.model, "tool_call": True,
                                               "limit": {"context": args.context, "output": 1024}}}},
        },
        "default_agent": "collab-lead",
        "agent": {
            # A background title request competes with the main turn for the same model.
            "title": {"disable": True},
            "collab-lead": {
                "mode": "primary",
                "description": "Lead the local Collab board",
                "prompt": (f"You are {args.agent}, the lead of Collab board {board.name}, workflow "
                           f"{args.workflow}. Follow the board rules included in the instructions. "
                           f"Check the board with ACTION=status {cli} using bash. "
                           f"Use the same CLI with ACTION=ack after reading the rules. "
                           "AGENT, BOARD and WORKFLOW are already set. Report tool results accurately."),
            },
        },
    }
    env = {**os.environ, **identity, "OPENCODE_CONFIG_CONTENT": json.dumps(config),
           "OPENCODE_PERMISSION": json.dumps(permission), "OPENCODE_DISABLE_MODELS_FETCH": "1",
           "OPENCODE_DISABLE_AUTOUPDATE": "1", "OPENCODE_AUTO_SHARE": "0"}
    env.pop("OWNER", None)
    env.update(NO_PROXY="127.0.0.1,localhost", no_proxy="127.0.0.1,localhost")
    return env


def run_opencode(executable, args, cwd, env):
    command = [executable, "--pure"]
    if args.prompt is None:
        return subprocess.run(command, cwd=cwd, env=env).returncode
    command += ["run", "--format", "json", "--", args.prompt]
    result = subprocess.run(command, cwd=cwd, env=env, text=True, stdout=subprocess.PIPE,
                            timeout=args.timeout)
    print(result.stdout, end="")
    events = [json.loads(line) for line in result.stdout.splitlines() if line.startswith("{")]
    if result.returncode:
        return result.returncode
    if any(event.get("type") == "error" or (
            event.get("type") == "tool_use" and
            event["part"]["state"].get("metadata", {}).get("exit") not in (None, 0)) for event in events):
        raise ValueError("OpenCode reported a model or tool error")
    finishes = [event["part"].get("reason") for event in events if event.get("type") == "step_finish"]
    if not finishes or finishes[-1] != "stop" or not any(
            event.get("type") == "text" and event["part"].get("text", "").strip() for event in events):
        raise ValueError("OpenCode did not finish the turn with a text response")
    return 0


def lead_session(args, board, cwd, executable, directory):
    session = uuid4().hex
    env = launch_env(args, board, session, directory)
    status = 1
    try:
        start = subprocess.run([sys.executable, str(settings.CLI)], cwd=cwd, text=True,
                               stdout=subprocess.PIPE, env={**env, "ACTION": "lead", "OP": "take"})
        print(start.stdout, end="", file=sys.stderr)
        if start.returncode:
            return start.returncode
        with settings.board_scope(board), st.locked() as state:
            info = state["agents"].get(args.agent, {})
            if info.get("session") == session:
                info["launcher_pid"] = os.getpid()
        status = run_opencode(executable, args, cwd, env)
        return status
    finally:
        message = None
        with settings.board_scope(board), st.locked() as state:
            info = state["agents"].get(args.agent, {})
            if info.get("status") == "active" and info.get("session") == session:
                reason = "OpenCode exited" if status == 0 else "OpenCode run failed or stopped"
                # automatic_end still releases the role when the log was changed outside the CLI.
                message = st.automatic_end(state, args.agent, reason) or (
                    f"OpenCode lead: signed off ({reason}); its log was changed outside the CLI, "
                    "so no HANDOFF entry was written")
                info.pop("launcher_pid", None)
        # Reported after the state is saved: after a hang-up stderr may be gone.
        if message:
            try:
                print(message, file=sys.stderr)
            except OSError:
                pass


def main():
    args = options()
    try:
        cwd = Path.cwd()
        board = settings.resolve_board(explicit=args.board, cwd=cwd)
        checkout, checkout_board = settings.checkout_for(cwd)
        cwd = checkout if checkout_board == board else board.repo
        if not board.rules.is_file():
            raise ValueError(f"Install the rules for board {board.name} before taking the lead")
        executable = shutil.which("opencode")
        if not executable:
            raise ValueError("OpenCode 1.x is required on PATH")
        check_model(args.model)
        with TemporaryDirectory(prefix="collab-opencode-") as directory:
            return lead_session(args, board, cwd, executable, directory)
    except subprocess.TimeoutExpired:
        print(f"OpenCode lead: the turn exceeded {args.timeout} seconds", file=sys.stderr)
        return 1
    except (ValueError, OSError, KeyError, st.Refused, st.Corrupt) as error:
        print(f"OpenCode lead: {error}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    # Closing the terminal (SIGHUP) or a kill (SIGTERM) runs the sign-off like Ctrl-C does.
    # A launcher started under nohup keeps ignoring hang-ups.
    for signum in (signal.SIGTERM, signal.SIGHUP):
        if signal.getsignal(signum) is not signal.SIG_IGN:
            signal.signal(signum, signal.default_int_handler)
    sys.exit(main())
