#!/usr/bin/env bash
# Fetch a run's asker view and reviewer view from the gate and open both in the browser.
#
# Usage: scripts/views.sh <run id>
#
# Reads ANSWER_LINEAGE_GATE_HOST and ANSWER_LINEAGE_GATE_PORT from .env and
# ANSWER_LINEAGE_ASKER_TOKEN from the secrets file beside it, as scripts/reply.sh does; the token
# reaches curl on its standard input. The pages are written to views/<run id>/ in this checkout.
set -euo pipefail

if [[ $# -ne 1 || ! $1 =~ ^[A-Za-z0-9_.:-]+$ ]]; then
  echo "usage: scripts/views.sh <run id>" >&2
  exit 2
fi
run_id=$1

root=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)

# Prints the value of the one NAME= line in a file; exits 1 unless there is exactly one and it is
# not empty.
setting() {
  local file=$1 name=$2 lines
  if [[ ! -f $file ]]; then
    echo "views.sh: $file is missing" >&2
    exit 1
  fi
  lines=$(grep -E "^${name}=" "$file" || true)
  if [[ -z $lines || $lines == *$'\n'* || -z ${lines#*=} ]]; then
    echo "views.sh: $file needs exactly one $name= line with a value" >&2
    exit 1
  fi
  printf '%s' "${lines#*=}"
}

host=$(setting "$root/.env" ANSWER_LINEAGE_GATE_HOST)
port=$(setting "$root/.env" ANSWER_LINEAGE_GATE_PORT)
token=$(setting "$root/.env.secrets" ANSWER_LINEAGE_ASKER_TOKEN)

out="$root/views/$run_id"
mkdir -p "$out"
for view in asker reviewer; do
  printf 'Authorization: Bearer %s\n' "$token" \
    | curl -sS --fail-with-body -H @- -o "$out/$view.html" "http://$host:$port/runs/$run_id/$view"
  echo "$out/$view.html"
done
open "$out/asker.html" "$out/reviewer.html"
