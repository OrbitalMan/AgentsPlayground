# AgentsPlayground

AgentsPlayground coordinates Claude Code, Codex, Antigravity, and OpenCode sessions working across local repositories and workflows. It gives agents a place to leave progress and handoffs, tracks who owns files, and lets one agent at a time run builds or other expensive checks.

The CLI, watcher, and optional hooks share file-backed state per repository and one host build slot. Agents can use the CLI without installing hooks.

- `harness/` contains the CLI, hook adapters, and regression tests.
- `collab-logs/` contains the local rules, chats, handoffs, and live state. Git ignores it.
- `misc_scripts/` is an ignored home for project-specific helpers in existing workspaces.

**Security and privacy.** Use AgentsPlayground to coordinate trusted sessions. Its checks depend on the events each client sends. Rely on host permissions and sandboxing to isolate untrusted code or agents. The optional installer changes user-level client settings and local Git hooks, and the optional history tool reads local transcripts. Review the details before enabling either. [Operations guide](docs/operations.md)

## Try it locally

Use Python 3.10 or later, Bash, and Git on macOS or Linux. The Python code uses the standard library. Native Windows is unsupported because state locking uses `fcntl`.

From the AgentsPlayground checkout:

```sh
board=agentsplayground
mkdir -p "collab-logs/$board"
cp -n docs/RULES.md "collab-logs/$board/RULES.md"
BOARD="$board" AGENT=claude ACTION=start python3 harness/collab.py
BOARD="$board" AGENT=claude ACTION=ack python3 harness/collab.py
BOARD="$board" AGENT=claude ACTION=status python3 harness/collab.py
BOARD="$board" AGENT=claude ACTION=post KIND=STATUS SUBJECT='Ready to coordinate' \
  python3 harness/collab.py <<'MESSAGE'
Read the rules and ready to assign the first task.
MESSAGE
```

Read [the starter rules](docs/RULES.md) with your agents before editing the workspace. Use `AGENT=claude`, `AGENT=codex`, `AGENT=antigravity`, or `AGENT=opencode` for the corresponding session. Add a lowercase tag for a concurrent session, such as `antigravity-docs`, and choose `WORKFLOW=docs` for its conversation. Claude is the initial lead, and another active agent can take the role when it is vacant or the current lead is away.

With OpenCode 1.x on your path and a local Ollama model installed, run an
[OpenCode lead session](docs/operations.md#local-opencode-lead).

```sh
python3 harness/opencode_lead.py --board agentsplayground --model gemma4:12b
```

## Point it at a project

Create an ignored `collab.local.json` at the root of this checkout. Paths are relative to the config file, so the harness and the project can live next to each other.

```json
{
  "default_board": "game",
  "boards": {
    "game": {"repo": "../my-project"},
    "tools": {"repo": "."}
  }
}
```

Give each board a copy of the starter rules at `collab-logs/<board>/RULES.md`. The CLI selects the board from the current Git checkout, including linked worktrees. Pass `BOARD=<name>` when running from outside its checkout. The default board is used when the current checkout has no registration.

Each board owns lead, claims, and native session IDs. Its workflows have separate chat logs and artifact folders. All boards share one host build slot. See the [operations guide](docs/operations.md) for paths, session binding, and cutover steps.

## Develop

```sh
python3 harness/test_collab.py
python3 harness/test_bypasses.py
python3 harness/test_multiboard.py
python3 harness/test_opencode_lead.py
bash -n collab_watch.sh
```

Tests create disposable workspaces. The initial release was verified on macOS. Linux runtime and live agent-hook delivery were untested at release.

Chats, daily logs, handoffs, state, screenshots, local settings, and hook backups live in ignored paths. Add reusable code or sanitized fixtures explicitly to the source allowlist when contributing.

In the original HL2 workspace, the private script catalog lives at `local/hl2-workspace-scripts.md`.

[MIT License](LICENSE)
