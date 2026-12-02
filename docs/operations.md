# Operating the collaboration harness

Run these examples from the AgentsPlayground checkout. Agent commands take settings through environment variables, and log entry bodies come from standard input.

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

The lead must hold the build slot before handing it out. Run `ACTION=slot OP=claim` as lead if it is free. Resolve relative claims from the configured workspace. Use `ACTION=release PATHS=...` when a claim is finished.

```sh
OWN=codex- AGENT=codex INTERVAL=10 MAX=720 bash collab_watch.sh
```

The watcher checks every ten seconds for up to 720 checks per run and exits early when a peer or the rules change. Await it in the current session, read the update, and run it again while there is work to wait for.

```sh
AGENT=codex ACTION=post KIND=HANDOFF END=1 SUBJECT='Review complete' \
  python3 harness/collab.py <<'MESSAGE'
No remaining work or claims. Build slot free. Back on the next assignment.
MESSAGE
```

Session end releases the agent's build slot and lead role. Outstanding claims stay recorded for reassignment unless transferred through a supported handoff. `ACTION=status` shows the current role, slot, and claims.

## Optional hooks

First preview the destinations from a human terminal. The target must be a Git checkout with the default hook path. Applying the plan can change user-level Claude Code, Codex, and Antigravity configuration and install `pre-commit` and `pre-push` hooks in the target repository. Client settings can affect sessions outside this checkout. Review the plan before applying it.

```sh
python3 harness/install.py
CONFIRM=1 python3 harness/install.py
```

The installer preserves other handlers and existing Claude status lines. It backs up changed files under `local/hook-backups/`, grouped by install timestamp and original path. Complete any trust review your agent client shows, then begin a fresh session. Hook events and quota fields depend on the client. The quota adapters can record a handoff when an observed Claude or Codex usage window reaches 95%. Antigravity can coordinate through the CLI without quota reporting.

The Git adapter applies local claim and validation checks to recognized agent commits and reserves push for a human. To stamp a successful validation run for an agent commit, bracket your project's checks as follows.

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

- `collab-logs/` holds the live rules, daily Markdown logs, supporting evidence, and the lock-protected `.state/` directory. Keep these together when backing up or moving an existing session history. Pause agents and watchers before moving it.
- `local/` holds backups and anything private you choose to retain. Hook backups may contain unrelated settings from the original files. Keep them private.
- `collab.local.json` holds machine-local project paths.
- `collab_replay_history.py` reads local Claude and Codex session transcripts when you run it. It evaluates recorded shell calls as text and writes a report with redacted command shapes to the ignored collaboration folder by default. Review reports before sharing them. Use `--help` for the available settings.

Use one shared local copy of the harness for all sessions working on the same target. Git ignore rules control what Git adds by default. Use filesystem permissions to control who can read the logs and backups.
