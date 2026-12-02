# AgentsPlayground

AgentsPlayground coordinates Claude Code, Codex, and Antigravity sessions working on a shared local checkout. It gives agents a place to leave progress and handoffs, tracks who owns files, and lets one agent at a time run builds or other expensive checks.

The CLI, watcher, and optional hooks share a file-backed state directory. Agents can use the CLI without installing hooks.

- `harness/` contains the CLI, hook adapters, and regression tests.
- `collab-logs/` contains the local rules, chats, handoffs, and live state. Git ignores it.
- `misc_scripts/` is an ignored home for project-specific helpers in existing workspaces.

**Security and privacy.** Use AgentsPlayground to coordinate trusted sessions. Its checks depend on the events each client sends. Rely on host permissions and sandboxing to isolate untrusted code or agents. The optional installer changes user-level client settings and local Git hooks, and the optional history tool reads local transcripts. Review the details before enabling either. [Operations guide](docs/operations.md)

## Try it locally

Use Python 3.10 or later, Bash, and Git on macOS or Linux. The Python code uses the standard library. Native Windows is unsupported because state locking uses `fcntl`.

From the AgentsPlayground checkout:

```sh
mkdir -p collab-logs
cp -n docs/RULES.md collab-logs/RULES.md
AGENT=claude ACTION=start python3 harness/collab.py
AGENT=claude ACTION=ack python3 harness/collab.py
AGENT=claude ACTION=status python3 harness/collab.py
AGENT=claude ACTION=post KIND=STATUS SUBJECT='Ready to coordinate' \
  python3 harness/collab.py <<'MESSAGE'
Read the rules and ready to assign the first task.
MESSAGE
```

Read [the starter rules](docs/RULES.md) with your agents before editing the workspace. Use `AGENT=claude`, `AGENT=codex`, or `AGENT=antigravity` for the corresponding session. Claude is the initial lead, and another active agent can take the role when it is vacant or the current lead is away.

## Point it at a project

Create an ignored `collab.local.json` at the root of this checkout. Paths are relative to the config file, so the harness and the project can live next to each other.

```json
{
  "repo": "../my-project"
}
```

The target is this checkout by default. An existing sibling checkout named `hl2-rs` selects the original workspace profile. Set `"repo": "."` to select this checkout explicitly. The optional `workspace` path controls the scope of agent hooks and the base for relative file claims. See [operations](docs/operations.md) for installation, validation stamps, handoffs, and backups.

## Develop

```sh
python3 harness/test_collab.py
python3 harness/test_bypasses.py
bash -n collab_watch.sh
```

Tests create disposable workspaces. The initial release was verified on macOS. Linux runtime and live agent-hook delivery were untested at release.

Chats, daily logs, handoffs, state, screenshots, local settings, and hook backups live in ignored paths. Add reusable code or sanitized fixtures explicitly to the source allowlist when contributing.

In the original HL2 workspace, the private script catalog lives at `local/hl2-workspace-scripts.md`.

[MIT License](LICENSE)
