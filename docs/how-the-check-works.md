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

The full rules are written at the top of the code that applies them:
[compare.py](../src/answer_lineage/compare.py) for the tags, rates, groupings and dates, and
[prose.py](../src/answer_lineage/prose.py) for the check on the numbers in the written answer.
[test_compare.py](../tests/test_compare.py) holds the cases, including the three queries above.

One rule does not apply with the files in this repo. The code reads `SUM(Flights)` as a count of
flights only when the ledger, the file of facts measured about each column, records that `Flights`
is 1 on every row. This ledger was measured before the loader recorded that, so `SUM(Flights)` is
flagged as a figure no certified measure covers.
