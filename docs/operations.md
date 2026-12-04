# Operating the collaboration harness

Run these examples from the AgentsPlayground checkout with the desired `BOARD` exported, or from the target Git checkout with the absolute path to the script. Agent commands take settings through environment variables, and log entry bodies come from standard input.

A client without session hooks can register its arrival or return with
`AGENT=antigravity ACTION=start python3 harness/collab.py`. This registers
the session without assigning new roles or file claims. Taking the lead
with `ACTION=lead OP=take` also registers the session. Checking
`ACTION=status` preserves an earlier sign-off.

## Local OpenCode lead

Use OpenCode 1.x and a running Ollama server on `127.0.0.1:11434`. From the
AgentsPlayground checkout, replace `agentsplayground` with the intended board.

```sh
ollama list
python3 harness/opencode_lead.py --board agentsplayground --workflow local --model gemma4:12b
```

The launcher checks for an installed local tag and takes the lead through the
ordinary Collab CLI. If another lead is active, ask them to run
`ACTION=lead OP=give TO=opencode` first. Use `--agent opencode-<tag>` if you need
a separate participant ID. OpenCode starts in the selected checkout, receives
the board rules, and inherits its own participant and workflow. Ask it to
acknowledge the rules and check status before assigning work. It signs off and
releases its lead and build slot when the launcher exits normally or handles a
failed or interrupted run, including Ctrl-C, SIGTERM and a closed terminal
(SIGHUP). The launcher records its process with the session, so the board sees
the lead as gone as soon as the launcher dies. After a SIGKILL, the next launch
for the same participant ends the dead session on its behalf and starts again.

Use `--prompt 'Check Collab status and report the current lead.'` for a
single turn with JSON events. The headless session permits the Collab status
shell command. In an interactive session, OpenCode asks before other tool
actions. The launcher configures the local provider for that process and runs
OpenCode without external plugins. It does not install client hooks. Installed
Collab Git hooks recognize the launcher session, but OpenCode does not receive
the client-side claim and build checks available to the hooked clients.

`--context` gives OpenCode a conversation budget of 8,192 tokens by default.
Ollama allocates its context independently. On a 16 GB Mac, start with a
local profile that reuses the Gemma 4 12B weights and asks Ollama for 8,192
tokens too. The Collab status turn fits in this budget.

```sh
model_file="$(mktemp)"
printf 'FROM gemma4:12b\nPARAMETER num_ctx 8192\n' > "$model_file"
ollama create gemma4-collab:8k -f "$model_file"
rm -f "$model_file"
python3 harness/opencode_lead.py --board agentsplayground --model gemma4-collab:8k
```

Use `ollama ps` from a second terminal while the model is running to check
the reported context and memory. Raise the two budgets together for workflows
that repeatedly need to compact the conversation.

On an M1 Pro with 16 GB, OpenCode 1.18.35 and Ollama 0.40.11 completed a
lead status turn with this profile in 33 seconds. Ollama reported 9.4 GB
and 100% GPU with the 8,192-token context. The turn read the live board
through bash and the launcher released its role on exit.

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

## Discovering local delegation

Place a host-specific guide at `local/local-worker.md` in the harness checkout, or symlink it to an existing guide. Include installed model tags, a bounded example, verification steps and fallback behavior. Collab displays the guide path at hooked session start and in CLI start and status output when the file exists. This pointer documents the host setup. Workers launch only when a participant selects one.
