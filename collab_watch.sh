#!/usr/bin/env bash
set -euo pipefail

if [[ ${1:-} == --help ]]; then
  cat <<'USAGE'
Wait for collaboration activity and print what changed.
AGENT=<platform[-tag]> [BOARD=<board>] [WORKFLOW=<slug>] [INTERVAL=10] [MAX=720] bash collab_watch.sh
Wakes on: peer logs of the workflow, the board's RULES.md, and the board's lead, claims
and the host build holder. Heartbeats, your own log and artifacts never wake it.
COLLAB_DIR / COLLAB_CONFIG select an isolated collaboration folder for tests.
USAGE
  exit 0
fi

here="$(cd "$(dirname "$0")" && pwd -P)"
agent="${AGENT:-}"
interval="${INTERVAL:-10}"
max="${MAX:-720}"

if [[ -n "${WORKFLOW:-}" && ! "$WORKFLOW" =~ ^[a-z0-9][a-z0-9-]{0,31}$ ]]; then
  echo "WORKFLOW must be a lowercase slug" >&2
  exit 2
fi
if [[ ! "$interval" =~ ^[1-9][0-9]*$ || ! "$max" =~ ^[1-9][0-9]*$ ]]; then
  echo "INTERVAL and MAX must be positive integers" >&2
  exit 2
fi

export AGENT="$agent"
cli() { ACTION="$1" python3 "$here/harness/collab.py" </dev/null; }

state_dir="$(cli watch-dir)"
mkdir -p "$state_dir"
pidfile="$state_dir/watch-$agent.pid"
echo "$$" > "$pidfile"
trap 'if [[ "$(cat "$pidfile" 2>/dev/null)" == "$$" ]]; then rm -f "$pidfile"; fi' EXIT

# A snapshot that fails (state lock timeout, corrupt state) is not a change: skip that check, and
# report a persistent failure instead of waking falsely or exiting silently.
failures=0
snapshot() {
  if snap="$(cli watch-snapshot)"; then failures=0; return 0; fi
  failures=$((failures + 1))
  if ((failures >= ${FAIL_LIMIT:-30})); then
    echo "Watcher stopped: the collab state could not be read $failures times in a row (see stderr)." >&2
    exit 3
  fi
  return 1
}

# The first snapshot is retried until it reads (snapshot stops the watcher after FAIL_LIMIT).
until snapshot; do sleep "$interval"; done
start="$snap"
for ((check=0; check<max; check++)); do
  sleep "$interval"
  if snapshot && [[ "$snap" != "$start" ]]; then
    echo 'Collaboration changed.'
    cli watch-report || true
    exit 0
  fi
done
printf 'No collaboration changes in %s seconds.\n' "$((interval * max))"
