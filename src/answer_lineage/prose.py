"""Checking the numbers in an agent's written answer against the final query's result.

Every number in the text is checked except years, calendar dates and clock times. A number
matches when a result value, rounded to the digits the text shows, equals it; before a `%` sign
or the word `percent`, the value times 100 matches too, so `70.3%` matches 0.7034 as well as
70.3. A number
followed by `thousand`, `million` or `billion` is scaled first, and its shown digits are scaled
with it, so `13.6 million` matches 13,594,671. Rounding applies only to a value with a
significant digit at or above the last digit shown; a smaller value matches only when equal, so
`1` does not match 0.78 nor `0` match 0.12. A number that matches no result value is
recorded with where else it appears: a figure an earlier query of the run computed (matched the
same way; the caller passes only computed columns, never codes or stored values; each such query
is recorded with the number, by its time, purpose and SQL), the question,
the asker's replies, the definition of a certified measure the agent names or the final query's
rates are compared with, or the final query. One found in an earlier result, the definition or
the query (the 15 of "less than 15 minutes", the 0 of `ArrDel15 = 0`) is noted, not flagged; any
other is flagged, so a reviewer can tell a quoted figure from an invented one. Everything else
about the text (its verdict, its wording) is not checked.
"""

import re
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict

Source = Literal[
    "earlier query", "question", "asker's replies", "measure definition", "final query"
]
NOTED: frozenset[Source] = frozenset({"earlier query", "measure definition", "final query"})
"""Where an unmatched number comes from when it is noted, not flagged."""

_MONTHS = (
    "january|february|march|april|may|june|july|august|september|october|november|december|"
    "jan|feb|mar|apr|jun|jul|aug|sep|sept|oct|nov|dec"
)
# Calendar dates and clock times, removed before numbers are read: 2026-06-01, 6/1/2026 or 6/1,
# a day next to a month's name (June 1, June 1st, 1 June), and 17:00, 5:00 pm or 5 pm.
_DATES_AND_TIMES = re.compile(
    rf"\b\d{{4}}-\d{{1,2}}-\d{{1,2}}\b"
    rf"|\b\d{{1,2}}/\d{{1,2}}(?:/\d{{2,4}})?\b"
    rf"|\b(?:{_MONTHS})\.?\s+\d{{1,2}}(?:st|nd|rd|th)?\b"
    rf"|\b\d{{1,2}}(?:st|nd|rd|th)?\s+(?:of\s+)?(?:{_MONTHS})\b"
    r"|(?<![\d.])\d{1,2}:\d{2}(?:\s*[ap]\.?m\b\.?)?"
    r"|(?<![\d.])\d{1,2}\s*[ap]\.?m\b\.?",
    re.IGNORECASE,
)
_NUMBER = re.compile(
    r"(?<![\w.])(?P<number>-?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?)"
    r"(?:\s*(?P<percent>%|percent\b|per cent\b))?"
    r"(?:\s+(?P<scale>thousand|million|billion)\b)?",
    re.IGNORECASE,
)
_SCALES = {"thousand": 3, "million": 6, "billion": 9}
_YEAR = re.compile(r"(?:19|20)\d\d")


class EarlierQuery(BaseModel):
    """An earlier query of the run, as its receipt line records it."""

    model_config = ConfigDict(frozen=True)

    at: str
    """When its line was written."""
    question: str | None
    """What the agent said it answers; None when it said nothing."""
    sql: str


class ProseNumber(BaseModel):
    """One number in the written answer and what the check found."""

    model_config = ConfigDict(frozen=True)

    written: str
    """The number as the text writes it, with its `%` or scale word."""
    matched: bool
    """Whether a result value, rounded to the digits shown, equals it."""
    also_in: tuple[Source, ...]
    """For an unmatched number, where else the same number appears."""
    earlier: tuple[EarlierQuery, ...] = ()
    """For an unmatched number, each earlier query whose computed figures hold it, in run order."""


def check_prose(
    text: str,
    rows: Sequence[Mapping[str, Any]],
    question: str,
    replies: Iterable[str],
    definition: str,
    query: str,
    earlier: Sequence[tuple[EarlierQuery, Sequence[Mapping[str, Any]]]],
) -> tuple[ProseNumber, ...]:
    """Each number in `text`, years, dates and clock times left out, checked against the numbers in
    `rows`, in the order the text writes them. `definition` is the definitions of the certified
    measures the agent names or the final query's rates are compared with, empty when there is
    none. `earlier` is the run's other queries, each with its rows as its JSON line holds them."""
    values = [value for row in rows for value in _numbers_in_row(row)]
    earlier_values = [
        (earlier_query, [value for row in its_rows for value in _numbers_in_row(row, as_text=True)])
        for earlier_query, its_rows in earlier
    ]
    elsewhere: dict[Source, set[Decimal]] = {
        "question": _plain_numbers(question),
        "asker's replies": {number for reply in replies for number in _plain_numbers(reply)},
        "measure definition": _plain_numbers(definition),
        "final query": _plain_numbers(query),
    }
    checked = []
    for written in written_numbers(text):
        matched = any(written.states(value) for value in values)
        also_in: tuple[Source, ...] = ()
        found_in: tuple[EarlierQuery, ...] = ()
        if not matched:
            also_in = tuple(name for name, seen in elsewhere.items() if written.number in seen)
            found_in = tuple(
                earlier_query
                for earlier_query, computed in earlier_values
                if any(written.states(value) for value in computed)
            )
            if found_in:
                also_in = ("earlier query", *also_in)
        checked.append(
            ProseNumber(written=written.written, matched=matched, also_in=also_in, earlier=found_in)
        )
    return tuple(checked)


@dataclass(frozen=True)
class WrittenNumber:
    """A number as a text writes it, scaled by its scale word."""

    written: str
    """The number with its `%` or scale word."""
    number: Decimal
    shown: int
    """How many digits it shows after the point; negative for a scale word's zeros."""
    percent: bool

    def states(self, value: Decimal) -> bool:
        """Whether `value`, rounded to the digits shown, is this number; before a `%` sign,
        `value` times 100 is too."""
        candidates = (value, value * 100) if self.percent else (value,)
        return any(_rounds_to(candidate, self.number, self.shown) for candidate in candidates)

    def shows_all_of(self, value: Decimal) -> bool:
        """Whether this number states `value` with every digit it has after the point: `15.5`
        and `15.50` do, `15` states 15.5 only as a rounding."""
        candidates = (value, value * 100) if self.percent else (value,)
        return any(
            _rounds_to(candidate, self.number, self.shown) and _places(candidate) <= self.shown
            for candidate in candidates
        )


def written_numbers(text: str) -> list[WrittenNumber]:
    """The numbers a text writes, in order, years, calendar dates and clock times left out."""
    found = []
    for match in _number_matches(_DATES_AND_TIMES.sub(" ", text)):
        number = _decimal(match["number"])
        percent = match["percent"] is not None
        scale = match["scale"]
        shown = _shown_places(match["number"])
        if scale is not None:
            places = _SCALES[scale.lower()]
            number, shown = number.scaleb(places), shown - places
        found.append(WrittenNumber(match[0].strip(), number, shown, percent))
    return found


def number_spans(text: str) -> list[tuple[int, int]]:
    """Where in `text` each number `written_numbers` finds is written, as (start, end) offsets in
    the same order. Dates and times are blanked to the same length, so the offsets are the
    text's own."""
    blanked = _DATES_AND_TIMES.sub(lambda date: " " * len(date[0]), text)
    return [match.span() for match in _number_matches(blanked)]


def _number_matches(text: str) -> Iterator[re.Match[str]]:
    """The number matches in a text whose dates and times are blanked, years left out."""
    for match in _NUMBER.finditer(text):
        if _is_year(match["number"]) and match["percent"] is None and match["scale"] is None:
            continue
        yield match


_DECIMAL_TEXT = re.compile(r"-?\d+(?:\.\d+)?")


def stating_columns(
    written: WrittenNumber, rows: Sequence[Mapping[str, Any]], every_digit: bool = False
) -> set[str]:
    """The columns of `rows`, read back from their JSON line, holding a value `written` states in
    some row: the columns a matched number comes from. With `every_digit`, only a value it states
    with every digit the value has after the point (`WrittenNumber.shows_all_of`)."""
    return {
        column
        for row in rows
        for column, value in row.items()
        if (number := _number(value, as_text=True)) is not None
        and (written.shows_all_of(number) if every_digit else written.states(number))
    }


def _numbers_in_row(row: Mapping[str, Any], as_text: bool = False) -> list[Decimal]:
    """The numeric values of a result row; a decimal comes back from the warehouse as Decimal.
    With `as_text`, a row read back from its JSON line, where a decimal is written as its digits,
    a value that is only digits counts too."""
    return [number for value in row.values() if (number := _number(value, as_text)) is not None]


def _number(value: object, as_text: bool) -> Decimal | None:
    """A result value as a number, None when it is not one (see `_numbers_in_row`)."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int | float | Decimal):
        return Decimal(str(value))
    if as_text and isinstance(value, str) and _DECIMAL_TEXT.fullmatch(value):
        return Decimal(value)
    return None


def _plain_numbers(text: str) -> set[Decimal]:
    """The numbers written in a text, as values, dates included: a quoted year counts too."""
    return {_decimal(match["number"]) for match in _NUMBER.finditer(text)}


def _decimal(written: str) -> Decimal:
    return Decimal(written.replace(",", ""))


def _is_year(written: str) -> bool:
    return _YEAR.fullmatch(written) is not None


def _shown_places(written: str) -> int:
    """How many digits the text shows after the point."""
    _, point, fraction = written.partition(".")
    return len(fraction) if point else 0


def _places(value: Decimal) -> int:
    """How many digits a value has after the point, trailing zeros left out."""
    return max(0, -int(value.normalize().as_tuple().exponent))


def _rounds_to(value: Decimal, number: Decimal, places: int) -> bool:
    """Whether `value` is within half a unit of the last shown digit of `number`, when `value`
    has a significant digit at or above that digit; a smaller value only when it equals
    `number`, so `1` does not state 0.78 nor `0` state 0.12."""
    if abs(value) < Decimal(1).scaleb(-places):
        return value == number
    return abs(value - number) <= Decimal(5).scaleb(-places - 1)
