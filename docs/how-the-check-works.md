# How the check works

A certified definition is stored as SQL, and the agent's answer is SQL too. Checking one against
the other means comparing two lists of conditions, which ordinary code can do.

A model is needed to turn a person's question into a query. Once the query exists, the gate reads
what the query says, so no model is needed to check it.

## The model writes, the code checks

![A model understands the question, picks a measure and writes the SQL. Plain code splits the SQL into parts, compares them with the certified definition and tags each part.](check-flow.svg)

The agent uses judgment; the gate follows fixed rules. No model runs in the teal band. The same
query, definition and replies always get the same tags.

The agent says which measure it used and which of the asker's replies it relied on. The code checks
both claims against the query.

## First, code splits the query into parts

Someone asks, "What was the on-time rate this summer?" The agent asks which months summer is, and
the reply is "June to August". The agent writes this query:

```sql
SELECT AVG(CASE WHEN ArrDel15 = 0 AND Cancelled = 0 AND Diverted = 0 THEN 1 ELSE 0 END)
FROM flights
WHERE FlightDate BETWEEN '2026-06-01' AND '2026-08-31'
```

The `CASE` gives each flight a 1 when all three conditions hold and a 0 when they do not. The
average of those is the share of flights that were on time.

![The query as a tree: the flights table, what it counts (ArrDel15 = 0, Cancelled = 0 and Diverted = 0) and which dates](check-query-parts.svg)

An open source SQL parser, [sqlglot](https://github.com/tobymao/sqlglot), does the splitting. SQL
has a strict grammar, so a condition always sits in a known place. The teal parts are compared
with the certified definition. The blue part, the dates, is compared with what the asker said, also
by code. Both comparisons work on these parts, never on the raw text of the query.

## Then it compares them with the definition

The certified On-time rate is stored in [glossary/flights.json](../glossary/flights.json) like
this:

- **On top**, the flights counted as on time: `ArrDel15 = 0 AND Cancelled = 0 AND Diverted = 0`.
- **Underneath**, the flights that count is divided by: every scheduled flight in the period.

Here are three queries an agent could write for the question. Each is valid SQL that returns a
rate. Only the first is the certified On-time rate.

**Query 1** is the one above.

**Query 2** uses departure delay. `DepDel15 = 0` means the flight left less than 15 minutes late,
whenever it arrived:

```sql
SELECT AVG(CASE WHEN DepDel15 = 0 AND Cancelled = 0 AND Diverted = 0 THEN 1 ELSE 0 END)
FROM flights
WHERE FlightDate BETWEEN '2026-06-01' AND '2026-08-31'
```

**Query 3** removes cancelled and diverted flights before it divides:

```sql
SELECT AVG(CASE WHEN ArrDel15 = 0 THEN 1 ELSE 0 END)
FROM flights
WHERE FlightDate BETWEEN '2026-06-01' AND '2026-08-31'
  AND Cancelled = 0 AND Diverted = 0
```

| Certified definition | Query 1 | Query 2 | Query 3 |
|---|---|---|---|
| On top: `ArrDel15 = 0` | Same | **Missing** | Same |
| On top: `Cancelled = 0` | Same | Same | Same |
| On top: `Diverted = 0` | Same | Same | Same |
| On top: nothing else | Same | **Added:** `DepDel15 = 0` | Same |
| Underneath: every scheduled flight | Same | Same | **Fewer:** only flights not cancelled or diverted |
| Tag | Certified | Agent's choice | On top: certified<br>Underneath: agent's choice |
| Flags | None | "Leaves out ArrDel15 = 0, which On-time rate counts on top."<br>"Adds DepDel15 = 0, which On-time rate does not count on top." | "Adds Cancelled = 0, which On-time rate does not count underneath."<br>"Adds Diverted = 0, which On-time rate does not count underneath." |

Query 3 is the easy one to miss. It counts the right flights as on time, but divides by fewer, so
the rate comes out higher. Nothing in the number itself shows that. The quoted lines are the code's
own wording.

A flag does not block the answer. The asker still gets it, and the reviewer sees the flags. For
Query 3 the asker's page still shows the tag "Certified: On-time rate", because the flights
counted on top are the certified ones. The change underneath counts among the agent's own
choices there, and is flagged in the reviewer's view.

## The same meaning in different SQL

Agents write one calculation in many ways. Fixed rules reduce the common forms to the same list
of conditions before comparing. These two are both certified:

```sql
AVG(CASE WHEN ArrDel15 = 0 AND Cancelled = 0 AND Diverted = 0 THEN 1 ELSE 0 END)
```

```sql
100.0 * SUM(CASE WHEN Cancelled = 0 AND Diverted = 0 AND ArrDel15 = 0 THEN 1 ELSE 0 END) / COUNT(*)
```

An average of 1s and 0s is the same as the count of 1s divided by the count of rows. The order of
the conditions does not matter, and neither does scaling to a percentage.

## Where it stops

| Situation | What happens |
|---|---|
| **The calculation divides one total by another**, such as total output over total input | It gets no certified tag. The code compares only shares of rows: the rows meeting a condition over the rows counted. A total over a total is flagged "No certified measure covers this; what it measures is the agent's choice." |
| **The query joins tables** | A certified definition covers one table and cannot include a join. A rate in a query with a join is still compared, and its conditions can still be tagged certified. The join is listed as the agent's choice. It is flagged when it could repeat the rows being counted, but not when it drops rows, so a reviewer has to read it. |
| **The same meaning in wording the code does not know**, such as `ArrDelay < 15` (arrival delay in minutes) for `ArrDel15 = 0` | It is not certified, though both say the flight arrived less than 15 minutes late. The code compares what is written and does not know the two columns are related. |
| **A rate the code cannot read** | If the agent named a certified measure, the query is flagged for a person to check by hand. If not, the calculation is flagged as one no certified measure covers. The code does not guess. |
| **The asker's reply leaves something out** | "June to August" confirms the months, not the year. The same query over summer 2025 would also be tagged as what the asker said. |
| **The wrong measure for the question** | The code cannot tell. A correct Cancellation rate is certified even when the question was about on-time flights. The tags name the measure, so a person can judge. |

## The rules in detail

The rules live in [compare.py](../src/answer_lineage/compare.py), and
[test_compare.py](../tests/test_compare.py) holds the cases, including the three queries above.

### Tags

Each part of the final query gets one tag:

- **Certified:** it matches the certified calculation, condition for condition.
- **You said:** the asker's reply confirms it, or it is a date the question names.
- **You said, not confirmed:** the agent cites a reply, but the code cannot find the part's values
  in it. This is flagged.
- **Agent's choice:** nothing certified or said backs it.

A difference from the certified calculation is flagged. If the asker's reply asked for that
difference, it is noted instead.

### Rates

- Every rate in the query is compared on its own. It is compared with the measure the agent names,
  or with the certified measure it counts.
- A rate can also count the reverse of a certified measure. A share of late flights, among flights
  that were not cancelled or diverted, is compared with the On-time rate turned around. Dividing by
  fewer flights than the certified rate does is still flagged.
- A rate can be an average of 1s and 0s, or a count divided by a count. Rounding, casts, scaling
  by a number and `NULLIF(COUNT(*), 0)` do not change how it is read.
- A condition in `WHERE` narrows the flights on top and underneath alike. That is why Query 3
  matches on top and differs underneath.
- A `WHERE` condition the definition does not have, such as a single airport, is flagged as
  narrowing the flights underneath, or noted if the asker's reply asked for it. Conditions on the
  measure's date columns are the period and are not flagged as a difference.

### Other figures

- Any other figure the query computes or sorts by, such as an average delay, is flagged as the
  agent's choice, because no certified measure covers it.
- The first and last date a query covers are not figures. Neither is a text label, such as
  `MAX(OriginCityName)`, which names an airport's city.
- A plain count of rows is not a figure. Neither is the sum of a column that the ledger (the file of
  facts measured about each column) shows holds 1 on every row. `SUM(Flights)` is read that way
  once the ledger records `Flights` so. The ledger in this repo was measured before the loader
  recorded that, so with it `SUM(Flights)` is flagged as a figure.

### Filters and groupings

- Conditions in `WHERE` and `HAVING` are both listed as filters. `HAVING` drops whole groups, not
  rows inside a rate, so it is never compared with what a rate divides by.
- A breakdown the asker picked is confirmed when their reply names the glossary term for the column
  grouped by. "The brand on the ticket" names the term Brand, which is the column
  `Marketing_Airline_Network`.
- `GROUP BY 1` is read as the first column selected. A renamed column is read as the column it
  stands for.

### Dates

- A date the agent ties to a reply is confirmed when the reply holds it, as a date or as a month's
  name.
- A date with no reply behind it is the asker's when their question names it: "March 2025" covers
  `Year = 2025 AND Month = 3`.
- A range open on one side is not credited to the question, since `FlightDate >= '2025-03-01'`
  lets in every later month.

### The number check

A separate check reads the agent's written answer, also in plain code:

- It flags every number that is not in the final query's result. Years, dates and clock times are
  left out.
- A number is noted, not flagged, when it comes from the certified measure's definition, from the
  final query (the 15 of "less than 15 minutes") or from a figure an earlier query of the run
  computed.
- It does not check the wording or the conclusion.
