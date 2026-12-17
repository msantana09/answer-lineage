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
the right one for the question. The queries, diagrams, limits and detailed rules are in
[docs/how-the-check-works.md](docs/how-the-check-works.md).

## What the asker sees

![An answer to "Which airline had the worst delays out of Chicago last winter?" with its tags](docs/answer.jpg)

Someone asked which airline had the worst delays out of Chicago last winter. Claude asked whether
"airline" meant the name the ticket was sold under or the company that flew the plane, and the
asker picked the name on the ticket. The answer's tags come from the gate's reading of the final
query, not from Claude:

- **Not certified: 7 numbers.** The average delays and late shares are figures no certified
  measure covers. Each of those numbers is tinted amber and opens to the SQL that computed it.
- **Certified: Cancellation rate.** Spirit's 6.6% counts the cancelled flights the certified
  measure counts. The query also leaves out rows whose cancelled field is blank, a condition the
  certified measure lacks; the reviewer's table flags it as Claude's choice.
- **You said, not confirmed.** The answer groups airlines by the brand on the ticket, as the asker
  chose, but the reply does not name the glossary term for that column ("brand" or "marketing
  airline"), so the gate cannot confirm the grouping from the reply's words.
- **Claude's own choices: 9.** Among them, last winter as December 2025 to February 2026, and
  Chicago as O'Hare and Midway together.

Highlighted numbers were found in the final query's result; a dotted one was not. A run from the
question to the reviewer's view, screen by screen: [docs/walkthrough.md](docs/walkthrough.md).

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

- **The gate** is an MCP server and holds the only warehouse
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
- **The comparison** splits the final query into parts and tags each one certified, "you said" or
  the agent's choice. Code does this, never a model, and it flags a difference from the certified
  calculation unless the asker asked for it. [How the check works](docs/how-the-check-works.md)
  has the rules.
- **The number check** flags every number in the agent's written answer that is not in the final
  query's result. [A few kinds of number](docs/how-the-check-works.md#the-number-check) are left
  out or only noted.
- **Two views** come from the gate's log: the asker's (the answer and what it assumes) and the
  reviewer's (the same, plus the flags, the final query and every search, question and query the
  agent made, including the ones the gate refused and the questions that got no reply).

The reviewer's view of the answer above sets each part of the final query beside the certified
definition and what the asker said, and names where it came from:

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

You need:

- A Databricks workspace with Unity Catalog and a SQL warehouse.
- [uv](https://docs.astral.sh/uv/), jq, curl and openssl.
- For the agents: Claude Code with access to Claude Opus 5.5, and Codex with access to GPT-6.2
  Sol. The models are set in `scripts/agents.sh`, `scripts/stand_in.sh` and `codex.toml`.

### 1. Load the data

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

### 2. Give the gate a login

1. Create a service principal and an OAuth secret for it.
2. Write the secret alone to a file outside the checkout that only you can read.
3. Grant the principal Databricks SQL access, CAN USE on the warehouse (the gate starts it when
   it is stopped), USE CATALOG and USE SCHEMA, and SELECT on the four tables.

### 3. Configure

Copy `.env.template` to `.env` and fill it in: the template says what each line holds. Fill the
three token lines with `openssl rand -hex 32` each, then copy those three lines into
`.env.secrets` at the checkout's root, where the scripts read them. The gate does not try the
login when it starts: a wrong secret or grant shows on the page's warehouse line or on the first
query.

### 4. Start the gate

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

### 5. Ask in a browser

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

### From a terminal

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
| `questions/` | The question files the runs take (fields below) |
| `gate.json` | How Claude Code reaches the gate, with its tools only |
| `codex.toml` | How Codex reaches the gate, with its tools only |
| `docs/` | How the check works, the walkthrough of one run, and their diagrams and screenshots |
| `.env.template` | The settings the gate and the launchers read |

A question file holds per question its `id`, `level`, `question`, `intended_meaning` (what its
asker meant), `expected` (`ask`, `flag` or `cannot answer`), `expected_note` and, unless the data
cannot answer it, `reference_sql`: one row of the values a right answer states, where a column
named `<x>_percent` is a share in percent (stated only with `%` or `percent`) and a column named
`<x>_name` is the name that may state column `<x>`'s code.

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
