"""Comparing a final query's assumptions with the certified measure it names and the asker's
replies it cites.

Each assumption gets one tag:

- `certified`: it is the certified measure's stored calculation, term for term.
- `you said`: the agent cites the asker's reply for the columns it rests on, and every value it
  compares with (a date, a number, a code) is found in that reply; a strict bound counts as the
  last value it lets in, so `FlightDate < '2026-09-01'` is August 31. A 0/1 column's 0, in an
  equality ANDed into the condition, is in a reply that leaves the column out by name ("leave
  cancelled flights out" for `Cancelled = 0`), and its 1 in one that names it and never leaves
  it out (see `_flag_said`). When several cited replies rest on one condition, each of its terms
  is confirmed against the reply cited for its columns. A date condition the agent cites no
  reply for is the asker's too when the question they asked names every value it lets in: its
  year, its month as a word, its quarter in quarter wording, its day beside its month,
  or the first or last day of a named month, or of a named year when no month is named. Only a
  condition that keeps values in (=, IN, BETWEEN, <, <=, >, >=) is credited so. Other values
  found in the question stay the agent's choice: "at LGA" does not say whether the flights
  leave or reach LGA.
- `you said, not confirmed`: cited, but some value is not found in the reply; flagged.
- `agent's choice`: nothing certified or cited backs it.

Every rate in the query's select lists is read, outermost select first, in the forms a rate is
written in: an average of a 0/1 indicator (`AVG(CASE WHEN c THEN 1 ELSE 0 END)`, `AVG(IF(c, 1,
0))`, `AVG(CAST(c AS INT))`), or a count of rows meeting a condition over a count of rows
(`SUM(CASE ...) / COUNT(*)`, `COUNT_IF(c) / COUNT(*)`, `COUNT(CASE WHEN c THEN 1 END) /
COUNT(*)`), each possibly scaled by a number, cast or rounded. A 0/1 column (one a certified
calculation compares with 0 or 1) stands for its own indicator, so `SUM(ArrDel15) / COUNT(*)`
counts `ArrDel15 = 1` over every row; `AVG(ArrDel15)` counts it over the rows where ArrDel15 is
not null, as a count of a column counts the rows where it is not null. A filter the rate reads
that a measure's top counts narrows the rows on top and underneath alike, so
`SUM(ArrDel15) / COUNT(*) ... WHERE Cancelled = 0 AND Diverted = 0` is read as the late share
below, and the filter is compared as part of the rate. A rate written twice in one select, the
same terms on top and underneath, is read once. Each rate's condition counted is compared with
its measure's certified top, term by term; what the rate is taken over (the filters
of its select and of the subqueries and CTEs that select reads, and a counted denominator) with
the certified bottom. A difference is flagged, except one the asker's reply backs, which the
receipt marks as following the asker. A query that names a measure but holds no rate code can
read is flagged for the reviewer to check by hand.

Each rate's measure is the one whose condition counted on top it is, term for term, as written or
turned around: a late share (`Cancelled = 0 AND Diverted = 0 AND ArrDel15 = 1` over `Cancelled = 0
AND Diverted = 0`) is the On-time rate reversed, the rows underneath it does not count on top.
Turning a term around takes a column the certified calculation compares with 0 or 1 as holding
only those two values. The measure the agent names is tried first, then every certified measure.
When the agent names a measure and no rate counts it either way, the first rate that counts no
certified measure, or the first rate when each counts one, is compared with the named one and its
differences flagged; any other rate that counts no certified measure is compared with none. A
named measure with no rate read still sets which filters are the period.
"""

import calendar
import datetime
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Literal

from pydantic import BaseModel, ConfigDict
from sqlglot import exp

from answer_lineage.calls import DIALECT, Profile, Schema, check_statement, extract_calls
from answer_lineage.glossary import Glossary, Measure

Tag = Literal["certified", "you said", "you said, not confirmed", "agent's choice"]
Part = Literal[
    "rate: on top", "rate: underneath", "period", "filter", "grouping", "join", "counting"
]


class Citation(BaseModel):
    """The agent's claim that the conditions on `columns` rest on the asker's reply to a
    question."""

    model_config = ConfigDict(frozen=True)

    question_id: str
    columns: tuple[str, ...]


class Answered(BaseModel):
    """A question the asker answered in the run: the reply's text is the picked option's or their
    own words."""

    model_config = ConfigDict(frozen=True)

    question_id: str
    question: str
    reply: str


class Assumption(BaseModel):
    """One assumption of the final query, its tag, and what the reviewer should look at."""

    model_config = ConfigDict(frozen=True)

    part: Part
    sql: str
    columns: tuple[str, ...]
    tag: Tag
    question_id: str | None = None
    """The cited question, for `you said` and `you said, not confirmed`; None on `you said` when
    the asker's own question backs it."""
    flags: tuple[str, ...] = ()
    """Differences from the certified measure or the cited reply, for the reviewer to judge."""
    notes: tuple[str, ...] = ()
    """Differences from the certified measure that the asker's reply backs."""
    rate: int | None = None
    """For the parts "rate: on top" and "rate: underneath", the index of their rate in
    `Comparison.rates`; None for every other part."""


class RateCheck(BaseModel):
    """One rate of the final query's select lists and the certified measure it is compared
    with."""

    model_config = ConfigDict(frozen=True)

    column: str | None
    """The rate's alias in the select list; None when it has none."""
    sql: str
    measure: str | None
    """The certified measure the rate counts or, for one rate, the measure the agent named (see
    the module docstring); None when there is none."""
    reversed: bool = False
    """Whether the rate counts the rows the measure leaves out (a late share for the On-time
    rate)."""


class Comparison(BaseModel):
    model_config = ConfigDict(frozen=True)

    rates: tuple[RateCheck, ...] = ()
    """Every rate of the final query, in the order of its select lists. An answer line written
    before rates were read one by one holds `measure` and `reversed` instead, which this model
    ignores."""
    assumptions: tuple[Assumption, ...]
    flags: tuple[str, ...]
    """Flags about the query as a whole: a rate that code cannot read, a measure named but not
    computed, a citation that matches no condition."""

    @property
    def flag_count(self) -> int:
        return len(self.flags) + sum(len(assumption.flags) for assumption in self.assumptions)


def compare(
    sql: str,
    schema: Schema,
    profile: Profile,
    glossary: Glossary,
    measure_name: str | None,
    citations: Sequence[Citation],
    answered: Sequence[Answered],
    question: str,
) -> Comparison:
    """Read the final query's assumptions and tag and flag each; the query must pass the
    statement check. `question` is the question the asker asked.

    The date columns are those the ledger measures as dates and every certified measure's period
    columns."""
    tree = check_statement(sql, schema)
    replies = {asked.question_id: asked.reply for asked in answered}
    named = None
    if measure_name is not None:
        named = next(m for m in glossary.measures if m.name.lower() == measure_name.lower())
    date_columns = {_bare(column).lower() for column in profile.dates} | {
        name.lower()
        for m in glossary.measures
        for name in (m.calculation.period, *m.calculation.period_parts)
    }
    flag_columns = {
        column
        for m in glossary.measures
        for side in (m.calculation.top, m.calculation.bottom)
        if side is not None
        for column in _flag_columns(_terms(exp.condition(side, dialect=DIALECT)))
    }
    flag_words = {
        column: tuple(
            sorted(
                {column}
                | {
                    term.name.lower()
                    for term in glossary.terms
                    if any(_bare(c).lower() == column for c in term.columns)
                }
            )
        )
        for column in flag_columns
    }
    reader = _Reader(replies, citations, question, date_columns, flag_words)
    flags: list[str] = []
    assumptions: list[Assumption] = []

    rates = _find_rates(tree, flag_columns)
    picks = _picked(rates, named, glossary.measures)
    measures: list[Measure] = []
    for pick in picks:
        if pick.measure is not None and pick.measure not in measures:
            measures.append(pick.measure)
    chains = [_reading_chain(rate.select) for rate in rates]
    selects: list[exp.Select] = []
    for chain in chains or [_reading_chain(_outer_select(tree))]:
        selects += [select for select in chain if all(select is not s for s in selects)]

    if named is not None and not rates:
        flags.append(
            f"The agent names {named.name}, but code could not read a rate in the query's "
            "select list; check by hand that it computes the stored calculation."
        )
    for index, (rate, pick) in enumerate(zip(rates, picks, strict=True)):
        if pick.measure is None:
            parts = [reader.assumption("rate: on top", rate.top)]
            if rate.bottom is not None:
                parts.append(reader.assumption("rate: underneath", rate.bottom))
        else:
            parts = _measure_parts(pick, rate, reader)
        assumptions += [part.model_copy(update={"rate": index}) for part in parts]
    for measure in measures:
        tables = {
            table.name.lower()
            for chain, pick in zip(chains, picks, strict=True)
            if pick.measure == measure
            for select in chain
            for table in _tables(select)
        }
        if _bare(measure.calculation.table) not in tables:
            flags.append(
                f"{measure.name} is certified over {measure.calculation.table}; the query reads "
                f"{', '.join(sorted(tables)) or 'no table'}."
            )

    dates = {_bare(column).lower() for column in profile.dates}
    for select in selects:
        reading = [index for index, chain in enumerate(chains) if any(select is s for s in chain)]
        narrowed = [m for m in measures if any(picks[index].measure == m for index in reading)]
        periods = narrowed if rates or named is None else [named]
        period_columns = {
            name.lower()
            for measure in periods
            for name in (measure.calculation.period, *measure.calculation.period_parts)
        }
        for term in _where_terms(select):
            unfolded = [
                index for index in reading if all(term is not t for t in picks[index].folded)
            ]
            if reading and not unfolded:
                continue
            columns = _columns(term)
            if columns and {column.lower() for column in columns} <= period_columns:
                assumptions.append(reader.assumption("period", term))
                continue
            assumption = reader.assumption("filter", term)
            for measure in [
                m for m in measures if any(picks[index].measure == m for index in unfolded)
            ]:
                difference = (
                    f"Narrows the flights counted underneath: {measure.name} is certified over "
                    f"{_bottom_words(measure)}."
                )
                assumption = _with_difference(assumption, difference)
                if any(column.lower() in dates for column in columns):
                    assumption = assumption.model_copy(
                        update={
                            "flags": (
                                *assumption.flags,
                                f"Takes the period on {', '.join(columns)}; {measure.name} takes "
                                f"it on {measure.calculation.period}.",
                            )
                        }
                    )
            assumptions.append(assumption)

    for select in selects:
        group = select.args.get("group")
        if group is not None:
            for expression in group.expressions:
                assumptions.append(reader.assumption("grouping", expression))

    for call in extract_calls(tree, schema, profile).calls:
        if call.kind == "join":
            assumptions.append(
                Assumption(part="join", sql=call.sql, columns=call.columns, tag="agent's choice")
            )
        elif call.kind == "counting" and call.fanned_out:
            assumptions.append(
                Assumption(
                    part="counting",
                    sql=call.sql,
                    columns=call.columns,
                    tag="agent's choice",
                    flags=("A join can repeat the rows this counts.",),
                )
            )

    flags += reader.unused_citations()
    return Comparison(
        rates=tuple(
            RateCheck(
                column=rate.column,
                sql=rate.sql,
                measure=pick.measure.name if pick.measure else None,
                reversed=pick.reversed,
            )
            for rate, pick in zip(rates, picks, strict=True)
        ),
        assumptions=tuple(assumptions),
        flags=tuple(flags),
    )


# The rates


@dataclass(frozen=True)
class _Rate:
    select: exp.Select
    column: str | None
    """The rate's alias in the select list; None when it has none."""
    sql: str
    top: exp.Expr
    bottom: exp.Expr | None
    """The condition the denominator counts; None when it counts every row."""


def _find_rates(tree: exp.Query, flags: set[str]) -> list[_Rate]:
    """Every rate in a select list, outermost select first; a rate with the same terms on top and
    underneath as an earlier one of the same select is left out. One in another select is kept:
    that select's filters narrow it. `flags` are the 0/1 columns, whose sum counts the rows where
    they are 1."""
    rates: list[_Rate] = []
    for select in tree.find_all(exp.Select):
        seen: set[tuple[frozenset[str], frozenset[str] | None]] = set()
        for expression in select.expressions:
            rate = _rate(_unwrap(expression), flags)
            if rate is None:
                continue
            top, bottom = rate
            key = (
                frozenset(_key(term) for term in _terms(top)),
                None if bottom is None else frozenset(_key(term) for term in _terms(bottom)),
            )
            if key in seen:
                continue
            seen.add(key)
            rates.append(
                _Rate(
                    select=select,
                    column=expression.alias or None,
                    sql=_text(expression.unalias()),
                    top=top,
                    bottom=bottom,
                )
            )
    return rates


def _unwrap(expression: exp.Expr) -> exp.Expr:
    """Strip an alias, parentheses, a cast, a ROUND and a scaling by a number."""
    while True:
        if isinstance(expression, exp.Alias | exp.Paren | exp.Cast | exp.TryCast | exp.Round):
            expression = expression.this
        elif isinstance(expression, exp.Mul) and isinstance(expression.left, exp.Literal):
            expression = expression.right
        elif isinstance(expression, exp.Mul) and isinstance(expression.right, exp.Literal):
            expression = expression.left
        else:
            return expression


def _rate(expression: exp.Expr, flags: set[str]) -> tuple[exp.Expr, exp.Expr | None] | None:
    if isinstance(expression, exp.Avg):
        inner = _unwrap(expression.this)
        top = _indicator(inner, flags)
        if top is None:
            return None
        # AVG of a column leaves out the rows where it is null; of a CASE, it leaves none out.
        return top, (_not_null(inner) if isinstance(inner, exp.Column) else None)
    if isinstance(expression, exp.Div):
        top = _counted(_unwrap(expression.left), flags)
        if top is None:
            return None
        denominator = _unwrap(expression.right)
        if _counts_every_row(denominator):
            return top, None
        bottom = _counted(denominator, flags)
        return None if bottom is None else (top, bottom)
    return None


def _indicator(expression: exp.Expr, flags: set[str]) -> exp.Expr | None:
    """The condition of a 1-when-true, 0-otherwise expression; a 0/1 column is `column = 1`."""
    if isinstance(expression, exp.Column) and expression.name.lower() in flags:
        return exp.EQ(this=expression.copy(), expression=exp.Literal.number(1))
    if isinstance(expression, exp.Case) and len(expression.args.get("ifs") or []) == 1:
        branch = expression.args["ifs"][0]
        if _is_number(branch.args.get("true"), 1) and _is_number(expression.args.get("default"), 0):
            return branch.this
    if isinstance(expression, exp.If) and _is_number(expression.args.get("true"), 1):
        if _is_number(expression.args.get("false"), 0):
            return expression.this
    if isinstance(expression, exp.Predicate | exp.Connector | exp.Not):
        return expression
    return None


def _counted(expression: exp.Expr, flags: set[str]) -> exp.Expr | None:
    """The condition a count of matching rows counts; a count of a column counts the rows where
    it is not null."""
    if isinstance(expression, exp.Sum):
        return _indicator(_unwrap(expression.this), flags)
    if isinstance(expression, exp.CountIf):
        return expression.this
    if isinstance(expression, exp.Count):
        inner = _unwrap(expression.this)
        if isinstance(inner, exp.Case) and len(inner.args.get("ifs") or []) == 1:
            if inner.args.get("default") is None:
                return inner.args["ifs"][0].this
        if isinstance(inner, exp.Column):
            return _not_null(inner)
    return None


def _not_null(column: exp.Column) -> exp.Expr:
    return exp.Not(this=exp.Is(this=column.copy(), expression=exp.Null()))


def _counts_every_row(expression: exp.Expr) -> bool:
    if isinstance(expression, exp.Count):
        inner = expression.this
        return isinstance(inner, exp.Star) or _is_number(inner, 1)
    return isinstance(expression, exp.Sum) and _is_number(expression.this, 1)


def _is_number(expression: exp.Expr | None, value: int) -> bool:
    return (
        isinstance(expression, exp.Literal)
        and not expression.is_string
        and float(expression.this) == value
    )


@dataclass(frozen=True)
class _Pick:
    """The measure a rate is compared with, the rate's top terms to compare with the certified
    top, and whether they are the rate turned around. `folded` are the filters the rate reads
    that the certified top counts: they narrow the rows on top and underneath alike, so they are
    compared as part of the rate, not as filters."""

    measure: Measure | None
    top: list[exp.Expr]
    reversed: bool = False
    folded: tuple[exp.Expr, ...] = ()


def _picked(
    rates: Sequence[_Rate], named: Measure | None, measures: Sequence[Measure]
) -> list[_Pick]:
    """Each rate's measure: the named one as written or turned around; else any certified one,
    the same way; else, when no rate counts the named one, the named one for the first rate left
    and none for the others. When no rate counts the named one and none is left, the first rate
    is compared with the named one, so a measure the agent names is never left out."""
    picks = [None if named is None else _matched([named], rate) for rate in rates]
    named_counted = any(pick is not None for pick in picks)
    picks = [pick or _matched(measures, rate) for pick, rate in zip(picks, rates, strict=True)]
    if named is not None and not named_counted and rates:
        first = next((index for index, pick in enumerate(picks) if pick is None), 0)
        picks[first] = _Pick(named, _terms(rates[first].top))
    return [pick or _Pick(None, _terms(rate.top)) for pick, rate in zip(picks, rates, strict=True)]


def _matched(measures: Sequence[Measure], rate: _Rate) -> _Pick | None:
    """The first of `measures` whose top is the rate's, term for term; else the first whose top is
    the rate's turned around; None when there is none. The filters the rate reads that a
    measure's top counts are taken as part of the rate, on top and underneath."""
    where = [term for select in _reading_chain(rate.select) for term in _where_terms(select)]
    candidates: list[
        tuple[Measure, list[exp.Expr], list[exp.Expr], list[exp.Expr], tuple[exp.Expr, ...]]
    ] = []
    for measure in measures:
        certified = _terms(exp.condition(measure.calculation.top, dialect=DIALECT))
        keys = {_key(term) for term in certified}
        top = _terms(rate.top)
        shared: list[exp.Expr] = []
        for term in where:
            if _key(term) in keys and _key(term) not in {_key(t) for t in [*top, *shared]}:
                shared.append(term)
        bottom = [*(_terms(rate.bottom) if rate.bottom is not None else []), *shared]
        candidates.append((measure, certified, [*top, *shared], bottom, tuple(shared)))
    for measure, certified, top, _, folded in candidates:
        if _same_terms(top, certified):
            return _Pick(measure, top, folded=folded)
    for measure, certified, top, bottom, folded in candidates:
        turned = _turned_around(top, bottom, certified)
        if turned is not None and _same_terms(turned, certified):
            return _Pick(measure, turned, reversed=True, folded=folded)
    return None


def _same_terms(found: Sequence[exp.Expr], certified: Sequence[exp.Expr]) -> bool:
    return {_key(term) for term in found} == {_key(term) for term in certified}


def _turned_around(
    top: Sequence[exp.Expr], underneath: Sequence[exp.Expr], certified: Sequence[exp.Expr]
) -> list[exp.Expr] | None:
    """The top of the rate that counts the rows underneath that this one does not: the terms
    underneath, and the one top term outside them reversed. None when more than one top term
    lies outside, or that term cannot be reversed: a comparison of a column with 0 or 1 reverses
    only when the certified terms compare that column with 0 or 1."""
    below = {_key(term) for term in underneath}
    outside = [term for term in top if _key(term) not in below]
    if len(outside) != 1:
        return None
    reversed_term = _reversed(outside[0], _flag_columns(certified))
    return None if reversed_term is None else [*underneath, reversed_term]


def _flag_columns(terms: Sequence[exp.Expr]) -> set[str]:
    """The columns the terms compare with 0 or 1, taken as holding only those two values."""
    return {
        column.name.lower()
        for term in terms
        if isinstance(term, exp.EQ)
        and isinstance(column := term.this, exp.Column)
        and (_is_number(term.expression, 0) or _is_number(term.expression, 1))
    }


def _reversed(term: exp.Expr, flags: set[str]) -> exp.Expr | None:
    """A term's opposite: `NOT c` is `c`, `c <> v` is `c = v`, and `f = 1` is `f = 0` (and back)
    for a 0/1 column `f`; None for any other term."""
    if isinstance(term, exp.Paren):
        return _reversed(term.this, flags)
    if isinstance(term, exp.Not):
        return term.this.unnest()
    if isinstance(term, exp.NEQ):
        return exp.EQ(this=term.this.copy(), expression=term.expression.copy())
    if isinstance(term, exp.EQ):
        column, value = term.this, term.expression
        if isinstance(value, exp.Column) and isinstance(column, exp.Literal):
            column, value = value, column
        if isinstance(column, exp.Column) and column.name.lower() in flags:
            for one, other in ((0, 1), (1, 0)):
                if _is_number(value, one):
                    return exp.EQ(this=column.copy(), expression=exp.Literal.number(other))
    return None


def _measure_parts(pick: _Pick, rate: _Rate, reader: _Reader) -> list[Assumption]:
    """The two sides of the rate, with the filters folded into it, compared with the measure's;
    the top is compared as the pick's terms: the rate turned around when it counts what the
    measure leaves out."""
    measure = pick.measure
    if measure is None:
        raise ValueError("a rate compared with no measure has no measure parts")
    calculation = measure.calculation
    certified_top = _terms(exp.condition(calculation.top, dialect=DIALECT))
    top = reader.assumption(
        "rate: on top", exp.and_(rate.top, *pick.folded) if pick.folded else rate.top
    )
    top = _against_certified(top, pick.top, certified_top, measure, "on top")
    parts = [top]
    found = [*(_terms(rate.bottom) if rate.bottom is not None else []), *pick.folded]
    if found or calculation.bottom is not None:
        certified_bottom = (
            _terms(exp.condition(calculation.bottom, dialect=DIALECT)) if calculation.bottom else []
        )
        if pick.folded:
            written = exp.and_(*found)
        else:
            written = rate.bottom if rate.bottom is not None else exp.Star()
        bottom = reader.assumption("rate: underneath", written)
        parts.append(_against_certified(bottom, found, certified_bottom, measure, "underneath"))
    return parts


def _against_certified(
    assumption: Assumption,
    found: Sequence[exp.Expr],
    certified: Sequence[exp.Expr],
    measure: Measure,
    side: str,
) -> Assumption:
    """Tag a side of the rate certified when its terms are the certified ones, and otherwise
    record each missing and extra term."""
    found_keys = {_key(term): term for term in found}
    certified_keys = {_key(term): term for term in certified}
    differences = [
        f"Leaves out {_text(term)}, which {measure.name} counts {side}."
        for key, term in certified_keys.items()
        if key not in found_keys
    ] + [
        f"Adds {_text(term)}, which {measure.name} does not count {side}."
        for key, term in found_keys.items()
        if key not in certified_keys
    ]
    if not differences:
        return assumption.model_copy(update={"tag": "certified", "question_id": None, "flags": ()})
    for difference in differences:
        assumption = _with_difference(assumption, difference)
    return assumption


def _with_difference(assumption: Assumption, difference: str) -> Assumption:
    """A difference from the certified measure: a note when the asker's reply backs it, else a
    flag."""
    if assumption.tag == "you said":
        return assumption.model_copy(update={"notes": (*assumption.notes, difference)})
    return assumption.model_copy(update={"flags": (*assumption.flags, difference)})


def _bottom_words(measure: Measure) -> str:
    bottom = measure.calculation.bottom
    every = f"every row of {measure.calculation.table} in the period"
    return every if bottom is None else f"the rows where {bottom}"


# Reading conditions


def _outer_select(tree: exp.Query) -> exp.Select:
    select = tree if isinstance(tree, exp.Select) else tree.find(exp.Select)
    if select is None:
        raise ValueError("a checked query holds a SELECT")
    return select


def _reading_chain(select: exp.Select) -> list[exp.Select]:
    """The select and, through its FROM, each subquery or CTE whose rows it reads: their filters
    narrow the same rows."""
    chain = [select]
    ctes = {cte.alias_or_name.lower(): cte.this for cte in select.root().find_all(exp.CTE)}
    source = select.args.get("from_") or select.args.get("from")
    while source is not None:
        inner = source.this
        if isinstance(inner, exp.Subquery) and isinstance(inner.this, exp.Select):
            nested = inner.this
        elif isinstance(inner, exp.Table) and inner.name.lower() in ctes:
            nested = ctes[inner.name.lower()]
            if not isinstance(nested, exp.Select):
                break
        else:
            break
        chain.append(nested)
        source = nested.args.get("from_") or nested.args.get("from")
    return chain


def _tables(select: exp.Select) -> list[exp.Table]:
    source = select.args.get("from_") or select.args.get("from")
    tables = [source.this] if source is not None and isinstance(source.this, exp.Table) else []
    tables += [
        join.this for join in select.args.get("joins") or [] if isinstance(join.this, exp.Table)
    ]
    return tables


def _where_terms(select: exp.Select) -> list[exp.Expr]:
    where = select.args.get("where")
    return [] if where is None else _terms(where.this)


def _terms(condition: exp.Expr) -> list[exp.Expr]:
    """The top-level AND terms of a condition."""
    if isinstance(condition, exp.Paren):
        return _terms(condition.this)
    if isinstance(condition, exp.And):
        return _terms(condition.left) + _terms(condition.right)
    return [condition]


def _columns(expression: exp.Expr) -> tuple[str, ...]:
    return tuple(sorted({column.name for column in expression.find_all(exp.Column)}))


def _bare(name: str) -> str:
    """A column or table name without its qualifier."""
    return name.rsplit(".", 1)[-1]


def _key(term: exp.Expr) -> str:
    """A term's text with qualifiers dropped, names lowercased and a literal written first in an
    equality moved second, so `0 = flights.Cancelled` and `cancelled = 0` compare equal."""
    term = term.copy()
    for column in term.find_all(exp.Column):
        column.set("table", None)
    if isinstance(term, exp.EQ | exp.NEQ) and isinstance(term.left, exp.Literal):
        term = term.__class__(this=term.right, expression=term.left)
    return term.sql(dialect=DIALECT, normalize=True, identify=False).lower()


def _text(expression: exp.Expr) -> str:
    return expression.sql(dialect=DIALECT)


# Citations


_YEARS = re.compile(r"\b(?:19|20)\d\d\b")
_MONTH_NAMES = [name.lower() for name in calendar.month_name]
_MONTH_FUNCTIONS = ("month", "months")


class _Reader:
    """Tags assumptions from the agent's citations and confirms them against the replies, and
    credits an uncited date condition to the asker's question when the question holds its
    values."""

    def __init__(
        self,
        replies: Mapping[str, str],
        citations: Iterable[Citation],
        question: str,
        date_columns: set[str],
        flag_words: Mapping[str, tuple[str, ...]],
    ) -> None:
        self.replies = replies
        self.citations = list(citations)
        self.question = question
        self.date_columns = date_columns
        self.flag_words = flag_words
        """The words a reply names each 0/1 column by: its name and its glossary terms'."""
        self.used: set[int] = set()

    def assumption(self, part: Part, expression: exp.Expr) -> Assumption:
        """Tag a condition. When more than one citation rests on its columns, each of its ANDed
        terms is confirmed against the replies cited for that term's columns, or the first
        citation's when none is."""
        columns = _columns(expression)
        sql = _text(expression)
        cited = [
            (index, citation)
            for index, citation in enumerate(self.citations)
            if _cited(citation) & {column.lower() for column in columns}
        ]
        if cited:
            self.used.update(index for index, _ in cited)
            first = cited[0][1]
            failed = None
            failed_term = expression
            for term in _terms(expression) if len(cited) > 1 else [expression]:
                term_columns = {column.lower() for column in _columns(term)}
                covering = [c for _, c in cited if _cited(c) & term_columns] or [first]
                if not any(
                    (reply := self.replies.get(c.question_id)) is not None
                    and _confirmed(term, reply, self.flag_words)
                    for c in covering
                ):
                    failed, failed_term = covering[0], term
                    break
            if failed is None:
                return Assumption(
                    part=part,
                    sql=sql,
                    columns=columns,
                    tag="you said",
                    question_id=first.question_id,
                )
            reply = self.replies.get(failed.question_id)
            if reply is None:
                reason = f"no answered question {failed.question_id} in this run"
            elif next(failed_term.find_all(exp.Literal), None) is None:
                reason = f"it names no value to look for in the reply {reply!r}"
            else:
                reason = f"not every value it compares with is in the reply {reply!r}"
            return Assumption(
                part=part,
                sql=sql,
                columns=columns,
                tag="you said, not confirmed",
                question_id=failed.question_id,
                flags=(f"The agent cites the asker for this, but {reason}.",),
            )
        dated = bool(columns) and {_bare(c).lower() for c in columns} <= self.date_columns
        if dated and _in_question(expression, self.question):
            return Assumption(part=part, sql=sql, columns=columns, tag="you said")
        return Assumption(part=part, sql=sql, columns=columns, tag="agent's choice")

    def unused_citations(self) -> list[str]:
        """A flag for each citation no condition's columns rest on."""
        return [
            f"The agent cites question {citation.question_id} for "
            f"{', '.join(citation.columns)}, but no condition of the query rests on them."
            for index, citation in enumerate(self.citations)
            if index not in self.used
        ]


def _cited(citation: Citation) -> set[str]:
    """The bare, lowercased columns a citation names."""
    return {_bare(column).lower() for column in citation.columns}


def _confirmed(expression: exp.Expr, reply: str, flag_words: Mapping[str, tuple[str, ...]]) -> bool:
    """Whether every value the condition compares with is found in the reply. A 0/1 column's 0 or
    1 is found in words (see `_flag_said`)."""
    words = reply.lower()
    years = set(_YEARS.findall(reply))
    months = [
        node
        for node in expression.find_all(exp.Func, exp.Column)
        if isinstance(node, exp.Month)
        or (isinstance(node, exp.Column) and node.name.lower() == "month")
        or (isinstance(node, exp.Func) and node.sql_name().lower() in _MONTH_FUNCTIONS)
    ]
    month_values = {id(literal) for node in months for literal in _sibling_literals(node)}
    literals = list(expression.find_all(exp.Literal))
    if not literals:
        return False
    for literal in literals:
        value, step = literal.this, _strict_step(literal)
        flag = _flag_compared(literal, expression, flag_words)
        if flag is not None:
            if not _flag_said(flag, flag_words, value == "1", words):
                return False
        elif id(literal) in month_values and value.isdigit() and 1 <= int(value) <= 12:
            if int(value) + step not in _months_named(words):
                return False
        elif literal.is_string and (date := _iso_date(value)) is not None:
            if not _date_in(_shifted(date, step), words, years):
                return False
        elif literal.is_string:
            if value.lower() not in words:
                return False
        elif not _number_in(value, step, words):
            return False
    return True


def _flag_compared(
    literal: exp.Literal, condition: exp.Expr, flag_words: Mapping[str, tuple[str, ...]]
) -> str | None:
    """The 0/1 column a 0 or 1 is compared with for equality, lowercased, when that equality is
    one of the condition's ANDed terms (no NOT or OR above it); None otherwise."""
    parent = literal.parent
    if literal.is_string or literal.this not in ("0", "1") or not isinstance(parent, exp.EQ):
        return None
    node: exp.Expr | None = parent
    while node is not condition:
        node = node.parent if node is not None else None
        if not isinstance(node, exp.And | exp.Paren):
            return None
    other = parent.expression if parent.this is literal else parent.this
    if isinstance(other, exp.Column) and other.name.lower() in flag_words:
        return other.name.lower()
    return None


_LEAVE = r"(?:leave|leaving|keep|keeping|take|taking)"
_EXCLUDE = (
    r"(?:exclude|excluding|drop|dropping|omit|omitting|remove|removing|skip|skipping|without|no)"
)
_LEFT_OUT = r"(?:excluded|dropped|removed|omitted|left\s+out)"
_NEGATED = re.compile(r"(?:\bdon't|\bdo\s+not|\bnever|\bnot)\s+$")


def _flag_said(
    column: str, flag_words: Mapping[str, tuple[str, ...]], is_one: bool, words: str
) -> bool:
    """Whether a reply says what a 0/1 column's 0 or 1 says. The reply names a column by its name
    or a glossary term's. It leaves a list of named columns out in "leave X out", "leave out X",
    "exclude X" (or drop, omit, remove, skip, without, no) and "X excluded" (or dropped, removed,
    omitted, left out), unless "don't", "do not", "never" or "not" comes just before. A 0 is said
    when the reply leaves the column out; a 1 when it names the column and never leaves it out."""
    names = flag_words[column]
    if not any(re.search(rf"\b{re.escape(name)}\b", words) for name in names):
        return False
    every = sorted({name for named in flag_words.values() for name in named}, key=len, reverse=True)
    item = "|".join(re.escape(name) for name in every)
    listed = (
        rf"(?:(?:the|any|all)\s+)?(?:{item})(?:\s*(?:/|,|&|\band\b|\bor\b)\s*(?:{item}))*"
        r"(?:\s+flights?)?"
    )
    patterns = (
        rf"\b{_LEAVE}\s+{listed}\s+out\b",
        rf"\b{_LEAVE}\s+out\s+{listed}",
        rf"\b{_EXCLUDE}\s+{listed}",
        rf"\b{listed}\s+(?:(?:are|is)\s+)?{_LEFT_OUT}\b",
    )
    left_out = any(
        any(re.search(rf"\b{re.escape(name)}\b", match[0]) for name in names)
        and not _NEGATED.search(words[: match.start()])
        for pattern in patterns
        for match in re.finditer(pattern, words)
    )
    return not left_out if is_one else left_out


def _number_in(value: str, step: int, words: str) -> bool:
    """A number is in a reply written as the last value its bound lets in (`step`, see
    `_strict_step`), or, when it reads as a clock time the way the data writes local times
    (1700, 2400 for the end of the day), as that time. A strict bound's clock time is in a reply
    written as the bound itself ("before 5 pm" for `< 1700`) or as the last minute it lets in."""
    last = str(int(value) + step) if step and value.isdigit() else value
    if re.search(rf"(?<![\d.]){re.escape(last)}(?![\d])", words):
        return True
    if not value.isdigit() or len(value) not in (3, 4):
        return False
    hour, minute = divmod(int(value), 100)
    if minute > 59 or hour > 24 or (hour == 24 and minute):
        return False
    times = {(hour % 24, minute)}
    if step:
        times.add(divmod((hour * 60 + minute + step) % (24 * 60), 60))
    return any(_clock_said(hour, minute, words) for hour, minute in times)


def _clock_said(hour: int, minute: int, words: str) -> bool:
    """Whether a reply writes a clock time: `17:00`, `5 pm`, `5:00 pm`, and `noon` for 12:00 or
    `midnight` for the first or the last minute of the day."""
    twelve, half = hour % 12 or 12, "am" if hour < 12 else "pm"
    minutes = f":{minute:02d}" if minute else "(?::00)?"
    forms = [
        rf"(?<![\d:]){hour}:{minute:02d}(?![\d])",
        rf"(?<![\d:]){hour:02d}:{minute:02d}(?![\d])",
        rf"(?<![\d:]){twelve}{minutes}\s*{half}\b",
    ]
    if (hour, minute) in ((0, 0), (23, 59)):
        forms.append(r"\bmidnight\b")
    if (hour, minute) == (12, 0):
        forms.append(r"\b(?:noon|midday)\b")
    return any(re.search(form, words) for form in forms)


def _strict_step(literal: exp.Literal) -> int:
    """How far a strict bound sits from the last value it lets in: `x < 9` lets in 8 (-1),
    `x > 5` and `5 < x` let in 6 (+1); 0 for any other comparison."""
    parent = literal.parent
    if isinstance(parent, exp.LT):
        return -1 if parent.expression is literal else 1
    if isinstance(parent, exp.GT):
        return 1 if parent.expression is literal else -1
    return 0


def _shifted(date: tuple[int, int, int], days: int) -> tuple[int, int, int]:
    moved = datetime.date(*date) + datetime.timedelta(days=days)
    return moved.year, moved.month, moved.day


_MONTH = "|".join(name for name in _MONTH_NAMES if name)
_MONTH_RANGE = re.compile(rf"\b({_MONTH})\s*(?:to|through|until|-|–)\s*({_MONTH})\b")


def _months_named(words: str) -> set[int]:
    """The months a lower-cased reply names, each month of a range like `june to august`
    included."""
    named = {number for number, name in enumerate(_MONTH_NAMES) if name and name in words}
    for start, end in _MONTH_RANGE.findall(words):
        first, last = _MONTH_NAMES.index(start), _MONTH_NAMES.index(end)
        span = range(first, last + 1) if first <= last else [*range(first, 13), *range(1, last + 1)]
        named.update(span)
    return named


def _sibling_literals(month: exp.Expr) -> list[exp.Literal]:
    """The literals a month column or function is compared with: the other side of its
    comparison, or the list of an IN or the bounds of a BETWEEN it stands in."""
    parent = month.parent
    if isinstance(parent, exp.In | exp.Between | exp.Binary):
        return [node for node in parent.find_all(exp.Literal) if node.parent is not month]
    return []


def _iso_date(value: str) -> tuple[int, int, int] | None:
    match = re.fullmatch(r"(\d{4})-(\d{1,2})-(\d{1,2})", value)
    return None if match is None else (int(match[1]), int(match[2]), int(match[3]))


def _date_in(date: tuple[int, int, int], words: str, years: set[str]) -> bool:
    """A date is in a reply written as itself, or as its month's name with its day, or with no
    day when it is the month's first or last day; a reply that names years must name its year."""
    year, month, day = date
    if f"{year:04d}-{month:02d}-{day:02d}" in words:
        return True
    if years and str(year) not in years:
        return False
    if month not in _months_named(words):
        return False
    last = calendar.monthrange(year, month)[1]
    return day in (1, last) or re.search(rf"\b{day}\b", words) is not None


# The asker's question

_KEEPS_VALUES = (exp.EQ, exp.In, exp.Between, exp.GTE, exp.LTE, exp.GT, exp.LT)
_PERIOD_NAMES = {"year": ("year", "years"), "quarter": ("quarter",), "month": _MONTH_FUNCTIONS}
_ORDINALS = {1: ("first", "1st"), 2: ("second", "2nd"), 3: ("third", "3rd"), 4: ("fourth", "4th")}
_MAY_BEFORE = re.compile(r"\b(?:in|during|for|of|since|until|through|from|to|by)\s+$")
_MAY_AFTER = re.compile(r"\s*(?:\d{1,2}(?:st|nd|rd|th)?|\d{4})\b")
_Bound = Literal["equals", "lowest", "highest"]


def _in_question(expression: exp.Expr, question: str) -> bool:
    """Whether the asker's question names every value a date condition lets in. Stricter than
    `_confirmed`, which reads a short reply to a question about dates: a question is free text,
    so a year must be written in it, a month as a whole word ("may" only beside a number or
    after a word like "in"), a quarter in quarter wording, and a day beside its month. A bound
    that is a month's first or last day stands for that named month, and a year's for that year
    when the question names no month. A condition that leaves values out (<>, NOT) is never
    credited, and neither is a one-sided bound (`>=`, `<`, …) unless the same WHERE bounds its
    column from the other side with a value the question names too: on its own, `>= March 1`
    lets in every later month."""
    if not isinstance(expression, _KEEPS_VALUES) or expression.find(exp.Not, exp.NEQ) is not None:
        return False
    words = question.lower()
    compared: list[tuple[exp.Expr, exp.Expr, _Bound]] = []
    if isinstance(expression, exp.In):
        compared = [(expression.this, value, "equals") for value in expression.expressions]
    elif isinstance(expression, exp.Between):
        low, high = expression.args["low"], expression.args["high"]
        compared = [(expression.this, low, "lowest"), (expression.this, high, "highest")]
    elif (side := _one_side(expression)) is not None:
        compared = [side]
    strict = isinstance(expression, exp.GT | exp.LT)
    named = bool(compared) and all(
        _named(subject, value, bound, strict, words) for subject, value, bound in compared
    )
    if named and isinstance(expression, _ONE_SIDED):
        return _closed(expression, compared[0], words)
    return named


_ONE_SIDED = (exp.GTE, exp.LTE, exp.GT, exp.LT)


def _one_side(expression: exp.Expr) -> tuple[exp.Expr, exp.Expr, _Bound] | None:
    """The subject, value and bound of a comparison with a literal on either side."""
    if _literal(expression.expression) is not None:
        return expression.this, expression.expression, _bound(expression, flipped=False)
    if _literal(expression.this) is not None:
        return expression.expression, expression.this, _bound(expression, flipped=True)
    return None


def _closed(expression: exp.Expr, side: tuple[exp.Expr, exp.Expr, _Bound], words: str) -> bool:
    """Whether a condition ANDed with this one-sided bound in its WHERE bounds the same column
    from the other side, with a value the question names."""
    where = expression.find_ancestor(exp.Where)
    if where is None:
        return False
    subject = _text(side[0])
    for other in where.find_all(*_ONE_SIDED):
        if other is expression or not _conjoined(other, where):
            continue
        opposite = _one_side(other)
        if (
            opposite is not None
            and opposite[2] != side[2]
            and _text(opposite[0]) == subject
            and _named(*opposite, strict=isinstance(other, exp.GT | exp.LT), words=words)
        ):
            return True
    return False


def _conjoined(node: exp.Expr, where: exp.Where) -> bool:
    """Whether only ANDs and parentheses stand between a condition and its WHERE."""
    parent = node.parent
    while parent is not where:
        if not isinstance(parent, exp.And | exp.Paren):
            return False
        parent = parent.parent
    return True


def _bound(expression: exp.Expr, flipped: bool) -> _Bound:
    if isinstance(expression, exp.EQ):
        return "equals"
    lowest = isinstance(expression, exp.GT | exp.GTE) != flipped
    return "lowest" if lowest else "highest"


def _literal(node: exp.Expr) -> exp.Literal | None:
    """The literal a value is written as, bare or cast; None for anything else."""
    if isinstance(node, exp.Cast):
        node = node.this
    return node if isinstance(node, exp.Literal) else None


def _named(subject: exp.Expr, value: exp.Expr, bound: _Bound, strict: bool, words: str) -> bool:
    """Whether the question names the value `subject` is compared with."""
    literal = _literal(value)
    if literal is None:
        return False
    step = 0 if not strict else 1 if bound == "lowest" else -1
    text = literal.this
    if isinstance(subject, exp.Column):
        name = subject.name.lower()
    elif isinstance(subject, exp.Func):
        name = subject.sql_name().lower()
    else:
        name = ""
    kind = next((kind for kind, names in _PERIOD_NAMES.items() if name in names), None)
    if kind is not None:
        if not text.isdigit():
            return False
        number = int(text) + step
        if kind == "year":
            return len(str(number)) == 4 and _year_named(number, words)
        if kind == "quarter":
            return number in _quarters_named(words)
        return number in _question_months(words)
    date = _iso_date(text) if literal.is_string else None
    if date is None:
        return False
    return _date_named(_shifted(date, step), bound, words)


def _year_named(year: int, words: str) -> bool:
    return re.search(rf"(?<!\d){year}(?!\d)", words) is not None


def _date_named(date: tuple[int, int, int], bound: _Bound, words: str) -> bool:
    year, month, day = date
    if not _year_named(year, words):
        return False
    if f"{year:04d}-{month:02d}-{day:02d}" in words:
        return True
    months = _question_months(words)
    name = _MONTH_NAMES[month]
    beside = rf"\b{name}\s+{day}(?:st|nd|rd|th)?\b|\b{day}(?:st|nd|rd|th)?\s+(?:of\s+)?{name}\b"
    if month in months and re.search(beside, words):
        return True
    if bound == "equals":
        return False
    edge = 1 if bound == "lowest" else calendar.monthrange(year, month)[1]
    if day != edge:
        return False
    return month in months or (not months and month == (1 if bound == "lowest" else 12))


def _question_months(words: str) -> set[int]:
    """The months a lower-cased question names as whole words, each month of a range like
    `june to august` included; "may" counts only beside a number or after a word like "in"."""
    named: set[int] = set()
    for number, name in enumerate(_MONTH_NAMES):
        if not name:
            continue
        for match in re.finditer(rf"\b{name}\b", words):
            if name != "may" or (
                _MAY_BEFORE.search(words, 0, match.start()) or _MAY_AFTER.match(words, match.end())
            ):
                named.add(number)
                break
    for start, end in _MONTH_RANGE.findall(words):
        first, last = _MONTH_NAMES.index(start), _MONTH_NAMES.index(end)
        span = range(first, last + 1) if first <= last else [*range(first, 13), *range(1, last + 1)]
        named.update(span)
    return named


def _quarters_named(words: str) -> set[int]:
    """The quarters a lower-cased question names: `q2`, `quarter 2`, `second quarter`."""
    return {
        number
        for number, ordinals in _ORDINALS.items()
        if re.search(rf"\bq{number}\b|\bquarter\s+{number}\b", words)
        or any(re.search(rf"\b{ordinal}\s+quarter\b", words) for ordinal in ordinals)
    }
