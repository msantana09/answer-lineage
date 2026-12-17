# One run, start to finish

One question asked in the browser, followed from the asker's page to the reviewer's view. The
question: "Which airline had the worst delays out of Chicago last winter?", answered by Claude.

This page shows what happens on screen. [How the check works](how-the-check-works.md) explains why
the tags can be trusted without a model checking them.

```mermaid
%%{init: {"theme": "base", "themeVariables": {"actorBkg": "#ffffff", "actorBorder": "#475569", "actorTextColor": "#0f172a", "actorLineColor": "#94a3b8", "signalColor": "#475569", "signalTextColor": "#0f172a", "noteBkgColor": "#0f766e", "noteBorderColor": "#0f766e", "noteTextColor": "#ffffff"}}}%%
sequenceDiagram
  box rgb(255,255,255) One run
    participant P as Asker (you)
    participant G as Gate
    participant R as Runner
    participant A as Claude Code or Codex
    participant W as Databricks warehouse
  end
  P->>G: asks a question in the browser
  R->>G: takes the next question
  G-->>R: the question
  R->>A: starts the agent with the question
  A->>G: search_glossary, lookup
  G-->>A: terms, certified measures, column notes
  A->>G: ask, with options
  G->>P: question on the run page
  P-->>G: reply
  G-->>A: reply
  A->>G: run_query
  Note over G: statement check: one read query over served tables
  G->>W: query
  W-->>G: rows
  G-->>A: rows
  A->>G: answer: final query and written answer
  Note over G: statement check, run, comparison, number check
  G-->>P: answer with tags, and the reviewer view
```

## 1. Claude asks what "airline" means

The asker types the question on the gate's page. The runner hands it to Claude, and the page lists
each step as Claude takes it: a glossary search, a look at the flights table, a few queries to
explore. "Airline" can mean the brand on the ticket or the regional carrier that flew the plane,
and the two give different answers, so Claude asks. Its options become buttons; the asker can
click one or answer in their own words.

![Claude's question with two options to pick from, below the steps it took first](asking.jpg)

This screenshot is from an earlier run of the same question, so the options' wording differs from
the reply in the next one.

## 2. The answer and its tags

The asker picked the name on the ticket. Claude runs its final query and writes the answer; the
gate runs that query itself and reads it before the answer is shown.

![The written answer with highlighted numbers, amber numbers, and the tags under it](answer.jpg)

- A highlighted number was found in the final query's result. The dotted 10,000 was not.
- An amber number comes from a figure no certified measure covers, such as an average delay.
  Clicking one shows the SQL that computed it.
- The tags say which rates count what a certified measure counts (the cancellation rate), which
  parts rest on what the asker said, and how many are Claude's own choices. A condition Claude
  added to a certified rate counts among its own choices. The grouping by brand shows as "you said,
  not confirmed": the reply chose it, but it does not name the glossary term for the column, so
  the gate cannot confirm it from the words alone.

## 3. The reviewer's table

**Review** opens the reviewer's view. Its table lists each part of the final query: what the asker
said about it, the certified definition, the SQL that ran, and its source. A note under a part
says how it differs from the certified definition, or why no certified measure covers it.

![The reviewer's table: rates, figures, filters and the grouping, each with its source](review-table.jpg)

The header counts the flags and the numbers in the answer that are not in the result.

## 4. Everything Claude did

Further down, the same view lists every call Claude made to the gate, in order. Each step opens
to its query and the rows Claude saw, or to the question and the asker's reply. Queries the gate
refused and questions that got no reply are listed too.

![The list of ten steps, from the glossary search to the final query](review-steps.jpg)
