# shellcheck shell=bash
# Runs Claude Code or Codex on one question with the gate's five tools and nothing else. Sourced
# by the launchers in this directory, never run on its own.
#
# Reads four settings, each from its one NAME= line: ANSWER_LINEAGE_GATE_HOST and
# ANSWER_LINEAGE_GATE_PORT from .env, ANSWER_LINEAGE_CLAUDE_TOKEN and ANSWER_LINEAGE_CODEX_TOKEN
# from .env.secrets, both at the checkout's root. Neither file is sourced. Each token reaches only
# its own agent, through that agent's environment: gate.json reads Claude's into the Authorization
# header, and codex.toml names the variable Codex reads its own from.
#
# Both agents start in an empty directory of their own, so neither reads this checkout's files or
# instructions. Each run sends its run id and its question in the gate's headers; the gate refuses
# an answer call without the question, which it checks the answer against.
#
# A run_query or answer call sends nothing until its result is ready: the query, up to 300 seconds
# on the warehouse; an ask call waits for the asker's reply. Claude Code aborts an HTTP tool call
# after 60 seconds without a first byte and after 5 minutes idle unless the server's entry sets
# `timeout`, which raises both; gate.json sets it to Claude Code's own default tool limit, about
# 28 hours. codex.toml gives Codex the same limit (`tool_timeout_sec`), so neither agent cuts a
# gate call short.
#
# A result returns every row of its query. Each agent holds back part of an MCP tool result over
# its limit: Claude Code over MAX_MCP_OUTPUT_TOKENS (25,000 by default), Codex over the tool's
# `output_token_limit` (10,000 by default for its current models). Neither run has another tool
# to read the rest, so both limits are raised past any result that fits the model's context: the
# agent reads every row, at the cost of that context.

agents_root=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
agents_script=$(basename "$0")

# Prints the value of the one NAME= line in a file; exits 1 unless there is exactly one and it is
# not empty.
setting() {
  local file=$1 name=$2 lines
  if [[ ! -f $file ]]; then
    echo "$agents_script: $file is missing" >&2
    exit 1
  fi
  lines=$(grep -E "^${name}=" "$file" || true)
  if [[ -z $lines || $lines == *$'\n'* || -z ${lines#*=} ]]; then
    echo "$agents_script: $file needs exactly one $name= line with a value" >&2
    exit 1
  fi
  printf '%s' "${lines#*=}"
}

# Reads the gate's address and checks the gate answers there; exits 1 when it does not. Sets
# gate_url.
gate_up() {
  ANSWER_LINEAGE_GATE_HOST=$(setting "$agents_root/.env" ANSWER_LINEAGE_GATE_HOST)
  ANSWER_LINEAGE_GATE_PORT=$(setting "$agents_root/.env" ANSWER_LINEAGE_GATE_PORT)
  export ANSWER_LINEAGE_GATE_HOST ANSWER_LINEAGE_GATE_PORT
  gate_url="http://$ANSWER_LINEAGE_GATE_HOST:$ANSWER_LINEAGE_GATE_PORT/mcp"
  local code
  code=$(curl -s -o /dev/null -w '%{http_code}' "$gate_url" || true)
  if [[ $code != 401 ]]; then
    echo "$agents_script: the gate does not answer at $gate_url (HTTP ${code:-none}, expected 401 without a token)" >&2
    exit 1
  fi
}

# question_header <question>: prints the question for the question header, every byte
# percent-encoded so any text fits in a header.
question_header() {
  printf '%s' "$1" | od -An -v -tx1 | tr -d ' \n' | sed 's/../%&/g'
}

# Codex's own home for these runs: its sign-in, the config.toml written from codex.toml, and the
# session files that record what each run offered and called. Kept apart from any other Codex
# home, so none of its instructions, skills, hooks or servers reach the agent.
codex_home="$agents_root/.codex-home"

# Exits 1 unless Codex is signed in in its home for these runs.
codex_signed_in() {
  mkdir -p "$codex_home"
  if ! CODEX_HOME=$codex_home codex login status >/dev/null 2>&1; then
    echo "$agents_script: Codex is not signed in for these runs; run: CODEX_HOME=$codex_home codex login" >&2
    exit 1
  fi
}

# Each agent's token, read by the launcher before any run starts:
#   claude_token=$(setting "$agents_root/.env.secrets" ANSWER_LINEAGE_CLAUDE_TOKEN)
#   codex_token=$(setting "$agents_root/.env.secrets" ANSWER_LINEAGE_CODEX_TOKEN)
# A launcher calls run_claude and run_codex where a failure does not stop it, so neither reads a
# token itself.

# run_claude <question> <run id> <events file>: runs Claude Code on the question, writing its
# stream-json events to the events file; returns Claude Code's exit status. Call gate_up and set
# claude_token first.
# shellcheck disable=SC2154 # claude_token is set by the launcher
run_claude() {
  local question=$1 run_id=$2 events=$3 workdir status=0
  workdir=$(mktemp -d)
  (
    cd "$workdir"
    # Plugin directories named in the launching shell would load their hooks and context into the
    # agent, which --setting-sources does not cover; the agent sees only the gate's tools.
    unset CLAUDE_CODE_PLUGIN_DIRS
    ANSWER_LINEAGE_CLAUDE_TOKEN=$claude_token ANSWER_LINEAGE_RUN_ID=$run_id \
      ANSWER_LINEAGE_QUESTION=$(question_header "$question") MAX_MCP_OUTPUT_TOKENS=1000000 \
      claude -p --model claude-opus-5-5 --tools "" --strict-mcp-config \
      --mcp-config "$agents_root/gate.json" \
      --allowedTools mcp__gate__search_glossary,mcp__gate__lookup,mcp__gate__ask,mcp__gate__run_query,mcp__gate__answer \
      --no-chrome --setting-sources "" --output-format stream-json --verbose \
      -- "$question" </dev/null
  ) >"$events" || status=$?
  rm -rf "$workdir"
  return "$status"
}

# run_codex <question> <run id> <events file> <session file>: runs Codex on the question, writing
# its JSON events to the events file and copying the session file it recorded, which holds every
# tool it was offered and every call it made, to the session file; returns Codex's exit status.
# Call gate_up and codex_signed_in and set codex_token first.
# shellcheck disable=SC2154 # codex_token is set by the launcher
run_codex() {
  local question=$1 run_id=$2 events=$3 session=$4 workdir thread status=0
  # TOML reads no environment, so the gate's URL is appended to codex.toml's last table, the gate's.
  # The file is written beside the config and moved into place, so a Codex run starting meanwhile
  # reads it whole.
  local config
  config=$(mktemp "$codex_home/config.XXXXXX")
  { cat "$agents_root/codex.toml"; printf 'url = "%s"\n' "$gate_url"; } >"$config"
  mv "$config" "$codex_home/config.toml"
  workdir=$(mktemp -d)
  (
    cd "$workdir"
    CODEX_HOME=$codex_home ANSWER_LINEAGE_CODEX_TOKEN=$codex_token ANSWER_LINEAGE_RUN_ID=$run_id \
      ANSWER_LINEAGE_QUESTION=$(question_header "$question") \
      codex exec --strict-config --skip-git-repo-check --sandbox read-only --json \
      -- "$question" </dev/null
  ) >"$events" || status=$?
  rm -rf "$workdir"
  thread=$(jq -r 'select(.type == "thread.started") | .thread_id' "$events" 2>/dev/null | head -n 1)
  local recorded=()
  if [[ -n $thread ]]; then
    recorded=("$codex_home"/sessions/*/*/*/rollout-*"$thread".jsonl)
  fi
  if [[ ${#recorded[@]} -ne 1 || ! -f ${recorded[0]} ]]; then
    echo "$agents_script: no session file recorded for Codex thread ${thread:-none}" >&2
    return 1
  fi
  cp "${recorded[0]}" "$session"
  return "$status"
}
