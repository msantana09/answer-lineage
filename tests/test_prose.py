from decimal import Decimal

import pytest

from answer_lineage.prose import check_prose, number_spans, written_numbers

QUESTION = "Someone said only about 70 percent of flights were on time this summer. Is that right?"
QUERY = (
    "SELECT AVG(CASE WHEN ArrDel15 = 0 AND Cancelled = 0 AND Diverted = 0 THEN 1 ELSE 0 END) "
    "AS on_time FROM flights WHERE FlightDate BETWEEN '2026-06-01' AND '2026-08-31'"
)
DEFINITION = (
    "The share that reached the gate less than 15 minutes after the scheduled arrival time."
)


def checked(text: str, rows: list[dict[str, object]]) -> list[tuple[str, bool, tuple[str, ...]]]:
    numbers = check_prose(text, rows, QUESTION, ["June to August"], DEFINITION, QUERY, [])
    return [(number.written, number.matched, number.also_in) for number in numbers]


def test_a_quoted_figure_the_result_contradicts_is_flagged_and_says_where_it_came_from() -> None:
    assert checked("Yes, about 70% were on time.", [{"on_time": Decimal("0.7812")}]) == [
        ("70%", False, ("question",))
    ]


@pytest.mark.parametrize(
    ("text", "value"),
    [
        ("No: 78.1% were on time.", Decimal("0.7812")),
        ("No: 78 percent were on time.", Decimal("0.7812")),
        ("No: 78.1% were on time.", 78.12),
        ("About 13.6 million flights flew.", 13_594_671),
        ("13,594,671 flights flew.", 13_594_671),
    ],
)
def test_a_number_matches_a_result_value_rounded_to_the_digits_shown(
    text: str, value: object
) -> None:
    assert [matched for _, matched, _ in checked(text, [{"value": value}])] == [True]


def test_a_number_off_by_more_than_its_last_digit_is_flagged() -> None:
    assert checked("No: 78.3% were on time.", [{"on_time": Decimal("0.7812")}]) == [
        ("78.3%", False, ())
    ]


@pytest.mark.parametrize(
    ("text", "value", "matched"),
    [
        ("Only 1 was on time.", Decimal("0.78"), False),
        ("0 delays.", Decimal("0.12"), False),
        ("5 causes.", Decimal("5.3"), True),
        ("0.1 of them.", Decimal("0.12"), True),
        ("0 delays.", Decimal("0"), True),
    ],
)
def test_a_whole_number_does_not_match_a_value_below_its_last_digit(
    text: str, value: Decimal, matched: bool
) -> None:
    assert [found for _, found, _ in checked(text, [{"value": value}])] == [matched]


def test_years_calendar_dates_and_clock_times_are_not_checked() -> None:
    # Run 20261214T193240Z-ui.440afe2101e0: "between 5:00 pm and midnight" listed 5 and 00.
    text = (
        "From June 1 to 8/31/2026, in summer 2026 (2026-06-01 on), 78% of flights between "
        "5:00 pm and midnight (17:00 to 23:59), or after 9 pm, were on time."
    )
    assert checked(text, [{"on_time": Decimal("0.78")}]) == [("78%", True, ())]


def test_number_spans_point_at_each_written_number_after_a_date() -> None:
    text = "From June 1, 2026 to 8/31, 71.4% of 2,042,600 flights, some 13.6 million seats."
    spans = [text[start:end] for start, end in number_spans(text)]
    assert spans == [number.written for number in written_numbers(text)]
    assert spans == ["71.4%", "2,042,600", "13.6 million"]
