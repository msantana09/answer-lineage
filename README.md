# answer-lineage

AI agents increasingly write the SQL behind the answers people act on. Each query carries judgment
calls: which code means "weather", whether a cancelled flight counts as late, whether "airline"
means the brand that sold the flight or the airline that flew it. A reviewer reading the answer
never sees them, and reading every query does not scale.

answer-lineage is a gate between agents and a SQL warehouse. The agent still writes its own SQL;
the gate reads it, never writes it for the agent, runs the one query the agent answers with, and
records what that answer assumes: which parts match a certified definition, which rest on what the
person asking said, and which the agent chose on its own.

> [!TIP]
> **[See one run, start to finish](docs/walkthrough.md):** a question asked in the browser, the
> agent asking what it meant, the answer and its tags, and the reviewer's view, with a diagram of
> where the gate checks each call.

## How the check works without a model

A certified definition is stored as SQL, and the agent's answer is SQL too. Checking one against
the other means comparing two lists of conditions. Ordinary code does that, with no model. A model
is needed to turn a question into a query, but not to read the query once it exists.

Take the certified On-time rate. It counts a flight as on time when three conditions hold, then
divides by every scheduled flight:

- `ArrDel15 = 0`: it arrived less than 15 minutes late.
- `Cancelled = 0`: it was not cancelled.
- `Diverted = 0`: it was not diverted to another airport.

Someone asks, "What was the on-time rate this summer?" Here are three queries an agent could
write. Each is valid SQL that returns a rate, but only the first is the certified one:

| Certified definition | Query 1:<br>matches | Query 2:<br>uses departure delay | Query 3: removes cancelled and diverted flights first |
|---|---|---|---|
| `ArrDel15 = 0` | Same | **Missing** | Same |
| `Cancelled = 0` | Same | Same | Same |
| `Diverted = 0` | Same | Same | Same |
| No other condition | Same | **Added:** `DepDel15 = 0`, left less than 15 minutes late | Same |
| Divided by every scheduled flight | Same | Same | **Fewer:** only flights not cancelled or diverted |
| What the gate flags | Nothing | "Leaves out ArrDel15 = 0, which On-time rate counts on top."<br>"Adds DepDel15 = 0, which On-time rate does not count on top." | "Adds Cancelled = 0, which On-time rate does not count underneath."<br>"Adds Diverted = 0, which On-time rate does not count underneath." |

"On top" is the flights counted as on time; "underneath" is the flights they are divided by. Query
3 divides by fewer flights, so its rate comes out higher, and nothing in the number shows it.

The check has limits. It compares shares of one table's rows, not totals divided by totals. It
lists a join for a person to review and does not certify it. It cannot tell whether the measure was
the right one for the question. The queries, diagrams and limits in full are in
[docs/how-the-check-works.md](docs/how-the-check-works.md).

## What the asker sees

![An answer to "Which airline had the worst delays out of Chicago last winter?" with its tags](docs/answer.jpg)

Someone asked which airline had the worst delays out of Chicago last winter. Claude asked whether
"airline" meant the name on the ticket or the company that flew the plane, and the asker picked the
name on the ticket. The tags come from the gate's reading of the final query, not from Claude:

- **Not certified: 7 numbers.** No certified measure covers the average delays and late shares.
  Each of those numbers is tinted amber and opens to the SQL that computed it.
- **Certified: Cancellation rate.** It counts the cancelled flights the certified measure counts.
  The query also leaves out rows whose cancelled field is blank, which the reviewer's table flags.
- **You said, not confirmed.** The asker chose the brand on the ticket, but the reply does not use
  the glossary's name for that column, so the code cannot confirm it.
- **Claude's own choices: 9.** One is taking last winter as December 2025 to February 2026.

The whole run, screen by screen: [docs/walkthrough.md](docs/walkthrough.md).

## How it works

```mermaid
%%{init: {"theme": "base", "themeVariables": {"lineColor": "#475569", "edgeLabelBackground": "#ffffff"}}}%%
flowchart LR
  subgraph panel [" "]
    direction LR
    agent["Claude Code or Codex"]:::agent
    runner["Runner"]:::ours
    files["Glossary, schema, ledger<br/>(files in the repo)"]:::ours
    gate["Gate<br/>statement check · comparison · number check"]:::gate
    log[("Receipt log")]:::ours
    wh[("Databricks SQL warehouse")]:::data
    asker(["Asker, in a browser"]):::you
    runner -- "starts" --> agent
    runner -- "takes each new question" --> gate
    agent -- "five tools only" --> gate
    files -- "loaded at start" --> gate
    gate -- "read-only SQL, the only login" --> wh
    gate -- "every call" --> log
    asker -- "asks, replies, reads the two views" --> gate
  end
  style panel fill:#ffffff,stroke:#d0d7de
  classDef you fill:#ffffff,stroke:#334155,stroke-width:1.5px,color:#0f172a
  classDef agent fill:#1e293b,stroke:#64748b,color:#ffffff
  classDef data fill:#ffffff,stroke:#334155,stroke-width:1.5px,color:#0f172a
  classDef ours fill:#ffffff,stroke:#0f766e,stroke-width:1.5px,color:#0f172a
  classDef gate fill:#0f766e,stroke:#0f766e,color:#ffffff
```

Teal marks answer-lineage, with the gate in solid teal; the agent is the dark box; everything
else is outside the project.

- **The gate** is an MCP server and holds the only warehouse login. Agents get five tools: search
  the glossary, look up what is on record about a table, column or code value, ask the asker what
  they mean, run a query to explore, and answer with one final query, or decline.
- **The glossary** defines the business terms and the certified measures, each with a stored
  calculation a person signed off once. It is kept as files in `glossary/`. Databricks offers the
  same pieces inside Unity Catalog:
  [metric views](https://docs.databricks.com/aws/en/metric-views) for certified measures and
  [Pages](https://learn.microsoft.com/en-us/azure/databricks/uc-semantics/pages) for business terms.
- **The statement check** parses each query before it runs and refuses anything that is not one
  read query over the tables it serves.
- **The comparison** tags each part of the final query certified, "you said" or the agent's choice,
  as [above](#how-the-check-works-without-a-model).
- **The number check** flags every number in the written answer that is not in the final query's
  result. Years, dates and clock times are left out. A number from the certified definition or from a
  query of the run is noted instead.
- **Two views** come from the gate's log: the asker's (the answer and what it assumes) and the
  reviewer's (the same, plus the flags, the final query and every call the agent made, including
  the ones the gate refused).

The reviewer's view sets each part of the final query beside the certified definition and what the
asker said:

![The reviewer's table for the Chicago answer: each part of the final query, what was asked, the certified definition, what ran, and its source](docs/review-table.jpg)

## The dataset

US airline flights from the BTS Marketing Carrier On-Time Performance monthly files, January 2025
to September 2026, loaded into Databricks as one typed table of flights (every published column,
one row per flight) and three lookup tables: carriers, airports and cancellation codes. The
glossary, the ledger and the question file describe those 21 months.

## Beyond the flights data

The gate's checks take the tables, columns and measures from the schema, the glossary and the
ledger, which are data files, as are the example questions; they name no table or column of the
flights data. Pointing the gate at another domain means writing those files, changing the file
names the gate loads, and rewording what speaks of flights: the browser page, a few labels in the
two views and the comparison's notes ("Which flights"), the examples in the tools' descriptions,
and the word "flights" the comparison accepts in a reply such as "leave cancelled flights out". The
statement check, the log, the questions to the asker, the number check and the two views' structure
carry over.

This is a simplified example, though. A certified measure here is a share of one table's rows over
a date period: the rows meeting a condition over the rows counted (on-time flights over scheduled
flights), and the comparison reads rates written that way. Measures in an enterprise warehouse are
usually more involved. They join several tables, sum amounts, count distinct values, divide one sum
by another (per head, margin), or cannot be added up over time (an account balance). The comparison
cannot read those yet: a query computing one gets no certified tag, and when the agent names a
measure the gate flags the query for the reviewer to check by hand. In a warehouse that already
defines its measures in a semantic layer, such as Unity Catalog metric views, that layer is where
the glossary would come from.

## Run it

It needs a Databricks workspace with a SQL warehouse, [uv](https://docs.astral.sh/uv/), and Claude
Code or Codex. You load the flights data, give the gate a read-only login, start it and ask in a
browser: [docs/running.md](docs/running.md) has the steps, and the scripts that run a whole file of
questions and score the answers.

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
| `questions/` | The question files the runs take ([format](docs/running.md#the-question-file)) |
| `gate.json` | How Claude Code reaches the gate, with its tools only |
| `codex.toml` | How Codex reaches the gate, with its tools only |
| `docs/` | How the check works, the walkthrough of one run, how to run it, and the images |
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

## License

[MIT](LICENSE)
