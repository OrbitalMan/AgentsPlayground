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

if [[ ! "$agent" =~ ^(claude|codex|antigravity)(-[a-z0-9]{1,20})?$ ]]; then
  echo "AGENT must be claude, codex or antigravity, optionally with -<tag>" >&2
  exit 2
fi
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

start="$(cli watch-snapshot)"
for ((check=0; check<max; check++)); do
  sleep "$interval"
  if [[ "$(cli watch-snapshot)" != "$start" ]]; then
    echo 'Collaboration changed.'
    cli watch-report
    exit 0
  fi
done
printf 'No collaboration changes in %s seconds.\n' "$((interval * max))"
