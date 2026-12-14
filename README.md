# answer-lineage

AI agents increasingly write the SQL behind the answers people act on. Each query carries judgment
calls: which code means "weather", whether a cancelled flight counts as late, whether "airline"
means the brand that sold the flight or the airline that flew it. A reviewer reading the answer
never sees them, and reading every query does not scale.

answer-lineage is a gate between agents and a SQL warehouse. The agent still writes its own SQL;
the gate reads it, never writes it for the agent, runs the one query the agent answers with, and
records what that answer assumes: which parts match a certified definition, which rest on what the
person asking said, and which the agent chose on its own.

## What the asker sees

![An answer to "how often are evening flights out of denver late?" with its tags and details](docs/receipt.jpg)

Someone asked how often evening flights out of Denver are late. Claude asked which departure times
count as evening, offering three ranges, and the asker picked 5 pm to midnight. The answer's tags
come from the gate's reading of the final query, not from Claude:

- **Certified: On-time rate, reversed.** The late share counts late arrivals, the reverse of what
  the certified on-time rate counts.
- **Certified: On-time rate.** The query also computes the certified measure as signed off.
- **You said.** The 5 pm and midnight bounds match the asker's reply.
- **Claude's own choices: 2.** Leaving cancelled and diverted flights out of the late share
  differs from the certified measure, and nobody asked for it; reading "Denver" as the airport
  code `DEN` is Claude's call too.

Highlighted numbers were found in the final query's result; a dotted one was not.

## How it works

- **The gate** is an [MCP](https://modelcontextprotocol.io) server and holds the only warehouse
  login. Agents get five tools: search the glossary, look up what is on record about a table,
  column or code value, ask the person who asked what they mean (with options), run a query to
  explore, and answer with one final query, or decline when the data cannot answer.
- **The glossary** defines the business terms the data supports and the certified measures, each
  with a stored calculation a person signed off once. It is kept as files in `glossary/`.
  Databricks offers the same pieces inside Unity Catalog:
  [metric views](https://docs.databricks.com/aws/en/metric-views) for certified measures and
  [Pages](https://learn.microsoft.com/en-us/azure/databricks/uc-semantics/pages) for business terms.
- **The statement check** parses each query before it runs and refuses anything that is not one
  read query over the tables it serves.
- **The comparison** reads the final query's assumptions from the parsed query, never from its
  text and never by a model, and tags each one certified, "you said" (confirmed against the
  asker's reply, or a date the question names) or the agent's choice. A difference from the
  certified calculation is flagged. Every rate in the query is compared on its own: with the
  measure the agent names, or the certified measure it counts, or counts the reverse of (a late
  share against the on-time rate).
- **The number check** flags every number in the agent's written answer that is not in the final
  query's result, leaving out years, dates and clock times. One taken from the certified measure's
  definition, the final query (the 15 of "less than 15 minutes") or a figure an earlier query of
  the run computed is noted instead.
- **Two views** come from the gate's log: the asker's (the answer and what it assumes) and the
  reviewer's (the same, plus the flags, the final query and every search, question and query the
  agent made).

## The dataset

US airline flights from the BTS Marketing Carrier On-Time Performance monthly files, loaded into
Databricks as one typed table of flights (every published column, one row per flight) and three
lookup tables: carriers, airports and cancellation codes.

## Run it

The flights tables are loaded by the notebook in `loader/`. Copy `.env.template` to `.env`, fill
in the Databricks workspace, warehouse and service principal, and start the gate on the machine
that holds that login. It reads its settings from the environment:

```sh
uv run --env-file .env python -m answer_lineage.gate
```

The gate serves `search_glossary`, `lookup`, `ask`, `run_query` and `answer` to agents holding its
tokens, and appends every call, with the rows the agent saw, to a log outside the checkout.

### In a browser

The gate serves a page to ask a question, follow the agent as it works, answer what it asks you
and read the answer. The agents run where Claude Code or Codex is installed, through
`scripts/serve_ui_runs.sh`; that can be another machine than the gate's.

With the gate on port 8471 (`ANSWER_LINEAGE_GATE_PORT`):

1. If the gate runs elsewhere, forward its port:
   `ssh -f -N -o ExitOnForwardFailure=yes -L 127.0.0.1:8471:127.0.0.1:8471 <gate host>`
2. Start the runner at the checkout's root: `scripts/serve_ui_runs.sh` runs Claude;
   `scripts/serve_ui_runs.sh --agent codex` runs Codex.
3. Open http://127.0.0.1:8471

The runner takes each question as it arrives and runs it at once, so several can run together;
each run's events go to `runs/ui/events/`, and the run's page names the agent that took it. Stop
it with Ctrl-C: the runs it started stop and show as failed, unless their agent had already
answered. Do not ask in the browser while `scripts/run_questions.sh` runs: its stand-in asker
stops at the first question it does not know, which ends that run.

### From a terminal

`scripts/ask.sh '<question>'` asks Claude a question through the gate and
`scripts/ask_codex.sh '<question>'` asks Codex; `scripts/reply.sh` answers the agent's questions;
`scripts/views.sh <run id>` opens the run's two views.

`scripts/run_questions.sh questions/flights.json` runs every question of the flights question
file through Claude Code (Opus 5.5) and then Codex (GPT-6.2 Sol, high effort), each with the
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
uv run python -m answer_lineage.report questions/flights.json runs/<UTC date> > runs/<UTC date>/report.md
```

## Layout

| Path | Holds |
|---|---|
| `src/answer_lineage/` | The gate's code |
| `tests/` | Tests |
| `loader/` | The Databricks notebook that loads the flights data and measures it |
| `schema/` | The tables and columns the gate serves, per dataset |
| `ledger/` | What is known about each column and code value, per dataset |
| `glossary/` | The business terms and certified measures, per dataset |
| `scripts/` | Asking a question, running a question file through both agents, answering the agent's questions, opening a run's views, running the questions asked in the browser |
| `questions/` | The question files the runs take: per question its `id`, `level`, `question`, `intended_meaning` (what its asker meant), `expected` (`ask`, `flag` or `cannot answer`), `expected_note` and, unless the data cannot answer it, `reference_sql`: one row of the values a right answer states, where a column named `<x>_percent` is a share in percent (stated only with `%` or `percent`) and a column named `<x>_name` is the name that may state column `<x>`'s code |
| `gate.json`, `codex.toml` | How Claude Code and Codex reach the gate, with its tools only |
| `docs/` | The README's screenshot |
| `.env.template` | The settings the gate and the launchers read |

## Development

Python 3.14, managed with [uv](https://docs.astral.sh/uv/) from the committed `uv.lock`, which
resolves to published wheels only:

```sh
uv sync --frozen
uv run pytest
uv run ruff check
uv run basedpyright
```
