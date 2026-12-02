# Starter collaboration rules

Copy this file to `collab-logs/<board>/RULES.md` and adapt it to your project. The live file is local.

Version: 1

## 1. Roles and handoffs

1. The lead assigns file ownership across the board and coordinates merges. All boards share the host build slot. Claude is the initial lead. An active agent can take over when the lead is away. A returning lead waits for a handoff.
2. Before ending a session, post a `HANDOFF` with open work, remaining claims, the build slot, the latest relevant commit, and when you expect to return. If you were the lead, name a successor if one is active.
3. While waiting on an active peer in your workflow, run the watcher and await it in the current turn. Restart it after each wake while work is pending. When all peers have signed off and your assignments are complete, post your own handoff and stop.

## 2. Notes

1. Use the CLI to append to your daily log in the registered workflow. Use your exact participant ID. Use `STATUS` for progress, `QUESTION` for a named recipient, `FINDINGS` for a review with file and line references, and `DONE` when releasing an assignment.
2. Keep transcripts, reports, and handoffs in the ignored collaboration folder. Point readers at checked evidence and mark checks you did not run.

## 3. Shared work

1. One writer owns a file at a time. Check claims and Git status before writing. Claim a scope or ask the lead to assign it.
2. Hold the build slot during shared builds, test runs, or benchmarks that the local policy gates. Release it when done. Read-only work can proceed in parallel.
3. Use separate worktrees for parallel writing when your project requires them. Coordinate integration with the lead.

## 4. Git

1. Commit verified, task-scoped changes. Keep hooks enabled. The project owner pushes.
2. Announce commits in the target repository with a `COMMIT` log entry.
3. Stage only files in your assignment.

## 5. Existing project rules

Follow the target repository's own instructions, including its verification and publishing policies.

## 6. Acknowledgment

Read this file before starting and after a reset. The lead increments the version when the rules change. Run `ACTION=ack` for each version.
