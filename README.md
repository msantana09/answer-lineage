# answer-lineage

AI agents increasingly write the SQL behind the answers people act on. Each query carries judgment
calls: which code means "weather", whether a cancelled flight counts as late, whether "airline"
means the brand that sold the flight or the airline that flew it. A reviewer reading the answer
never sees them, and reading every query does not scale.

answer-lineage is a gate between agents and a SQL warehouse. The agent still writes its own SQL;
the gate reads it, never writes it for the agent, runs the one query the agent answers with, and
records what that answer assumes: which parts match a certified definition, which rest on what the
person asking said, and which the agent chose on its own.

## How it works

- **The gate** is an [MCP](https://modelcontextprotocol.io) server and holds the only warehouse
  login. Agents get five tools: search the glossary, look up what is on record about a table,
  column or code value, ask the person who asked what they mean (with options), run a query to
  explore, and answer with one final query.
- **The glossary** defines the business terms the data supports and the certified measures, each
  with a stored calculation a person signed off once.
- **The statement check** parses each query before it runs and refuses anything that is not one
  read query over the tables it serves.
- **The comparison** reads the final query's assumptions from the parsed query, never from its
  text and never by a model, and tags each one certified, "you said" (confirmed against the
  asker's reply) or the agent's choice. A difference from the certified calculation is flagged.
- **The number check** flags every number in the agent's written answer that is not in the final
  query's result.
- **Two views** come from the gate's log: the asker's (the answer and what it assumes) and the
  reviewer's (the same, plus the flags, the final query and every search, question and query the
  agent made).

## The dataset

US airline flights from the BTS Marketing Carrier On-Time Performance monthly files, loaded into
Databricks as one typed table of flights (every published column, one row per flight) and three
lookup tables: carriers, airports and cancellation codes.

## Status

Phase 1 is under construction; the first question has not yet run end to end against the live
warehouse. The gate, `python -m answer_lineage.gate`, serves `search_glossary`, `lookup`, `ask`,
`run_query` and `answer` to agents holding its tokens, and appends every call, with the rows the
agent saw, to a log outside the checkout. `scripts/ask.sh '<question>'` asks Claude a question
through the gate and `scripts/ask_codex.sh '<question>'` asks Codex; `scripts/reply.sh` answers
the agent's questions; `scripts/views.sh <run id>` opens the run's two views.

`scripts/run_questions.sh questions/flights.json` runs every question of the flights question
file through Claude Code (Opus 5.5) and then Codex (GPT-6.2 Sol, high effort), each with the
gate's five tools and nothing else, while `scripts/stand_in.sh` answers the agents' questions as
the person who asked. Each run's events, its validity check and whether it answered go to
`runs/<UTC date>/`.

## Layout

| Path | Holds |
|---|---|
| `src/answer_lineage/` | The gate's code |
| `tests/` | Tests |
| `loader/` | The Databricks notebook that loads the flights data and measures it |
| `schema/` | The tables and columns the gate serves, per dataset |
| `ledger/` | What is known about each column and code value, per dataset |
| `glossary/` | The business terms and certified measures, per dataset |
| `scripts/` | Asking a question, running a question file through both agents, answering the agent's questions, opening a run's views |
| `questions/` | The question files the runs take, each question with what its asker meant |
| `gate.json`, `codex.toml` | How Claude Code and Codex reach the gate, with its tools only |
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
