# answer-lineage

AI agents increasingly write the SQL behind the answers people act on. Each query carries judgment
calls: which code means "death", which of five date columns counts as "when", whether a join
counts reports or devices. A reviewer reading the answer never sees them, and reading every query
does not scale.

answer-lineage is a gate between agents and a SQL warehouse. The agent still writes its own SQL;
the gate reads it, never writes it for the agent, and returns every answer with a **receipt**:
each filter, join, date choice and counting choice the query made, and what backs each one, or
"nothing on record" when the agent guessed.

## How it works

- **The gate** is an [MCP](https://modelcontextprotocol.io) server and holds the only warehouse
  login. Agents get two tools: look up what is known about a table, column or code value, and run
  a query.
- **The statement check** parses each query before it runs and refuses anything that is not one
  read query over the tables it serves.
- **Calls** are pulled from the parsed query, never from its text and never by a model.
- **The ledger** records what is known about each column and code value, and how it is known. A
  call is backed when the ledger covers it.
- **The receipt** lists the calls, their backing, and for date choices what the answer would have
  been with the other date columns.

## The first dataset

FDA medical device problem reports ([MAUDE bulk files](https://www.fda.gov/medical-devices/medical-device-reporting-mdr-how-report-medical-device-problems/mdr-data-files)),
current-year files, loaded into Databricks exactly as published. The field reference that explains
the codes is held back from the gate, so the receipts show what an agent assumes on its own, and
the guesses can be scored against it afterwards.

## Status

Phase 1 is under construction. What exists today is the statement check, the fully qualified SQL
it hands the warehouse, and call extraction (filters, code meanings, joins, date handling and
counting, each traced to its source columns). The MAUDE loader, a Databricks notebook, loads the
current-year files as published and writes the table list the check allows and the measured
profile of every column, the ledger's first entries. Receipts are built from those: each call with
the ledger rows that back it, or nothing on record, printed offline by
`python -m answer_lineage.receipt <file.sql>`. The gate, `python -m answer_lineage.gate`, serves
`search_glossary`, `lookup`, `ask` and `run_query` over MCP to agents holding its tokens: it runs each checked query on the
warehouse, adds to the receipt what each date call's answer would be with the table's other date
columns, and appends every lookup and glossary search, and every query with its rows and receipt, to
a log outside the checkout. It has not yet run against a
live warehouse.

## Layout

| Path | Holds |
|---|---|
| `src/answer_lineage/` | The gate's code |
| `tests/` | Tests |
| `loader/` | The Databricks notebook that loads MAUDE and measures it |
| `schema/` | The tables and columns the gate serves, per dataset |
| `ledger/` | What is known about each column and code value, per dataset |
| `.env.template` | The settings the gate reads at start |

## Development

Python 3.14, managed with [uv](https://docs.astral.sh/uv/) from the committed `uv.lock`, which
resolves to published wheels only:

```sh
uv sync --frozen
uv run pytest
uv run ruff check
uv run basedpyright
```
