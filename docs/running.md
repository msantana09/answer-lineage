# Running answer-lineage

Run every command from the checkout's root.

You need:

- A Databricks workspace with Unity Catalog and a SQL warehouse.
- [uv](https://docs.astral.sh/uv/), jq, curl and openssl.
- For the agents: Claude Code with access to Claude Opus 5.5, and Codex with access to GPT-6.2
  Sol. The models are set in `scripts/agents.sh`, `scripts/stand_in.sh` and `codex.toml`.

## 1. Load the data

1. Create the schema `flights` in the catalog `workspace` (the names `schema/flights.json`
   records), and a volume in it.
2. Download the 21 monthly zips from BTS,
   `https://transtats.bts.gov/PREZIP/On_Time_Marketing_Carrier_On_Time_Performance_Beginning_January_2018_<year>_<month>.zip`
   for `2025_1` to `2026_9`, and upload each to the volume's `zips/` folder as
   `mkt_<year>_<month>.zip` (`mkt_2025_1.zip`).
3. From the lookup-table links of the carrier, airport and cancellation code fields on the
   [field list](https://www.transtats.bts.gov/Fields.asp?gnoyr_VQ=FGK), download
   `L_UNIQUE_CARRIERS.csv`, `L_AIRPORT.csv` and `L_CANCELLATION.csv` into the volume's `lookups/`
   folder.
4. Import `loader/load_flights.py` as a notebook, set its `catalog`, `schema` and `volume`
   widgets, leave `months` empty, and run it. It stops before replacing any table if a month's
   row count differs from the count BTS published, which the notebook records.

Loading into another catalog or schema works too: copy the volume's `out/flights.json` and
`out/ledger.jsonl` over `schema/flights.json` and `ledger/flights.jsonl`, and set the names in
`.env`.

## 2. Give the gate a login

1. Create a service principal and an OAuth secret for it.
2. Write the secret alone to a file outside the checkout that only you can read.
3. Grant the principal Databricks SQL access, CAN USE on the warehouse (the gate starts it when
   it is stopped), USE CATALOG and USE SCHEMA, and SELECT on the four tables.

## 3. Configure

Copy `.env.template` to `.env` and fill it in: the template says what each line holds. Fill the
three token lines with `openssl rand -hex 32` each, then copy those three lines into
`.env.secrets` at the checkout's root, where the scripts read them. The gate does not try the
login when it starts: a wrong secret or grant shows on the page's warehouse line or on the first
query.

## 4. Start the gate

```sh
uv sync --frozen
PYTHONPATH=src uv run --env-file .env python -m answer_lineage.gate
```

The gate serves `search_glossary`, `lookup`, `ask`, `run_query` and `answer` to agents holding its
tokens, and appends every call, with the rows the agent saw, to a log outside the checkout. A
query or answer it refuses or that fails is logged with the error, and a question to the asker is
logged when it is asked, so one that never gets a reply stays on record. Only a call the server
turns away before the gate sees it is not logged: one without the run's id, or with arguments the
tool does not take. It listens on `ANSWER_LINEAGE_GATE_BIND`; keep that 127.0.0.1, since the
browser pages take no token.

## 5. Ask in a browser

The gate serves a page to ask a question, follow the agent as it works, answer what it asks you
and read the answer. Agents take the questions through a runner:

1. Codex only: sign Codex in for these runs, which keep their own Codex home in the checkout:
   `CODEX_HOME=.codex-home codex login`
2. Start the runner at the checkout's root: `scripts/serve_ui_runs.sh` runs Claude;
   `scripts/serve_ui_runs.sh --agent codex` runs Codex.
3. Open http://127.0.0.1:8471

The agents can run on another machine than the gate's: forward the gate's port there with
`ssh -f -N -o ExitOnForwardFailure=yes -L 127.0.0.1:8471:127.0.0.1:8471 <gate host>`.

The runner takes each question as it arrives and runs it at once, so several can run together;
each run's events go to `runs/ui/events/`, and the run's page names the agent that took it. Stop
it with Ctrl-C: the runs it started stop and show as failed, unless their agent had already
answered. Do not ask in the browser while `scripts/run_questions.sh` runs: its stand-in asker
stops at the first question it does not know, which ends that run.

## From a terminal

`scripts/ask.sh '<question>'` asks Claude a question through the gate and
`scripts/ask_codex.sh '<question>'` asks Codex; `scripts/reply.sh` answers the agent's questions;
`scripts/views.sh <run id>` saves the run's two views and opens them with macOS `open`.

`scripts/run_questions.sh questions/flights.json` runs every question of the flights question
file through Claude Code (Opus 5.5) and then Codex (GPT-6.2 Sol, high effort), so it needs both
agents and `ANSWER_LINEAGE_RECEIPTS_COMMAND` in `.env`. Each agent has the
gate's five tools and nothing else, while `scripts/stand_in.sh` answers the agents' questions as
the person who asked. Before the agents run, the gate runs each question's reference query, on a
route only the asker's token opens, and its rows go to `references.jsonl`. Each run's events,
its validity check and whether it answered go to `runs/<UTC date>/` too.

The run report reads that directory and the question file and prints Markdown: per agent, two
scores and a row per question. **Asked when it should** counts the questions it should have asked
the person about and did; questions it asked when it did not need to are counted beside it, never
subtracted. **Answer right** counts the final answers that state every value of the question's
reference row (a number rounded to the digits the answer shows, a share only with `%` or
`percent`, a code as the data writes it or its name), or, on a question the data cannot answer,
the runs that declined. The report also shows each reference query with its result, where the two
agents' final queries made different calls, and the failed runs, which are not scored.

The report reads only the question file and the run directory's `runs.jsonl`, `failed.jsonl`,
`receipts.jsonl` and `references.jsonl`, and prints Markdown to standard output:

```sh
PYTHONPATH=src uv run python -m answer_lineage.report questions/flights.json runs/<UTC date> > runs/<UTC date>/report.md
```

## The question file

A question file holds per question its `id`, `level`, `question`, `intended_meaning` (what its
asker meant), `expected` (`ask`, `flag` or `cannot answer`), `expected_note` and, unless the data
cannot answer it, `reference_sql`: one row of the values a right answer states, where a column
named `<x>_percent` is a share in percent (stated only with `%` or `percent`) and a column named
`<x>_name` is the name that may state column `<x>`'s code.
