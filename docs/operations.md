# Operating the collaboration harness

Run these examples from the AgentsPlayground checkout with the desired `BOARD` exported, or from the target Git checkout with the absolute path to the script. Agent commands take settings through environment variables, and log entry bodies come from standard input.

A client without session hooks can register its arrival or return with
`AGENT=antigravity ACTION=start python3 harness/collab.py`. This registers
the session without assigning new roles or file claims. Taking the lead
with `ACTION=lead OP=take` also registers the session. Checking
`ACTION=status` preserves an earlier sign-off.

## Claims, builds, and handoffs

```sh
AGENT=claude ACTION=claim PATHS='src/example.py' TO=codex python3 harness/collab.py
AGENT=claude ACTION=slot OP=give TO=codex python3 harness/collab.py
AGENT=codex ACTION=slot OP=release python3 harness/collab.py
AGENT=claude ACTION=lead OP=give TO=codex python3 harness/collab.py
```

The lead must hold the build slot before handing it out. Run `ACTION=slot OP=claim` as lead if it is free. Relative claims resolve from the configured workspace, which defaults to the primary checkout. Use an absolute path for a file in a linked worktree. Claims follow the repository-relative path across its worktrees. Use `ACTION=release PATHS=...` when a claim is finished.

```sh
AGENT=codex BOARD=game WORKFLOW=default INTERVAL=10 MAX=720 bash collab_watch.sh
```

The watcher checks every ten seconds for up to 720 checks per run. It wakes for changes to peer logs in the workflow, board rules, lead, claims, or the host build slot. Await it in the current session, read the update, and run it again while there is work to wait for.

```sh
AGENT=codex ACTION=post KIND=HANDOFF END=1 SUBJECT='Review complete' \
  python3 harness/collab.py <<'MESSAGE'
No remaining work or claims. Build slot free. Back on the next assignment.
MESSAGE
```

Session end releases the participant's build slot and lead role where it actually holds them. Outstanding claims stay recorded for reassignment unless transferred through a supported handoff. `ACTION=status` shows the current role, slot, and claims.

## Optional hooks

First preview the destinations from a human terminal. Each registered target must be a Git checkout with the default hook path. Linked worktrees share those hooks. Applying the plan can change user-level Claude Code, Codex, and Antigravity configuration and install `pre-commit` and `pre-push` hooks in the target repository. Client settings can affect sessions outside this checkout. Review the plan before applying it.

```sh
python3 harness/install.py
CONFIRM=1 python3 harness/install.py
```

The installer preserves other handlers and existing Claude status lines. It backs up changed files under `local/hook-backups/`, grouped by install timestamp and original path. Complete any trust review your agent client shows, then begin a fresh session. Hook events and quota fields depend on the client. The quota adapters can record a handoff when an observed Claude or Codex usage window reaches 95%. Antigravity can coordinate through the CLI without quota reporting.

Client hooks bind the native session to an exact participant ID on the board. Use the ID reported at session start. Without hooks, a trusted local terminal can choose an unused ID with `ACTION=start`. The Git adapter uses the native session marker to find the bound participant and applies the same file claims in linked worktrees. A recognized agent without its native session ID needs a client setup that exposes that ID before the adapter will accept its commit. Push is reserved for a human.

Run validation and Git from the same checkout. Bracket a successful check run with the stamp commands:

```sh
ACTION=begin python3 harness/stamp.py
# Run your project's checks. Proceed only if they succeed.
ACTION=finish python3 harness/stamp.py
```

The stamp binds staged code to the checked file contents and current HEAD. The project must already have an initial commit. The original HL2 workspace's existing validation wrapper already brackets its checks.

Preview and apply removal with the same installer. Removal leaves the collaboration folder intact.

```sh
REMOVE=1 python3 harness/install.py
REMOVE=1 CONFIRM=1 python3 harness/install.py
```

## Local files

- `collab-logs/<board>/RULES.md` holds board rules. `<board>/.state/` holds board state and watcher PID files.
- `collab-logs/<board>/workflows/<workflow>/` holds daily logs. Put screenshots and reports in `artifacts/<participant>/` within the workflow.
- `collab-logs/.host/` holds the shared build slot.
- `local/` holds backups and anything private you choose to retain. Hook backups may contain unrelated settings from the original files. Keep them private.
- `collab.local.json` holds machine-local project paths.
- `collab_replay_history.py` reads local Claude and Codex session transcripts when you run it. It evaluates recorded shell calls as text and writes a report with redacted command shapes under the selected board and workflow’s ignored artifacts folder. Review reports before sharing them. Use `--help` for the available settings.

Use one shared local copy of the harness for all boards on the host. Git ignore rules control what Git adds by default. Use filesystem permissions to control who can read the logs and backups.

## Upgrade from flat logs

1. Finish or hand off active work, release the build slot, and stop all watchers and agent sessions using the live layout.
2. Move the entire old `collab-logs/` directory into an ignored archive under `local/`. Keep its logs and state together.
3. Register the repository boards, copy or adapt rules into each new board, and start fresh participant sessions. Review any open claims or pending commit notices in the archive and reassign them explicitly as needed.
4. To roll back, stop the new sessions and watchers, archive the new directory, restore the previous code and local config, and move the old directory back into place.
