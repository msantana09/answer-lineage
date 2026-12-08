#!/usr/bin/env bash
# Answer the oldest question an agent is waiting on: show it with its options, read a reply, and
# send it to the gate. Type an option's number to pick it, or anything else to answer in your own
# words. With no question waiting, says so and exits.
#
# Usage: scripts/reply.sh
#
# Reads ANSWER_LINEAGE_GATE_HOST and ANSWER_LINEAGE_GATE_PORT from .env, and
# ANSWER_LINEAGE_ASKER_TOKEN from the secrets file beside it, each from its one NAME= line, the
# same way scripts/ask.sh reads its settings. The token reaches curl on its standard input, never
# on the command line.
set -euo pipefail

if [[ $# -ne 0 ]]; then
  echo "usage: scripts/reply.sh" >&2
  exit 2
fi

root=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)

# Prints the value of the one NAME= line in a file; exits 1 unless there is exactly one and it is
# not empty.
setting() {
  local file=$1 name=$2 lines
  if [[ ! -f $file ]]; then
    echo "reply.sh: $file is missing" >&2
    exit 1
  fi
  lines=$(grep -E "^${name}=" "$file" || true)
  if [[ -z $lines || $lines == *$'\n'* || -z ${lines#*=} ]]; then
    echo "reply.sh: $file needs exactly one $name= line with a value" >&2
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

waiting=$(gate "$url")
if [[ $(jq 'length' <<<"$waiting") -eq 0 ]]; then
  echo "No question is waiting."
  exit 0
fi

question=$(jq '.[0]' <<<"$waiting")
id=$(jq -r '.id' <<<"$question")
count=$(jq '.options | length' <<<"$question")
jq -r '"Run \(.run_id), from \(.agent):\n\n\(.question)\n"' <<<"$question"
jq -r '.options | to_entries[] | "  \(.key + 1). \(.value)"' <<<"$question"
echo
read -r -p "Your reply (a number to pick, or your own words): " reply

if [[ $reply =~ ^[0-9]+$ ]] && ((10#$reply >= 1 && 10#$reply <= count)); then
  body=$(jq -n --argjson option "$((10#$reply))" '{option: $option}')
else
  body=$(jq -n --arg words "$reply" '{words: $words}')
fi

answered=$(gate -X POST -H 'Content-Type: application/json' --data-binary "$body" "$url/$id")
jq -r 'if .option then "Sent: option \(.option), \(.words)" else "Sent: \(.words)" end' <<<"$answered"
