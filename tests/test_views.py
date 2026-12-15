import re
from collections.abc import Callable, Sequence
from html import escape
from pathlib import Path
from typing import Any

import pytest

from answer_lineage.compare import NO_CERTIFIED_MEASURE, compare
from answer_lineage.glossary import Glossary, load_glossary
from answer_lineage.ledger import load_ledger, load_schema
from answer_lineage.parts import answer_text_html, step_summary
from answer_lineage.receipt import envelope
from answer_lineage.views import asker_view, reviewer_view

ROOT = Path(__file__).resolve().parent.parent
SCHEMA = load_schema(ROOT / "schema" / "flights.json")
GLOSSARY = load_glossary(ROOT / "glossary" / "flights.json", SCHEMA)

AT = "2026-12-09T18:24:02.859724+00:00"
QUESTION_ID = "79109e7334ca4f30bef77eb582264d34"
ON_TOP = "ArrDel15 = 0 AND Cancelled = 0 AND Diverted = 0"
ROW_FLAG = "The agent cites the asker for this, but not every value it compares with is in it."
UNUSED = (
    f"The agent cites question {QUESTION_ID} for flights.Dest, but no condition of the query "
    "rests on them."
)


def ask(words: str = "June to August 2026", **fields: Any) -> dict[str, Any]:
    return {
        "kind": "ask",
        "agent": "claude",
        "run_id": "run-1",
        "at": AT,
        "question_id": QUESTION_ID,
        "question": "Which months do you mean by this summer?",
        "options": ["June to August 2026", "June 21 to September 22, 2026"],
        "asked_at": AT,
        "reply": {"option": 1, "words": words},
        **fields,
    }


def answer(**fields: Any) -> dict[str, Any]:
    """An answer line as `Gate._record` writes it: 71.4% in the result, 70% not, 15 noted; one
    certified assumption, one that cites the reply with a flag, and a flag about the query."""
    return {
        "kind": "answer",
        "agent": "claude",
        "run_id": "run-1",
        "at": AT,
        "question": "Were 70 percent of flights on time this summer?",
        "sql": f"SELECT AVG(CASE WHEN {ON_TOP} THEN 1.0 ELSE 0 END) AS rate FROM flights "
        "WHERE Month IN (6, 7, 8)",
        "text": "No: 71.4% were on time, not 70%, counting 15 minutes late as late.",
        "measure": "On-time rate",
        "declined": False,
        "based_on": [{"question_id": QUESTION_ID, "columns": ["Month"]}],
        "row_count": 1,
        "answer": envelope([{"rate": 0.714}]),
        "prose": [
            {"written": "71.4%", "matched": True, "also_in": []},
            {"written": "70%", "matched": False, "also_in": ["question"]},
            {"written": "15", "matched": False, "also_in": ["measure definition"]},
        ],
        "comparison": {
            "measure": "On-time rate",
            "assumptions": [
                {
                    "part": "rate: on top",
                    "sql": ON_TOP,
                    "columns": ["ArrDel15", "Cancelled", "Diverted"],
                    "tag": "certified",
                    "question_id": None,
                    "flags": [],
                    "notes": [],
                },
                {
                    "part": "period",
                    "sql": "Month IN (6, 7, 8)",
                    "columns": ["Month"],
                    "tag": "you said, not confirmed",
                    "question_id": QUESTION_ID,
                    "flags": [ROW_FLAG],
                    "notes": [],
                },
            ],
            "flags": [UNUSED],
        },
        **fields,
    }


def test_each_flag_sits_in_the_row_it_concerns_and_query_wide_ones_under_the_measure() -> None:
    page = reviewer_view([ask(), answer()], GLOSSARY)

    table = page.split('<table class="data">')[1].split("</table>")[0]
    on_top, period = (row for row in table.split("<tr>") if "</td>" in row)
    assert ON_TOP in on_top and 'class="flag"' not in on_top
    assert "Month IN (6, 7, 8)" in period and ROW_FLAG in period
    under_measure = page.index("reply to “Which months do you mean by this summer?”")
    assert page.index("Measure: On-time rate, certified") < under_measure
    assert under_measure < page.index('<table class="data">')
    section = page.split("<h2>Asked, defined, executed</h2>")[1].split("</section>")[0]
    assert QUESTION_ID not in section


def test_dates_from_the_question_are_credited_to_it_and_the_agent_s_choices_are_listed() -> None:
    def assumption(sql: str, column: str, tag: str) -> dict[str, Any]:
        part = "filter" if tag == "agent's choice" else "period"
        return {"part": part, "sql": sql, "columns": [column], "tag": tag, "question_id": None}

    question = "What was the on-time rate at LGA in March 2025?"
    line = answer(
        question=question,
        based_on=[],
        comparison={
            "measure": "On-time rate",
            "assumptions": [
                {**assumption(ON_TOP, "ArrDel15", "certified"), "part": "rate: on top"},
                assumption("Origin = 'LGA'", "flights.Origin", "agent's choice"),
                assumption("Year = 2025", "flights.Year", "you said"),
                assumption("Month = 3", "flights.Month", "you said"),
            ],
            "flags": [],
        },
    )
    for a in line["comparison"]["assumptions"]:
        a.update(flags=[], notes=[])

    asker = asker_view([line], GLOSSARY)
    reviewer = reviewer_view([line], GLOSSARY)

    assert f"You said: “{question}”</button>" in asker
    assert f'<div class="k">Your question</div>“{question}”' in asker
    assert (
        '<ul class="own"><li><code>Origin = &#x27;LGA&#x27;</code> '
        '<span class="term">Origin airport</span></li></ul>'
    ) in asker
    table = reviewer.split('<table class="data">')[1].split("</table>")[0]
    year = next(row for row in table.split("<tr>") if "Year = 2025" in row)
    origin = next(row for row in table.split("<tr>") if "Origin = " in row)
    assert f"“{question}”" in year and question not in origin


def test_an_answer_that_reverses_a_certified_measure_says_so() -> None:
    late = "Cancelled = 0 AND Diverted = 0 AND ArrDel15 = 1"
    line = answer(
        measure=None,
        based_on=[],
        comparison={
            "measure": "On-time rate",
            "reversed": True,
            "assumptions": [
                {
                    "part": "rate: on top",
                    "sql": late,
                    "columns": ["ArrDel15", "Cancelled", "Diverted"],
                    "tag": "certified",
                    "question_id": None,
                    "flags": [],
                    "notes": [],
                }
            ],
            "flags": [],
        },
    )

    asker = asker_view([line], GLOSSARY)
    reviewer = reviewer_view([line], GLOSSARY)

    assert "Certified: On-time rate, reversed</button>" in asker
    assert "<b>On-time rate, reversed:</b> this answer counts the flights it does not." in asker
    assert "Measure: On-time rate, certified, reversed" in reviewer
    on_top = next(row for row in reviewer.split("<tr>") if escape(late) in row)
    assert "Counted as not meeting the measure" in on_top


def test_each_rate_of_the_final_query_shows_the_measure_it_is_compared_with() -> None:
    late = "Cancelled = 0 AND Diverted = 0 AND ArrDel15 = 1"

    def on_top(rate: int, sql: str) -> dict[str, Any]:
        return {
            "part": "rate: on top",
            "sql": sql,
            "columns": ["ArrDel15", "Cancelled", "Diverted"],
            "tag": "certified",
            "question_id": None,
            "flags": [],
            "notes": [],
            "rate": rate,
        }

    line = answer(
        based_on=[],
        comparison={
            "rates": [
                {
                    "column": "pct_late_of_completed",
                    "sql": f"SUM(CASE WHEN {late} THEN 1 ELSE 0 END) / COUNT(*)",
                    "measure": "On-time rate",
                    "reversed": True,
                },
                {
                    "column": "on_time_rate",
                    "sql": f"AVG(CASE WHEN {ON_TOP} THEN 1 ELSE 0 END)",
                    "measure": "On-time rate",
                    "reversed": False,
                },
            ],
            "assumptions": [on_top(0, late), on_top(1, ON_TOP)],
            "flags": [],
        },
    )

    asker = asker_view([line], GLOSSARY)
    reviewer = reviewer_view([line], GLOSSARY)

    assert "Certified: On-time rate, reversed</button>" in asker
    assert "Certified: On-time rate</button>" in asker
    assert "<b>On-time rate, reversed:</b> this answer counts the flights it does not." in asker
    assert "Measure: On-time rate, certified, reversed" in reviewer
    assert "Measure: On-time rate, certified</b>" in reviewer
    table = reviewer.split('<table class="data">')[1].split("</table>")[0]
    reversed_row, certified_row = (row for row in table.split("<tr>") if "</td>" in row)
    assert "Counted as not meeting the measure (pct_late_of_completed)" in reversed_row
    assert "Counted as meeting the measure (on_time_rate)" in certified_row


# Run 20261215T180126Z-ui.ba37c1f37152's final query.
WORST_DELAYS = (
    "SELECT Marketing_Airline_Network AS airline, COUNT(*) AS flights,"
    " ROUND(AVG(CASE WHEN Cancelled = 0 AND Diverted = 0 THEN DepDelay END), 1) AS avg_dep_delay,"
    " ROUND(AVG(CASE WHEN Cancelled = 0 AND Diverted = 0 THEN ArrDelay END), 1) AS avg_arr_delay,"
    " ROUND(100 * AVG(CASE WHEN Cancelled = 0 AND Diverted = 0 THEN ArrDel15 END), 1)"
    " AS pct_late_arr,"
    " ROUND(100 * AVG(CASE WHEN Cancelled = 0 AND Diverted = 0 THEN DepDel15 END), 1)"
    " AS pct_late_dep,"
    " ROUND(100 * AVG(Cancelled), 1) AS pct_cancelled"
    " FROM flights"
    " WHERE OriginCityMarketID = '30977' AND FlightDate BETWEEN '2025-12-01' AND '2026-02-28'"
    " GROUP BY Marketing_Airline_Network ORDER BY avg_dep_delay DESC"
)


WORST_DELAYS_COMPARISON = compare(
    WORST_DELAYS,
    SCHEMA,
    load_ledger(ROOT / "ledger" / "flights.jsonl").profile(),
    GLOSSARY,
    None,
    (),
    (),
    "Which airline had the worst delays out of Chicago last winter?",
)
# The answer quotes pct_late_arr, avg_arr_delay and avg_dep_delay, none certified, and
# pct_cancelled, certified; it never quotes pct_late_dep. A decimal is stored as its digits.
WORST_DELAYS_TEXT = (
    "Spirit (NK) had the worst delays: 42.6% arrived late, the average arrival delay was 29.6 "
    "minutes and the average departure delay 38.5 minutes. It also cancelled 6.6% of its 1,301 "
    "flights."
)
WORST_DELAYS_ROWS = [
    {
        "airline": "NK",
        "flights": 1301,
        "avg_dep_delay": "38.5",
        "avg_arr_delay": 29.6,
        "pct_late_arr": 42.6,
        "pct_late_dep": 44.9,
        "pct_cancelled": 6.6,
    },
    {
        "airline": "AA",
        "flights": 34590,
        "avg_dep_delay": "26.0",
        "avg_arr_delay": 22.0,
        "pct_late_arr": 34.7,
        "pct_late_dep": 32.3,
        "pct_cancelled": 2.9,
    },
]


def worst_delays(**fields: Any) -> dict[str, Any]:
    """Run 20261215T180126Z-ui.ba37c1f37152's final query, answered with WORST_DELAYS_TEXT."""
    prose = [
        {"written": written, "matched": True, "also_in": []}
        for written in ("42.6%", "29.6", "38.5", "6.6%", "1,301")
    ]
    return answer(
        **{
            "question": "Which airline had the worst delays out of Chicago last winter?",
            "sql": WORST_DELAYS,
            "text": WORST_DELAYS_TEXT,
            "measure": None,
            "based_on": [],
            "answer": envelope(WORST_DELAYS_ROWS),
            "prose": prose,
            "comparison": WORST_DELAYS_COMPARISON.model_dump(mode="json"),
            **fields,
        }
    )


def test_the_not_certified_tag_counts_the_figures_the_answer_quotes_and_the_table_lists_all() -> (
    None
):
    asker = asker_view([worst_delays()], GLOSSARY)
    reviewer = reviewer_view([worst_delays()], GLOSSARY)

    assert asker.index("Not certified: 3 figures</button>") < asker.index(
        "Certified: Cancellation rate</button>"
    )
    assert "Claude&#x27;s own choices: 9</button>" in asker
    table = reviewer.split('<table class="data">')[1].split("</table>")[0]
    for column in ("avg_dep_delay", "pct_late_dep"):
        figure = next(row for row in table.split("<tr>") if f"Figure ({column})" in row)
        assert "<td>No certified measure</td>" in figure
        assert escape(NO_CERTIFIED_MEASURE) in figure
        assert "<td>Claude's choice</td>" in figure
    assert "Figure (flights)" not in table


def test_a_number_from_a_figure_no_certified_measure_covers_is_marked_and_opens_its_sql() -> None:
    sql = {rate.column: rate.sql for rate in WORST_DELAYS_COMPARISON.rates} | {
        a.column: a.sql for a in WORST_DELAYS_COMPARISON.assumptions if a.part == "figure"
    }
    asker = asker_view([worst_delays()], GLOSSARY)
    reviewer = reviewer_view([worst_delays()], GLOSSARY)

    for page in (asker, reviewer):
        assert re.findall(r'class="n u" data-num="(\d+)"', page) == ["0", "1", "2"]
        assert re.findall(r'class="n" data-num="(\d+)"', page) == ["3", "4"]
    for index, column in enumerate(("pct_late_arr", "avg_arr_delay", "avg_dep_delay")):
        row = asker.split(f'<tr id="num-{index}">')[1].split("</tr>")[0]
        assert "Not certified" in row
        assert escape(f"{sql[column]} AS {column}") in row
    assert "Not certified" not in asker.split('<tr id="num-3">')[1].split("</tr>")[0]
    numbers = reviewer.split('<div id="sec-nums">')[1].split("</section>")[0]
    for written, column in (("42.6%", "pct_late_arr"), ("38.5", "avg_dep_delay")):
        shown = next(line for line in numbers.split("<li>") if f"AS {column}" in line)
        assert written in shown


def test_a_whole_number_that_only_rounds_a_figure_s_value_is_not_marked() -> None:
    # "15 or more minutes late" is the definition of late, and only rounds a 15.5-minute delay.
    rows = [{**WORST_DELAYS_ROWS[0], "avg_dep_delay": "15.5"}]
    text = "Spirit: 42.6% arrived 15 or more minutes late."
    prose = [{"written": written, "matched": True, "also_in": []} for written in ("42.6%", "15")]

    asker = asker_view([worst_delays(text=text, prose=prose, answer=envelope(rows))], GLOSSARY)

    assert re.findall(r'class="n u" data-num="(\d+)"', asker) == ["0"]
    assert re.findall(r'class="n" data-num="(\d+)"', asker) == ["1"]


def test_a_figure_computed_inside_a_cte_is_counted_though_no_number_can_be_marked() -> None:
    sql = (
        "WITH t AS (SELECT Marketing_Airline_Network AS brand, AVG(ArrDelay) AS avg_arr "
        "FROM flights GROUP BY Marketing_Airline_Network) "
        "SELECT brand, ROUND(avg_arr, 1) AS arr FROM t"
    )
    profile = load_ledger(ROOT / "ledger" / "flights.jsonl").profile()
    comparison = compare(sql, SCHEMA, profile, GLOSSARY, None, (), (), "Average arrival delay?")
    line = answer(
        question="Average arrival delay?",
        sql=sql,
        text="Spirit averaged 29.6 minutes.",
        measure=None,
        based_on=[],
        answer=envelope([{"brand": "NK", "arr": 29.6}]),
        prose=[{"written": "29.6", "matched": True, "also_in": []}],
        comparison=comparison.model_dump(mode="json"),
    )

    asker = asker_view([line], GLOSSARY)

    assert "Not certified: 1 figure</button>" in asker
    assert 'class="n u"' not in asker


def test_an_answer_whose_numbers_cannot_be_lined_up_counts_every_figure_not_certified() -> None:
    older = worst_delays(prose=[])

    asker = asker_view([older], GLOSSARY)

    assert "Not certified: 4 figures</button>" in asker
    assert 'class="n u"' not in asker


def test_the_header_counts_flags_and_numbers_not_in_the_result_apart() -> None:
    page = reviewer_view([ask(), answer()], GLOSSARY)

    assert '<p class="counts">2 flags · 1 number not in the result</p>' in page


def test_only_a_run_asked_in_the_browser_links_back_to_its_question_page() -> None:
    assert "← The question" not in reviewer_view([ask(), answer()], GLOSSARY)
    assert "← The question" in reviewer_view([ask(), answer()], GLOSSARY, asked_here=True)


def test_a_declined_run_shows_its_text_and_evidence_before_what_was_asked() -> None:
    declined = answer(
        declined=True,
        text="The data ends in September, so it cannot say.",
        prose=[],
        comparison={"measure": None, "assumptions": [], "flags": []},
    )
    page = reviewer_view([ask(), declined], GLOSSARY)

    order = [
        "The data ends in September, so it cannot say.",
        "<h2>Result</h2>",
        "<h2>Final query</h2>",
        "<h2>Asked</h2>",
        "<h2>Asked, defined, executed</h2>",
    ]
    assert [page.index(block) for block in order] == sorted(page.index(block) for block in order)
    assert '<p class="counts">No flags</p>' in page


HOSTILE = '<img src=x onerror="alert(1)">'


@pytest.mark.parametrize("view", [asker_view, reviewer_view])
def test_every_value_from_a_person_an_agent_or_the_dataset_is_escaped(
    view: Callable[[Sequence[dict[str, Any]], Glossary], str],
) -> None:
    run = {"agent": "claude", "run_id": HOSTILE, "at": AT}
    lines: list[dict[str, Any]] = [
        {"kind": "search", **run, "words": HOSTILE, "entries": ["On-time rate"]},
        {"kind": "lookup", **run, "subject": HOSTILE, "resolved": None, "rows": []},
        {
            "kind": "query",
            **run,
            "row_count": 1,
            "answer": envelope([{HOSTILE: HOSTILE}]),
            "receipt": {"question": HOSTILE, "sql": HOSTILE},
        },
        ask(words=HOSTILE, question=HOSTILE, options=[HOSTILE], run_id=HOSTILE),
        error(run_id=HOSTILE, question=HOSTILE, sql=HOSTILE, error=f"refused: {HOSTILE}"),
        error(run_id=HOSTILE, tool="answer", text=HOSTILE, sql=HOSTILE, error=HOSTILE),
        unanswered(run_id=HOSTILE, question=HOSTILE, options=[HOSTILE]),
        answer(
            run_id=HOSTILE,
            question=HOSTILE,
            sql=HOSTILE,
            text=HOSTILE,
            prose=[
                {
                    "written": "1",
                    "matched": False,
                    "also_in": ["earlier query"],
                    "earlier": [{"at": HOSTILE, "question": HOSTILE, "sql": HOSTILE}],
                }
            ],
            answer=envelope([{HOSTILE: HOSTILE}]),
            comparison={
                "rates": [
                    {"column": HOSTILE, "sql": HOSTILE, "measure": None, "reversed": False},
                    {"column": "other", "sql": "", "measure": None, "reversed": False},
                ],
                "assumptions": [
                    {
                        "part": "rate: on top",
                        "sql": HOSTILE,
                        "columns": [],
                        "tag": "agent's choice",
                        "question_id": None,
                        "flags": [],
                        "notes": [],
                        "rate": 0,
                    },
                    {
                        "part": "filter",
                        "sql": HOSTILE,
                        "columns": [HOSTILE],
                        "tag": "you said",
                        "question_id": QUESTION_ID,
                        "flags": [HOSTILE],
                        "notes": [HOSTILE],
                    },
                ],
                "flags": [HOSTILE, f"The agent cites question {QUESTION_ID} for x."],
            },
        ),
    ]
    page = view(lines, GLOSSARY)

    assert HOSTILE not in page
    assert escape(HOSTILE) in page


def test_the_answer_shows_its_formatting_with_each_number_still_marked() -> None:
    text = (
        "**About 71.4%** were on time.\n\n"
        "- June: 70.2%\n"
        "| Month | Flights |\n"
        "|---|---|\n"
        "| July | 690,100 |\n"
        "<b>raw</b>"
    )
    prose = [
        {"written": "71.4%", "matched": True, "also_in": []},
        {"written": "70.2%", "matched": False, "also_in": []},
        {"written": "690,100", "matched": True, "also_in": []},
    ]

    html = answer_text_html(answer(text=text, prose=prose))

    assert '<p><strong>About <button type="button" class="n" data-num="0"' in html
    assert '<li>June: <span class="d">70.2%</span></li>' in html
    assert "<tr><th>Month</th><th>Flights</th></tr>" in html
    assert '<td><button type="button" class="n" data-num="2"' in html
    assert "|---|" not in html
    assert "&lt;b&gt;raw&lt;/b&gt;" in html


def error(**fields: Any) -> dict[str, Any]:
    """An error line as `Gate._record` writes it for a call the gate refused or that failed."""
    return {
        "kind": "error",
        "agent": "claude",
        "run_id": "run-1",
        "at": AT,
        "tool": "run_query",
        "question": "flights a year",
        "sql": "DELETE FROM flights",
        "error": "refused: only a SELECT is allowed, not DELETE",
        **fields,
    }


def unanswered(**fields: Any) -> dict[str, Any]:
    """An `asked` line as `Gate._record` writes it before the wait, left without its `ask` line
    when no reply came."""
    question = {key: value for key, value in ask().items() if key != "reply"}
    return {**question, "kind": "asked", **fields}


def test_a_refused_or_failed_call_and_an_unanswered_question_each_show_as_a_step() -> None:
    failed = error(tool="answer", text="12", error="the query failed:\nno warehouse")
    page = reviewer_view([unanswered(), error(), failed, ask(), answer()], GLOSSARY)

    question = escape("Which months do you mean by this summer?")
    assert f"Asked “{question}”; no reply came" in page
    assert "Tried a query the gate refused: only a SELECT is allowed, not DELETE" in page
    assert "Tried an answer that failed" in page
    assert "no warehouse" in page
    assert step_summary(unanswered(), GLOSSARY, "Claude") == (
        f"Asked you “{question}”; no reply came"
    )
