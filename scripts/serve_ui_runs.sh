#!/usr/bin/env bash
# Run the questions people ask in the browser, until stopped: take each one from the gate as it
# arrives, run the agent on it with the gate's tools and nothing else, and tell the gate how the
# agent exited. The agent is Claude Code, or Codex with --agent codex; the gate records which one
# took each run, and the browser names it. Each run starts in the background as soon as it is
# taken, so a run waiting on its asker's reply holds up no other. The person follows the run,
# replies to the agent's questions and reads the answer in the browser.
#
# Usage: scripts/serve_ui_runs.sh [--agent claude|codex]
#
# Each run's events go to runs/ui/events/<run id>.jsonl, and for Codex the session file it
# recorded to <run id>.session.jsonl. Stopping the runner (Ctrl-C) stops the runs it started and
# reports each to the gate as stopped, which shows as failed unless its agent had already answered.
# It exits at the start unless the gate answers. Once running, while the gate does not answer,
# the runner says so and keeps asking every 2 seconds, for new questions and for a run's end alike.
#
# Reads the asker's token, ANSWER_LINEAGE_ASKER_TOKEN, with the agent's token from .env.secrets
# before any run starts; the asker's token reaches curl on its standard input. For Codex, checks
# first that Codex is signed in for these runs. The other settings it reads, and how each agent is
# held to the gate's tools: agents.sh.
set -euo pipefail

agent=claude
if [[ $# -eq 2 && $1 == --agent && ($2 == claude || $2 == codex) ]]; then
  agent=$2
elif [[ $# -ne 0 ]]; then
  echo "usage: scripts/serve_ui_runs.sh [--agent claude|codex]" >&2
  exit 2
fi

# shellcheck source=scripts/agents.sh
source "$(dirname "${BASH_SOURCE[0]}")/agents.sh"

POLL_SECONDS=2
STOPPED='{"reason": "the runner stopped during the run"}'

gate_up
if [[ $agent == codex ]]; then
  codex_signed_in
  codex_token=$(setting "$agents_root/.env.secrets" ANSWER_LINEAGE_CODEX_TOKEN)
else
  claude_token=$(setting "$agents_root/.env.secrets" ANSWER_LINEAGE_CLAUDE_TOKEN)
fi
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

# report <run id> <body>: tells the gate the run is done. A failure is printed; it returns 1 only
# when the gate was not reached. A refusal is final: the gate refuses a run it already ended, as it
# does every run in progress when it restarts.
report() {
  local answer code=0
  answer=$(gate -X POST -H 'Content-Type: application/json' --data-binary "$2" \
    "$base/runner/$1/done" 2>&1) || code=$?
  if ((code != 0)); then
    echo "serve_ui_runs.sh: the gate did not take the end of $1: $answer" >&2
  fi
  # curl exits 22 when the gate answered with an error status; any other failure reached no gate.
  ((code == 0 || code == 22))
}

# finish <run id> <body>: reports the run done, asking again every POLL_SECONDS until the gate is
# reached, and only then drops its marker, so stopping the runner meanwhile still reports it.
finish() {
  until report "$1" "$2"; do
    sleep "$POLL_SECONDS"
  done
  rm -f "$running/$1"
}

# serve <run id> <question>: runs the agent on the question and reports how it exited.
serve() {
  local run_id=$1 question=$2 status=0
  local events="$dir/events/$run_id.jsonl"
  case $agent in
    claude) run_claude "$question" "$run_id" "$events" || status=$? ;;
    codex) run_codex "$question" "$run_id" "$events" "$dir/events/$run_id.session.jsonl" || status=$? ;;
  esac
  echo "ended $run_id: $agent exited $status"
  finish "$run_id" "$(jq -cn --argjson exit "$status" '{exit: $exit}')"
}

# descendants <pid>: prints every process the process started, and theirs, one per line.
descendants() {
  local child
  for child in $(pgrep -P "$1" || true); do
    echo "$child"
    descendants "$child"
  done
}

# Reports every run in progress as stopped, once each, then stops the runs and the agents they
# started.
cleanup() {
  local marker pids
  for marker in "$running"/*; do
    if [[ -e $marker ]]; then
      report "$(basename "$marker")" "$STOPPED" || true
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

claim=$(jq -cn --arg agent "$agent" '{agent: $agent}')
echo "Taking the browser's questions from $base for $agent; stop with Ctrl-C."
while true; do
  if ! claimed=$(gate -X POST -H 'Content-Type: application/json' --data-binary "$claim" \
    "$base/runner/claim" 2>&1); then
    echo "serve_ui_runs.sh: the gate did not answer: $claimed" >&2
    sleep "$POLL_SECONDS"
    continue
  fi
  if [[ -z $claimed ]]; then
    sleep "$POLL_SECONDS"
    continue
  fi
  run_id=$(jq -r '.run_id' <<<"$claimed")
  question=$(jq -r '.question' <<<"$claimed")
  touch "$running/$run_id"
  echo "started $run_id: $agent"
  serve "$run_id" "$question" &
done
