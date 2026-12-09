"""The glossary: the business terms the data supports, and the certified measures.

A term says in plain words what something means and names the columns that hold it. A certified
measure adds a stored calculation, written once when it is certified and signed off by the data
steward; the receipt checks a final query against it.
"""

import re
from pathlib import Path
from typing import Literal

import sqlglot
from pydantic import BaseModel, ConfigDict, ValidationError
from sqlglot import exp
from sqlglot.errors import ParseError

from answer_lineage.calls import DIALECT, Schema


class Source(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    title: str
    url: str | None
    """None for a decision with no page behind it."""


class Term(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    group: str
    name: str
    definition: str
    columns: tuple[str, ...]
    """Each written `table.column`, spelled as the schema spells it."""
    sources: tuple[str, ...]
    """Keys into the glossary's sources."""


class Calculation(BaseModel):
    """A measure as a fraction of one table's rows over a period: the rows on top over the rows
    underneath, both counted within the period the question names."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    table: str
    top: str
    """The SQL condition a row meets to be counted on top."""
    bottom: str | None
    """The SQL condition a row meets to be counted underneath; None counts every row."""
    period: str
    """The date column the question's period is taken on."""
    period_parts: tuple[str, ...] = ()
    """Columns that hold a part of the period's date (its year, quarter, month): a filter on them
    picks the period as one on the date column would."""

    def columns(self) -> tuple[str, ...]:
        """Each column the calculation names, written `table.column`, the period and its parts
        last; raise `ParseError` when a condition is not SQL."""
        named: list[str] = []
        for condition in (self.top, self.bottom):
            if condition is None:
                continue
            try:
                parsed = sqlglot.parse_one(condition, read=DIALECT, into=exp.Condition)
            except ParseError as error:
                raise ParseError(f"{condition!r} is not a SQL condition") from error
            named.extend(column.name for column in parsed.find_all(exp.Column))
        named += [self.period, *self.period_parts]
        return tuple(f"{self.table}.{name}" for name in dict.fromkeys(named))


class Measure(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    name: str
    definition: str
    calculation: Calculation
    sources: tuple[str, ...]


class Glossary(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    sources: dict[str, Source]
    terms: tuple[Term, ...]
    measures: tuple[Measure, ...]


def load_glossary(path: Path, schema: Schema) -> Glossary:
    """Read the glossary and check it against the served tables.

    Refused with a ValueError when a term or calculation names a column the tables lack, or a
    calculation's condition is not SQL: a glossary that does not match the data is never served.
    """
    try:
        glossary = Glossary.model_validate_json(path.read_text(encoding="utf-8"))
    except ValidationError as error:
        raise ValueError(f"{path}: not a glossary: {error}") from error
    for term in glossary.terms:
        for column in term.columns:
            table, _, name = column.partition(".")
            if name not in schema.tables.get(table, {}):
                raise ValueError(f"{path}: term {term.name!r} names {column}, which is not served")
    for measure in glossary.measures:
        _check_calculation(path, measure.name, measure.calculation, schema)
    return glossary


def _check_calculation(path: Path, measure: str, calculation: Calculation, schema: Schema) -> None:
    columns = schema.tables.get(calculation.table)
    if columns is None:
        raise ValueError(
            f"{path}: {measure!r} counts table {calculation.table}, which is not served"
        )
    try:
        named = calculation.columns()
    except ParseError as error:
        raise ValueError(f"{path}: {measure!r}: {error}") from error
    for column in named:
        if column.partition(".")[2] not in columns:
            raise ValueError(f"{path}: {measure!r} names {column}, which is not served")


# Search

# A word: a run of capitals not followed by a lower-case letter (`CRS`), a word that may start
# with a capital (`Dep`, `time`), or a number. Column names split at their capitals this way.
_WORD = re.compile(r"[A-Z]+(?![a-z])|[A-Z]?[a-z]+|[0-9]+")
_SHORTEST = 3
_SHARED_START = 5
_COMMON = frozenset(
    {
        *("the", "and", "for", "are", "was", "were", "with", "from", "that", "this", "these"),
        *("what", "how", "has", "have", "its", "not", "any", "all", "per", "than", "into"),
        *("you", "your", "our", "their", "which", "who", "does", "did", "doing", "been"),
        *("about", "there", "can", "only"),
    }
)


class Entry(BaseModel):
    """One glossary entry as a search returns it."""

    model_config = ConfigDict(frozen=True)

    kind: Literal["term", "certified measure"]
    name: str
    group: str | None
    """A term's group; None for a measure."""
    definition: str
    columns: tuple[str, ...]
    """Each `table.column`: a term's columns, or the columns a measure's calculation names."""
    calculation: Calculation | None
    """A certified measure's stored calculation; None for a term."""


def search(glossary: Glossary, words: str) -> tuple[Entry, ...]:
    """Every entry that shares a word with `words`, matched in its name first.

    Words are split at spaces, punctuation and a column name's capitals, and compared without
    regard to case. Words under three letters and common words (`the`, `of`, `what`) are
    dropped. Two words match when one starts with the other or they share their first five
    letters, so `delay` finds `delays` and `cancelled` finds `cancellation`. Entries whose name
    matches come first, then those matched only in their definition or columns, each in glossary
    order.
    """
    wanted = _words(words)
    by_name: list[Entry] = []
    by_text: list[Entry] = []
    for entry in _entries(glossary):
        if _shares_a_word(wanted, _words(entry.name)):
            by_name.append(entry)
        elif _shares_a_word(wanted, _words(" ".join([entry.definition, *entry.columns]))):
            by_text.append(entry)
    return (*by_name, *by_text)


def _entries(glossary: Glossary) -> list[Entry]:
    terms = [
        Entry(
            kind="term",
            name=term.name,
            group=term.group,
            definition=term.definition,
            columns=term.columns,
            calculation=None,
        )
        for term in glossary.terms
    ]
    measures = [
        Entry(
            kind="certified measure",
            name=measure.name,
            group=None,
            definition=measure.definition,
            columns=measure.calculation.columns(),
            calculation=measure.calculation,
        )
        for measure in glossary.measures
    ]
    return [*terms, *measures]


def _words(text: str) -> set[str]:
    words = {word.lower() for word in _WORD.findall(text)}
    return {word for word in words if len(word) >= _SHORTEST and word not in _COMMON}


def _shares_a_word(wanted: set[str], words: set[str]) -> bool:
    return any(_same_word(one, other) for one in wanted for other in words)


def _same_word(one: str, other: str) -> bool:
    if one.startswith(other) or other.startswith(one):
        return True
    return len(one) >= _SHARED_START and one[:_SHARED_START] == other[:_SHARED_START]
