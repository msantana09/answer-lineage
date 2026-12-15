"""The ledger: what is known about each column, code value and key, and how it is known.

A ledger file holds one JSON row per thing known. Its subject is a column (`table.COLUMN`), a code
value of a column (`table.COLUMN = 'value'`, a quote in the value doubled) or the coverage of a
child table's key by a parent's (`child.COLUMN -> parent.COLUMN`). Column rows carry marks in
their facts: `coded` with the code values, `date` with the format the values are written in, and
`unique` on key columns. Rows are validated as they load; a malformed row stops the load.
"""

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from answer_lineage.calls import Profile, Schema


class DateMark(BaseModel):
    """The format a date column's values are written in, and the share of values it parses."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    format: str
    parse_share: float


class Bounds(BaseModel):
    """A column's least and greatest value: a date as written, or a number."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    min: int | float | str
    max: int | float | str


class Facts(BaseModel):
    """A row's measurements. The marks, the counts of rows and values and the bounds are typed;
    the other facts are kept as recorded."""

    model_config = ConfigDict(frozen=True, extra="allow")

    coded: Literal[True] | None = None
    """Present on a column that holds a short list of code values."""
    date: DateMark | None = None
    """Present on a column whose values are dates."""
    unique: bool | None = None
    """Present on a key column: whether each value identifies one row of its table."""
    rows: int | None = None
    """On a column, the rows of its table; on a code value, the rows holding it."""
    non_null: int | None = None
    """Present on a column when the measurement recorded it: the rows where it is not NULL."""
    range: Bounds | None = None
    """Present on a date column holding a value, and on a number column holding a value when
    the measurement took its bounds: its least and greatest value."""


class Row(BaseModel):
    """One thing known, as the ledger file records it."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    subject: str
    kind: str
    """How it is known: `measured` for a fact read from the data."""
    statement: str
    facts: Facts
    source: str
    """For a measured row, the SQL that measured it."""
    measured_at: datetime


@dataclass(frozen=True)
class Ledger:
    """The ledger's rows by subject; a subject may hold several rows."""

    rows: Mapping[str, tuple[Row, ...]]

    def about(self, subject: str) -> tuple[Row, ...]:
        """The rows on a subject, in file order; none when the ledger holds nothing on it."""
        return self.rows.get(subject, ())

    def profile(self) -> Profile:
        """The profile call extraction reads, from the marks on the column rows."""
        rows = [row for subject_rows in self.rows.values() for row in subject_rows]
        return Profile(
            dates=frozenset(row.subject for row in rows if row.facts.date is not None),
            coded=frozenset(row.subject for row in rows if row.facts.coded),
            unique=frozenset(row.subject for row in rows if row.facts.unique),
            always_one=frozenset(row.subject for row in rows if _always_one(row.facts)),
        )


def _always_one(facts: Facts) -> bool:
    """Whether a column is measured to hold a value on every row, with 1 as its least and its
    greatest value. The exact count of values is read, not the null share, which is rounded."""
    bounds = facts.range
    return (
        facts.rows is not None
        and facts.non_null == facts.rows
        and bounds is not None
        and bounds.min == 1 == bounds.max
    )


def load_ledger(path: Path) -> Ledger:
    """Read a ledger JSONL file; raise `ValueError` naming the line of a malformed row."""
    rows: dict[str, list[Row]] = {}
    for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        try:
            row = Row.model_validate_json(line)
        except ValidationError as error:
            raise ValueError(f"{path}:{number}: not a ledger row: {error}") from error
        rows.setdefault(row.subject, []).append(row)
    return Ledger({subject: tuple(subject_rows) for subject, subject_rows in rows.items()})


class _SchemaFile(BaseModel):
    model_config = ConfigDict(extra="forbid")

    catalog: str
    schema_: str = Field(alias="schema")
    types: dict[str, dict[str, str]]
    """Each served table's columns in order, each with the type the warehouse stores it as."""
    held_back: dict[str, list[str]]


def load_schema(path: Path) -> Schema:
    """Read a dataset's table list into the `Schema` the gate serves.

    The file's `held_back` tables are left out: the gate never serves or reads them.
    """
    try:
        file = _SchemaFile.model_validate_json(path.read_text(encoding="utf-8"))
    except ValidationError as error:
        raise ValueError(f"{path}: not a table list: {error}") from error
    return Schema(catalog=file.catalog, schema=file.schema_, tables=file.types)
