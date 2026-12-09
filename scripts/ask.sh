#!/usr/bin/env bash
# Ask Claude one question with the gate's tools and nothing else, then print its final text and the
# run id. When Claude asks you something, answer it with scripts/reply.sh in a second terminal: the
# run waits for your reply. Read the run's asker and reviewer views with scripts/views.sh <run id>.
#
# Usage: scripts/ask.sh '<question>'
#
# The settings it reads, and how Claude is held to the gate's tools: agents.sh.
set -euo pipefail

if [[ $# -ne 1 || -z $1 ]]; then
  echo "usage: scripts/ask.sh '<question>'" >&2
  exit 2
fi

# shellcheck source=scripts/agents.sh
source "$(dirname "${BASH_SOURCE[0]}")/agents.sh"

gate_up
claude_token=$(setting "$agents_root/.env.secrets" ANSWER_LINEAGE_CLAUDE_TOKEN)
run_id="ask-$(date -u +%Y%m%dT%H%M%SZ)"

events=$(mktemp)
trap 'rm -f "$events"' EXIT

status=0
run_claude "$1" "$run_id" "$events" || status=$?

# A failed run's stream can end mid-event, so it is printed as written, not parsed.
if ((status != 0)); then
  echo "ask.sh: claude exited $status; its stream-json events follow" >&2
  cat "$events" >&2
  exit "$status"
fi

# The final result text and the run id; the gate holds the run's answer and its two views.
jq -rs '[.[] | select(.type == "result") | .result] | last // ""' "$events"
echo
echo "Run $run_id: read its views with scripts/views.sh $run_id"
