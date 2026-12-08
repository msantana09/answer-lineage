"""The glossary: the business terms the data supports, and the certified measures.

A term says in plain words what something means and names the columns that hold it. A certified
measure adds a stored calculation, written once when it is certified and signed off by the data
steward; the receipt checks a final query against it.
"""

from pathlib import Path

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
    named = [calculation.period]
    for condition in (calculation.top, calculation.bottom):
        if condition is None:
            continue
        try:
            parsed = sqlglot.parse_one(condition, read=DIALECT, into=exp.Condition)
        except ParseError as error:
            raise ValueError(
                f"{path}: {measure!r}: {condition!r} is not a SQL condition"
            ) from error
        named.extend(column.name for column in parsed.find_all(exp.Column))
    for name in named:
        if name not in columns:
            raise ValueError(
                f"{path}: {measure!r} names {calculation.table}.{name}, which is not served"
            )
