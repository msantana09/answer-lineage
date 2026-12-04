"""Reading an agent's SQL: the statement check, the executed SQL, and the calls a query makes.

`check_statement` parses the SQL and refuses anything that is not one read query over the served
tables. `executed_sql` regenerates a checked tree with every table fully qualified, so the
warehouse resolves exactly the names that were checked. `extract_calls` lists the judgment calls
the query makes (filters, code meanings, joins, date handling, counting), read from the parsed
tree only, and `returns_aggregates` whether the rows it returns are aggregates over groups.
"""

import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from itertools import pairwise
from typing import Literal, get_args

from sqlglot import exp
from sqlglot.dialects.dialect import Dialect
from sqlglot.errors import OptimizeError
from sqlglot.optimizer.annotate_types import annotate_types
from sqlglot.optimizer.normalize_identifiers import normalize_identifiers
from sqlglot.optimizer.qualify import qualify
from sqlglot.optimizer.resolver import Resolver
from sqlglot.optimizer.scope import Scope, find_all_in_scope, traverse_scope
from sqlglot.schema import ensure_schema
from sqlglot.tokenizer_core import Token, TokenType

DIALECT = "databricks"


@dataclass(frozen=True)
class Schema:
    """The tables the gate serves: one catalog and schema, and each table's columns in order,
    each with the type the warehouse stores it as (`INT`, `STRING`, `DATE` and so on)."""

    catalog: str
    schema: str
    tables: Mapping[str, Mapping[str, str]]

    def table_name(self, name: str) -> str | None:
        """The table's name as the schema spells it, matched without regard to case."""
        return next((table for table in self.tables if table.lower() == name.lower()), None)

    def column_name(self, table: str, name: str) -> str | None:
        """The column's name as the schema spells it, matched without regard to case."""
        columns = self.tables[table]
        return next((column for column in columns if column.lower() == name.lower()), None)


@dataclass(frozen=True)
class Profile:
    """What measured data says about columns, each named `table.COLUMN` as the schema spells it."""

    dates: frozenset[str]
    """Columns that hold dates (in MAUDE, `MM/DD/YYYY` strings)."""
    coded: frozenset[str]
    """Columns that hold a short list of code values."""
    unique: frozenset[str]
    """Columns whose value identifies one row of their table."""


CallKind = Literal["filter", "code meaning", "join", "date", "counting"]


@dataclass(frozen=True)
class Call:
    """One judgment call a query makes.

    `columns` are the source columns it rests on, as `table.COLUMN`, sorted. `sql` is the
    fragment regenerated from the tree in the Databricks dialect, with every column that is a
    source column passed through unchanged written as `table.COLUMN`, except where the query's
    own qualifier is needed to read it: a self-join's two sides, or a subquery's own sources.
    Such a column keeps the name the query reads it by when a CTE or subquery renamed it. The
    aliases and names that qualification made up are left out, so the fragment reads as written.
    The other fields belong to one kind each.
    """

    kind: CallKind
    columns: tuple[str, ...]
    sql: str
    join_type: str | None = None
    """For a join: `inner`, `left`, `right`, `full`, `left semi`, `left anti`."""
    value: str | None = None
    """For a code meaning: the code value compared with the coded column, when it is written as a
    string, or as a number compared with a number column. None when it is a number compared
    with a text column, which no value of a text column is as written, or an expression the
    warehouse computes, such as `upper('d')`, whose `sql` it is."""
    equated: tuple[tuple[str, str], ...] = ()
    """For a join: each pair of different source columns that an equality among the top-level
    AND terms of its conditions equates, as keys (see `_side_source`), each pair sorted, sorted."""
    fanned_out: bool | None = None
    """For counting: whether a join, LATERAL VIEW or UNPIVOT can repeat the rows it reads.

    A join repeats the rows of a side it keeps unless the other side is unique on the join key:
    an inner or LEFT join keeps the sources written before it, a RIGHT join the source it joins,
    a FULL join both.
    """
    tables: tuple[str, ...] = ()
    """For counting: the served tables whose rows the aggregate reads, sorted.

    They are followed into each CTE, subquery and set operation branch that returns the rows it
    reads, and not into one that groups or removes duplicates (see `_groups`; UNION, a PIVOT),
    whose rows are no longer a table's own. The target of a SEMI or ANTI join, and the second
    branch of an EXCEPT, only remove rows.
    """


@dataclass(frozen=True)
class ColumnRead:
    """A column reference in a checked tree that reads a served table's column as stored."""

    position: int
    """The reference's place among the tree's columns in `find_all(exp.Column)` order, which
    `executed_tree` keeps."""
    column: str
    """The column it reads, as `table.COLUMN`."""
    qualifier: str
    """The name the query reads the table by there."""


@dataclass(frozen=True)
class DateParse:
    """A to_date or to_timestamp call in a checked tree that parses a date column with a format
    written as a string: its whole first argument reads the column's values unchanged."""

    position: int
    """The call's place among the tree's to_date and to_timestamp calls, in
    `find_all(*DATE_PARSES)` order, which `executed_tree` keeps."""
    column: str
    """The date column it parses, as `table.COLUMN`, read through CTEs and subqueries too."""
    read_at: int | None
    """The place of the reference it parses, as `ColumnRead.position` counts it, when that
    reference is written as a column, or stands for one, as a lateral alias does."""


@dataclass(frozen=True)
class DateSwap:
    """Date calls whose date columns can be swapped for others together, and where.

    `reads` are the references to swap: those in the calls' fragments, and, in a SELECT that
    groups or removes duplicates, every reference to the same column of the same source outside
    an aggregate and outside WHERE and the joins, since SQL requires the select list, GROUP BY,
    HAVING, QUALIFY and ORDER BY to agree on it there. Calls tied that way are swapped together.
    `reads` is None when one of those references is not
    written in the query (a star or a USING join stands for it) or reads the column through a
    CTE, subquery or LATERAL VIEW; the column is then swapped in every use, and the calls that
    swap the same columns that way share one `DateSwap`.
    """

    calls: tuple[Call, ...]
    columns: tuple[str, ...]
    """The date columns the calls rest on, sorted."""
    reads: tuple[ColumnRead, ...] | None
    parses: tuple[DateParse, ...]
    """The parses of `columns` a swap changes the values of: those of the references in `reads`,
    wherever the parse is written, or, when `reads` is None, every parse of them in the query."""


@dataclass(frozen=True)
class Extraction:
    """The calls a query makes, and the fragments no call could be attributed to."""

    calls: tuple[Call, ...]
    not_extracted: tuple[str, ...]
    date_swaps: tuple[DateSwap, ...] = field(default=(), compare=False)
    """The date calls grouped by what swapping their columns must change together. Derived from
    the calls and the tree, so not compared."""


class Refused(Exception):
    """The statement is not one read query; `reason` says why, in words an agent can act on."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


# Parameter markers and variable references: each stands for a value the warehouse fills in at
# run time, so the query it runs would not be the query that was checked. `?`, `:name` and
# `{name}` parse as placeholders; `${name}`, `@name`, `@@name` and `$1` as parameters.
_PARAMETERS: tuple[type[exp.Expr], ...] = (exp.Placeholder, exp.Parameter, exp.SessionParameter)

# The node classes a read query over the served tables is made of, apart from functions (see
# `_ALLOWED_FUNCTIONS`), matched by exact class. Any other node refuses the query, so a construct
# nobody has looked at cannot pass by default.
_ALLOWED_NODES: frozenset[type[exp.Expr]] = frozenset(
    {
        # Queries and set operations
        exp.Select,
        exp.Union,
        exp.Intersect,
        exp.Except,
        exp.Subquery,
        exp.With,  # `_check_nodes` refuses WITH RECURSIVE
        exp.CTE,
        # Sources
        exp.From,
        exp.Join,
        exp.Lateral,  # LATERAL VIEW; `_check_sources` allows only explode and posexplode
        exp.Values,  # VALUES (...), (...): rows written into the query
        exp.TableSample,  # TABLESAMPLE (10 PERCENT), (100 ROWS), (BUCKET 1 OUT OF 10)
        exp.Pivot,  # PIVOT and UNPIVOT
        exp.PivotAlias,  # the 'D' AS death of PIVOT (... FOR EVENT_TYPE IN ('D' AS death))
        # Clauses
        exp.Where,
        exp.Group,
        exp.Rollup,  # ROLLUP (...), and GROUP BY ... WITH ROLLUP
        exp.Cube,
        exp.GroupingSets,
        exp.Having,
        exp.Qualify,
        exp.Order,
        exp.Ordered,
        exp.Distribute,  # DISTRIBUTE BY
        exp.Cluster,  # CLUSTER BY
        exp.Sort,  # SORT BY
        exp.Limit,
        exp.Offset,
        exp.Distinct,
        exp.Window,  # OVER (...), and WINDOW w AS (...)
        exp.WindowSpec,  # ROWS or RANGE BETWEEN ...
        # Clauses around an aggregate
        exp.Filter,
        exp.WithinGroup,
        exp.IgnoreNulls,
        exp.RespectNulls,
        # Names
        exp.Table,
        exp.TableAlias,
        exp.Column,
        exp.Identifier,
        exp.Star,
        exp.Alias,
        exp.Var,  # a bare keyword: the DAY of date_add(DAY, 30, ...) or of INTERVAL 30 DAY
        # Values
        exp.Literal,
        exp.Null,
        exp.Boolean,
        exp.Interval,
        # Operators and predicates
        exp.Paren,
        exp.Tuple,  # (a, b) IN (('x', 'y')), and a grouping set or VALUES row
        exp.Not,
        exp.Neg,
        exp.Add,
        exp.Sub,
        exp.Mul,
        exp.Div,
        exp.IntDiv,  # div(a, b), a DIV b
        exp.Mod,
        exp.DPipe,  # ||
        exp.EQ,
        exp.NEQ,
        exp.GT,
        exp.GTE,
        exp.LT,
        exp.LTE,
        exp.NullSafeEQ,  # <=>
        exp.NullSafeNEQ,
        exp.Is,
        exp.Between,
        exp.Like,
        exp.ILike,
        exp.Escape,  # LIKE ... ESCAPE '!'
        exp.In,
        exp.Any,  # = ANY (subquery), = SOME (subquery)
        exp.All,  # <> ALL (subquery)
        # Data types, in casts
        exp.DataType,
        exp.DataTypeParam,
        # Lambdas, subscripts and colon paths
        exp.Lambda,
        exp.Bracket,  # array[i], element_at
        exp.JSONPath,  # the path of column:field.subfield
        exp.JSONPathRoot,
        exp.JSONPathKey,
        exp.JSONPathSubscript,  # column:items[0]
        exp.JSONPathWildcard,  # column:items[*]
    }
)

# Plain names for refused constructs whose sqlglot class name would not tell an agent what to
# change; any other refused construct is named by its class name in words.
_CONSTRUCT_NAMES: Mapping[type[exp.Expr], str] = {
    exp.QueryTransform: "TRANSFORM ... USING (it runs a script on the warehouse)",
}

_VARIABLE_SUBSTITUTION = (
    "${...} is variable substitution, which the warehouse can apply before parsing; "
    "remove it, from strings and quoted names too"
)

_TIME_TRAVEL = (
    "time travel (VERSION AS OF, TIMESTAMP AS OF, table@v...) reads a table version other than "
    "the served one; read the table without it"
)

# The aggregates a query may call, matched by exact node class. Where the class name differs
# from the SQL name, the comment gives the SQL names that parse to it.
_AGGREGATES: frozenset[type[exp.Func]] = frozenset(
    {
        exp.Count,
        exp.CountIf,
        exp.Sum,
        exp.Avg,
        exp.Min,
        exp.Max,
        exp.ApproxDistinct,  # approx_count_distinct
        exp.Quantile,  # percentile
        exp.ApproxQuantile,  # percentile_approx, approx_percentile
        exp.PercentileCont,
        exp.PercentileDisc,
        exp.Median,
        exp.ArrayUniqueAgg,  # collect_set
        exp.ArrayAgg,  # collect_list
        exp.First,
        exp.Last,
        exp.AnyValue,
    }
)

# Clauses that wrap an aggregate and change what it computes, each holding it as `this`.
_AGGREGATE_WRAPPERS: tuple[type[exp.Expr], ...] = (
    exp.Filter,  # FILTER (WHERE ...)
    exp.WithinGroup,  # WITHIN GROUP (ORDER BY ...)
    exp.IgnoreNulls,  # IGNORE NULLS, and first(x, true)
    exp.RespectNulls,
    exp.Window,  # OVER (...)
)

# The functions a query may call, matched by exact node class so that nothing is allowed by
# inheritance. sqlglot models AND, OR, CASE and EXISTS as function nodes too. Where the class
# name differs from the SQL name, the comment gives the SQL names that parse to it.
_ALLOWED_FUNCTIONS: frozenset[type[exp.Func]] = frozenset(
    {
        # Connectives and conditionals
        exp.And,
        exp.Or,
        exp.Case,
        exp.If,  # if, iff, and each WHEN of a CASE
        exp.Coalesce,  # coalesce, nvl
        exp.Nullif,
        exp.Exists,  # EXISTS (subquery), exists(array, lambda)
        *_AGGREGATES,
        # Window functions
        exp.RowNumber,
        exp.Rank,
        exp.DenseRank,
        exp.Lag,
        exp.Lead,
        exp.Ntile,
        # Which rows ROLLUP, CUBE or GROUPING SETS added
        exp.Grouping,
        exp.GroupingId,
        # Casts
        exp.Cast,  # CAST, ::
        exp.TryCast,
        # Strings
        exp.Substring,  # substr, substring
        exp.Upper,
        exp.Lower,
        exp.Trim,  # trim, ltrim, rtrim
        exp.Length,
        exp.Concat,
        exp.ConcatWs,
        exp.RegexpSplit,  # split
        exp.SplitPart,
        exp.RegexpExtract,
        exp.RegexpReplace,
        exp.Replace,
        exp.Pad,  # lpad, rpad
        exp.Left,
        exp.Right,
        exp.StrPosition,  # instr, locate
        exp.StartsWith,
        exp.EndsWith,
        exp.Contains,
        exp.JSONExtract,  # the colon path, column:field.subfield
        # Dates
        exp.TsOrDsToDate,  # to_date, and the argument of year, month, day, dayofweek, weekofyear
        exp.StrToTime,  # to_timestamp
        exp.TimeToStr,  # date_format
        exp.TimeStrToTime,  # the argument of date_format
        exp.Year,
        exp.Month,
        exp.Day,
        exp.Quarter,
        exp.DayOfWeek,
        exp.WeekOfYear,
        exp.TimestampTrunc,  # date_trunc
        exp.DateDiff,  # datediff
        exp.TsOrDsAdd,  # date_add(date, n), date_sub
        exp.TimestampAdd,  # date_add(unit, n, date), dateadd, timestampadd
        exp.AddMonths,
        exp.MonthsBetween,
        exp.LastDay,
        # Math
        exp.Round,
        exp.Floor,
        exp.Ceil,
        exp.Abs,
        # Arrays and higher-order functions (element_at and array[i] parse as subscripts)
        exp.ArraySize,  # size
        exp.ArrayContains,
        exp.Explode,
        exp.Posexplode,
        exp.ArrayFilter,  # filter
        exp.Transform,
        exp.Array,
    }
)

# Functions sqlglot has no class for, by lower-cased name.
_ALLOWED_ANONYMOUS_FUNCTIONS = frozenset({"btrim", "make_date"})

# The `meta` key that marks a join written with USING or NATURAL, before qualify rewrites it.
_WRITTEN_WITH_USING = "written_with_using"

# The `meta` key that holds the name an output alias was written with, before qualify adds aliases
# of its own and renames some; an alias without it is one qualify made.
_WRITTEN_NAME = "written_name"

# The `meta` key that holds a source's alias as written, its column list included, before qualify
# names unnamed sources and moves a column list onto the outputs it names; an alias without it is
# one qualify made.
_WRITTEN_TABLE_ALIAS = "written_table_alias"

# The `meta` key that holds the stars of a select list written with one, which qualify expands
# into the names it gives the source's columns: each star as written, in its place, and None in
# the place of each other projection. Those are marked with `_WRITTEN_PROJECTION`, so that they
# can be told apart from the projections a star expands into.
_WRITTEN_SELECTS = "written_selects"
_WRITTEN_PROJECTION = "written_projection"

# The `meta` key that holds the name a column was written with, before qualify lower-cases it; a
# column without it is one qualify made.
_WRITTEN_COLUMN = "written_column"

# The `meta` key that holds a column's place among the columns of the tree as parsed (in
# `find_all` order); a copy qualify makes of a projection, for GROUP BY 1, keeps the projection's.
# An ORDER BY term holds the places of its columns, as qualify can put an output's name in its
# place (see `_Extractor._ordered_reads`).
_WRITTEN_AT = "written_at"
_WRITTEN_PARSE_AT = "written_parse_at"
_WRITTEN_ORDER_AT = "written_order_at"

# The nodes a SELECT reads rows from, and the `meta` key that holds the position of each among
# the nodes of its kinds in the tree as parsed (in `find_all` order), so that a refusal can name
# a source as the query wrote it.
_SOURCE_NODES: tuple[type[exp.Expr], ...] = (exp.Table, exp.Subquery, exp.Values, exp.Lateral)
_WRITTEN_SOURCE = "written_source"

# The functions a join key, or a column compared with a code value, can be written under: each
# maps the column's distinct values to values that are still mostly distinct, so an equality
# between two of them still pairs rows by key, and a value compared with one is compared with
# the column's own values. btrim, which trims as trim does, has no class (see `_key_operand`).
_KEY_FUNCTIONS: frozenset[type[exp.Expr]] = frozenset(
    {exp.Cast, exp.TryCast, exp.Trim, exp.Upper, exp.Lower}
)

# The nodes that compare an expression with a value for being equal or not (see `_compared`):
# `=`, `<>`, `<=>`, IS DISTINCT FROM, IN and NOT IN, nullif, a CASE that compares one expression
# WHEN by WHEN, array_contains, and LIKE and ILIKE with a pattern that has no wildcard.
_EQUALITIES: tuple[type[exp.Expr], ...] = (
    exp.EQ,
    exp.NEQ,
    exp.NullSafeEQ,
    exp.NullSafeNEQ,
    exp.In,
    exp.Nullif,
    exp.Case,
    exp.ArrayContains,
    exp.Like,
    exp.ILike,
)

_COMPARISONS: tuple[type[exp.Expr], ...] = (
    exp.EQ,
    exp.NEQ,
    exp.GT,
    exp.GTE,
    exp.LT,
    exp.LTE,
    exp.NullSafeEQ,
    exp.NullSafeNEQ,
    exp.Between,
    exp.Like,
    exp.ILike,
    exp.In,
)


def check_statement(sql: str, schema: Schema) -> exp.Query:
    """Parse `sql`; return its tree if it is one read query over `schema`, else raise `Refused`."""
    dialect = Dialect.get_or_raise(DIALECT)
    try:
        tokens = dialect.tokenize(sql)
        statements = [s for s in dialect.parser().parse(tokens, sql) if s is not None]
    except Exception as error:
        # Besides ParseError and TokenError, sqlglot raises IndexError on some malformed calls,
        # e.g. map(1), and RecursionError on deep nesting.
        raise Refused(f"the SQL does not parse: {error}") from error
    if len(statements) != 1:
        raise Refused(f"send exactly one statement; this has {len(statements)}")
    tree = statements[0]
    if not isinstance(tree, exp.Select | exp.SetOperation):
        raise Refused(f"only a SELECT is allowed, not {tree.key.upper()}")
    try:
        _check_query(tree, sql, tokens, schema)
        # The tree must also regenerate as the executed SQL, which recurses deeper than parsing.
        executed = executed_sql(tree, schema)
    except RecursionError as error:
        raise Refused("the query is nested too deeply to check; flatten its subqueries") from error
    # The executed SQL is read too, because an escape such as '$\{x}' or '${x}' is written
    # there as ${x}.
    if "${" in executed:
        raise Refused(_VARIABLE_SUBSTITUTION)
    return tree


def _check_query(tree: exp.Query, sql: str, tokens: list[Token], schema: Schema) -> None:
    """Raise `Refused` unless a parsed SELECT reads only served tables, as one read query."""
    _check_nodes(tree)
    # Spark can replace ${name} anywhere in the SQL text, strings and quoted names included,
    # before parsing it; `${name}` outside them parses as a parameter, which `_check_nodes` names.
    if "${" in sql:
        raise Refused(_VARIABLE_SUBSTITUTION)
    _check_cte_names(tree)
    try:
        tables = _schema_table_references(tree)
    except OptimizeError as error:
        raise Refused(f"the query's structure cannot be read: {error}") from error
    for table in tables:
        _served_table(table, schema)
    _check_sources(tree)
    # A comma join and CROSS JOIN parse to the same node, so the written keyword is read from
    # the tokens.
    if any(
        a.token_type == TokenType.CROSS and b.token_type == TokenType.JOIN
        for a, b in pairwise(tokens)
    ):
        raise Refused("CROSS JOIN is not allowed; join on a key with JOIN ... ON")
    try:
        scopes = traverse_scope(_qualify(tree, schema))
    except OptimizeError as error:
        raise Refused(f"the query's names cannot be resolved: {error}") from error
    _check_columns(scopes, schema)
    written = list(tree.find_all(*_SOURCE_NODES))
    for scope in scopes:
        if isinstance(scope.expression, exp.Select):
            _check_linked(scope.expression, written)


def executed_sql(tree: exp.Query, schema: Schema) -> str:
    """The SQL to run for a checked tree, with every served table as catalog.schema.table."""
    return _sql(executed_tree(tree, schema))


def executed_tree(tree: exp.Query, schema: Schema) -> exp.Query:
    """A copy of a checked tree with every served table as catalog.schema.table.

    In it, a table reference with a schema name is a served table; one without is a CTE.
    """
    executed = tree.copy()
    for table in _schema_table_references(executed):
        table.set("this", exp.to_identifier(_served_table(table, schema)))
        table.set("db", exp.to_identifier(schema.schema))
        table.set("catalog", exp.to_identifier(schema.catalog))
    return executed


def extract_calls(tree: exp.Query, schema: Schema, profile: Profile) -> Extraction:
    """The calls a checked tree makes, grouped by kind in the order of `CallKind`.

    Within a kind, calls follow sqlglot's scope order: each CTE, derived table and subquery
    before the query that reads it.
    """
    try:
        # Types tell a value computed from a date column apart from a count or other number.
        qualified = annotate_types(
            _qualify(tree, schema), schema=_column_types(schema), dialect=DIALECT
        )
        scopes = traverse_scope(qualified)
    except OptimizeError:
        return Extraction(calls=(), not_extracted=(_sql(tree),))
    return _Extractor(schema, profile, scopes).run()


def returns_aggregates(tree: exp.Query) -> bool:
    """Whether each row a checked query returns is an aggregate over a group of the rows it reads.

    Names are compared without regard to case, as Databricks compares them.
    """
    return _aggregates(traverse_scope(normalize_identifiers(tree.copy(), dialect=DIALECT))[-1])


def _aggregates(scope: Scope) -> bool:
    """Whether each row a scope returns is an aggregate over a group of the rows it reads.

    A SELECT's rows are when it groups the rows it reads (see `_groups`), unless its select list
    explodes them again; or, with no LATERAL VIEW, when every source it reads rows from is a
    PIVOT, or a CTE or subquery whose rows are. A set operation's rows are when it removes
    duplicates, or when the rows of every branch it returns rows from are; for INTERSECT ALL,
    when the rows of any branch are, since each row it returns is a row of every branch.
    """
    expression = scope.expression
    if isinstance(expression, exp.SetOperation):
        if expression.args.get("distinct"):
            return True
        branches = [_aggregates(branch) for branch in _row_branches(scope)]
        return any(branches) if isinstance(expression, exp.Intersect) else all(branches)
    if not isinstance(expression, exp.Select):
        return False
    if any(projection.find(exp.Explode, exp.Posexplode) for projection in expression.expressions):
        return False
    if _groups(expression):
        return True
    if not expression.args.get("from_") or expression.args.get("laterals"):
        return False
    filtering = {
        id(join.this)
        for join in find_all_in_scope(expression, exp.Join)
        if join.is_semi_or_anti_join
    }
    for node in _sources(expression):
        if id(node) in filtering or _pivoted(node):
            continue
        source = _source(scope, node)
        if not (isinstance(source, Scope) and _aggregates(source)):
            return False
    return True


def _schema_table_references(tree: exp.Query) -> list[exp.Table]:
    """Every table node that names a schema table, as opposed to a CTE in scope where it is used.

    A CTE is visible only to the query that defines it and the CTEs after it, so the same name
    can be a CTE in one place and a table in another (`WITH mdrfoi AS (SELECT ... FROM mdrfoi)`).
    """
    cte_references: set[int] = set()
    for scope in traverse_scope(tree):
        visible = {name.lower() for name in scope.cte_sources}
        for table in scope.tables:
            if (
                isinstance(table.this, exp.Identifier)
                and not table.args.get("db")
                and not table.args.get("catalog")
                and table.name.lower() in visible
            ):
                cte_references.add(id(table))
    return [table for table in tree.find_all(exp.Table) if id(table) not in cte_references]


def _served_table(table: exp.Table, schema: Schema) -> str:
    """The schema's name for a table reference, or `Refused` when it is not a served table."""
    served = f"{schema.catalog}.{schema.schema}"
    if not isinstance(table.this, exp.Identifier):
        raise Refused(f"{_sql(table.this)} is not a table; read the tables in {served}")
    written = ".".join(part.name for part in table.parts)
    catalog, db = table.catalog, table.db
    if (catalog and catalog.lower() != schema.catalog.lower()) or (
        db and db.lower() != schema.schema.lower()
    ):
        raise Refused(f"{written} is outside {served}; read only its tables")
    name = schema.table_name(table.name)
    if name is None:
        raise Refused(f"unknown table {written}; the tables are {', '.join(schema.tables)}")
    return name


def _check_sources(tree: exp.Query) -> None:
    """Rows come only from tables, CTEs, subqueries, VALUES and LATERAL VIEW explode/posexplode."""
    for clause in tree.find_all(exp.From, exp.Join):
        source = clause.this
        if not isinstance(source, exp.Table | exp.Subquery | exp.Values):
            raise Refused(f"cannot read from {source.key.upper()}; read tables, CTEs or subqueries")
    for lateral in tree.find_all(exp.Lateral):
        if not (lateral.args.get("view") and type(lateral.this) in (exp.Explode, exp.Posexplode)):
            raise Refused(
                "the only lateral source allowed is LATERAL VIEW explode(...) or posexplode(...)"
            )
    # In a LATERAL VIEW or the SELECT list alike, explode returns a row per element for every
    # row it reads.
    for generator in tree.find_all(exp.Explode, exp.Posexplode):
        if generator.this.find(exp.Query) is not None:
            raise Refused(
                f"{generator.sql_name().lower()} of a subquery pairs every row with what the "
                "subquery collects; join the subquery on a key instead"
            )


def _check_nodes(tree: exp.Query) -> None:
    """Refuse any node that is not on the allowlists, naming the construct.

    A table reference that is not a plain name, such as `read_files(...)` or `IDENTIFIER(...)`,
    is not descended into: `_served_table` refuses it as not a table.
    """
    for node in tree.walk(
        prune=lambda node: isinstance(node, exp.Table) and not isinstance(node.this, exp.Identifier)
    ):
        kind = type(node)
        # `mdrfoi@v1` parses as the table aliased by a parameter.
        version_alias = kind is exp.Parameter and isinstance(node.parent, exp.TableAlias)
        if kind is exp.Version or version_alias:
            raise Refused(_TIME_TRAVEL)
        # RECURSIVE is an argument of the WITH node, not a node of its own.
        if kind is exp.With and node.args.get("recursive"):
            raise Refused(
                "WITH RECURSIVE can run without bound; write each level as its own CTE or join"
            )
        # The aggregate any(condition) and = ANY ('a', 'b') parse to the same node as
        # = ANY (SELECT ...).
        if kind in (exp.Any, exp.All) and not isinstance(node.this, exp.Query):
            raise Refused(
                "ANY and ALL are allowed only before a subquery, as in = ANY (SELECT ...); "
                "compare with a list by IN, and count matching rows by count_if(...)"
            )
        if kind in _PARAMETERS:
            raise Refused(
                "parameter markers and variables are not allowed; write each value into the query"
            )
        if kind in _ALLOWED_NODES:
            continue
        if kind is exp.Dot and isinstance(node.expression, exp.Func):
            # schema.function(...) names a user-defined function, whatever it is called.
            raise Refused(f"{_sql(node)} is not a built-in function")
        if isinstance(node, exp.Func):
            _check_function(node)
            continue
        name = (
            _CONSTRUCT_NAMES.get(kind) or re.sub(r"(?<=[a-z])(?=[A-Z])", " ", kind.__name__).lower()
        )
        raise Refused(f"{name} is not allowed in a query: {_shortened(_sql(node))}")


def _sql(node: exp.Expr) -> str:
    """A node as Databricks SQL, without the comments written in the query: those are the
    agent's text, not part of what the query does."""
    return node.sql(dialect=DIALECT, comments=False)


def _shortened(sql: str) -> str:
    """SQL quoted in a refusal, cut to 60 characters."""
    return sql if len(sql) <= 60 else sql[:57] + "..."


def _check_function(node: exp.Func) -> None:
    if type(node) is exp.Anonymous:
        allowed = node.name.lower() in _ALLOWED_ANONYMOUS_FUNCTIONS
    else:
        allowed = type(node) in _ALLOWED_FUNCTIONS
    if not allowed:
        # Named as the function is written, not by its class: decode(...) parses to DecodeCase.
        # A function written as an operator between two operands, such as COLLATE, is named
        # by its SQL name.
        if isinstance(node, exp.Binary):
            name = node.sql_name()
        else:
            name = _sql(node).split("(", 1)[0]
        raise Refused(f"function {name.lower()} is not allowed")


def _check_cte_names(tree: exp.Query) -> None:
    """Refuse a CTE name defined twice, in any WITH.

    The Databricks generator moves every nested WITH up into the statement's own, so the
    executed SQL would hold both definitions in one WITH.
    """
    seen: set[str] = set()
    for cte in tree.find_all(exp.CTE):
        name = cte.alias_or_name
        if name.lower() in seen:
            raise Refused(f"the CTE name {name} is defined twice; give each CTE its own name")
        seen.add(name.lower())


def _check_columns(scopes: list[Scope], schema: Schema) -> None:
    """Refuse a bare name that is a column of no source its SELECT, or an outer one, can read.

    qualify qualifies every name it can place, raises on a qualified name its source lacks, and
    leaves a bare name unqualified when two sources have it or none does. Databricks reads a
    name no source has as a function where one exists, without parentheses: `user` is the
    session user. sqlglot's scope leaves the bare names in HAVING and QUALIFY out of its
    columns, since they can name the SELECT's outputs, so those are read here too. The bare names
    of a set operation are those of its ORDER BY, which names its outputs (qualify writes ORDER BY
    1 as the first output's name).

    qualify also names each unnamed output `_col_0` and the like (`_made_output_names`), and
    resolves a written name to it; Databricks names such an output by its SQL text, so a
    written name is refused when it names one.
    """
    types = ensure_schema(_column_types(schema), dialect=DIALECT)
    for scope in scopes:
        for column in find_all_in_scope(scope.expression, exp.Column):
            if _WRITTEN_COLUMN in column.meta and column.name in _made_names(scope, column):
                raise _not_a_column(column)
        resolver = Resolver(scope, types)
        resolvers = [resolver, *resolver.outer_resolvers()]
        names = {name for outer in resolvers for name in outer.all_columns}
        select = scope.expression
        if isinstance(select, exp.SetOperation):
            names |= set(select.named_selects)
        bare = [(column, names) for column in scope.unqualified_columns]
        if isinstance(select, exp.Select):
            outputs = names | set(select.named_selects)
            for clause in (select.args.get("having"), select.args.get("qualify")):
                if clause is not None:
                    bare += [
                        (column, outputs)
                        for column in find_all_in_scope(clause, exp.Column)
                        if not column.table and not isinstance(column.this, exp.Star)
                    ]
        for column, known in bare:
            if column.name not in known:
                raise _not_a_column(column)


def _not_a_column(column: exp.Column) -> Refused:
    return Refused(
        f"{_written_column(column)} is not a column of any source the query reads; "
        "name a column of its tables, CTEs or subqueries, and name the columns of "
        "VALUES and LATERAL VIEW in their alias"
    )


def _made_names(scope: Scope, column: exp.Column) -> set[str]:
    """The names qualify made for unnamed outputs (`_made_output_names`) of the query whose
    outputs a column of a scope can name: the source its qualifier names, or for a bare name,
    the scope's own query, whose ORDER BY, HAVING and QUALIFY name its outputs."""
    if column.table:
        binding = _binding_scope(scope, column.table)
        source = None if binding is None else binding.sources[column.table]
        query = source.expression if isinstance(source, Scope) else None
    else:
        query = scope.expression
    if not isinstance(query, exp.Query):
        return set()
    listed = _listed_names(query) if column.table else set()
    return {name for name in _made_output_names(query) if name is not None} - listed


def _check_linked(select: exp.Select, written: list[exp.Expr]) -> None:
    """Refuse a SELECT of a qualified tree whose sources are not all linked to each other.

    `written` are the source nodes of the tree as parsed (see `_WRITTEN_SOURCE`), by which a
    refusal names a source as the query wrote it.

    The sources (tables, CTEs, subqueries, VALUES and LATERAL VIEWs) are the nodes of a graph,
    each named as the query's columns name it, and no two may share a name. Each equality
    (`=` or `<=>`) between two sources is an edge (see `_link`), found among the top-level AND
    terms of a join's ON (qualify writes USING and NATURAL out as ON) and of WHERE. A LATERAL
    VIEW is linked to the sources its exploded expression reads, or to all of them when it
    explodes a constant. VALUES is data the query wrote, linked only by an equality like any
    other source. A source the first one cannot reach pairs its rows with every row of the
    others.
    """
    sources = _sources(select)
    if len(sources) < 2:
        return
    names = [_source_name(source) for source in sources]
    seen: set[str] = set()
    for source, name in zip(sources, names, strict=True):
        # qualify does not compare a PIVOT's name with the other sources' names.
        if name.lower() in seen:
            raise _same_name(_written_source(source, written))
        seen.add(name.lower())
    edges = [link.sources for link in _where_links(select)]
    constants = [
        lateral.alias_or_name
        for lateral in select.args.get("laterals") or []
        if lateral.this.find(exp.Column) is None
    ]
    for join in find_all_in_scope(select, exp.Join):
        written_with_using = bool(join.meta.get(_WRITTEN_WITH_USING))
        earlier = join.parent.args["joins"][: join.index] if join.parent is not None else []
        if written_with_using and any(_is_comma_join(other) for other in earlier):
            # In `a, b JOIN c USING (k)` qualify takes k from a, but a comma can bind looser
            # than JOIN, which takes k from b; the check could read another query than runs.
            raise Refused(
                "a USING or NATURAL JOIN after a comma join can be read two ways; "
                "write it as JOIN ... ON <column> = <column>"
            )
        on = join.args.get("on")
        for predicate in _conjuncts(on) if on is not None else []:
            link = _link(predicate, set(names), written_with_using)
            if link is not None:
                edges.append(link.sources)
    for lateral in select.args.get("laterals") or []:
        edges += [
            (lateral.alias_or_name, column.table)
            for column in lateral.this.find_all(exp.Column)
            if column.table in names
        ]
    neighbours: dict[str, set[str]] = {name: set() for name in names}
    for left, right in edges:
        neighbours[left].add(right)
        neighbours[right].add(left)
    reached = {names[0], *constants}
    pending = [names[0]]
    while pending:
        for name in neighbours[pending.pop()] - reached:
            reached.add(name)
            pending.append(name)
    written_names = [_source_name(_written_source(source, written)).lower() for source in sources]
    for source in sources:
        if _source_name(source) not in reached:
            written_source = _written_source(source, written)
            # qualify renames the second of two sources written with one name and no alias
            # (`mdrfoi_2`), and qualifies the columns written with that name by the first.
            written_name = _source_name(written_source).lower()
            if written_name and written_names.count(written_name) > 1:
                raise _same_name(written_source)
            unlinked = _describe_source(written_source)
            first = _describe_source(_written_source(sources[0], written))
            raise Refused(
                f"{unlinked} is not linked to {first} by an equality between their columns; "
                "join it on a key with ON <column> = <column>, USING (<column>) or an equality "
                "in WHERE"
            )


def _same_name(source: exp.Expr) -> Refused:
    """The refusal for a source of a tree as parsed whose name another source has."""
    name = _source_name(source)
    return Refused(f"two sources of one SELECT are named {name}; give each source its own name")


def _written_source(source: exp.Expr, written: list[exp.Expr]) -> exp.Expr:
    """The node as parsed of a source of a qualified tree (see `_WRITTEN_SOURCE`)."""
    return written[source.meta[_WRITTEN_SOURCE]]


def _describe_source(source: exp.Expr) -> str:
    """A source of a tree as parsed, in words: a table as written, with its alias; a subquery,
    VALUES list or LATERAL VIEW by its name, or by its SQL when it has none."""
    written = _shortened(_sql(source))
    if isinstance(source, exp.Table):
        return written
    if isinstance(source, exp.Subquery):
        return f"the subquery {source.alias or written}"
    # The SQL of VALUES and LATERAL VIEW starts with the words that name it.
    kind = "LATERAL VIEW" if isinstance(source, exp.Lateral) else "the VALUES list"
    return f"{kind} {source.alias}" if source.alias else written


def _source_name(source: exp.Expr) -> str:
    """The name a SELECT's columns use for one of its sources: a PIVOT's name, if it has one.

    qualify names every PIVOT and UNPIVOT, and qualifies the pivoted source's columns with it.
    """
    pivots = source.args.get("pivots")
    if pivots and pivots[-1].alias:
        return pivots[-1].alias
    return source.alias_or_name


def _is_comma_join(join: exp.Join) -> bool:
    """A comma join; CROSS JOIN parses to the same node and is refused before this is asked."""
    return join.text("kind").upper() == "CROSS"


def _is_inner_join(join: exp.Join) -> bool:
    return _is_comma_join(join) or _join_type(join) == "inner"


@dataclass(frozen=True)
class _Link:
    """An equality between two different sources of one SELECT."""

    equality: exp.EQ | exp.NullSafeEQ
    sources: tuple[str, str]
    """The two sources' names in the query, as the equality's sides name them."""


def _link(predicate: exp.Expr, names: set[str], written_with_using: bool = False) -> _Link | None:
    """The link `predicate` makes, if it is an equality between two of `names`.

    Each side must be a key of one source (see `_side_source`), and the two sources must differ.

    In the ON that qualify writes for a USING or NATURAL join, a side can be the COALESCE of the
    key columns that earlier USING joins merged, such as `COALESCE(a.k, b.k) = c.k`. Those
    sources are linked to each other already, so the side is read as its first column.
    """
    if not isinstance(predicate, exp.EQ | exp.NullSafeEQ):
        return None
    sides: list[str] = []
    for side in (predicate.this.unnest(), predicate.expression.unnest()):
        if written_with_using and isinstance(side, exp.Coalesce):
            side = side.this
        source = _side_source(side, names)
        if source is None:
            return None
        sides.append(source)
    left, right = sides
    return None if left == right else _Link(predicate, (left, right))


def _side_source(side: exp.Expr, names: set[str]) -> str | None:
    """The one source of `names` whose key a side of an equality is, if there is one.

    A key is a column, or a column under functions that keep its value apart from other values
    (see `_KEY_FUNCTIONS`), such as `trim(a.k)` or `CAST(a.k AS INT)`, or a COALESCE of keys of
    one source and literal defaults. Any other expression can be equal on every pair of rows, as
    `left(a.k, 0)` is.
    """
    operand = _key_operand(side)
    if isinstance(operand, exp.Column):
        return operand.table if operand.table in names else None
    if isinstance(operand, exp.Coalesce):
        sources = {
            _side_source(arg, names)
            for arg in (operand.this, *operand.expressions)
            if not isinstance(arg, exp.Literal | exp.Null)
        }
        return sources.pop() if len(sources) == 1 else None
    return None


def _key_operand(expression: exp.Expr) -> exp.Expr | None:
    """The expression inside the key functions (`_KEY_FUNCTIONS`, and btrim) and parentheses
    around it.

    None when a TRIM or btrim removes characters that are not written as a literal: given a
    column's own value, it leaves ''.
    """
    node = expression.unnest()
    while True:
        if type(node) in _KEY_FUNCTIONS:
            inner, characters = node.this, node.args.get("expression")
        elif type(node) is exp.Anonymous and node.name.lower() == "btrim" and node.expressions:
            inner, *rest = node.expressions
            characters = rest[0] if rest else None
        else:
            return node
        if characters is not None and not isinstance(characters, exp.Literal):
            return None
        node = inner.unnest()


def _where_links(select: exp.Select) -> list[_Link]:
    """The links among the top-level AND terms of a SELECT's WHERE."""
    where = select.args.get("where")
    if where is None:
        return []
    names = {_source_name(source) for source in _sources(select)}
    links = (_link(predicate, names) for predicate in _conjuncts(where.this))
    return [link for link in links if link is not None]


def _join_links(select: exp.Select) -> dict[int, list[exp.Expr]]:
    """The WHERE links that are join keys, by the id of the join each belongs to.

    A link belongs to the join that brings the later of its two sources in the order written
    together with the earlier one: the outermost join whose target holds the later source and
    not the earlier, so a source inside a parenthesised join, `a, (b JOIN c ON ...)`, is joined
    to `a` by the comma join to the parentheses. The link is a join key when that is an inner
    join (a comma join, or JOIN without a side). On any other join, the equality filters rows the
    join has already made, so it stays a filter.
    """
    names = [_source_name(source) for source in _sources(select)]
    targets = [
        (join, {_source_name(target) for target in _join_targets(join.this)})
        for join in find_all_in_scope(select, exp.Join)
    ]
    links: dict[int, list[exp.Expr]] = {}
    for link in _where_links(select):
        earlier, later = sorted(link.sources, key=names.index)
        owners = [(join, held) for join, held in targets if later in held and earlier not in held]
        if not owners:
            continue
        join, _ = max(owners, key=lambda owner: len(owner[1]))
        if _is_inner_join(join):
            links.setdefault(id(join), []).append(link.equality)
    return links


def _sources(select: exp.Select) -> list[exp.Expr]:
    """The tables, derived tables, VALUES and LATERAL VIEWs a SELECT reads, in the order written.

    Only FROM and join targets are sources; a subquery inside a join condition is not.
    """
    from_ = select.args.get("from_")
    sources = _join_targets(from_.this) if from_ else []
    for join in select.args.get("joins") or []:
        sources += _join_targets(join.this)
    return sources + list(select.args.get("laterals") or [])


def _join_targets(node: exp.Expr) -> list[exp.Expr]:
    """A FROM or join target; `FROM (a, b)` parses as a subquery around `a` holding the joins."""
    if isinstance(node, exp.Subquery) and not isinstance(node.this, exp.Query):
        node = node.this
    targets = [node]
    for join in node.args.get("joins") or []:
        targets += _join_targets(join.this)
    return targets


def _conjuncts(condition: exp.Expr) -> list[exp.Expr]:
    """A condition split at each AND, inside parentheses too; an OR stays whole."""
    conjuncts: list[exp.Expr] = []
    pending = [condition]
    while pending:
        node = pending.pop().unnest()
        if isinstance(node, exp.And):
            pending += [node.expression, node.this]
        else:
            conjuncts.append(node)
    return conjuncts


def _same_type(left: exp.Expr, right: exp.Expr) -> bool:
    """Whether two typed values compare without converting either: both text of any kind, or
    both of one known type."""
    if all(side.is_type(*exp.DataType.TEXT_TYPES) for side in (left, right)):
        return True
    kind = left.type
    return kind is not None and not kind.is_type(exp.DataType.Type.UNKNOWN) and right.is_type(kind)


def _column_types(schema: Schema) -> dict[str, object]:
    """The schema as sqlglot reads one, each column with its stored type."""
    return {
        schema.catalog: {
            schema.schema: {table: dict(columns) for table, columns in schema.tables.items()}
        }
    }


def _qualify(tree: exp.Query, schema: Schema) -> exp.Query:
    """A copy of `tree` with every table and column qualified by sqlglot against `schema`.

    Identifiers come back lower-cased, the way Databricks compares them. qualify rewrites a
    USING or NATURAL join as ON; such a join is marked in its `meta` first, so the join check
    can still tell how it was written. `= SOME (SELECT ...)` parses its query bare, which renders
    as `ANY(SELECT ...)` and parses back inside a subquery; it is put in that subquery first, so
    a fragment renders the same from the executed SQL. Aliases, columns and starred select lists
    are marked with what was written, so a fragment can be rendered without the names qualify
    makes, and each source with its place in `tree`, so a refusal can name it as written. Each
    column, each ORDER BY term's columns, and each to_date and to_timestamp call are marked with
    their places in `tree`, so a what-if can swap a column, and the format a call parses it
    with, where the query wrote them (see `DateSwap`).
    """
    qualified = tree.copy()
    for index, source in enumerate(qualified.find_all(*_SOURCE_NODES)):
        source.meta[_WRITTEN_SOURCE] = index
    for position, column in enumerate(qualified.find_all(exp.Column)):
        column.meta[_WRITTEN_AT] = position
        if isinstance(column.this, exp.Identifier):
            column.meta[_WRITTEN_COLUMN] = column.name
    for position, call in enumerate(qualified.find_all(*DATE_PARSES)):
        call.meta[_WRITTEN_PARSE_AT] = position
    for ordered in qualified.find_all(exp.Ordered):
        ordered.meta[_WRITTEN_ORDER_AT] = [
            column.meta[_WRITTEN_AT] for column in ordered.find_all(exp.Column)
        ]
    for join in qualified.find_all(exp.Join):
        if join.args.get("using") or join.text("method").upper() == "NATURAL":
            join.meta[_WRITTEN_WITH_USING] = True
    for alias in qualified.find_all(exp.Alias):
        alias.meta[_WRITTEN_NAME] = alias.alias
    for table_alias in qualified.find_all(exp.TableAlias):
        table_alias.meta[_WRITTEN_TABLE_ALIAS] = table_alias.copy()
    for values in qualified.find_all(exp.Values):
        _name_values_columns(values)
    for select in qualified.find_all(exp.Select):
        if any(projection.is_star for projection in select.expressions):
            select.meta[_WRITTEN_SELECTS] = [
                projection.copy() if projection.is_star else None
                for projection in select.expressions
            ]
            for projection in select.expressions:
                if not projection.is_star:
                    projection.meta[_WRITTEN_PROJECTION] = True
    for any_ in qualified.find_all(exp.Any):
        if isinstance(any_.this, exp.Select | exp.SetOperation):
            any_.set("this", exp.Subquery(this=any_.this))
    return qualify(
        qualified,
        dialect=DIALECT,
        schema=_column_types(schema),
        catalog=schema.catalog,
        db=schema.schema,
        validate_qualify_columns=False,
        quote_identifiers=False,
        identify=False,
    )


def _name_values_columns(values: exp.Values) -> None:
    """Name the columns of a VALUES source written without a column list as Databricks does:
    col1, col2 and so on."""
    alias = values.args.get("alias")
    if alias is not None and alias.columns:
        return
    rows = values.expressions
    width = len(rows[0].expressions) if rows and isinstance(rows[0], exp.Tuple) else 1
    columns = [exp.to_identifier(f"col{index}") for index in range(1, width + 1)]
    if alias is None:
        values.set("alias", exp.TableAlias(columns=columns))
    else:
        alias.set("columns", columns)


@dataclass(frozen=True)
class _Origin:
    """Where a column's values come from.

    `direct` when the values pass through unchanged from the source columns: one column, or one
    per branch of a set operation. `carried` are the columns whose values can reach this value:
    not those that only choose it, as a CASE condition does.
    """

    columns: frozenset[str]
    direct: bool
    carried: frozenset[str]

    @property
    def column(self) -> str | None:
        """The one source column whose values these are, unchanged."""
        return next(iter(self.columns)) if self.direct and len(self.columns) == 1 else None


DATE_PARSES = (exp.TsOrDsToDate, exp.StrToTime)  # to_date, to_timestamp


def parsing_call(column: exp.Column) -> exp.TsOrDsToDate | exp.StrToTime | None:
    """The to_date or to_timestamp call whose first argument is this reference, inside
    parentheses or not, when the call's format is written as a string."""
    value: exp.Expr = column
    while isinstance(value.parent, exp.Paren):
        value = value.parent
    call = value.parent
    if not isinstance(call, DATE_PARSES) or value.arg_key != "this":
        return None
    return call if _parsed_column(call) is column else None


def _parsed_column(call: exp.TsOrDsToDate | exp.StrToTime) -> exp.Column | None:
    """The reference a to_date or to_timestamp call parses, when its whole first argument is one,
    inside parentheses or not, and its format is written as a string."""
    written = call.args.get("format")
    if not (isinstance(written, exp.Literal) and written.is_string):
        return None
    value = call.this
    while isinstance(value, exp.Paren):
        value = value.this
    return value if isinstance(value, exp.Column) else None


def _date_fragment(column: exp.Column) -> exp.Expr | None:
    """The expression that handles a date column at this reference, if any.

    The column itself when it is grouped (in ROLLUP, CUBE and GROUPING SETS too), sorted,
    clustered or partitioned on; the comparison when it is compared as written, alone or in a
    tuple, with its ESCAPE; otherwise the outermost chain of functions and subscripts around it.
    Parentheses around the column, and the DISTINCT of an aggregate, pass its value on as it is.
    """
    grouping = column.parent
    while isinstance(grouping, exp.Rollup | exp.Cube | exp.GroupingSets | exp.Tuple | exp.Paren):
        grouping = grouping.parent
    if isinstance(grouping, exp.Group | exp.Ordered | exp.Cluster):
        return column
    value: exp.Expr = column
    while isinstance(value.parent, exp.Paren) or (
        isinstance(value.parent, exp.Distinct) and isinstance(value.parent.parent, exp.AggFunc)
    ):
        value = value.parent
    parent = value.parent
    if isinstance(parent, exp.Window) and value.arg_key == "partition_by":
        return column
    if isinstance(parent, exp.Tuple) and isinstance(parent.parent, _COMPARISONS):
        parent = parent.parent
    if isinstance(parent, _COMPARISONS):
        return parent.parent if isinstance(parent.parent, exp.Escape) else parent
    node = value
    while isinstance(node.parent, exp.Func | exp.Bracket) and not isinstance(
        node.parent, exp.Connector
    ):
        node = node.parent
    return None if node is value else node


# What a column reads (see `_Extractor._reads`): a source column's name, or node identities.
type _Read = str | tuple[int, ...]


def _may_hold_a_date(value: exp.Expr) -> bool:
    """Whether a value computed from a date column can still hold date text or a date.

    It cannot when sqlglot types it as a number or a boolean, as for a count of dates.
    """
    kind = value.type
    return kind is None or not kind.is_type(*exp.DataType.NUMERIC_TYPES, exp.DataType.Type.BOOLEAN)


class _Extractor:
    """Reads the calls out of a qualified tree, one scope at a time."""

    def __init__(self, schema: Schema, profile: Profile, scopes: list[Scope]) -> None:
        self.schema = schema
        self.profile = profile
        self.scopes = scopes
        self.owners = {
            id(column): scope
            for scope in scopes
            for column in find_all_in_scope(scope.expression, exp.Column)
        }
        self.query_scopes = {id(scope.expression): scope for scope in scopes}
        root = scopes[-1].expression
        self.root = root
        # The names the query itself gives its sources; any other qualifier is one qualify made.
        self.written_names = {table.name.lower() for table in root.find_all(exp.Table)} | {
            alias.meta[_WRITTEN_TABLE_ALIAS].name.lower()
            for alias in root.find_all(exp.TableAlias)
            if _WRITTEN_TABLE_ALIAS in alias.meta
        }
        self.cte_names = {cte.alias_or_name.lower() for cte in root.find_all(exp.CTE)}
        self.origins: dict[int, _Origin | None] = {}
        # Each call, under the call and what the columns of the fragment it was read from read.
        self.calls: dict[CallKind, dict[tuple[Call, tuple[_Read, ...]], Call]] = {
            kind: {} for kind in get_args(CallKind)
        }
        self.not_extracted: list[str] = []
        self.unattributed: set[int] = set()
        self.join_links: set[int] = set()
        # Each date call's references to its date columns that can be swapped where they stand,
        # under its key in `calls`, and whether that is all of them (see `DateSwap`).
        self.date_reads: dict[tuple[Call, tuple[_Read, ...]], tuple[list[ColumnRead], bool]] = {}
        # For each SELECT that groups, and each column of a source it reads outside an aggregate
        # there, those references that can be swapped where they stand, and whether that is all.
        self.tied_reads: list[tuple[list[ColumnRead], bool]] = []

    def run(self) -> Extraction:
        for scope in self.scopes:
            # A clause on a source comes before the conditions that read the source.
            self._unmodelled(scope)
            self._joins(scope)
            self._filters(scope)
            self._code_meanings(scope)
            self._counting(scope)
            self._dates(scope)
            self._tied_dates(scope)
        calls = [call for kind in get_args(CallKind) for call in self.calls[kind].values()]
        return Extraction(
            tuple(calls), tuple(dict.fromkeys(self.not_extracted)), self._date_swaps()
        )

    # The five kinds of call

    def _joins(self, scope: Scope) -> None:
        """A join call for each join: its ON, and the WHERE links that belong to it."""
        select = scope.expression
        if not isinstance(select, exp.Select):
            return
        where_links = _join_links(select)
        for join in find_all_in_scope(select, exp.Join):
            on = join.args.get("on")
            links = where_links.get(id(join), [])
            self.join_links.update(id(link) for link in links)
            conditions = ([on] if on is not None else []) + links
            if not conditions:
                # A comma-joined source can be linked only by equalities that belong to the
                # join of a source written after it.
                if not _is_comma_join(join):
                    self._unattributed(join)
                continue
            origins = [self._fragment_origin(condition) for condition in conditions]
            if None in origins:
                self._unattributed(on if on is not None else join)
                continue
            columns = frozenset().union(*(o.columns for o in origins if o is not None))
            rendered = [self._render(condition) for condition in conditions]
            if len(conditions) > 1:
                # AND binds tighter than OR, so an OR joined to the WHERE links keeps its group.
                rendered = [
                    f"({sql})" if isinstance(condition, exp.Or) else sql
                    for condition, sql in zip(conditions, rendered, strict=True)
                ]
            sql = " AND ".join(rendered)
            join_type = "inner" if _is_comma_join(join) else _join_type(join)
            equated = self._equated(conditions, bool(join.meta.get(_WRITTEN_WITH_USING)))
            call = Call("join", tuple(sorted(columns)), sql, join_type=join_type, equated=equated)
            self._add(call, join)

    def _equated(
        self, conditions: list[exp.Expr], written_with_using: bool
    ) -> tuple[tuple[str, str], ...]:
        """The pairs of source columns a join's conditions equate (see `Call.equated`). A side of
        the ON qualify writes for USING or NATURAL can be a COALESCE of the keys earlier USING
        joins merged, `COALESCE(a.k, b.k) = c.k`, which equates c.k with each of them."""
        pairs: set[tuple[str, str]] = set()
        for predicate in (term for condition in conditions for term in _conjuncts(condition)):
            if not isinstance(predicate, exp.EQ | exp.NullSafeEQ):
                continue
            sides: list[list[str]] = []
            for side in (predicate.this.unnest(), predicate.expression.unnest()):
                merged = written_with_using and isinstance(side, exp.Coalesce)
                keys = [side.this, *side.expressions] if merged else [side]
                sides.append([column for key in keys if (column := self._key_column(key))])
            left, right = sides
            pairs |= {(min(a, b), max(a, b)) for a in left for b in right if a != b}
        return tuple(sorted(pairs))

    def _key_column(self, side: exp.Expr) -> str | None:
        """The source column a key (see `_side_source`) passes through unchanged, if any."""
        operand = _key_operand(side)
        origin = self._origin(operand) if isinstance(operand, exp.Column) else None
        return None if origin is None else origin.column

    def _filters(self, scope: Scope) -> None:
        select = scope.expression
        if not isinstance(select, exp.Select):
            return
        for clause in ("where", "having", "qualify"):
            node = select.args.get(clause)
            if node is not None:
                self._predicates(node.this)

    def _predicates(self, condition: exp.Expr) -> None:
        """A filter call for each predicate of a condition."""
        for predicate in _conjuncts(condition):
            if id(predicate) in self.join_links:
                continue
            origin = self._fragment_origin(predicate)
            if origin is None:
                self._unattributed(predicate)
            elif origin.columns:
                self._add(Call("filter", self._sorted(origin), self._render(predicate)), predicate)

    def _code_meanings(self, scope: Scope) -> None:
        """A code meaning for each value written in the query that a coded column is compared with.

        Every comparison for being equal or not counts (see `_compared`), wherever it is: in any
        clause, inside an aggregate, a CASE or a join condition, and the FOR of a PIVOT, which
        compares its column with each value it lists. The column may be written under functions
        that keep its values apart (`_coded_column`), and the value is still checked as written.
        A value is a literal, or an expression whose values are written in the query
        (`_written_values`); one the warehouse computes from them is named by its SQL, with no
        `value`.
        """
        for comparison in find_all_in_scope(scope.expression, *_EQUALITIES):
            for side, other in self._compared(comparison):
                column = self._coded_column(side)
                if column is None:
                    continue
                number_column = side.is_type(*exp.DataType.NUMERIC_TYPES)
                for value in self._written_values(other):
                    as_written = isinstance(value, exp.Literal) and (
                        value.is_string or (value.is_number and number_column)
                    )
                    written = value.name if as_written else None
                    call = Call("code meaning", (column,), self._render(value), value=written)
                    self._add(call, comparison)

    def _compared(self, comparison: exp.Expr) -> list[tuple[exp.Expr, exp.Expr]]:
        """Each pair of expressions a node of `_EQUALITIES` compares, in both orders, since either
        can be the column: an equality, or an IN with a subquery, pairs its sides position by
        position (`_paired`); an IN with a list pairs the expression in each place on its left
        with each value of its list in that place; a CASE pairs its expression with each WHEN;
        array_contains pairs its value with each element of an array it is written with. A LIKE or
        ILIKE pairs its expression with its pattern, in that order only, when the pattern matches
        only itself (`_exact_pattern`)."""
        pairs: list[tuple[exp.Expr, exp.Expr]]
        if isinstance(comparison, exp.In):
            query = comparison.args.get("query")
            pairs = _in_pairs(comparison) if query is None else self._paired(comparison.this, query)
        elif isinstance(comparison, exp.Case):
            subject = comparison.this
            whens = comparison.args["ifs"] if isinstance(subject, exp.Expr) else []
            pairs = [(subject, when.this) for when in whens]
        elif isinstance(comparison, exp.ArrayContains):
            array = comparison.this
            elements = array.expressions if isinstance(array, exp.Array) else []
            pairs = [(comparison.expression, element) for element in elements]
        elif isinstance(comparison, exp.Like | exp.ILike):
            exact = _exact_pattern(comparison)
            return [(comparison.this, comparison.expression)] if exact else []
        else:
            pairs = self._paired(comparison.this, comparison.expression)
        return pairs + [(right, left) for left, right in pairs]

    def _paired(self, left: exp.Expr, right: exp.Expr) -> list[tuple[exp.Expr, exp.Expr]]:
        """The expressions two compared sides hold at each position, paired: a tuple holds one
        expression at each position, a subquery its output there (in each branch of a set
        operation), and any other expression itself, at one position."""
        lefts, rights = self._positions(left), self._positions(right)
        if len(lefts) != len(rights):
            return []
        return [
            (one, other)
            for ones, others in zip(lefts, rights, strict=True)
            for one in ones
            for other in others
        ]

    def _positions(self, side: exp.Expr) -> list[list[exp.Expr]]:
        side = side.unnest()  # a subquery's query, inside its parentheses
        if isinstance(side, exp.Tuple):
            return [[expression] for expression in side.expressions]
        if isinstance(side, exp.Query):
            return [self._query_outputs(side, index) for index in range(len(side.selects))]
        return [[side]]

    def _coded_column(self, expression: exp.Expr) -> str | None:
        """The coded source column whose value an expression holds, as `table.COLUMN`.

        The expression is the column, or the column under functions that keep its values apart
        (see `_key_operand`), such as `upper(EVENT_TYPE)`, or in a COALESCE with literal defaults;
        or a column of a CTE or subquery that selects such an expression under that name, in
        every branch of a set operation; or an element of an array of such expressions
        (`_array_elements`).
        """
        column = _key_operand(expression)
        if isinstance(column, exp.Coalesce):
            arguments = (column.this, *column.expressions)
            names = {
                self._coded_column(argument)
                for argument in arguments
                if not isinstance(argument, exp.Literal | exp.Null)
            }
            return names.pop() if len(names) == 1 else None
        elements = self._array_elements(column) if column is not None else None
        if elements is not None:
            names = {self._coded_column(element) for element in elements}
            return names.pop() if len(names) == 1 else None
        if not isinstance(column, exp.Column):
            return None
        origin = self._origin(column)
        if origin is None:
            return None
        if origin.column is not None:
            return origin.column if origin.column in self.profile.coded else None
        source = self._column_source(column)
        projected = _projections(source, column.name) if isinstance(source, Scope) else None
        names = {self._coded_column(output) for output in projected or []}
        return names.pop() if len(names) == 1 else None

    def _written_values(self, expression: exp.Expr) -> list[exp.Expr]:
        """The values written in the query that an expression holds, each a literal where it is
        one.

        - A literal, and a string cast to STRING, which is the string itself.
        - Each value a CASE or IF returns, and each argument of a COALESCE.
        - Each output of a scalar subquery, or of `= ANY (SELECT ...)` and the like.
        - Each element of the array a lambda's variable or a LATERAL VIEW column stands for
          (`_array_elements`).
        - For any other column: each value of a VALUES column it reads, or each one a CTE or
          subquery selects under its name (in each branch of a set operation).
        - Any other expression the warehouse computes from values written in the query alone,
          such as `upper('d')` or `'DE' || 'ATH'`, as itself: the value it computes is not read
          here. An aggregate or window computes from rows, not from values written in the query.

        NULL is no value.
        """
        expression = expression.unnest()
        if isinstance(expression, exp.Literal):
            return [expression]
        if isinstance(expression, exp.Null):
            return []
        if isinstance(expression, exp.Cast | exp.TryCast) and expression.to.is_type(
            exp.DataType.Type.TEXT
        ):
            inner = self._written_values(expression.this)
            if all(isinstance(value, exp.Literal) and value.is_string for value in inner):
                return inner
        branches = _value_branches(expression)
        if branches is not None:
            return [value for branch in branches for value in self._written_values(branch)]
        if isinstance(expression, exp.Any | exp.All):
            expression = expression.this.unnest()
        if isinstance(expression, exp.Query):
            outputs = self._query_outputs(expression, 0)
            return [value for output in outputs for value in self._written_values(output)]
        elements = self._array_elements(expression)
        if elements is not None:
            return [value for element in elements for value in self._written_values(element)]
        if isinstance(expression, exp.Column):
            return self._column_values(expression)
        return [expression] if self._computed_from_written(expression) else []

    def _computed_from_written(self, expression: exp.Expr) -> bool:
        """Whether the warehouse computes an expression from values written in the query alone:
        no column in it reads a source column, each lambda variable in it stands for elements
        written so (`_array_elements`), and it holds no aggregate or window."""
        origin = self._fragment_origin(expression)
        if origin is None or origin.columns or expression.find(exp.AggFunc, exp.Window):
            return False
        for identifier in expression.find_all(exp.Identifier):
            if isinstance(identifier.parent, exp.Column) or _lambda_of(identifier) is None:
                continue
            elements = self._array_elements(identifier)
            if not elements or not all(map(self._computed_from_written, elements)):
                return False
        return True

    def _column_values(self, column: exp.Column) -> list[exp.Expr]:
        """The values written in the query that a column of a VALUES, CTE or subquery holds."""
        source = self._column_source(column)
        if not isinstance(source, Scope):
            return []
        values = source.expression
        if isinstance(values, exp.Values):
            names = values.alias_column_names
            if column.name not in names:
                return []
            index = names.index(column.name)
            rows = [
                row.expressions if isinstance(row, exp.Tuple) else [row]
                for row in values.expressions
            ]
            cells = [row[index] for row in rows if index < len(row)]
            return [value for cell in cells for value in self._written_values(cell)]
        projected = _projections(source, column.name) or []
        return [value for output in projected for value in self._written_values(output)]

    def _array_elements(self, expression: exp.Expr) -> list[exp.Expr] | None:
        """The expressions an element of an array stands for, when `expression` is one: a
        lambda's variable for the elements (not their positions), or the LATERAL VIEW column
        that explode or posexplode fills with them. They are the elements of an array written as
        `array(...)`; of an array computed any other way, none are known. None when the
        expression is no element of an array."""
        if isinstance(expression, exp.Identifier):
            lambda_ = _lambda_of(expression)
            if lambda_ is None:
                return None
            element = lambda_.expressions[0].name == expression.name
            function = lambda_.parent if lambda_.arg_key == "expression" else None
            array = function.this if function is not None and element else None
        elif isinstance(expression, exp.Column):
            source = self._column_source(expression)
            lateral = source.expression if isinstance(source, Scope) else None
            if not isinstance(lateral, exp.Lateral):
                return None
            # posexplode fills its first column with the position, explode has none.
            element = 1 if isinstance(lateral.this, exp.Posexplode) else 0
            names = lateral.alias_column_names
            filled = expression.name in names and names.index(expression.name) == element
            array = lateral.this.this if filled else None
        else:
            return None
        return list(array.expressions) if isinstance(array, exp.Array) else []

    def _query_outputs(self, query: exp.Expr, index: int) -> list[exp.Expr]:
        """The expressions a query in a condition selects at an output's position, one per
        branch of a set operation."""
        return _projections_at(self.query_scopes[id(query.unnest())], index) or []

    def _column_source(self, column: exp.Column) -> exp.Table | Scope | None:
        """The source a qualified column reads."""
        scope = self.owners.get(id(column))
        if scope is None or not column.table:
            return None
        return _find_source(scope, column.table)

    def _counting(self, scope: Scope) -> None:
        aggregates = [
            node
            for node in find_all_in_scope(scope.expression, exp.AggFunc)
            if type(node) in _AGGREGATES and not _in_pivot(node)
        ]
        if not aggregates:
            return
        fanned_out = self._input_fans_out(scope)
        tables = tuple(sorted(self._counted_tables(scope)))
        for aggregate in aggregates:
            # The call is the aggregate with the clauses around it: FILTER, OVER and the like.
            fragment: exp.Expr = aggregate
            while isinstance(fragment.parent, _AGGREGATE_WRAPPERS) and fragment.arg_key == "this":
                fragment = fragment.parent
                if isinstance(fragment, exp.Filter):
                    self._predicates(fragment.expression.this)
            origin = self._fragment_origin(fragment)
            if origin is None:
                self._unattributed(fragment)
            else:
                sql = self._render(fragment)
                call = Call(
                    "counting", self._sorted(origin), sql, fanned_out=fanned_out, tables=tables
                )
                self._add(call, fragment)

    def _dates(self, scope: Scope) -> None:
        for column in find_all_in_scope(scope.expression, exp.Column):
            fragment = _date_fragment(column)
            if fragment is None or _in_pivot(column):
                continue
            origin = self._origin(column)
            if origin is None:
                # A column that cannot be resolved may be a date; report where it is handled,
                # unless a filter, join or aggregate around it was reported already.
                if not any(id(node) in self.unattributed for node in _ancestors(column)):
                    self._unattributed(fragment)
                continue
            value: exp.Expr = column
            if fragment is column and not column.table:
                # ORDER BY an output name, which qualify writes for ORDER BY 1 too: the sort
                # handles the value its projection computes.
                projected = _projections(scope, column.name)
                if projected is not None and len(projected) == 1:
                    value = fragment = projected[0]
            if origin.carried & self.profile.dates and (origin.direct or _may_hold_a_date(value)):
                fragment_origin = self._fragment_origin(fragment)
                if fragment_origin is None:
                    self._unattributed(fragment)
                else:
                    call = Call("date", self._sorted(fragment_origin), self._render(fragment))
                    key = self._add(call, fragment)
                    known, known_complete = self.date_reads.get(key, ([], True))
                    reads, complete = self._date_reads(fragment)
                    self.date_reads[key] = ([*known, *reads], known_complete and complete)

    def _date_reads(self, fragment: exp.Expr) -> tuple[list[ColumnRead], bool]:
        """The references in a date call's fragment to the date columns it rests on, and whether
        each of them reads a served table's column where it stands, as written."""
        reads: list[ColumnRead] = []
        complete = True
        for column in fragment.find_all(exp.Column):
            if self._unread_output(column, fragment):
                continue
            origin = self._origin(column)
            if origin is None or not origin.columns & self.profile.dates:
                continue
            read = self._column_read(column, origin)
            if read is None:
                complete = False
            else:
                reads.append(read)
        return reads, complete

    def _date_parses(self) -> list[DateParse]:
        """The to_date and to_timestamp calls in the query that parse a date column with a
        format."""
        parses: list[DateParse] = []
        for call in self.root.find_all(*DATE_PARSES):
            column = _parsed_column(call)
            position = call.meta.get(_WRITTEN_PARSE_AT)
            if column is None or position is None:
                continue
            origin = self._origin(column)
            if origin is not None and origin.column in self.profile.dates:
                parses.append(DateParse(position, origin.column, column.meta.get(_WRITTEN_AT)))
        return parses

    def _column_read(self, column: exp.Column, origin: _Origin) -> ColumnRead | None:
        """The reference as a `ColumnRead`, if it reads a served table's column as written."""
        source = self._column_source(column)
        if not isinstance(source, exp.Table) or origin.column is None:
            return None
        position = column.meta.get(_WRITTEN_AT)
        return None if position is None else ColumnRead(position, origin.column, column.table)

    def _tied_dates(self, scope: Scope) -> None:
        """Record, in a SELECT that groups, the references to each date column of each source
        outside an aggregate and outside WHERE and the joins: the select list, GROUP BY, HAVING,
        QUALIFY and ORDER BY must agree on them. A subquery there that refers to the SELECT's
        sources is held to the same rule, wherever the reference sits inside it."""
        select = scope.expression
        if not isinstance(select, exp.Select) or not _groups(select):
            return
        tied: dict[tuple[str, str], tuple[list[ColumnRead], bool]] = {}
        for column in select.find_all(exp.Column):
            owner = self.owners.get(id(column))
            if owner is None or _clause(column, select) in ("from", "joins", "where", "with"):
                continue
            if owner is not scope:
                if not column.table or _binding_scope(owner, column.table) is not scope:
                    continue
            elif _in_aggregate(column, select):
                continue
            found = (
                self._ordered_reads(scope, column)
                if not column.table
                else [(column, column.meta.get(_WRITTEN_AT))]
            )
            for reference, position in found:
                origin = self._origin(reference)
                if origin is None or origin.column not in self.profile.dates:
                    continue
                if not isinstance(self._column_source(reference), exp.Table):
                    continue
                key = (reference.table, origin.column)
                reads, complete = tied.get(key, ([], True))
                if position is None:
                    tied[key] = (reads, False)
                else:
                    tied[key] = (
                        [*reads, ColumnRead(position, origin.column, reference.table)],
                        complete,
                    )
        self.tied_reads.extend(tied.values())

    def _ordered_reads(
        self, scope: Scope, column: exp.Column
    ) -> list[tuple[exp.Column, int | None]]:
        """For an ORDER BY term that names an output, each column of the output's expression with
        the place of the column the term was written with that reads the same, if any.

        In a SELECT that groups, qualify writes the output's name in place of an ORDER BY term
        equal to an output's expression, so the term's columns are those of the expression, in
        the same order. A term written as a column of the output's name reads that column when it
        is a whole output. A term written as an output's own name, or as its position, reads no
        column.
        """
        ordered = column.parent
        projected = _projections(scope, column.name)
        if not isinstance(ordered, exp.Ordered) or projected is None or len(projected) != 1:
            return []
        (projection,) = projected
        columns = list(projection.find_all(exp.Column))
        position = column.meta.get(_WRITTEN_AT)
        if position is None:
            places = ordered.meta.get(_WRITTEN_ORDER_AT)
            if places == []:
                return []
            if places is None or len(places) != len(columns):
                return [(inner, None) for inner in columns]
            return list(zip(columns, places, strict=True))
        written = column.meta.get(_WRITTEN_COLUMN, "")
        if isinstance(projection, exp.Column) and written.lower() == projection.name.lower():
            return [(projection, position)]
        return []

    def _date_swaps(self) -> tuple[DateSwap, ...]:
        """The date calls grouped into `DateSwap`s, in the order of their first calls.

        Calls that a grouping SELECT ties (`_tied_dates`) are one group; a call whose fragment
        holds another's, as a comparison with a subquery does, is not tied to it. A group is
        swapped where its references stand when every reference in it and in its ties is written
        as a served table's column; otherwise its columns are swapped in every use, and the
        groups that swap the same columns that way are one.
        """
        keys = list(self.calls["date"])
        parents = list(range(len(keys)))

        def root(index: int) -> int:
            while parents[index] != index:
                index = parents[index]
            return index

        owners: dict[int, list[int]] = {}
        for index, key in enumerate(keys):
            for read in self.date_reads[key][0]:
                owners.setdefault(read.position, []).append(index)
        touched_ties: list[tuple[int, list[ColumnRead], bool]] = []
        for reads, complete in self.tied_reads:
            touched = [index for read in reads for index in owners.get(read.position, [])]
            for index in touched[1:]:
                parents[root(index)] = root(touched[0])
            if touched:
                touched_ties.append((touched[0], reads, complete))
        groups: dict[int, list[int]] = {}
        for index in range(len(keys)):
            groups.setdefault(root(index), []).append(index)
        tied: dict[int, list[ColumnRead]] = {}
        incomplete: set[int] = set()
        for index, reads, complete in touched_ties:
            tied.setdefault(root(index), []).extend(reads)
            if not complete:
                incomplete.add(root(index))
        swaps: list[DateSwap] = []
        everywhere: dict[tuple[str, ...], int] = {}
        every_parse = {parse.position: parse for parse in self._date_parses()}
        for group, indexes in groups.items():
            calls = tuple(keys[index][0] for index in indexes)
            dates = {column for call in calls for column in call.columns}
            columns = tuple(sorted(dates & self.profile.dates))
            if group not in incomplete and all(self.date_reads[keys[i]][1] for i in indexes):
                found = [read for index in indexes for read in self.date_reads[keys[index]][0]]
                unique = {read.position: read for read in [*found, *tied.get(group, [])]}
                parses = tuple(p for p in every_parse.values() if p.read_at in unique)
                swaps.append(DateSwap(calls, columns, tuple(unique.values()), parses))
            elif columns in everywhere:
                shared = swaps[everywhere[columns]]
                swaps[everywhere[columns]] = DateSwap(
                    (*shared.calls, *calls), columns, None, shared.parses
                )
            else:
                everywhere[columns] = len(swaps)
                parses = tuple(p for p in every_parse.values() if p.column in columns)
                swaps.append(DateSwap(calls, columns, None, parses))
        return tuple(swaps)

    def _unmodelled(self, scope: Scope) -> None:
        """Report whole, as not extracted, the clauses no kind of call describes.

        A PIVOT or UNPIVOT names the pivoted source's columns and its own outputs in one clause,
        which the column resolution here does not model, so no call is read inside it but code
        meanings (`_code_meanings`), whose columns name the pivoted source's columns. A
        TABLESAMPLE reads part of a source's rows. A LATERAL VIEW OUTER keeps a row, with NULL
        for the element, for each row whose array is empty or NULL, which a LATERAL VIEW drops.
        """
        for clause in find_all_in_scope(scope.expression, exp.Pivot, exp.TableSample):
            self._unattributed(clause)
        for lateral in find_all_in_scope(scope.expression, exp.Lateral):
            if lateral.args.get("outer"):
                self._unattributed(lateral)

    # Fan-out: whether the rows an aggregate reads can repeat, and whose rows they are

    def _counted_tables(self, scope: Scope) -> set[str]:
        """The served tables whose rows a scope reads (see `Call.tables`)."""
        expression = scope.expression
        if isinstance(expression, exp.SetOperation):
            branches = _row_branches(scope)
            return set().union(*(self._passed_tables(branch) for branch in branches))
        if not isinstance(expression, exp.Select):
            return set()
        filtering = {
            id(join.this)
            for join in find_all_in_scope(expression, exp.Join)
            if join.is_semi_or_anti_join
        }
        tables: set[str] = set()
        for node in _sources(expression):
            if _pivoted(node):
                # A PIVOT returns a row per group of the rows it reads.
                continue
            source = _source(scope, node)
            if isinstance(source, exp.Table) and id(node) not in filtering:
                name = self.schema.table_name(source.name)
                if name is not None:
                    tables.add(name)
            elif isinstance(source, Scope) and id(node) not in filtering:
                tables |= self._passed_tables(source)
        return tables

    def _passed_tables(self, scope: Scope) -> set[str]:
        """The served tables whose rows a CTE, subquery or branch returns as it read them."""
        expression = scope.expression
        if isinstance(expression, exp.Select) and _groups(expression):
            return set()
        if isinstance(expression, exp.SetOperation) and expression.args.get("distinct"):
            return set()
        return self._counted_tables(scope)

    def _input_fans_out(self, scope: Scope) -> bool:
        """Whether the rows a scope reads can repeat through its joins, laterals or sources."""
        select = scope.expression
        if not isinstance(select, exp.Select):
            return False
        if select.args.get("laterals"):
            return True
        joins = list(find_all_in_scope(select, exp.Join))
        if any(self._join_fans_out(scope, select, join) for join in joins):
            return True
        from_ = select.args.get("from_")
        nodes = [from_.this] if from_ else []
        nodes += [join.this for join in joins if not join.is_semi_or_anti_join]
        # An UNPIVOT returns one row per source row for each column it unpivots.
        pivots = [pivot for node in nodes for pivot in node.args.get("pivots") or []]
        if any(pivot.args.get("unpivot") for pivot in pivots):
            return True
        for node in nodes:
            # A PIVOT returns a row per group, so the rows of its source cannot repeat in it.
            source = None if _pivoted(node) else _source(scope, node)
            if isinstance(source, Scope) and self._output_fans_out(source):
                return True
        return False

    def _output_fans_out(self, scope: Scope) -> bool:
        """Whether the rows a scope returns can repeat what it read. Grouping restarts the count,
        as removing duplicates does, but an explode in the select list returns a row per element
        after any grouping. INTERSECT ALL returns a row as often as the branch that holds it
        least often, so its rows repeat only when every branch's do."""
        expression = scope.expression
        if isinstance(expression, exp.Lateral):
            return True
        if isinstance(expression, exp.SetOperation):
            if expression.args.get("distinct"):
                return False
            branches = [self._output_fans_out(branch) for branch in _row_branches(scope)]
            return all(branches) if isinstance(expression, exp.Intersect) else any(branches)
        if not isinstance(expression, exp.Select):
            return False
        if any(
            projection.find(exp.Explode, exp.Posexplode) for projection in expression.expressions
        ):
            return True
        if _groups(expression):
            return False
        return self._input_fans_out(scope)

    def _join_fans_out(self, scope: Scope, select: exp.Select, join: exp.Join) -> bool:
        """Whether a join can repeat the rows of a side it keeps (see `Call.fanned_out`).

        An inner or LEFT join repeats the rows before it unless the joined source is unique on
        a key. A RIGHT join repeats the joined source's rows unless the one source before it is
        unique on a key; when several sources come before it, their joined rows may repeat a
        key whatever the profile says. A FULL join needs both.

        The join's conditions are its ON and the WHERE links that belong to it (`_join_links`).
        A key is a bare column that `=` equates with a key of the other side, both of one type, so
        neither is converted to compare them: a cast of text to a number can make two distinct
        strings equal ('1' and '01'). `<=>` is no key, since it matches every row whose column
        is NULL.
        """
        if join.is_semi_or_anti_join:
            return False
        joined = _source_name(join.this)
        on = join.args.get("on")
        conditions = _conjuncts(on) if on is not None else []
        conditions += _join_links(select).get(id(join), [])
        names = [_source_name(source) for source in _sources(select)]
        written_with_using = bool(join.meta.get(_WRITTEN_WITH_USING))
        keys: dict[str, list[str]] = {}
        for condition in conditions:
            link = _link(condition, set(names), written_with_using)
            if link is None or not isinstance(condition, exp.EQ) or joined not in link.sources:
                continue
            sides = (condition.this.unnest(), condition.expression.unnest())
            if not _same_type(*sides):
                continue
            for side in sides:
                if isinstance(side, exp.Column):
                    keys.setdefault(side.table, []).append(side.name)
        side = join.text("side").upper()
        must_be_unique = [] if side == "RIGHT" else [joined]
        if side in ("RIGHT", "FULL"):
            before = names[: names.index(joined)] if joined in names else []
            if len(before) != 1:
                return True
            must_be_unique += before
        return not all(self._unique_key(scope, name, keys.get(name, [])) for name in must_be_unique)

    def _unique_key(self, scope: Scope, name: str, keys: list[str]) -> bool:
        """Whether one of `keys` identifies one row of the source `name` names in `scope`."""
        source = scope.sources.get(name)
        return source is not None and any(self._unique_on(source, key) for key in keys)

    def _unique_on(self, source: exp.Table | Scope, name: str) -> bool:
        """Whether `name` identifies one row of a source, per the profile or the source's shape."""
        if isinstance(source, exp.Table):
            origin = self._source_origin(source, name)
            return origin is not None and origin.column in self.profile.unique
        select = source.expression
        if not isinstance(select, exp.Select):
            return False
        projected = _projections(source, name)
        if projected is None or len(projected) != 1:
            return False
        (expression,) = projected
        group = select.args.get("group")
        if group is not None:
            # GROUPING SETS, CUBE and ROLLUP can return a group more than once.
            several = any(group.args.get(arg) for arg in ("grouping_sets", "cube", "rollup"))
            return not several and group.expressions == [expression]
        if select.args.get("distinct"):
            return len(select.expressions) == 1
        if select.args.get("joins") or select.args.get("laterals"):
            return False
        if not isinstance(expression, exp.Column):
            return False
        inner = source.sources.get(expression.table)
        return inner is not None and self._unique_on(inner, expression.name)

    # Resolving columns to their source columns

    def _origin(self, column: exp.Column) -> _Origin | None:
        key = id(column)
        if key not in self.origins:
            self.origins[key] = None  # a reference back to itself resolves to nothing
            self.origins[key] = self._resolve(column)
        return self.origins[key]

    def _resolve(self, column: exp.Column) -> _Origin | None:
        scope = self.owners.get(id(column))
        if scope is None:
            return None
        if not column.table:
            # qualify leaves a reference to an output name in ORDER BY unqualified; anything else
            # unqualified is ambiguous or unknown.
            order = column.find_ancestor(exp.Order, exp.Select)
            if isinstance(order, exp.Order) and order.parent is scope.expression:
                projected = _projections(scope, column.name)
                return None if projected is None else self._projected_origin(projected)
            return None
        source = _find_source(scope, column.table)
        return None if source is None else self._source_origin(source, column.name)

    def _source_origin(self, source: exp.Table | Scope, name: str) -> _Origin | None:
        if isinstance(source, exp.Table):
            table = self.schema.table_name(source.name)
            column = table and self.schema.column_name(table, name)
            if not column:
                return None
            columns = frozenset({f"{table}.{column}"})
            return _Origin(columns, direct=True, carried=columns)
        lateral = source.expression
        if isinstance(lateral, exp.Lateral):
            # Every column of a LATERAL VIEW comes from the expression it explodes.
            exploded = self._fragment_origin(lateral.this)
            position = lateral.alias_column_names[:1] == [name]
            if exploded is not None and isinstance(lateral.this, exp.Posexplode) and position:
                # The position counts the array's elements; no element's value reaches it.
                return _Origin(exploded.columns, direct=False, carried=frozenset())
            return exploded
        if isinstance(source.expression, exp.Values):
            # The values are written into the query; no source column backs them.
            known = name in source.expression.alias_column_names
            return _Origin(frozenset(), direct=False, carried=frozenset()) if known else None
        projected = _projections(source, name)
        return None if projected is None else self._projected_origin(projected)

    def _projected_origin(self, projected: list[exp.Expr]) -> _Origin | None:
        origins = [
            self._origin(expression)
            if isinstance(expression, exp.Column)
            else self._fragment_origin(expression)
            for expression in projected
        ]
        if any(origin is None for origin in origins):
            return None
        columns = frozenset().union(*(o.columns for o in origins if o is not None))
        carried = frozenset().union(*(o.carried for o in origins if o is not None))
        direct = all(o is not None and o.direct for o in origins)
        return _Origin(columns, direct=direct, carried=carried)

    def _fragment_origin(self, fragment: exp.Expr) -> _Origin | None:
        """The source columns of every column in a fragment, or None if one cannot be resolved.

        A column in the condition of a CASE WHEN or IF chooses the fragment's value without
        reaching it, so the columns it carries are not carried by the fragment. A column in an
        output that a query inside the fragment selects and nothing reads is left out (see
        `_unread_output`).
        """
        columns: set[str] = set()
        carried: set[str] = set()
        for column in fragment.find_all(exp.Column):
            if self._unread_output(column, fragment):
                continue
            origin = self._origin(column)
            if origin is None:
                return None
            columns |= origin.columns
            if not _in_condition(column, fragment):
                carried |= origin.carried
        return _Origin(frozenset(columns), direct=False, carried=frozenset(carried))

    def _unread_output(self, column: exp.Column, fragment: exp.Expr) -> bool:
        """Whether a column sits in an output of a query inside `fragment` that only a column
        naming the output reads.

        The outputs of a CTE and a derived table (or a branch of one, through UNION ALL) are read
        by name, and a column that names one rests on the output's own columns (`_origin`); the
        outputs of the query of EXISTS are not read at all. An output still decides which rows
        such a query returns when it explodes, or when the query removes duplicates, groups by
        all its outputs, or is a branch of a set operation other than UNION ALL.
        """
        node: exp.Expr = column
        while node is not fragment and node.parent is not None:
            select = node.parent
            if (
                isinstance(select, exp.Select)
                and select is not fragment
                and node.arg_key == "expressions"
                and node.find(exp.Explode, exp.Posexplode) is None
                and not select.args.get("distinct")
                and not (select.args.get("group") and select.args["group"].args.get("all"))
                and _outputs_read_by_name(self.query_scopes[id(select)])
            ):
                return True
            node = select
        return False

    # Output

    def _render(self, fragment: exp.Expr) -> str:
        """The fragment as Databricks SQL, each source column passed through as table.COLUMN.

        Such a column keeps the query's qualifier instead when the qualifier names a source
        inside the fragment (a subquery's own FROM), or when the fragment reaches the column's
        table through more than one qualifier (a self-join), so that the rendered SQL still
        reads as one query. It is then written with the schema's spelling of the column name,
        unless a CTE or subquery renamed the column: the qualifier reads it by the new name, as
        written. Any other column keeps the name it was written with.

        The names qualify made are left out, so the fragment reads as the query wrote it: the
        aliases qualify gives tables, unnamed subqueries, VALUES and outputs, the qualifiers that
        name them, and the catalog and schema of a served table, kept only where a CTE has the
        table's name. An alias qualify renamed gets its written name back, the stars of a select
        list written with one are written so again, and an ORDER BY that named an unnamed output
        by its position does so again. The ON qualify writes for a join written with USING or
        NATURAL is written as USING with the columns it joins on when it names a source by a name
        qualify made, since its two sides would read alike without that name.
        """
        rendered = fragment.copy()
        pairs = list(zip(fragment.walk(), rendered.walk(), strict=True))
        columns = [
            (original, copied) for original, copied in pairs if isinstance(original, exp.Column)
        ]
        sources: dict[int, tuple[str, str]] = {}
        qualifiers: dict[str, set[str]] = {}
        for original, _ in columns:
            origin = self._origin(original)
            source = None if origin is None else origin.column
            if source is not None:
                table, name = source.split(".")
                sources[id(original)] = (table, name)
                qualifiers.setdefault(table, set()).add(original.table)
        made_qualifier_left_out = False
        for original, copied in columns:
            if id(original) in sources:
                table, name = sources[id(original)]
                if len(qualifiers[table]) > 1 or self._bound_inside(original, fragment):
                    table = original.table
                    if name.lower() != original.name.lower():
                        name = _written_column(original)
                qualifier = self._written_qualifier(table)
                made_qualifier_left_out |= qualifier is None
                replacement = exp.column(name, qualifier)
            elif (position := _output_position(original)) is not None:
                replacement = exp.Literal.number(position)
            elif original.table and self._written_qualifier(original.table) is None:
                made_qualifier_left_out = True
                replacement = exp.column(_written_column(original))
            else:
                written = original.meta.get(_WRITTEN_COLUMN)
                if written is not None:
                    copied.set("this", exp.to_identifier(written))
                continue
            if copied is rendered:
                rendered = replacement
            else:
                copied.replace(replacement)
        for original, copied in pairs:
            written = original.meta.get(_WRITTEN_NAME)
            if isinstance(original, exp.Alias) and written is None:
                copied.replace(copied.this)
            elif isinstance(original, exp.Alias) and written != copied.alias:
                copied.set("alias", exp.to_identifier(written))
            elif isinstance(original, exp.TableAlias):
                written_alias = original.meta.get(_WRITTEN_TABLE_ALIAS)
                copied.replace(None if written_alias is None else written_alias.copy())
            elif isinstance(copied, exp.Table) and copied.name.lower() not in self.cte_names:
                copied.set("catalog", None)
                copied.set("db", None)
        # Last, as it replaces whole select lists the passes above walk into: each star is put
        # back in place of the projections qualify expanded it into, and the projections written
        # beside it keep their place, rendered as above.
        for original, copied in pairs:
            written_selects = original.meta.get(_WRITTEN_SELECTS)
            if written_selects is not None:
                written = iter(
                    rendered_projection
                    for projection, rendered_projection in zip(
                        original.expressions, copied.expressions, strict=True
                    )
                    if _written_projection(projection)
                )
                copied.set(
                    "expressions",
                    [next(written) if star is None else star.copy() for star in written_selects],
                )
        if isinstance(rendered, exp.Pivot):
            # A PIVOT's name names the source it makes, not the clause.
            rendered.set("alias", None)
        if made_qualifier_left_out and _in_using_on(fragment):
            # qualify writes each equality of such an ON with the joined source's column on the
            # right.
            joined = [equality.expression for equality in _conjuncts(rendered)]
            return f"USING ({', '.join(_sql(column) for column in joined)})"
        return _sql(rendered)

    def _written_qualifier(self, name: str) -> str | None:
        """A column qualifier as rendered: None when qualify made the name it qualifies by."""
        return name if name.lower() in self.written_names else None

    def _bound_inside(self, column: exp.Column, fragment: exp.Expr) -> bool:
        """Whether the source a column's qualifier names is declared inside the fragment."""
        scope = self.owners.get(id(column))
        binding = None if scope is None else _binding_scope(scope, column.table)
        if binding is None:
            return False
        declared = binding.expression
        return declared is fragment or any(node is fragment for node in _ancestors(declared))

    def _add(self, call: Call, fragment: exp.Expr) -> tuple[Call, tuple[_Read, ...]]:
        """Add a call unless it was added already from a fragment whose columns read the same.

        The rendered SQL names a column of a CTE or subquery by its output name, and leaves out
        the names qualify gave unnamed sources, so two equal calls can read different values: the
        same condition on two unnamed subqueries that compute the output differently. Two equal
        calls are one only when each column of one fragment reads what the column in its place
        in the other reads (`_reads`), however the query spells their qualifiers. A code meaning
        names its source column and value, so two equal ones are one wherever they were read.
        Returns the call's key in `calls`.
        """
        if call.kind == "code meaning":
            reads: tuple[_Read, ...] = ()
        else:
            reads = tuple(self._reads(column) for column in fragment.find_all(exp.Column))
        self.calls[call.kind].setdefault((call, reads), call)
        return call, reads

    def _reads(self, column: exp.Column) -> _Read:
        """What a column reads: the source column it passes through unchanged, by name, or else
        the nodes that compute it, by identity."""
        origin = self._origin(column)
        if origin is not None and origin.column is not None:
            return origin.column
        source = self._column_source(column)
        if isinstance(source, Scope):
            projected = _projections(source, column.name)
            return tuple(id(node) for node in projected or [source.expression])
        return (id(column),)

    def _unattributed(self, fragment: exp.Expr) -> None:
        self.unattributed.add(id(fragment))
        self.not_extracted.append(self._render(fragment))

    @staticmethod
    def _sorted(origin: _Origin) -> tuple[str, ...]:
        return tuple(sorted(origin.columns))


def _in_pairs(comparison: exp.In) -> list[tuple[exp.Expr, exp.Expr]]:
    """Each value an IN list compares with each expression on its left, position by position.

    The left side is one expression or a tuple; the list is values, tuples, or one VALUES. In a
    PIVOT's FOR, a value or tuple can have an alias, which names the output it makes.
    """
    left = comparison.this
    targets = left.expressions if isinstance(left, exp.Tuple) else [left]
    rows = comparison.expressions
    if len(rows) == 1 and isinstance(rows[0], exp.Values):
        rows = rows[0].expressions
    pairs: list[tuple[exp.Expr, exp.Expr]] = []
    for row in rows:
        if isinstance(row, exp.PivotAlias):
            row = row.this
        values = row.expressions if isinstance(row, exp.Tuple) else [row]
        if len(values) == len(targets):
            pairs += zip(targets, values, strict=True)
    return pairs


def _value_branches(expression: exp.Expr) -> list[exp.Expr] | None:
    """The expressions whose values an expression returns as they are: each THEN and the ELSE of
    a CASE, both values of an IF, each argument of a COALESCE, and each element of an array
    written as `array(...)` that explode returns a row for. None for any other expression."""
    if isinstance(expression, exp.Case):
        branches = [when.args.get("true") for when in expression.args["ifs"]]
        branches.append(expression.args.get("default"))
    elif isinstance(expression, exp.If):
        branches = [expression.args.get("true"), expression.args.get("false")]
    elif isinstance(expression, exp.Coalesce):
        branches = [expression.this, *expression.expressions]
    elif type(expression) is exp.Explode:
        array = expression.this
        branches = list(array.expressions) if isinstance(array, exp.Array) else []
    else:
        return None
    return [branch for branch in branches if branch is not None]


def _lambda_of(variable: exp.Identifier) -> exp.Lambda | None:
    """The lambda whose parameters name a variable used in its body, if it is one."""
    for ancestor in _ancestors(variable):
        if not isinstance(ancestor, exp.Lambda) or variable.parent is ancestor:
            continue
        if any(parameter.name == variable.name for parameter in ancestor.expressions):
            return ancestor
    return None


def _exact_pattern(like: exp.Like | exp.ILike) -> bool:
    """Whether a LIKE or ILIKE pattern matches only the text it spells (ILIKE in any case): a
    string with no wildcard (`%` or `_`) and no escape character, which is `\\` unless ESCAPE
    names another."""
    pattern = like.expression
    if not (isinstance(pattern, exp.Literal) and pattern.is_string):
        return False
    escape = like.parent.expression if isinstance(like.parent, exp.Escape) else None
    special = ("%", "_", "\\" if escape is None else escape.name)
    return not any(character in pattern.name for character in special)


def _find_source(scope: Scope, name: str) -> exp.Table | Scope | None:
    """The source a column's table qualifier names, looking outward from a correlated subquery.

    As in `_source`, a table that names a CTE read with a PIVOT or UNPIVOT is looked up among the
    CTEs: the columns of the clause name the CTE's columns.
    """
    binding = _binding_scope(scope, name)
    if binding is None:
        return None
    source = binding.sources[name]
    if isinstance(source, exp.Table) and source.args.get("pivots"):
        return binding.cte_sources.get(source.name, source)
    return source


def _binding_scope(scope: Scope, name: str) -> Scope | None:
    """The scope that declares the source a column's table qualifier names."""
    current: Scope | None = scope
    while current is not None:
        if name in current.sources:
            return current
        current = current.parent if current.can_be_correlated else None
    return None


def _projections(scope: Scope, name: str) -> list[exp.Expr] | None:
    """The expressions a scope selects under an output name; one per branch of a set operation."""
    expression = scope.expression
    if not isinstance(expression, exp.Query):
        return None
    names = expression.named_selects
    if name not in names:
        return None
    return _projections_at(scope, names.index(name))


def _projections_at(scope: Scope, index: int) -> list[exp.Expr] | None:
    expression = scope.expression
    if isinstance(expression, exp.SetOperation):
        projected: list[exp.Expr] = []
        for branch in scope.set_operation_scopes:
            branch_projected = _projections_at(branch, index)
            if branch_projected is None:
                return None
            projected += branch_projected
        return projected
    if isinstance(expression, exp.Select) and index < len(expression.expressions):
        return [expression.expressions[index].unalias()]
    return None


def _output_position(column: exp.Column) -> int | None:
    """The position of the output an ORDER BY column names, when qualify named that output.

    qualify writes ORDER BY 2 as a reference to the second output's name, and names an output
    that is an unnamed expression `_col_1` (`_made_output_names`); a set operation's outputs are
    those of its first branch.
    """
    order = column.parent.parent if isinstance(column.parent, exp.Ordered) else None
    query = order.parent if isinstance(order, exp.Order) else None
    if column.table or not isinstance(query, exp.Query):
        return None
    made = _made_output_names(query)
    return made.index(column.name) + 1 if column.name in made else None


def _made_output_names(query: exp.Query) -> list[str | None]:
    """The name qualify gave each output of a query that is an unnamed expression, in place;
    None for any other output. Inside the query, Databricks names such an output by its SQL
    text; outside it, by that text, or by the name the alias of its subquery or CTE lists for
    it, which qualify moves onto the output."""
    return [
        projection.alias
        if isinstance(projection, exp.Alias)
        and _WRITTEN_NAME not in projection.meta
        and not projection.this.output_name
        else None
        for projection in query.selects
    ]


def _listed_names(query: exp.Query) -> set[str]:
    """The column names the written alias of a subquery or CTE lists, lower-cased."""
    alias = query.parent.args.get("alias") if query.parent is not None else None
    written = alias.meta.get(_WRITTEN_TABLE_ALIAS) if isinstance(alias, exp.TableAlias) else None
    return {column.name.lower() for column in written.columns} if written is not None else set()


def _written_column(column: exp.Column) -> str:
    """A column's name as written; a column qualify made is named as qualify named it."""
    return column.meta.get(_WRITTEN_COLUMN, column.name)


def _written_projection(projection: exp.Expr) -> bool:
    """Whether a projection of a starred select list was written, not expanded from a star; qualify
    may have put a written one inside an alias of its own."""
    return _WRITTEN_PROJECTION in projection.meta or (
        isinstance(projection, exp.Alias) and _WRITTEN_PROJECTION in projection.this.meta
    )


def _in_using_on(fragment: exp.Expr) -> bool:
    """Whether a fragment is, or is part of, the ON qualify wrote for a join written with USING or
    NATURAL."""
    node = fragment
    while node.parent is not None and not isinstance(node.parent, exp.Join):
        node = node.parent
    join = node.parent
    return (
        isinstance(join, exp.Join)
        and node.arg_key == "on"
        and bool(join.meta.get(_WRITTEN_WITH_USING))
    )


def _join_type(join: exp.Join) -> str:
    side, kind = join.text("side").lower(), join.text("kind").lower()
    if kind in ("semi", "anti") and not side:
        # Databricks reads SEMI JOIN and ANTI JOIN as LEFT SEMI JOIN and LEFT ANTI JOIN.
        side = "left"
    words = [side, kind]
    return " ".join(word for word in words if word and word not in ("inner", "outer")) or "inner"


def _in_condition(column: exp.Column, fragment: exp.Expr) -> bool:
    """Whether a column inside `fragment` sits in the condition of a CASE WHEN or IF there."""
    node: exp.Expr = column
    while node is not fragment and node.parent is not None:
        if isinstance(node.parent, exp.If) and node.arg_key == "this":
            return True
        node = node.parent
    return False


def _groups(select: exp.Select) -> bool:
    """Whether a SELECT returns a row per group of the rows it reads, not a row per row read.

    It does with GROUP BY, DISTINCT or HAVING (which without GROUP BY makes all the rows one
    group), or with an aggregate that is not the function a window computes: in
    `sum(count(*)) OVER ()`, `count(*)` groups the rows and `sum` is computed over the groups. An
    aggregate inside a PIVOT belongs to the PIVOT's source, not to the SELECT.
    """
    if any(select.args.get(arg) for arg in ("group", "distinct", "having")):
        return True
    return any(
        not _windowed(aggregate) and not _in_pivot(aggregate)
        for aggregate in find_all_in_scope(select, exp.AggFunc)
    )


def _clause(node: exp.Expr, select: exp.Select) -> str | None:
    """The argument of `select` a node inside it sits in: `expressions`, `where`, `group` and
    so on."""
    while node.parent is not None and node.parent is not select:
        node = node.parent
    return node.arg_key if node.parent is select else None


def _in_aggregate(node: exp.Expr, select: exp.Select) -> bool:
    """Whether a node inside `select` is the argument of an aggregate that groups its rows, not
    one a window computes, nor GROUPING, which names a grouping column."""
    current = node.parent
    while current is not None and current is not select:
        if (
            isinstance(current, exp.AggFunc)
            and not isinstance(current, exp.Grouping | exp.GroupingId)
            and not _windowed(current)
        ):
            return True
        current = current.parent
    return False


def _windowed(aggregate: exp.Expr) -> bool:
    """Whether an aggregate is the function a window computes, through FILTER and the like."""
    node = aggregate
    while isinstance(node.parent, _AGGREGATE_WRAPPERS) and node.arg_key == "this":
        node = node.parent
        if isinstance(node, exp.Window):
            return True
    return False


def _pivoted(source: exp.Expr) -> bool:
    """Whether a source has a PIVOT, which returns a row per group; an UNPIVOT does not count."""
    return any(not pivot.args.get("unpivot") for pivot in source.args.get("pivots") or [])


def _source(scope: Scope, node: exp.Expr) -> exp.Table | Scope | None:
    """The source a FROM or join target of a scope's SELECT reads.

    sqlglot gives a CTE read with a PIVOT or UNPIVOT as a table of the CTE's name, so such a table
    is looked up among the CTEs.
    """
    source = scope.sources.get(node.alias_or_name)
    if isinstance(source, exp.Table) and node.args.get("pivots"):
        return scope.cte_sources.get(source.name, source)
    return source


def _outputs_read_by_name(scope: Scope) -> bool:
    """Whether a query's outputs are read only where a column names them, or not at all: those
    of a CTE, a derived table and a branch of one through UNION ALL, and those of the query of
    EXISTS (see `_Extractor._unread_output`)."""
    while scope.is_set_operation and scope.parent is not None:
        operation = scope.parent.expression
        if not isinstance(operation, exp.Union) or operation.args.get("distinct"):
            return False
        scope = scope.parent
    return scope.is_cte or scope.is_derived_table or isinstance(scope.expression.parent, exp.Exists)


def _row_branches(scope: Scope) -> list[Scope]:
    """The branches whose rows a set operation returns: EXCEPT returns its first branch's rows,
    and the second only removes some of them."""
    branches = scope.set_operation_scopes
    return branches[:1] if isinstance(scope.expression, exp.Except) else branches


def _in_pivot(node: exp.Expr) -> bool:
    return any(isinstance(ancestor, exp.Pivot) for ancestor in _ancestors(node))


def _ancestors(node: exp.Expr) -> list[exp.Expr]:
    ancestors: list[exp.Expr] = []
    while node.parent is not None:
        node = node.parent
        ancestors.append(node)
    return ancestors
