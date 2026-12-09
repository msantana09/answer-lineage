#!/usr/bin/env bash
# Ask Codex one question with the gate's tools and nothing else, then print its final message and
# the run id. When Codex asks you something, answer it with scripts/reply.sh in a second terminal:
# the run waits for your reply. Read the run's asker and reviewer views with
# scripts/views.sh <run id>.
#
# Usage: scripts/ask_codex.sh '<question>'
#
# The settings it reads, and how Codex is held to the gate's tools: agents.sh and codex.toml.
set -euo pipefail

if [[ $# -ne 1 || -z $1 ]]; then
  echo "usage: scripts/ask_codex.sh '<question>'" >&2
  exit 2
fi

# shellcheck source=scripts/agents.sh
source "$(dirname "${BASH_SOURCE[0]}")/agents.sh"

gate_up
codex_signed_in
codex_token=$(setting "$agents_root/.env.secrets" ANSWER_LINEAGE_CODEX_TOKEN)
run_id="ask-codex-$(date -u +%Y%m%dT%H%M%SZ)"

events=$(mktemp)
session=$(mktemp)
trap 'rm -f "$events" "$session"' EXIT

status=0
run_codex "$1" "$run_id" "$events" "$session" || status=$?

# A failed run's events can end mid-line, so they are printed as written, not parsed.
if ((status != 0)); then
  echo "ask_codex.sh: codex exited $status; its JSON events follow" >&2
  cat "$events" >&2
  exit "$status"
fi

# The final message and the run id; the gate holds the run's answer and its two views.
jq -rs '[.[] | select(.type == "item.completed") | .item | select(.type == "agent_message")
  | .text] | last // ""' "$events"
echo
echo "Run $run_id: read its views with scripts/views.sh $run_id"
