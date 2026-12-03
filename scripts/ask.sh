#!/usr/bin/env bash
# Ask Claude one question with the gate's two tools and nothing else, then print its answer and
# the receipt of its last run_query call.
#
# Usage: scripts/ask.sh '<question>'
#
# Reads three settings, each from its one NAME= line: ANSWER_LINEAGE_GATE_HOST and
# ANSWER_LINEAGE_GATE_PORT from .env, ANSWER_LINEAGE_CLAUDE_TOKEN from .env.secrets, both at the
# checkout's root. Neither file is sourced. The token reaches Claude only through the environment,
# which gate.json reads into the Authorization header.
set -euo pipefail

if [[ $# -ne 1 || -z $1 ]]; then
  echo "usage: scripts/ask.sh '<question>'" >&2
  exit 2
fi

root=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)

# Prints the value of the one NAME= line in a file; exits 1 unless there is exactly one and it is
# not empty.
setting() {
  local file=$1 name=$2 lines
  if [[ ! -f $file ]]; then
    echo "ask.sh: $file is missing" >&2
    exit 1
  fi
  lines=$(grep -E "^${name}=" "$file" || true)
  if [[ -z $lines || $lines == *$'\n'* || -z ${lines#*=} ]]; then
    echo "ask.sh: $file needs exactly one $name= line with a value" >&2
    exit 1
  fi
  printf '%s' "${lines#*=}"
}

ANSWER_LINEAGE_GATE_HOST=$(setting "$root/.env" ANSWER_LINEAGE_GATE_HOST)
ANSWER_LINEAGE_GATE_PORT=$(setting "$root/.env" ANSWER_LINEAGE_GATE_PORT)
ANSWER_LINEAGE_CLAUDE_TOKEN=$(setting "$root/.env.secrets" ANSWER_LINEAGE_CLAUDE_TOKEN)
export ANSWER_LINEAGE_GATE_HOST ANSWER_LINEAGE_GATE_PORT ANSWER_LINEAGE_CLAUDE_TOKEN

url="http://$ANSWER_LINEAGE_GATE_HOST:$ANSWER_LINEAGE_GATE_PORT/mcp"
code=$(curl -s -o /dev/null -w '%{http_code}' "$url" || true)
if [[ $code != 401 ]]; then
  echo "ask.sh: the gate does not answer at $url (HTTP ${code:-none}, expected 401 without a token)" >&2
  exit 1
fi

ANSWER_LINEAGE_RUN_ID="ask-$(date -u +%Y%m%dT%H%M%SZ)"
export ANSWER_LINEAGE_RUN_ID
# The gate gives each warehouse statement 300 seconds and, after the query, runs one what-if
# statement for each group of date calls it can swap. This covers the query and one what-if; a
# query with two or more such groups can run past it.
export MCP_TOOL_TIMEOUT=660000

events=$(mktemp)
trap 'rm -f "$events"' EXIT

status=0
claude -p "$1" --tools "" --strict-mcp-config --mcp-config "$root/gate.json" \
  --allowedTools mcp__gate__lookup,mcp__gate__run_query --no-chrome --setting-sources "" \
  --output-format stream-json --verbose >"$events" || status=$?

# A failed run's stream can end mid-event, so it is printed as written, not parsed.
if ((status != 0)); then
  echo "ask.sh: claude exited $status; its stream-json events follow" >&2
  cat "$events" >&2
  exit "$status"
fi

# The final result text, then the text of the last run_query tool result: the answer and its
# receipt. A tool result's content is a string or a list of content blocks.
jq -rs '
  def text: if type == "string" then . else [.[]? | select(.type == "text") | .text] | join("\n") end;
  [.[] | select(.type == "assistant") | .message.content[]?
    | select(.type == "tool_use" and .name == "mcp__gate__run_query") | .id] as $ids
  | ([.[] | select(.type == "result") | .result] | last) as $result
  | ([.[] | select(.type == "user") | .message.content[]?
      | select(.type == "tool_result" and (.tool_use_id | IN($ids[])))] | last) as $receipt
  | if $receipt == null then
      "ask.sh: no run_query result in run \($run), so no receipt; final text: \($result // "none")\n"
      | halt_error(1)
    else
      "\($result // "")\n\n\($receipt.content | text)"
    end
' --arg run "$ANSWER_LINEAGE_RUN_ID" "$events"
