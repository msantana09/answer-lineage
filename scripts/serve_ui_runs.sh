#!/usr/bin/env bash
# Run the questions people ask in the browser, until stopped: take each one from the gate as it
# arrives, run its agent (Claude Code or Codex) on it with the gate's tools and nothing else, and
# tell the gate how the agent exited. Each run starts in the background as soon as it is taken,
# so a run waiting on its asker's reply holds up no other. The person follows the run, replies to
# the agent's questions and reads the answer in the browser.
#
# Usage: scripts/serve_ui_runs.sh
#
# Each run's events go to runs/ui/events/<run id>.jsonl, and for Codex the session file it
# recorded to <run id>.session.jsonl. Stopping the runner (Ctrl-C) stops the runs it started and
# reports each to the gate as failed: the runner stopped during the run. While the gate does not
# answer, the runner says so and keeps asking every 2 seconds.
#
# Reads the asker's token, ANSWER_LINEAGE_ASKER_TOKEN, with both agents' tokens from .env.secrets
# before any run starts; the asker's token reaches curl on its standard input. The other settings
# it reads, and how each agent is held to the gate's tools: agents.sh.
set -euo pipefail

if [[ $# -ne 0 ]]; then
  echo "usage: scripts/serve_ui_runs.sh" >&2
  exit 2
fi

# shellcheck source=scripts/agents.sh
source "$(dirname "${BASH_SOURCE[0]}")/agents.sh"

POLL_SECONDS=2
STOPPED='{"reason": "the runner stopped during the run"}'

gate_up
codex_signed_in
claude_token=$(setting "$agents_root/.env.secrets" ANSWER_LINEAGE_CLAUDE_TOKEN)
codex_token=$(setting "$agents_root/.env.secrets" ANSWER_LINEAGE_CODEX_TOKEN)
asker_token=$(setting "$agents_root/.env.secrets" ANSWER_LINEAGE_ASKER_TOKEN)
base="http://$ANSWER_LINEAGE_GATE_HOST:$ANSWER_LINEAGE_GATE_PORT"

dir="$agents_root/runs/ui"
mkdir -p "$dir/events"
# One empty file per run in progress, named by its run id, so stopping can report each.
running=$(mktemp -d)

# gate <curl args>: curl with the asker's token as a header read from standard input.
gate() {
  printf 'Authorization: Bearer %s\n' "$asker_token" | curl -sS --fail-with-body -H @- "$@"
}

# report <run id> <body>: tells the gate the run is done. A refusal is printed and the runner goes
# on: the gate refuses a run it already ended, as it does every run in progress when it restarts.
report() {
  local answer
  if ! answer=$(gate -X POST -H 'Content-Type: application/json' --data-binary "$2" \
    "$base/runner/$1/done" 2>&1); then
    echo "serve_ui_runs.sh: the gate did not take the end of $1: $answer" >&2
  fi
}

# serve <run id> <agent> <question>: runs the agent on the question and reports how it exited.
serve() {
  local run_id=$1 agent=$2 question=$3 status=0
  local events="$dir/events/$run_id.jsonl"
  case $agent in
    claude) run_claude "$question" "$run_id" "$events" || status=$? ;;
    codex) run_codex "$question" "$run_id" "$events" "$dir/events/$run_id.session.jsonl" || status=$? ;;
    *)
      report "$run_id" "$(jq -cn --arg agent "$agent" '{reason: "no agent is named \($agent)"}')"
      rm -f "$running/$run_id"
      return
      ;;
  esac
  echo "ended $run_id: $agent exited $status"
  report "$run_id" "$(jq -cn --argjson exit "$status" '{exit: $exit}')"
  rm -f "$running/$run_id"
}

# descendants <pid>: prints every process the process started, and theirs, one per line.
descendants() {
  local child
  for child in $(pgrep -P "$1" || true); do
    echo "$child"
    descendants "$child"
  done
}

# Reports every run in progress as stopped, then stops the runs and the agents they started.
cleanup() {
  local marker pids
  for marker in "$running"/*; do
    if [[ -e $marker ]]; then
      report "$(basename "$marker")" "$STOPPED"
    fi
  done
  pids=$(for pid in $(jobs -p); do
    echo "$pid"
    descendants "$pid"
  done)
  if [[ -n $pids ]]; then
    # shellcheck disable=SC2086 # one process id per word
    kill $pids 2>/dev/null || true
  fi
  rm -rf "$running"
}
trap cleanup EXIT
trap 'exit 130' INT TERM

echo "Taking the browser's questions from $base; stop with Ctrl-C."
while true; do
  if ! claimed=$(gate -X POST "$base/runner/claim" 2>&1); then
    echo "serve_ui_runs.sh: the gate did not answer: $claimed" >&2
    sleep "$POLL_SECONDS"
    continue
  fi
  if [[ -z $claimed ]]; then
    sleep "$POLL_SECONDS"
    continue
  fi
  run_id=$(jq -r '.run_id' <<<"$claimed")
  agent=$(jq -r '.agent' <<<"$claimed")
  question=$(jq -r '.question' <<<"$claimed")
  touch "$running/$run_id"
  echo "started $run_id: $agent"
  serve "$run_id" "$agent" "$question" &
done
