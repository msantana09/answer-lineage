#!/usr/bin/env bash
# Run every question of a question file through Claude Code and through Codex, each with the
# gate's tools only, and collect what the run report reads.
#
# Usage: scripts/run_questions.sh <questions.json> [<run directory>]
#
# The question file is a JSON list of {"id", "question", "intended_meaning", ...}, as
# questions/flights.json: each id letters, digits and `_`, appearing once; each question and
# intended meaning a non-empty string; a reference_sql, where there is one, a non-empty string.
# The run directory defaults to runs/<UTC date>/; a re-run names the directory of the run it adds
# to.
#
# Before any agent runs, each question's reference_sql runs once per run directory on the gate's
# reference route, with the asker's token, and its rows go to references.jsonl. A re-run skips a
# question whose reference_sql is already there unchanged; a corrected one runs again and its
# line is appended, which the report takes over the earlier one. A refused or failed reference
# query stops the script before any agent runs.
#
# For the whole run, scripts/stand_in.sh answers the agents' questions as the person who asked,
# from the same question file, writing its replies to stand_in.log in the run directory. It
# answers every question waiting at the gate and stops at one from a run it does not know, so
# nothing else asks through the gate meanwhile. When it has stopped, the next run does not start
# and the script exits 1.
#
# Each question runs once per agent, Claude Code first, under the run id
# <UTC time>-<question id>-<agent>, which the gate stamps on that run's receipts. In the run
# directory it writes:
#
#   runs.jsonl       one {"run_id", "question_id", "agent", "answered"} per run, in launch order,
#                    appended to on each re-run; answered is whether the run called answer and
#                    the gate recorded it, rather than refusing it or failing
#   failed.jsonl     one {"run_id", "question_id", "agent", "reason"} per failed run
#   references.jsonl one {"question_id", "sql", "rows"} per reference query, as the gate returns it
#   events/          each run's events: <run id>.jsonl, and for Codex <run id>.session.jsonl, the
#                    session file that lists every tool the model was offered and every call
#   stand_in.log     the stand-in's replies, appended to on each re-run
#   receipts.jsonl   the gate's receipt-log lines whose run id is in runs.jsonl, rewritten whole
#
# A run fails when its agent exits with an error, when any of the gate's five tools was not
# offered to the model, or when its events show a call to any other tool or another tool offered
# (for Codex, one beyond the built-in tools in CODEX_BUILT_IN, which its config cannot turn off;
# a call to one of those passes, except apply_patch, which edits files).
# It stays in runs.jsonl, as every launched run does; a later run of the same question by the same
# agent takes its place in the report. The script exits 1 when any run failed.
#
# Reads ANSWER_LINEAGE_RECEIPTS_COMMAND from .env: a command that prints the gate's receipt log,
# run once after the last question. The asker's token, ANSWER_LINEAGE_ASKER_TOKEN, which the
# reference queries and the stand-in use, is read from .env.secrets before any run starts. The
# other settings it reads: agents.sh.
set -euo pipefail

if [[ $# -lt 1 || $# -gt 2 || ! -f $1 ]]; then
  echo "usage: scripts/run_questions.sh <questions.json> [<run directory>]" >&2
  exit 2
fi
questions_file=$1

# shellcheck source=scripts/agents.sh
source "$(dirname "${BASH_SOURCE[0]}")/agents.sh"

GATE_TOOLS='["search_glossary", "lookup", "ask", "run_query", "answer"]'

# Codex offers these tools whatever its config says: its current models run with a tool that
# executes JavaScript, with no file system or network, holding a few nested tools, and with a tool
# that sends the user a message. None reaches the warehouse, and the gate's tools are kept out of
# the JavaScript tool, so a call to one passes; a call to apply_patch, which edits files, fails the
# run.
CODEX_BUILT_IN='["exec", "wait", "send_message_to_user_async", "apply_patch",
  "list_mcp_resources", "list_mcp_resource_templates", "read_mcp_resource", "clock__curr_time"]'

fail() {
  echo "run_questions.sh: $*" >&2
  exit 1
}

# check_claude <events file>: prints why the run fails, or nothing when it passes. The init event
# lists the tools Claude Code offered the model; each tool_use block is a call.
check_claude() {
  jq -rs --argjson gate "$GATE_TOOLS" '
    ($gate | map("mcp__gate__" + .)) as $allowed
    | [.[] | select(.type == "system" and .subtype == "init")] as $inits
    | if ($inits | length) == 0 then "no init event lists the tools offered"
      else
        ([$inits[] | .tools[]?] | unique) as $tools
        | ($tools - $allowed) as $offered
        | ($allowed - $tools) as $missing
        | ([.[] | select(.type == "assistant") | .message.content[]?
            | select(.type == "tool_use") | .name] | unique - $allowed) as $called
        | ([$inits[] | .mcp_servers[]? | .name] | unique - ["gate"]) as $servers
        | [ if ($missing | length) > 0 then "not offered \($missing | join(", "))" else empty end,
            if ($offered | length) > 0 then "offered \($offered | join(", "))" else empty end,
            if ($called | length) > 0 then "called \($called | join(", "))" else empty end,
            if ($servers | length) > 0 then "connected to \($servers | join(", "))" else empty end ]
        | join("; ")
      end
  ' "$1"
}

# check_codex <events file> <session file>: prints why the run fails, or nothing when it passes.
# The session file records the tools offered to the model (additional_tools) and every call the
# model made, nested calls included; the events carry the calls Codex reports as items.
check_codex() {
  local from_events from_session
  from_events=$(jq -rs --argjson gate "$GATE_TOOLS" --argjson built_in "$CODEX_BUILT_IN" '
    ($built_in - ["apply_patch"]) as $callable
    | [.[] | select(.type == "item.completed") | .item
      | select(
          (.type == "agent_message" or .type == "reasoning" or .type == "error"
           or (.type == "mcp_tool_call" and .server == "gate" and (.tool | IN($gate[])))
           or (.type == "mcp_tool_call" and (.tool | IN($callable[]))))
          | not)
      | if .type == "mcp_tool_call" then "\(.server).\(.tool)" else .type end]
    | unique | if length > 0 then "events show \(join(", "))" else empty end
  ' "$1")
  from_session=$(jq -rs --argjson gate "$GATE_TOOLS" --argjson built_in "$CODEX_BUILT_IN" '
    # A tool in the model tool list, or nested in the code-running tool, whose description gives
    # each nested tool a "### `name`" heading.
    def named: [.. | objects | select((.type == "function" or .type == "custom")
      and (.name | type) == "string")
      | .name, (.description // "" | scan("### `([A-Za-z0-9_]+)`") | .[0])];
    ([.[] | select(.type == "response_item" and .payload.type == "additional_tools")
      | .payload | named[]] | unique) as $tools
    | ($tools - $gate - $built_in) as $offered
    | ($gate - $tools) as $missing
    | ([.[] | select(.type == "response_item") | .payload
        | select(.type | test("_call$")) | .name // .type] | unique - $gate
        - ($built_in - ["apply_patch"])) as $called
    | ([.[] | select(.type == "event_msg" and .payload.type == "item_completed")
        | .payload.item.type // "unknown"] | unique
        - ["AgentMessage", "Reasoning", "UserMessage", "McpToolCall"]) as $items
    | [ if ($missing | length) > 0 then "not offered \($missing | join(", "))" else empty end,
        if ($offered | length) > 0 then "offered \($offered | join(", "))" else empty end,
        if ($called | length) > 0 then "called \($called | join(", "))" else empty end,
        if ($items | length) > 0 then "recorded \($items | join(", "))" else empty end ]
    | join("; ")
  ' "$2")
  printf '%s' "$from_events${from_events:+${from_session:+; }}$from_session"
}

# answered_claude <events file>: prints true when the run called answer and the gate recorded it,
# and false otherwise. A refused or failed call comes back as an error result.
answered_claude() {
  jq -rs '
    [.[] | select(.type == "assistant") | .message.content[]?
      | select(.type == "tool_use" and .name == "mcp__gate__answer") | .id] as $ids
    | any(.[] | select(.type == "user") | .message.content[]?
        | select(.type == "tool_result" and (.tool_use_id | IN($ids[]))); .is_error != true)
  ' "$1"
}

# answered_codex <events file>: the same for a Codex run, from its answer items. A refused or
# failed call carries no structured result.
answered_codex() {
  jq -rs '
    any(.[] | select(.type == "item.completed") | .item
        | select(.type == "mcp_tool_call" and .server == "gate" and .tool == "answer");
      .status == "completed" and (.result.structured_content | type) == "object")
  ' "$1"
}

questions=$(jq -c . "$questions_file") || fail "$questions_file is not JSON"
if [[ $(jq '
    type == "array" and length > 0
    and all(.[]; type == "object"
      and (.id | type == "string" and test("^[A-Za-z0-9_]+$"))
      and (.question | type == "string" and test("\\S"))
      and (.intended_meaning | type == "string" and test("\\S"))
      and ((has("reference_sql") | not) or (.reference_sql | type == "string" and test("\\S"))))
    and (map(.id) | unique | length) == length
  ' <<<"$questions") != true ]]; then
  fail "$questions_file is not a list of {\"id\", \"question\", \"intended_meaning\"} with distinct ids of letters, digits and _, each reference_sql a non-empty string"
fi

receipts_command=$(setting "$agents_root/.env" ANSWER_LINEAGE_RECEIPTS_COMMAND)
gate_up
codex_signed_in
claude_token=$(setting "$agents_root/.env.secrets" ANSWER_LINEAGE_CLAUDE_TOKEN)
codex_token=$(setting "$agents_root/.env.secrets" ANSWER_LINEAGE_CODEX_TOKEN)
asker_token=$(setting "$agents_root/.env.secrets" ANSWER_LINEAGE_ASKER_TOKEN)

dir=${2:-$agents_root/runs/$(date -u +%F)}
mkdir -p "$dir/events"
touch "$dir/runs.jsonl" "$dir/failed.jsonl" "$dir/references.jsonl"

count=$(jq length <<<"$questions")
references_url="http://$ANSWER_LINEAGE_GATE_HOST:$ANSWER_LINEAGE_GATE_PORT/references"
for ((index = 0; index < count; index++)); do
  question_id=$(jq -r ".[$index].id" <<<"$questions")
  sql=$(jq -r ".[$index].reference_sql // empty" <<<"$questions")
  # The gate records the query with its surrounding whitespace removed.
  if [[ -z $sql ]] || [[ $(jq -s --arg id "$question_id" --arg sql "$sql" '
      ($sql | sub("^\\s+"; "") | sub("\\s+$"; "")) as $stripped
      | any(.[]; .question_id == $id and .sql == $stripped)
    ' "$dir/references.jsonl") == true ]]; then
    continue
  fi
  body=$(jq -n --arg sql "$sql" '{sql: $sql}')
  # The asker's token goes in a header read from standard input, off the command line.
  line=$(printf 'Authorization: Bearer %s\n' "$asker_token" |
    curl -sS --fail-with-body -H @- -H 'Content-Type: application/json' --data-binary "$body" \
      "$references_url/$question_id") ||
    fail "the reference query of $question_id did not run: $line"
  jq -c . <<<"$line" >>"$dir/references.jsonl"
  echo "reference $question_id"
done

stand_in_pid=""
receipts=""
# Stops the stand-in and removes the receipt copy, however the script ends.
cleanup() {
  if [[ -n $stand_in_pid ]]; then
    kill "$stand_in_pid" 2>/dev/null || true
    wait "$stand_in_pid" 2>/dev/null || true
  fi
  if [[ -n $receipts ]]; then
    rm -f "$receipts"
  fi
}
trap cleanup EXIT
trap 'exit 130' INT TERM

"$agents_root/scripts/stand_in.sh" "$questions_file" >>"$dir/stand_in.log" 2>&1 &
stand_in_pid=$!

failed=0
for ((index = 0; index < count; index++)); do
  question_id=$(jq -r ".[$index].id" <<<"$questions")
  question=$(jq -r ".[$index].question" <<<"$questions")
  for agent in claude codex; do
    kill -0 "$stand_in_pid" 2>/dev/null || fail "the stand-in asker stopped; see $dir/stand_in.log"
    run_id="$(date -u +%Y%m%dT%H%M%SZ)-$question_id-$agent"
    events="$dir/events/$run_id.jsonl"
    status=0
    if [[ $agent == claude ]]; then
      run_claude "$question" "$run_id" "$events" || status=$?
      if ((status == 0)); then
        reason=$(check_claude "$events")
      else
        reason="claude exited $status"
      fi
      answered=$(answered_claude "$events" 2>/dev/null || echo false)
    else
      session="$dir/events/$run_id.session.jsonl"
      run_codex "$question" "$run_id" "$events" "$session" || status=$?
      if ((status == 0)); then
        reason=$(check_codex "$events" "$session")
      else
        reason="codex exited $status"
      fi
      answered=$(answered_codex "$events" 2>/dev/null || echo false)
    fi
    jq -cn --arg run_id "$run_id" --arg question_id "$question_id" --arg agent "$agent" \
      --argjson answered "$answered" \
      '{run_id: $run_id, question_id: $question_id, agent: $agent, answered: $answered}' \
      >>"$dir/runs.jsonl"
    if [[ -z $reason ]]; then
      echo "passed $run_id"
    else
      jq -cn --arg run_id "$run_id" --arg question_id "$question_id" --arg agent "$agent" \
        --arg reason "$reason" \
        '{run_id: $run_id, question_id: $question_id, agent: $agent, reason: $reason}' \
        >>"$dir/failed.jsonl"
      echo "FAILED $run_id: $reason"
      failed=$((failed + 1))
    fi
  done
done

receipts=$(mktemp)
bash -c "$receipts_command" >"$receipts" || fail "ANSWER_LINEAGE_RECEIPTS_COMMAND failed"
jq -c --slurpfile runs "$dir/runs.jsonl" \
  '($runs | map(.run_id)) as $ids | select(.run_id | IN($ids[]))' "$receipts" \
  >"$dir/receipts.jsonl"
echo "$(wc -l <"$dir/receipts.jsonl" | tr -d ' ') receipts in $dir/receipts.jsonl"

if ((failed > 0)); then
  echo "run_questions.sh: $failed runs failed; see $dir/failed.jsonl" >&2
  exit 1
fi
