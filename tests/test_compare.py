import dataclasses
import json
import threading
from pathlib import Path

import pytest

from answer_lineage.compare import Answered, Citation, Comparison, compare
from answer_lineage.glossary import load_glossary
from answer_lineage.ledger import load_ledger, load_schema

ROOT = Path(__file__).resolve().parents[1]
SCHEMA = load_schema(ROOT / "schema" / "flights.json")
PROFILE = load_ledger(ROOT / "ledger" / "flights.jsonl").profile()
GLOSSARY = load_glossary(ROOT / "glossary" / "flights.json", SCHEMA)

SUMMER = Answered(question_id="q1", question="Which months is summer?", reply="June to August")
ON_TIME = "AVG(CASE WHEN ArrDel15 = 0 AND Cancelled = 0 AND Diverted = 0 THEN 1 ELSE 0 END)"
IN_SUMMER = "FlightDate BETWEEN '2026-06-01' AND '2026-08-31'"


def compared(
    sql: str,
    measure: str | None = "On-time rate",
    citations: tuple[Citation, ...] = (Citation(question_id="q1", columns=("FlightDate",)),),
    answered: tuple[Answered, ...] = (SUMMER,),
    question: str = "What was the on-time rate this summer?",
) -> Comparison:
    return compare(sql, SCHEMA, PROFILE, GLOSSARY, measure, citations, answered, question)


def tags(comparison: Comparison) -> list[tuple[str, str]]:
    return [(assumption.part, assumption.tag) for assumption in comparison.assumptions]


def test_dates_in_the_asker_s_question_are_theirs_and_other_values_stay_the_agent_s() -> None:
    sql = (
        f"SELECT {ON_TIME} AS on_time FROM flights "
        "WHERE Origin = 'LGA' AND Year = 2025 AND Month = 3"
    )
    comparison = compared(
        sql, citations=(), answered=(), question="what was the on-time rate at lga in march 2025"
    )

    assert [(a.sql, a.tag, a.question_id) for a in comparison.assumptions[1:]] == [
        ("Origin = 'LGA'", "agent's choice", None),
        ("Year = 2025", "you said", None),
        ("Month = 3", "you said", None),
    ]


def test_the_certified_rate_over_the_asker_s_months_has_no_flag() -> None:
    comparison = compared(f"SELECT {ON_TIME} AS on_time FROM flights WHERE {IN_SUMMER}")

    assert tags(comparison) == [("rate: on top", "certified"), ("period", "you said")]
    assert comparison.flag_count == 0


def test_a_cte_named_after_the_table_it_narrows_reads_that_table() -> None:
    """Inside its own body a CTE's name is the table it shadows; reading it as the CTE again
    looped forever and the final answer never returned."""
    sql = (
        f"WITH flights AS (SELECT * FROM flights WHERE {IN_SUMMER}) "
        f"SELECT {ON_TIME} AS on_time FROM flights"
    )
    done: list[Comparison] = []
    worker = threading.Thread(target=lambda: done.append(compared(sql)), daemon=True)
    worker.start()
    worker.join(timeout=10)

    assert done, "compare did not return"
    assert tags(done[0]) == [("rate: on top", "certified"), ("period", "you said")]


@pytest.mark.parametrize(
    ("condition", "question", "credited"),
    [
        ("Year = 2025 AND Month = 3", "on-time rate in march 2025", True),
        ("FlightDate BETWEEN '2025-03-01' AND '2025-03-31'", "on-time rate in march 2025", True),
        ("FlightDate >= '2025-03-01' AND FlightDate < '2025-04-01'", "in march 2025?", True),
        ("Month IN (6, 7, 8)", "on-time rate from june to august 2025", True),
        ("Month = 5", "on-time rate in may 2025", True),
        ("FlightDate = '2025-03-14'", "on-time rate on march 14, 2025", True),
        ("FlightDate BETWEEN '2024-01-01' AND '2024-12-31'", "on-time rate in 2024", True),
        ("FlightDate >= '2024-01-01' AND FlightDate < '2025-01-01'", "on-time rate in 2024", True),
        ("Quarter = 2", "on-time rate in q2 2025", True),
        ("Quarter = 1", "on-time rate in the first quarter of 2025", True),
        # A year the question does not name is the agent's.
        ("FlightDate BETWEEN '2024-03-01' AND '2024-03-31'", "on-time rate in march?", False),
        ("Year = 2025", "on-time rate for flight 20251", False),
        # A month named only inside another word, or "may" as a verb.
        ("Month = 5", "which carrier may have the best on-time rate in 2025?", False),
        ("Month = 3", "which flights marched out late in 2025?", False),
        ("Month = 5", "maybe the mayor knows the on-time rate in 2025", False),
        # A quarter needs quarter wording, not any number.
        ("Quarter = 2", "which 2 airports had the best on-time rate in 2025?", False),
        # A day needs its month beside it.
        ("FlightDate = '2025-03-14'", "on-time rate in march 2025 at the 14 busiest", False),
        # A condition that leaves the question's values out.
        ("Year <> 2025", "on-time rate at lga in march 2025", False),
        ("Year != 2025", "on-time rate at lga in march 2025", False),
        ("NOT Month = 3", "on-time rate at lga in march 2025", False),
        ("Month NOT IN (3)", "on-time rate at lga in march 2025", False),
        # A range wider than the month the question names.
        ("FlightDate BETWEEN '2025-01-01' AND '2025-03-31'", "on-time rate in march 2025", False),
        # A bound on one side only lets in every later (or earlier) date.
        ("FlightDate >= '2025-03-01'", "on-time rate in march 2025", False),
        ("Year >= 2025", "on-time rate in 2025", False),
        ("FlightDate >= '2025-03-01' OR FlightDate < '2025-04-01'", "in march 2025?", False),
    ],
)
def test_only_dates_the_asker_s_question_names_are_credited_to_it(
    condition: str, question: str, credited: bool
) -> None:
    sql = f"SELECT {ON_TIME} AS on_time FROM flights WHERE {condition}"

    comparison = compared(sql, citations=(), answered=(), question=question)

    periods = comparison.assumptions[1:]
    assert periods and {a.tag for a in periods} == {"you said" if credited else "agent's choice"}


def test_a_count_over_all_rows_with_month_columns_reads_as_the_same_rate() -> None:
    sql = (
        "SELECT 100.0 * SUM(CASE WHEN Cancelled = 0 AND Diverted = 0 AND ArrDel15 = 0 THEN 1 "
        "ELSE 0 END) / COUNT(*) FROM flights WHERE Year = 2026 AND Month IN (6, 7, 8)"
    )
    comparison = compared(sql, citations=(Citation(question_id="q1", columns=("Month",)),))

    assert tags(comparison) == [
        ("rate: on top", "certified"),
        ("period", "agent's choice"),
        ("period", "you said"),
    ]
    assert comparison.flag_count == 0


def test_counting_departure_delays_is_flagged_against_the_certified_rate() -> None:
    sql = (
        "SELECT AVG(CASE WHEN DepDel15 = 0 AND Cancelled = 0 AND Diverted = 0 THEN 1 ELSE 0 END) "
        f"FROM flights WHERE {IN_SUMMER}"
    )
    top = compared(sql).assumptions[0]

    assert (top.part, top.tag) == ("rate: on top", "agent's choice")
    assert top.flags == (
        "Leaves out ArrDel15 = 0, which On-time rate counts on top.",
        "Adds DepDel15 = 0, which On-time rate does not count on top.",
    )


def test_leaving_cancelled_flights_out_from_underneath_is_flagged() -> None:
    sql = (
        "SELECT AVG(CASE WHEN ArrDel15 = 0 THEN 1 ELSE 0 END) FROM flights "
        f"WHERE {IN_SUMMER} AND Cancelled = 0 AND Diverted = 0"
    )
    comparison = compared(sql)

    assert tags(comparison) == [
        ("rate: on top", "certified"),
        ("rate: underneath", "agent's choice"),
        ("period", "you said"),
    ]
    assert comparison.assumptions[1].flags == (
        "Adds Cancelled = 0, which On-time rate does not count underneath.",
        "Adds Diverted = 0, which On-time rate does not count underneath.",
    )


def test_a_narrowing_the_asker_asked_for_is_noted_not_flagged() -> None:
    brand = Answered(
        question_id="q2", question="Which Delta?", reply="Delta (DL) and its regional partners"
    )
    sql = f"SELECT {ON_TIME} FROM flights WHERE {IN_SUMMER} AND Marketing_Airline_Network = 'DL'"
    citations = (
        Citation(question_id="q1", columns=("FlightDate",)),
        Citation(question_id="q2", columns=("Marketing_Airline_Network",)),
    )
    brand_filter = compared(sql, citations=citations, answered=(SUMMER, brand)).assumptions[2]

    assert (brand_filter.tag, brand_filter.flags) == ("you said", ())
    assert brand_filter.notes == (
        "Narrows the flights counted underneath: On-time rate is certified over every row of "
        "flights in the period.",
    )


def test_a_cited_reply_that_does_not_hold_the_query_s_values_is_flagged() -> None:
    sql = f"SELECT {ON_TIME} FROM flights WHERE FlightDate BETWEEN '2026-05-15' AND '2026-08-31'"
    period = compared(sql).assumptions[1]

    assert period.tag == "you said, not confirmed"
    assert period.flags == (
        "The agent cites the asker for this, but not every value it compares with is in the "
        "reply 'June to August'.",
    )


@pytest.mark.parametrize(
    ("column", "reply", "flags"),
    [
        (
            "Operating_Airline",
            "The company that actually flew the plane",
            (
                "The agent cites the asker for this, but it names no value to look for in the "
                "reply 'The company that actually flew the plane'.",
            ),
        ),
        (
            "Marketing_Airline_Network",
            "The brand on the ticket (regional partners count under American, United, Delta, etc.)",
            (),
        ),
        # "Airport" lists Origin, Dest and more, so naming it does not pick Dest.
        (
            "Dest",
            "Highest cancellation rate at the departure airport",
            (
                "The agent cites the asker for this, but it names no value to look for in the "
                "reply 'Highest cancellation rate at the departure airport'.",
            ),
        ),
    ],
)
def test_a_cited_split_is_confirmed_when_the_reply_names_its_glossary_term(
    column: str, reply: str, flags: tuple[str, ...]
) -> None:
    airline = Answered(
        question_id="q2",
        question='By "airline", the brand or the company that flew the plane?',
        reply=reply,
    )
    sql = f"SELECT {column}, {ON_TIME} FROM flights WHERE {IN_SUMMER} GROUP BY {column}"
    citations = (
        Citation(question_id="q1", columns=("FlightDate",)),
        Citation(question_id="q2", columns=(column,)),
    )
    split = compared(sql, citations=citations, answered=(SUMMER, airline)).assumptions[-1]

    assert (split.part, split.tag, split.flags) == (
        "grouping",
        "you said" if not flags else "you said, not confirmed",
        flags,
    )


RUN_5_SQL = """
SELECT Marketing_Airline_Network AS brand, COUNT(*) AS scheduled, COUNT(ArrDel15) AS completed, ROUND(100*AVG(ArrDel15),1) AS late_pct, ROUND(AVG(ArrDelay),1) AS avg_arr_delay, ROUND(AVG(DepDelay),1) AS avg_dep_delay, ROUND(100*AVG(DepDel15),1) AS dep_late_pct, ROUND(100*AVG(Cancelled),1) AS cancelled_pct
FROM flights
WHERE OriginCityMarketID = '30977' AND FlightDate BETWEEN '2025-12-01' AND '2026-02-28'
GROUP BY 1
ORDER BY late_pct DESC
"""  # noqa: E501
BRAND = Answered(
    question_id="q1",
    question=(
        'When you say "airline", do you mean the name the ticket was sold under, or the company '
        "that actually flew the plane? The worst one differs: regional carriers fly many flights "
        "for American, United and Delta."
    ),
    reply="The brand on the ticket (regional partners count under American, United, Delta, etc.)",
)


def brand_compared(sql: str) -> Comparison:
    return compared(
        sql,
        measure=None,
        citations=(Citation(question_id="q1", columns=("flights.Marketing_Airline_Network",)),),
        answered=(BRAND,),
        question="Which airline had the worst delays out of Chicago last winter?",
    )


def test_a_grouping_by_select_list_position_groups_by_that_expression() -> None:
    # Run 5: GROUP BY 1 was read as a grouping on no column, and the brand citation as unused.
    comparison = brand_compared(RUN_5_SQL)
    grouping = next(a for a in comparison.assumptions if a.part == "grouping")

    assert (grouping.sql, grouping.columns, grouping.tag, grouping.flags) == (
        "Marketing_Airline_Network",
        ("Marketing_Airline_Network",),
        "you said",
        (),
    )
    assert not any("no condition of the query rests on them" in f for f in comparison.flags)
    assert comparison.flag_count == 6


@pytest.mark.parametrize(
    "sql",
    [
        # A select-list alias no source holds names the aliased expression.
        "SELECT Marketing_Airline_Network AS brand, COUNT(*) AS scheduled FROM flights "
        "GROUP BY brand",
        # A name a source holds is that column, even when an alias also names it.
        "SELECT Operating_Airline AS Marketing_Airline_Network, COUNT(*) AS scheduled "
        "FROM flights GROUP BY Marketing_Airline_Network",
        # A column a CTE writes under another name reads the column it renames.
        "WITH t AS (SELECT Marketing_Airline_Network AS brand FROM flights) "
        "SELECT brand, COUNT(*) AS scheduled FROM t GROUP BY brand",
    ],
)
def test_a_grouping_rests_on_the_column_it_groups_by(sql: str) -> None:
    comparison = brand_compared(sql)
    grouping = next(a for a in comparison.assumptions if a.part == "grouping")

    assert (grouping.columns, grouping.tag) == (("Marketing_Airline_Network",), "you said")
    assert comparison.flags == ()


@pytest.mark.parametrize(
    ("condition", "column", "confirmed"),
    [
        ("FlightDate >= '2026-06-01' AND FlightDate < '2026-09-01'", "FlightDate", True),
        ("'2026-05-31' < FlightDate AND FlightDate <= '2026-08-31'", "FlightDate", True),
        ("Month > 5 AND Month < 9", "Month", True),
        ("FlightDate >= '2026-06-01' AND FlightDate < '2026-09-02'", "FlightDate", False),
        ("FlightDate >= '2026-06-01' AND FlightDate <= '2026-09-01'", "FlightDate", False),
        ("Month >= 6 AND Month <= 9", "Month", False),
    ],
)
def test_a_strict_bound_is_read_as_the_last_value_it_lets_in(
    condition: str, column: str, confirmed: bool
) -> None:
    sql = f"SELECT {ON_TIME} FROM flights WHERE {condition}"
    citations = (Citation(question_id="q1", columns=(column,)),)
    periods = [a for a in compared(sql, citations=citations).assumptions if a.part == "period"]

    assert len(periods) == 2
    assert all(period.tag == "you said" for period in periods) is confirmed


@pytest.mark.parametrize(
    ("times", "reply", "confirmed"),
    [
        ("CRSDepTime >= 1700 AND CRSDepTime <= 2359", "5pm to midnight (17:00–23:59)", True),
        ("CRSDepTime >= 1700 AND CRSDepTime <= 2359", "from 5 pm until 11:59 pm", True),
        ("CRSDepTime >= 1700 AND CRSDepTime <= 2359", "17:00 to 22:00", False),
        # Run 20261214T193240Z-ui.440afe2101e0: the choice the agent offered, picked.
        ("CRSDepTime >= 1700 AND CRSDepTime <= 2359", "5:00 pm to midnight", True),
        ("CRSDepTime >= 1700 AND CRSDepTime < 2400", "5:00 pm to midnight", True),
        ("CRSDepTime >= 1200 AND CRSDepTime < 1700", "noon to 5 pm", True),
        ("CRSDepTime >= 1700 AND CRSDepTime <= 2359", "5 pm to 11 pm", False),
        ("CRSDepTime >= 1700 AND CRSDepTime < 2100", "5 pm to 8 pm", False),
    ],
)
def test_a_clock_time_in_the_reply_confirms_the_time_the_query_compares_with(
    times: str, reply: str, confirmed: bool
) -> None:
    sql = f"SELECT {ON_TIME} FROM flights WHERE Origin = 'DEN' AND {times}"
    evening = Answered(question_id="q1", question="Which departures are evening?", reply=reply)
    citations = (Citation(question_id="q1", columns=("CRSDepTime",)),)

    tags = [
        a.tag
        for a in compared(sql, citations=citations, answered=(evening,)).assumptions
        if "CRSDepTime" in a.sql
    ]

    assert len(tags) == 2
    assert all(tag == "you said" for tag in tags) is confirmed


@pytest.mark.parametrize(
    ("reply", "condition", "confirmed"),
    [
        # Run 20261214T184240Z-ui.458abbfaeab2: the reply said to leave them out, in words.
        (
            "Arrived 15+ min late at its destination; leave cancelled/diverted flights out",
            "Cancelled = 0 AND Diverted = 0",
            True,
        ),
        ("Exclude cancelled flights", "Cancelled = 0", True),
        ("Only the cancelled flights", "Cancelled = 1", True),
        ("Count cancelled flights too", "Cancelled = 0", False),
        ("Leave cancelled flights out", "Cancelled = 1", False),
        ("Leave diverted flights out", "Cancelled = 0", False),
        # An excluding word that excludes something else, or is itself negated.
        ("Count cancelled and diverted flights as not on time", "Cancelled = 0", False),
        ("Include cancelled flights out of Denver", "Cancelled = 0", False),
        ("Don't leave out cancelled flights", "Cancelled = 0", False),
        ("Leave out diverted flights and keep cancelled flights", "Cancelled = 0", False),
        ("Leave out diverted flights and keep cancelled flights", "Diverted = 0", True),
        # "Late" alone does not name arrival delay.
        ("Departed 15+ minutes late", "ArrDel15 = 1", False),
        # Under a NOT, a 1 keeps nothing the words can confirm.
        ("Leave cancelled/diverted flights out", "NOT (Cancelled = 1 OR Diverted = 1)", False),
        ("Count cancelled and diverted flights", "NOT (Cancelled = 1 OR Diverted = 1)", False),
    ],
)
def test_a_reply_in_words_confirms_a_yes_no_column_compared_with_0_or_1(
    reply: str, condition: str, confirmed: bool
) -> None:
    sql = f"SELECT COUNT(*) AS n FROM flights WHERE {condition}"
    late = Answered(question_id="q2", question="Which flights count?", reply=reply)
    citations = (Citation(question_id="q2", columns=("Cancelled", "Diverted", "ArrDel15")),)

    filters = compared(sql, measure=None, citations=citations, answered=(late,)).assumptions

    assert filters
    assert all(f.tag == "you said" for f in filters) is confirmed


COMPLETED = "Cancelled = 0 AND Diverted = 0"
LATE_SHARE = (
    f"ROUND(100.0 * SUM(CASE WHEN {COMPLETED} AND ArrDel15 = 1 THEN 1 ELSE 0 END) "
    f"/ SUM(CASE WHEN {COMPLETED} THEN 1 ELSE 0 END), 1)"
)


@pytest.mark.parametrize(
    ("rate", "measure", "reversed_", "underneath"),
    [
        # The late share among completed flights is the On-time rate turned around; it leaves
        # out the cancelled and diverted flights the certified rate counts underneath.
        (
            LATE_SHARE,
            "On-time rate",
            True,
            (
                "Adds Cancelled = 0, which On-time rate does not count underneath.",
                "Adds Diverted = 0, which On-time rate does not count underneath.",
            ),
        ),
        ("AVG(CASE WHEN Cancelled = 0 THEN 1 ELSE 0 END)", "Cancellation rate", True, None),
        ("COUNT_IF(NOT Cancelled = 1) / COUNT(*)", "Cancellation rate", True, None),
        # Counting the column only where the condition pins it to a value counts no fewer rows.
        (
            "COUNT(CASE WHEN Cancelled = 1 THEN Cancelled END) / COUNT(*)",
            "Cancellation rate",
            False,
            None,
        ),
        (ON_TIME, "On-time rate", False, None),
        # A simple CASE compares its operand with each WHEN value (#5).
        ("AVG(CASE Cancelled WHEN 1 THEN 1 ELSE 0 END)", "Cancellation rate", False, None),
        ("SUM(CASE Cancelled WHEN 1 THEN 1 END) / COUNT(*)", "Cancellation rate", False, None),
        # Neither the rate nor its reverse counts what a certified measure counts.
        ("AVG(CASE WHEN Diverted = 1 THEN 1 ELSE 0 END)", None, False, None),
        ("AVG(CASE WHEN ArrDel15 = 1 THEN 1 ELSE 0 END)", None, False, None),
    ],
)
def test_a_rate_the_agent_names_no_measure_for_is_compared_with_the_one_it_counts(
    rate: str, measure: str | None, reversed_: bool, underneath: tuple[str, ...] | None
) -> None:
    sql = f"SELECT {rate} AS share FROM flights WHERE {IN_SUMMER}"

    comparison = compared(sql, measure=None)

    assert [(r.measure, r.reversed) for r in comparison.rates] == [(measure, reversed_)]
    parts = {a.part: a for a in comparison.assumptions}
    assert parts["rate: on top"].tag == ("certified" if measure else "agent's choice")
    if underneath is not None:
        assert parts["rate: underneath"].flags == underneath


def test_every_rate_in_the_select_list_is_compared_with_the_named_measure() -> None:
    # Run 20261214T173907Z-ui.82d1014eda12: only the first rate, the late share, was compared,
    # and the certified on_time_rate after it was never read.
    sql = (
        "SELECT COUNT(*) AS scheduled,"
        " SUM(CASE WHEN Cancelled=1 THEN 1 ELSE 0 END) AS cancelled,"
        " SUM(CASE WHEN Diverted=1 THEN 1 ELSE 0 END) AS diverted,"
        " SUM(CASE WHEN Cancelled=0 AND Diverted=0 THEN 1 ELSE 0 END) AS completed,"
        " SUM(CASE WHEN Cancelled=0 AND Diverted=0 AND ArrDel15=1 THEN 1 ELSE 0 END)"
        " AS late_arrivals,"
        " ROUND(100.0*SUM(CASE WHEN Cancelled=0 AND Diverted=0 AND ArrDel15=1 THEN 1 ELSE 0 END)"
        "/SUM(CASE WHEN Cancelled=0 AND Diverted=0 THEN 1 ELSE 0 END),1) AS pct_late_of_completed,"
        " ROUND(100.0*SUM(CASE WHEN ArrDel15=0 AND Cancelled=0 AND Diverted=0 THEN 1 ELSE 0 END)"
        "/COUNT(*),1) AS on_time_rate,"
        " MIN(FlightDate) AS first_date, MAX(FlightDate) AS last_date"
        " FROM flights WHERE Origin='DEN' AND CRSDepTime BETWEEN 1700 AND 2359"
    )

    comparison = compared(sql, citations=(), answered=())

    assert [(r.column, r.measure, r.reversed) for r in comparison.rates] == [
        ("pct_late_of_completed", "On-time rate", True),
        ("on_time_rate", "On-time rate", False),
    ]
    rate_parts = {(a.rate, a.part): a for a in comparison.assumptions if a.rate is not None}
    assert rate_parts[(1, "rate: on top")].tag == "certified"
    assert rate_parts[(0, "rate: underneath")].flags == (
        "Adds Cancelled = 0, which On-time rate does not count underneath.",
        "Adds Diverted = 0, which On-time rate does not count underneath.",
    )


def test_a_late_share_counting_the_flag_over_the_completed_flights_is_the_reversed_measure() -> (
    None
):
    # Run 20261214T184240Z-ui.458abbfaeab2: the late share written as a sum of the 0/1 column,
    # with cancelled and diverted flights left out in WHERE, was not read as a rate at all.
    sql = (
        "SELECT MIN(FlightDate) AS first_date, MAX(FlightDate) AS last_date,"
        " COUNT(*) AS flights_flown, SUM(ArrDel15) AS late_flights,"
        " ROUND(100.0 * SUM(ArrDel15) / COUNT(*), 1) AS pct_late"
        " FROM flights"
        " WHERE Origin = 'DEN' AND CRSDepTime >= 1700 AND CRSDepTime <= 2359"
        " AND Cancelled = 0 AND Diverted = 0"
    )
    # Each left-out kind of flight cited to its own reply.
    answered = (
        Answered(question_id="q1", question="Cancelled?", reply="Exclude cancelled flights"),
        Answered(question_id="q2", question="Diverted?", reply="Leave diverted flights out"),
    )
    citations = (
        Citation(question_id="q1", columns=("Cancelled",)),
        Citation(question_id="q2", columns=("Diverted",)),
    )

    comparison = compared(sql, measure=None, citations=citations, answered=answered)

    assert [(r.column, r.measure, r.reversed) for r in comparison.rates] == [
        ("pct_late", "On-time rate", True)
    ]
    parts = {a.part: a for a in comparison.assumptions if a.rate == 0}
    assert (parts["rate: on top"].sql, parts["rate: on top"].tag) == (
        "ArrDel15 = 1 AND Cancelled = 0 AND Diverted = 0",
        "certified",
    )
    underneath = parts["rate: underneath"]
    assert (underneath.sql, underneath.tag) == ("Cancelled = 0 AND Diverted = 0", "you said")
    assert underneath.notes == (
        "Adds Cancelled = 0, which On-time rate does not count underneath.",
        "Adds Diverted = 0, which On-time rate does not count underneath.",
    )
    filters = [a.sql for a in comparison.assumptions if a.part == "filter"]
    assert filters == ["Origin = 'DEN'", "CRSDepTime >= 1700", "CRSDepTime <= 2359"]
    assert comparison.flags == ()


@pytest.mark.parametrize(
    ("sql", "bottom"),
    [
        # Over every flight, the flag's share is not the On-time rate turned around: that counts
        # cancelled and diverted flights as not on time too.
        ("SELECT SUM(ArrDel15) / COUNT(*) AS late FROM flights WHERE Origin = 'DEN'", None),
        (
            "SELECT SUM(ArrDel15) / COUNT(ArrDel15) AS late FROM flights WHERE Origin = 'DEN'",
            "NOT ArrDel15 IS NULL",
        ),
        # AVG leaves out the rows where the column is null, here even with cancelled and
        # diverted flights left out too: code does not know those are the same rows.
        (
            "SELECT AVG(ArrDel15) AS late FROM flights"
            " WHERE Origin = 'DEN' AND Cancelled = 0 AND Diverted = 0",
            "NOT ArrDel15 IS NULL",
        ),
    ],
)
def test_a_flag_share_that_is_no_certified_measure_is_read_and_compared_with_none(
    sql: str, bottom: str | None
) -> None:
    comparison = compared(sql, measure=None, citations=(), answered=())

    assert [(r.column, r.measure) for r in comparison.rates] == [("late", None)]
    parts = {a.part: a.sql for a in comparison.assumptions if a.rate == 0}
    assert parts.get("rate: underneath") == bottom


NO_CERTIFIED_MEASURE = "No certified measure covers this; what it measures is the agent's choice."
COMPLETED_ONLY = "CASE WHEN Cancelled = 0 AND Diverted = 0 THEN"
# Run 20261215T180126Z-ui.ba37c1f37152's final query: the answer ranked the airlines by
# avg_dep_delay and cited pct_late_arr, and code read only pct_cancelled.
WORST_DELAYS = (
    "SELECT Marketing_Airline_Network AS airline, COUNT(*) AS flights,"
    f" ROUND(AVG({COMPLETED_ONLY} DepDelay END), 1) AS avg_dep_delay,"
    f" ROUND(AVG({COMPLETED_ONLY} ArrDelay END), 1) AS avg_arr_delay,"
    f" ROUND(100 * AVG({COMPLETED_ONLY} ArrDel15 END), 1) AS pct_late_arr,"
    f" ROUND(100 * AVG({COMPLETED_ONLY} DepDel15 END), 1) AS pct_late_dep,"
    " ROUND(100 * AVG(Cancelled), 1) AS pct_cancelled"
    " FROM flights"
    " WHERE OriginCityMarketID = '30977' AND FlightDate BETWEEN '2025-12-01' AND '2026-02-28'"
    " GROUP BY Marketing_Airline_Network"
    " ORDER BY avg_dep_delay DESC"
)


def test_every_figure_no_certified_measure_covers_is_the_agent_s_choice_and_flagged() -> None:
    comparison = compared(
        WORST_DELAYS,
        measure=None,
        citations=(),
        answered=(),
        question="Which airline had the worst delays out of Chicago last winter?",
    )

    assert [(r.column, r.measure, r.reversed) for r in comparison.rates] == [
        ("pct_late_arr", None, False),
        ("pct_cancelled", "Cancellation rate", False),
    ]
    late = {a.part: a for a in comparison.assumptions if a.rate == 0}
    assert (late["rate: on top"].sql, late["rate: on top"].flags) == (
        "Cancelled = 0 AND Diverted = 0 AND ArrDel15 = 1",
        (NO_CERTIFIED_MEASURE,),
    )
    assert (late["rate: underneath"].sql, late["rate: underneath"].flags) == (
        "Cancelled = 0 AND Diverted = 0 AND NOT ArrDel15 IS NULL",
        (),
    )
    figures = [(a.column, a.tag, a.flags) for a in comparison.assumptions if a.part == "figure"]
    assert figures == [
        (column, "agent's choice", (NO_CERTIFIED_MEASURE,))
        for column in ("avg_dep_delay", "avg_arr_delay", "pct_late_dep")
    ]
    # Three figures, the uncertified rate's top, pct_cancelled's underneath and the city filter.
    assert comparison.flag_count == 6
    assert sum(a.tag == "agent's choice" for a in comparison.assumptions) == 9


LATE_COMPLETED = f"{COMPLETED} AND ArrDel15 = 1"
COMPLETED_REPORTED = f"{COMPLETED} AND NOT ArrDel15 IS NULL"


@pytest.mark.parametrize(
    ("written", "top", "underneath"),
    [
        (
            f"AVG(CASE WHEN {COMPLETED} THEN ArrDel15 ELSE NULL END)",
            LATE_COMPLETED,
            COMPLETED_REPORTED,
        ),
        (f"AVG(IF({COMPLETED}, ArrDel15))", LATE_COMPLETED, COMPLETED_REPORTED),
        (f"AVG(IF({COMPLETED}, ArrDel15, NULL))", LATE_COMPLETED, COMPLETED_REPORTED),
        (f"SUM(CASE WHEN {COMPLETED} THEN ArrDel15 END) / COUNT(*)", LATE_COMPLETED, None),
        (f"SUM(CASE WHEN {COMPLETED} THEN ArrDel15 ELSE 0 END) / COUNT(*)", LATE_COMPLETED, None),
        (f"SUM(IF({COMPLETED}, ArrDel15, 0)) / COUNT(*)", LATE_COMPLETED, None),
        (f"COUNT(CASE WHEN {COMPLETED} THEN ArrDel15 END) / COUNT(*)", COMPLETED_REPORTED, None),
        # Averaged over every row with 0 for the rest: no exact rate, so a figure.
        (f"AVG(CASE WHEN {COMPLETED} THEN ArrDel15 ELSE 0 END)", None, None),
    ],
)
def test_a_flag_column_taken_when_a_condition_holds_is_read_as_the_rows_it_counts(
    written: str, top: str | None, underneath: str | None
) -> None:
    sql = f"SELECT {written} AS late FROM flights WHERE Origin = 'DEN'"

    comparison = compared(sql, measure=None, citations=(), answered=())

    parts = {a.part: (a.sql, a.flags) for a in comparison.assumptions if a.rate == 0}
    figures = [(a.column, a.flags) for a in comparison.assumptions if a.part == "figure"]
    if top is None:
        assert (comparison.rates, parts) == ((), {})
        assert figures == [("late", (NO_CERTIFIED_MEASURE,))]
    else:
        assert [(r.column, r.measure) for r in comparison.rates] == [("late", None)]
        assert parts["rate: on top"] == (top, (NO_CERTIFIED_MEASURE,))
        assert parts.get("rate: underneath") == (None if underneath is None else (underneath, ()))
        assert figures == []


def test_a_rate_besides_the_named_measure_that_counts_no_certified_one_is_flagged_uncovered() -> (
    None
):
    diverted = "AVG(CASE WHEN Diverted = 1 THEN 1 ELSE 0 END)"
    sql = f"SELECT {ON_TIME} AS on_time, {diverted} AS diverted FROM flights WHERE {IN_SUMMER}"

    comparison = compared(sql)

    assert [(r.column, r.measure, r.reversed) for r in comparison.rates] == [
        ("on_time", "On-time rate", False),
        ("diverted", None, False),
    ]
    extra = next(a for a in comparison.assumptions if a.rate == 1)
    assert (extra.part, extra.tag, extra.flags) == (
        "rate: on top",
        "agent's choice",
        (NO_CERTIFIED_MEASURE,),
    )
    assert comparison.flag_count == 1


@pytest.mark.parametrize(
    ("inner", "measure"),
    [
        ("AVG(CASE WHEN Cancelled = 1 THEN 1 ELSE 0 END)", "Cancellation rate"),
        (ON_TIME, "On-time rate"),
    ],
)
def test_each_rate_is_taken_over_the_filters_of_its_own_select(inner: str, measure: str) -> None:
    sql = (
        f"SELECT {ON_TIME} AS den, (SELECT {inner} FROM flights WHERE Origin = 'ORD') AS ord"
        " FROM flights WHERE Origin = 'DEN'"
    )

    comparison = compared(sql, citations=(), answered=())

    assert [r.measure for r in comparison.rates] == ["On-time rate", measure]
    filters = {a.sql: a.flags for a in comparison.assumptions if a.part == "filter"}
    assert filters == {
        f"Origin = '{origin}'": (
            f"Narrows the flights counted underneath: {narrowed} is certified over every row of "
            "flights in the period.",
        )
        for origin, narrowed in (("DEN", "On-time rate"), ("ORD", measure))
    }


def test_a_named_measure_no_rate_counts_is_compared_with_the_first_rate() -> None:
    sql = (
        f"SELECT AVG(CASE WHEN Cancelled = 1 THEN 1 ELSE 0 END) AS r FROM flights WHERE {IN_SUMMER}"
    )

    comparison = compared(sql)

    assert [(r.measure, r.reversed) for r in comparison.rates] == [("On-time rate", False)]
    top = next(a for a in comparison.assumptions if a.part == "rate: on top")
    assert top.flags == (
        "Leaves out ArrDel15 = 0, which On-time rate counts on top.",
        "Leaves out Cancelled = 0, which On-time rate counts on top.",
        "Leaves out Diverted = 0, which On-time rate counts on top.",
        "Adds Cancelled = 1, which On-time rate does not count on top.",
    )


def test_a_named_measure_code_cannot_read_is_flagged_for_a_check_by_hand() -> None:
    # The ratio of counts code cannot read is left to that check, not called a figure no
    # certified measure covers.
    sql = (
        "SELECT COUNT(*) AS flights,"
        " COUNT_IF(ArrDel15 = 0) / COUNT(DISTINCT FlightDate) AS share"
        f" FROM flights WHERE {IN_SUMMER}"
    )

    comparison = compared(sql)

    assert comparison.flags == (
        "The agent names On-time rate, but code could not read a rate in the query's select "
        "list; check by hand that it computes the stored calculation.",
    )
    assert [a for a in comparison.assumptions if a.part == "figure"] == []


def test_a_rate_over_a_count_guarded_by_nullif_is_read() -> None:
    # Stored final of 2026-12-09: x / NULLIF(COUNT(*), 0) is x / COUNT(*) wherever it is not null.
    sql = (
        "SELECT COUNT(*) AS scheduled_flights,"
        " COUNT_IF(ArrDel15 = 0 AND Cancelled = 0 AND Diverted = 0) AS on_time_flights,"
        " ROUND(100.0 * COUNT_IF(ArrDel15 = 0 AND Cancelled = 0 AND Diverted = 0)"
        " / NULLIF(COUNT(*), 0), 2) AS on_time_pct"
        " FROM flights WHERE FlightDate >= DATE '2026-06-01' AND FlightDate < DATE '2026-09-01'"
    )

    comparison = compared(sql, citations=(), answered=())

    assert [(r.column, r.measure, r.reversed) for r in comparison.rates] == [
        ("on_time_pct", "On-time rate", False)
    ]
    assert tags(comparison)[0] == ("rate: on top", "certified")
    assert [a for a in comparison.assumptions if a.part == "figure"] == []
    assert comparison.flags == ()


# Stored finals of 2026-12-09 that rank, look back or count across a window.
RANKED = (
    "WITH airline_rates AS (SELECT Operating_Airline AS airline_code,"
    " COUNT(*) AS scheduled_flights,"
    " COUNT_IF(ArrDel15 = 0 AND Cancelled = 0 AND Diverted = 0) AS on_time_flights,"
    " COUNT_IF(ArrDel15 = 0 AND Cancelled = 0 AND Diverted = 0) * 1.0 / COUNT(*) AS on_time_rate,"
    " MIN(FlightDate) AS first_flight_date, MAX(FlightDate) AS last_flight_date"
    " FROM flights GROUP BY Operating_Airline),"
    " ranked AS (SELECT *, DENSE_RANK() OVER (ORDER BY on_time_rate) AS rate_rank,"
    " COUNT(*) OVER () AS airlines_compared, MIN(first_flight_date) OVER () AS data_start,"
    " MAX(last_flight_date) OVER () AS data_end FROM airline_rates)"
    " SELECT airline_code, scheduled_flights, on_time_flights, on_time_rate, airlines_compared,"
    " data_start, data_end FROM ranked WHERE rate_rank = 1 ORDER BY airline_code"
)
YEAR_OVER_YEAR = (
    "WITH annual_rates AS (SELECT Year AS flight_year, COUNT(*) AS scheduled_flights,"
    " 100.0 * COUNT_IF(ArrDel15 = 0 AND Cancelled = 0 AND Diverted = 0) / COUNT(*) AS on_time_pct"
    " FROM flights WHERE Operating_Airline = 'DL' GROUP BY Year)"
    " SELECT flight_year, scheduled_flights, ROUND(on_time_pct, 2) AS on_time_rate_pct,"
    " ROUND(on_time_pct - LAG(on_time_pct) OVER (ORDER BY flight_year), 2) AS yoy_change_pp"
    " FROM annual_rates ORDER BY flight_year"
)
SHARE_OF_TOTAL = (
    "SELECT COALESCE(c.description, 'Unknown reason') AS cancellation_reason,"
    " COUNT(*) AS cancellations, SUM(COUNT(*)) OVER () AS total_cancellations"
    " FROM flights AS f LEFT JOIN cancellation_codes AS c ON f.CancellationCode = c.code"
    " WHERE f.Year = 2025 AND f.Cancelled = 1"
    " GROUP BY COALESCE(c.description, 'Unknown reason')"
)


@pytest.mark.parametrize(
    ("sql", "figures"),
    [
        # Its dates are the range covered: date bounds, over a window of the CTE's date bounds too.
        (RANKED, set()),
        (YEAR_OVER_YEAR, set()),
        (SHARE_OF_TOTAL, set()),
        # The average delay the airlines are ranked by is a figure.
        (
            "SELECT Marketing_Airline_Network AS airline,"
            " RANK() OVER (ORDER BY AVG(DepDelay) DESC) AS delay_rank"
            " FROM flights GROUP BY Marketing_Airline_Network",
            {"delay_rank"},
        ),
    ],
)
def test_a_window_that_counts_ranks_or_looks_back_is_no_figure(sql: str, figures: set[str]) -> None:
    comparison = compared(sql, measure=None, citations=(), answered=())

    assert {a.column for a in comparison.assumptions if a.part == "figure"} == figures


@pytest.mark.parametrize(
    ("sql", "figures"),
    [
        # Stored final of 2026-12-09.
        (
            "SELECT Origin, Dest, COUNT(*) AS scheduled, COUNT(ArrDel15) AS arrived,"
            " SUM(ArrDel15) AS late, ROUND(100*AVG(ArrDel15),1) AS late_pct,"
            " MIN(FlightDate) AS first_d, MAX(FlightDate) AS last_d FROM flights"
            " GROUP BY Origin, Dest HAVING COUNT(ArrDel15) >= 100 ORDER BY late_pct DESC LIMIT 15",
            set(),
        ),
        # Stored final of 2026-12-09: the bounds of a CTE's date bounds over a window.
        (
            "WITH period AS (SELECT Origin, FlightDate, WheelsOff, TaxiOut,"
            " MIN(FlightDate) OVER () AS first_flight_date,"
            " MAX(FlightDate) OVER () AS last_flight_date FROM flights"
            " WHERE FlightDate >= DATE '2026-01-01' AND FlightDate < DATE '2027-01-01')"
            " SELECT Origin AS airport, COUNT(*) AS takeoffs,"
            " MEDIAN(TaxiOut) AS median_taxi_out_minutes, COUNT(TaxiOut) AS taxi_out_observations,"
            " MIN(first_flight_date) AS first_flight_date,"
            " MAX(last_flight_date) AS last_flight_date"
            " FROM period WHERE WheelsOff IS NOT NULL GROUP BY Origin"
            " ORDER BY takeoffs DESC, airport LIMIT 10",
            {"median_taxi_out_minutes"},
        ),
        # The days covered hold only date bounds; flights per day and the worst delay measure.
        (
            "SELECT MIN(FlightDate) AS first_date, MAX(FlightDate) AS last_date,"
            " DATEDIFF(MAX(FlightDate), MIN(FlightDate)) + 1 AS days,"
            " MAX(DepDelay) AS worst_delay,"
            " COUNT(*) / DATEDIFF(MAX(FlightDate), MIN(FlightDate)) AS flights_per_day"
            " FROM flights WHERE Origin = 'DEN'",
            {"worst_delay", "flights_per_day"},
        ),
    ],
)
def test_the_range_of_dates_a_query_covers_is_no_figure(sql: str, figures: set[str]) -> None:
    comparison = compared(sql, measure=None, citations=(), answered=())

    assert {a.column for a in comparison.assumptions if a.part == "figure"} == figures


def test_the_least_or_greatest_of_a_text_column_labels_a_group_and_is_no_figure() -> None:
    sql = (
        "SELECT Origin, MAX(OriginCityName) AS city, MIN(c.state) AS state,"
        " MAX(DepDelay) AS worst_delay, AVG(DepDelay) AS avg_dep_delay"
        " FROM flights JOIN (SELECT Origin AS code, OriginStateName AS state FROM flights) c"
        " ON c.code = flights.Origin GROUP BY Origin"
    )

    comparison = compared(sql, measure=None, citations=(), answered=())

    figures = {a.column for a in comparison.assumptions if a.part == "figure"}
    assert figures == {"worst_delay", "avg_dep_delay"}


def test_a_sum_of_counts_a_cte_writes_is_a_count_and_no_figure() -> None:
    sql = (
        "WITH by_airport AS (SELECT Origin, COUNT(DepDelay) AS recorded_departures,"
        " COUNT(*) AS scheduled FROM flights GROUP BY Origin)"
        " SELECT SUM(recorded_departures) AS recorded, SUM(scheduled) AS total,"
        " AVG(recorded_departures) AS per_airport FROM by_airport"
    )

    comparison = compared(sql, measure=None, citations=(), answered=())

    # The average number of departures per airport is a figure; the totals count flights.
    assert {a.column for a in comparison.assumptions if a.part == "figure"} == {"per_airport"}


def test_an_aggregate_the_query_orders_by_is_read_like_one_it_selects() -> None:
    sql = (
        "SELECT Marketing_Airline_Network AS airline, ROUND(AVG(DepDelay), 1) AS avg_dep_delay,"
        " ROUND(SUM(ArrDelayMinutes) * 1.0 / COUNT(*), 2) AS avg_arr_delay,"
        " 100.0 * SUM(CarrierDelay) / SUM(ArrDelayMinutes) AS carrier_share"
        " FROM flights WHERE Origin = 'ORD' GROUP BY Marketing_Airline_Network"
        " ORDER BY AVG(DepDelay) DESC, SUM(ArrDelayMinutes) / COUNT(*) DESC,"
        " SUM(CarrierDelay) / SUM(ArrDelayMinutes) DESC, AVG(ArrDelay) DESC, AVG(ArrDel15) DESC,"
        " AVG(Cancelled) DESC, COUNT(*) DESC, MAX(FlightDate) DESC"
    )

    comparison = compared(sql, measure=None, citations=(), answered=())

    assert [(r.column, r.sql, r.measure) for r in comparison.rates] == [
        (None, "AVG(ArrDel15)", None),
        (None, "AVG(Cancelled)", "Cancellation rate"),
    ]
    assert [(a.column, a.sql) for a in comparison.assumptions if a.part == "figure"] == [
        ("avg_dep_delay", "ROUND(AVG(DepDelay), 1)"),
        ("avg_arr_delay", "ROUND(SUM(ArrDelayMinutes) * 1.0 / COUNT(*), 2)"),
        ("carrier_share", "100.0 * SUM(CarrierDelay) / SUM(ArrDelayMinutes)"),
        (None, "AVG(ArrDelay)"),
    ]


def test_having_conditions_are_filters_that_narrow_no_rate() -> None:
    # Stored final of 2026-12-09.
    sql = (
        "SELECT Year, Quarter, COUNT(*) AS scheduled_flights,"
        " ROUND(AVG(CASE WHEN ArrDel15 = 0 AND Cancelled = 0 AND Diverted = 0 THEN 1.0 ELSE 0.0"
        " END), 4) AS on_time_rate, ROUND(AVG(ArrDelay), 2) AS avg_arrival_delay_min"
        " FROM flights WHERE Quarter <= 3 GROUP BY ROLLUP(Year, Quarter) HAVING Year IS NOT NULL"
        " ORDER BY Year, Quarter NULLS LAST"
    )

    comparison = compared(sql, citations=(), answered=(), question="Are delays getting worse?")

    assert [
        (a.part, a.sql, a.tag, a.flags, a.notes)
        for a in comparison.assumptions
        if a.part in ("period", "filter")
    ] == [
        ("period", "Quarter <= 3", "agent's choice", (), ()),
        ("filter", "NOT Year IS NULL", "agent's choice", (), ()),
    ]


# Stored final of 2026-12-09: every count and the share sum Flights.
LATE_AIRCRAFT = (
    "SELECT SUM(Flights) AS late_arrivals, SUM(CASE WHEN LateAircraftDelay > 0"
    " AND LateAircraftDelay > CarrierDelay AND LateAircraftDelay > WeatherDelay"
    " AND LateAircraftDelay > NASDelay AND LateAircraftDelay > SecurityDelay"
    " THEN Flights ELSE 0 END)"
    " AS mainly_late_aircraft, ROUND(100.0 * SUM(CASE WHEN LateAircraftDelay > 0"
    " AND LateAircraftDelay > CarrierDelay AND LateAircraftDelay > WeatherDelay"
    " AND LateAircraftDelay > NASDelay AND LateAircraftDelay > SecurityDelay"
    " THEN Flights ELSE 0 END)"
    " / NULLIF(SUM(Flights), 0), 2) AS share_pct, SUM(CASE WHEN LateAircraftDelay IS NULL"
    " OR CarrierDelay IS NULL OR WeatherDelay IS NULL OR NASDelay IS NULL OR SecurityDelay IS NULL"
    " THEN Flights ELSE 0 END) AS missing_cause_fields FROM flights"
    " WHERE FlightDate >= DATE '2026-07-01' AND FlightDate < DATE '2026-10-01' AND ArrDelay >= 15"
)


@pytest.mark.parametrize(
    ("facts", "counts"),
    [
        # Measured by the loader: a value on every row, 1 at the least and the greatest.
        ({"null_share": 0.0, "non_null": 13594671, "range": {"min": 1, "max": 1}}, True),
        # 3 NULLs round to a null share of 0.
        ({"null_share": 0.0, "non_null": 13594668, "range": {"min": 1, "max": 1}}, False),
        ({"null_share": 0.000001, "non_null": 13594660, "range": {"min": 1, "max": 1}}, False),
        ({"null_share": 0.0, "non_null": 13594671, "range": {"min": 0, "max": 1}}, False),
        # Measured before the loader recorded the count of values or the least and greatest
        # value of a number column.
        ({"null_share": 0.0, "range": {"min": 1, "max": 1}}, False),
        ({"null_share": 0.0, "non_null": 13594671}, False),
    ],
)
def test_a_sum_of_a_column_measured_as_1_on_every_row_counts_rows(
    tmp_path: Path, facts: dict[str, object], counts: bool
) -> None:
    lines = (ROOT / "ledger" / "flights.jsonl").read_text(encoding="utf-8").splitlines()
    rows = [json.loads(line) for line in lines]
    flights = next(row for row in rows if row["subject"] == "flights.Flights")
    flights["facts"] = {"rows": 13594671, "type": "INT", "approx_distinct": 1, **facts}
    ledger = tmp_path / "flights.jsonl"
    ledger.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
    profile = load_ledger(ledger).profile()

    comparison = compare(LATE_AIRCRAFT, SCHEMA, profile, GLOSSARY, None, (), (), "Why late?")

    figures = [a.column for a in comparison.assumptions if a.part == "figure"]
    if counts:
        assert [(r.column, r.measure) for r in comparison.rates] == [("share_pct", None)]
        assert next(a.sql for a in comparison.assumptions if a.part == "rate: on top") == (
            "LateAircraftDelay > 0 AND LateAircraftDelay > CarrierDelay"
            " AND LateAircraftDelay > WeatherDelay AND LateAircraftDelay > NASDelay"
            " AND LateAircraftDelay > SecurityDelay"
        )
        assert figures == []
    else:
        assert comparison.rates == ()
        assert figures == [
            "late_arrivals",
            "mainly_late_aircraft",
            "share_pct",
            "missing_cause_fields",
        ]


@pytest.mark.parametrize(
    ("sql", "rates", "figures"),
    [
        # `flights` here is a count of planes, not the Flights column that is 1 on every row.
        (
            "WITH d AS (SELECT FlightDate, Cancelled, COUNT(DISTINCT Tail_Number) AS flights"
            " FROM flights GROUP BY FlightDate, Cancelled)"
            " SELECT SUM(CASE WHEN Cancelled = 1 THEN flights ELSE 0 END) / SUM(flights) AS share"
            " FROM d",
            [],
            ["share"],
        ),
        # `ArrDel15` outside is each airport's late share, not the 0/1 column: their average is
        # no share of flights.
        (
            "SELECT AVG(ArrDel15) AS share FROM"
            " (SELECT Origin, AVG(ArrDel15) AS ArrDel15 FROM flights GROUP BY Origin) AS t",
            [("ArrDel15", None)],
            ["share"],
        ),
        # The same through a join: `a.ArrDel15` is the joined subquery's average.
        (
            "SELECT f.Origin, AVG(a.ArrDel15) AS share FROM flights AS f"
            " JOIN (SELECT Origin, AVG(ArrDel15) AS ArrDel15 FROM flights GROUP BY Origin) AS a"
            " ON a.Origin = f.Origin GROUP BY f.Origin",
            [("ArrDel15", None)],
            ["share"],
        ),
        # Columns of the table joined to a CTE are the table's own: the 0/1 column, the date
        # bound and the column that holds 1 on every row.
        (
            "WITH busiest AS (SELECT Origin, COUNT(*) AS departures FROM flights GROUP BY Origin)"
            " SELECT b.Origin, AVG(f.ArrDel15) AS late_share, MIN(f.FlightDate) AS first_date,"
            " SUM(f.Flights) AS n FROM busiest AS b JOIN flights AS f ON f.Origin = b.Origin"
            " GROUP BY b.Origin",
            [("late_share", None)],
            [],
        ),
        (
            "WITH busiest AS (SELECT Origin AS hub, COUNT(*) AS departures FROM flights"
            " GROUP BY Origin)"
            " SELECT hub, AVG(ArrDel15) AS late_share, MIN(FlightDate) AS first_date,"
            " SUM(Flights) AS n FROM busiest JOIN flights ON Origin = hub GROUP BY hub",
            [("late_share", None)],
            [],
        ),
        # A CTE that passes every column of the table on, joined to a lookup table.
        (
            "WITH recent AS (SELECT * FROM flights WHERE Year = 2026)"
            " SELECT c.description, AVG(ArrDel15) AS late_share, MIN(FlightDate) AS first_date,"
            " SUM(Flights) AS n FROM recent AS r"
            " JOIN cancellation_codes AS c ON r.CancellationCode = c.code GROUP BY c.description",
            [("late_share", None)],
            [],
        ),
    ],
)
def test_a_column_is_what_the_source_it_is_read_from_writes(
    sql: str, rates: list[tuple[str, str | None]], figures: list[str]
) -> None:
    profile = dataclasses.replace(PROFILE, always_one=frozenset({"flights.Flights"}))

    comparison = compare(sql, SCHEMA, profile, GLOSSARY, None, (), (), "Which share?")

    assert [(r.column, r.measure) for r in comparison.rates] == rates
    assert [a.column for a in comparison.assumptions if a.part == "figure"] == figures


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT COUNT_IF(Cancelled = 0 AND Diverted = 0 AND ArrDel15 = 0) / COUNT(Flights)"
        " AS on_time FROM flights",
        "SELECT COUNT(CASE WHEN Cancelled = 0 AND Diverted = 0 AND ArrDel15 = 0 THEN Flights END)"
        " / COUNT(*) AS on_time FROM flights",
    ],
)
def test_a_count_of_a_column_measured_as_1_on_every_row_counts_every_row(sql: str) -> None:
    profile = dataclasses.replace(PROFILE, always_one=frozenset({"flights.Flights"}))

    comparison = compare(sql, SCHEMA, profile, GLOSSARY, None, (), (), "What is the on-time rate?")

    assert [(r.column, r.measure) for r in comparison.rates] == [("on_time", "On-time rate")]
    assert tags(comparison) == [("rate: on top", "certified")]
    assert comparison.flag_count == 0
