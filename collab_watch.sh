#!/usr/bin/env bash
set -euo pipefail

if [[ ${1:-} == --help ]]; then
  cat <<'USAGE'
Wait for collaboration activity and display recent Markdown entries.
OWN=my-agent- AGENT=my-agent INTERVAL=10 MAX=720 bash collab_watch.sh
COLLAB_DIR can override the collaboration directory for an isolated test.
USAGE
  exit 0
fi

here="$(cd "$(dirname "$0")" && pwd -P)"
dir="${COLLAB_DIR:-$here/agent-collab}"
own="${OWN:-}"
agent="${AGENT:-${own%-}}"
interval="${INTERVAL:-10}"
max="${MAX:-720}"

if [[ -n "$agent" && ! "$agent" =~ ^(claude|codex|antigravity)$ ]]; then
  echo "AGENT must be claude, codex or antigravity" >&2
  exit 2
fi
if [[ ! "$interval" =~ ^[1-9][0-9]*$ || ! "$max" =~ ^[1-9][0-9]*$ ]]; then
  echo "INTERVAL and MAX must be positive integers" >&2
  exit 2
fi
mkdir -p "$dir/.state"
if [[ -n "$agent" ]]; then
  pidfile="$dir/.state/watch-$agent.pid"
  echo "$$" > "$pidfile"
  trap 'if [[ "$(cat "$pidfile" 2>/dev/null)" == "$$" ]]; then rm -f "$pidfile"; fi' EXIT
fi

cd "$dir"
snapshot() {
  find . -path './.state' -prune -o -type f ! -name "${own}*" -exec cksum {} + | sort | cksum
}

start="$(snapshot)"
for ((check=0; check<max; check++)); do
  sleep "$interval"
  if [[ "$(snapshot)" != "$start" ]]; then
    echo 'Collaboration folder changed.'
    find . -maxdepth 1 -type f -name '*.md' ! -name "${own}*" -exec ls -1t {} + |
      sed -n '1,3p' | while IFS= read -r file; do
        printf '\n=== %s ===\n' "$file"
        tail -n 40 "$file"
      done
    exit 0
  fi
done
printf 'No collaboration changes in %s seconds.\n' "$((interval * max))"
