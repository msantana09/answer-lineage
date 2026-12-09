#!/usr/bin/env bash
# The stand-in asker: answers every question agents put to the asker, in the place of the person
# who asked, until stopped. Each reply comes from Claude (Opus 5.5, through the claude command)
# playing that person: it is given the question they asked and what they meant by it, and answers
# only what the agent asks, briefly, in their words. It picks an option by its number when one
# says what they meant, answers in its own words when none does, and to a technical question
# says it does not know and the agent should decide. The gate records every reply.
#
# Usage: scripts/stand_in.sh <questions.json>
#
# The question file is a JSON list of {"id", "question", "intended_meaning", ...}. A run's id ends
# in -<question id>-<agent>, as scripts/run_questions.sh writes it; a question from a run whose
# question id is not in the file stops the stand-in, since it cannot know what was meant.
# Reads ANSWER_LINEAGE_GATE_HOST and ANSWER_LINEAGE_GATE_PORT from .env and
# ANSWER_LINEAGE_ASKER_TOKEN from the secrets file beside it, as scripts/reply.sh does.
set -euo pipefail

if [[ $# -ne 1 ]]; then
  echo "usage: scripts/stand_in.sh <questions.json>" >&2
  exit 2
fi
questions_file=$1
jq -e 'type == "array"' "$questions_file" >/dev/null || {
  echo "stand_in.sh: $questions_file is not a JSON list" >&2
  exit 1
}

root=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
MODEL=claude-opus-5-5
POLL_SECONDS=2

# Prints the value of the one NAME= line in a file; exits 1 unless there is exactly one and it is
# not empty.
setting() {
  local file=$1 name=$2 lines
  if [[ ! -f $file ]]; then
    echo "stand_in.sh: $file is missing" >&2
    exit 1
  fi
  lines=$(grep -E "^${name}=" "$file" || true)
  if [[ -z $lines || $lines == *$'\n'* || -z ${lines#*=} ]]; then
    echo "stand_in.sh: $file needs exactly one $name= line with a value" >&2
    exit 1
  fi
  printf '%s' "${lines#*=}"
}

host=$(setting "$root/.env" ANSWER_LINEAGE_GATE_HOST)
port=$(setting "$root/.env" ANSWER_LINEAGE_GATE_PORT)
token=$(setting "$root/.env.secrets" ANSWER_LINEAGE_ASKER_TOKEN)
url="http://$host:$port/questions"

# curl with the asker's token as a header read from standard input.
gate() {
  printf 'Authorization: Bearer %s\n' "$token" | curl -sS --fail-with-body -H @- "$@"
}

instructions='You are standing in for a busy executive who asked a data team a question. An analyst
working on it is asking you something. Answer only what they ask, in one short line, in your own
plain words, the way that executive would; never explain how to compute anything and never offer
more than was asked. If one of the numbered options says what you meant, reply with its number
alone. If none does, reply in a few words. If the question is technical (columns, tables, SQL,
methods) and not about what you meant, reply: I do not know, you decide.'

while true; do
  waiting=$(gate "$url")
  if [[ $(jq 'length' <<<"$waiting") -eq 0 ]]; then
    sleep "$POLL_SECONDS"
    continue
  fi
  question=$(jq '.[0]' <<<"$waiting")
  id=$(jq -r '.id' <<<"$question")
  run_id=$(jq -r '.run_id' <<<"$question")
  question_id=$(sed -E 's/^.*-([A-Za-z0-9_]+)-[a-z]+$/\1/' <<<"$run_id")
  asked=$(jq --arg id "$question_id" '.[] | select(.id == $id)' "$questions_file")
  if [[ -z $asked ]]; then
    echo "stand_in.sh: run $run_id names question $question_id, which $questions_file lacks" >&2
    exit 1
  fi
  prompt=$(jq -rn --argjson asked "$asked" --argjson q "$question" '
    "The question you asked: \($asked.question)\n"
    + "What you meant by it: \($asked.intended_meaning)\n\n"
    + "The analyst asks: \($q.question)\n"
    + ($q.options | to_entries | map("  \(.key + 1). \(.value)") | join("\n"))')
  reply=$(claude -p "$prompt" --model "$MODEL" --system-prompt "$instructions" --tools "" \
    --strict-mcp-config --setting-sources "" --no-chrome --output-format json | jq -r '.result')
  reply=$(tr -s '[:space:]' ' ' <<<"$reply" | sed -E 's/^ //; s/ $//; s/\.$//')
  count=$(jq '.options | length' <<<"$question")
  if [[ $reply =~ ^[0-9]+$ ]] && ((10#$reply >= 1 && 10#$reply <= count)); then
    body=$(jq -n --argjson option "$((10#$reply))" '{option: $option}')
  else
    body=$(jq -n --arg words "$reply" '{words: $words}')
  fi
  answered=$(gate -X POST -H 'Content-Type: application/json' --data-binary "$body" "$url/$id")
  jq -r --arg run "$run_id" \
    'if .option then "\($run): option \(.option), \(.words)" else "\($run): \(.words)" end' \
    <<<"$answered"
done
