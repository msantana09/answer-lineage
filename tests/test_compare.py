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


def test_a_cited_split_is_flagged_for_naming_no_value_to_look_for() -> None:
    operator = Answered(
        question_id="q2",
        question='By "airline", the brand or the company that flew the plane?',
        reply="The company that actually flew the plane",
    )
    sql = (
        f"SELECT Operating_Airline, {ON_TIME} FROM flights WHERE {IN_SUMMER} "
        "GROUP BY Operating_Airline"
    )
    citations = (
        Citation(question_id="q1", columns=("FlightDate",)),
        Citation(question_id="q2", columns=("Operating_Airline",)),
    )
    split = compared(sql, citations=citations, answered=(SUMMER, operator)).assumptions[-1]

    assert (split.part, split.tag) == ("grouping", "you said, not confirmed")
    assert split.flags == (
        "The agent cites the asker for this, but it names no value to look for in the reply "
        "'The company that actually flew the plane'.",
    )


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
        (ON_TIME, "On-time rate", False, None),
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


def test_a_rate_besides_the_named_measure_that_counts_no_certified_one_is_not_compared() -> None:
    diverted = "AVG(CASE WHEN Diverted = 1 THEN 1 ELSE 0 END)"
    sql = f"SELECT {ON_TIME} AS on_time, {diverted} AS diverted FROM flights WHERE {IN_SUMMER}"

    comparison = compared(sql)

    assert [(r.column, r.measure, r.reversed) for r in comparison.rates] == [
        ("on_time", "On-time rate", False),
        ("diverted", None, False),
    ]
    extra = next(a for a in comparison.assumptions if a.rate == 1)
    assert (extra.part, extra.tag, extra.flags) == ("rate: on top", "agent's choice", ())
    assert comparison.flag_count == 0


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
    sql = f"SELECT COUNT(*) FROM flights WHERE {IN_SUMMER}"

    assert compared(sql).flags == (
        "The agent names On-time rate, but code could not read a rate in the query's select "
        "list; check by hand that it computes the stored calculation.",
    )
