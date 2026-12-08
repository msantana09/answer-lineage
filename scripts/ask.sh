#!/usr/bin/env bash
# Ask Claude one question with the gate's tools and nothing else, then print its answer and the
# receipt of its last run_query call. When Claude asks you something, answer it with
# scripts/reply.sh in a second terminal: the run waits for your reply.
#
# Usage: scripts/ask.sh '<question>'
#
# Reads three settings, each from its one NAME= line: ANSWER_LINEAGE_GATE_HOST and
# ANSWER_LINEAGE_GATE_PORT from .env, ANSWER_LINEAGE_CLAUDE_TOKEN from .env.secrets, both at the
# checkout's root. Neither file is sourced. The token reaches Claude only through the environment,
# which gate.json reads into the Authorization header.
#
# A run_query call sends nothing until its answer is ready: the query and its date what-ifs, each
# up to 300 seconds on the warehouse, with no bound on how many what-ifs a query gets. Claude Code
# aborts an HTTP tool call after 60 seconds without a first byte and after 5 minutes idle unless
# the server's entry sets `timeout`, which raises both; gate.json sets it to Claude Code's own
# default tool limit, about 28 hours, so neither cuts a gate call short.
#
# An answer also returns every row of every what-if, one run of the query per other date column.
# Claude Code holds back an MCP tool result over MAX_MCP_OUTPUT_TOKENS (25,000 by default) and
# this run has no tool to read it another way, so the limit is raised past any result that fits
# the model's context: the agent reads every row, at the cost of that context.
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
MAX_MCP_OUTPUT_TOKENS=1000000
export ANSWER_LINEAGE_RUN_ID MAX_MCP_OUTPUT_TOKENS

events=$(mktemp)
trap 'rm -f "$events"' EXIT

status=0
claude -p "$1" --tools "" --strict-mcp-config --mcp-config "$root/gate.json" \
  --allowedTools mcp__gate__search_glossary,mcp__gate__lookup,mcp__gate__ask,mcp__gate__run_query --no-chrome --setting-sources "" \
  --output-format stream-json --verbose >"$events" || status=$?

# A failed run's stream can end mid-event, so it is printed as written, not parsed.
if ((status != 0)); then
  echo "ask.sh: claude exited $status; its stream-json events follow" >&2
  cat "$events" >&2
  exit "$status"
fi

# The final result text, then the receipt of the last run_query call: the receipt of its answer
# as indented JSON, since Claude Code passes the agent the structured answer, or the call's own
# text when the gate refused or failed it. A tool result's content is a string or a list of
# content blocks.
jq -rs '
  def text: if type == "string" then . else [.[]? | select(.type == "text") | .text] | join("\n") end;
  def receipt: (try fromjson catch null) as $answer
    | if ($answer | type) == "object" and ($answer.receipt | type) == "object"
      then $answer.receipt else . end;
  [.[] | select(.type == "assistant") | .message.content[]?
    | select(.type == "tool_use" and .name == "mcp__gate__run_query") | .id] as $ids
  | ([.[] | select(.type == "result") | .result] | last) as $result
  | ([.[] | select(.type == "user") | .message.content[]?
      | select(.type == "tool_result" and (.tool_use_id | IN($ids[])))] | last) as $receipt
  | if $receipt == null then
      "ask.sh: no run_query result in run \($run), so no receipt; final text: \($result // "none")\n"
      | halt_error(1)
    else
      "\($result // "")\n", ($receipt.content | text | receipt)
    end
' --arg run "$ANSWER_LINEAGE_RUN_ID" "$events"
