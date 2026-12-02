"""Reading an agent's SQL: the statement check, the executed SQL, and the calls a query makes.

`check_statement` parses the SQL and refuses anything that is not one read query over the served
tables. `executed_sql` regenerates a checked tree with every table fully qualified, so the
warehouse resolves exactly the names that were checked. `extract_calls` lists the judgment calls
the query makes (filters, code meanings, joins, date handling, counting), read from the parsed
tree only.
"""

import re
from collections.abc import Mapping
from dataclasses import dataclass
from itertools import pairwise
from typing import Literal, get_args

from sqlglot import exp
from sqlglot.dialects.dialect import Dialect
from sqlglot.errors import OptimizeError
from sqlglot.optimizer.annotate_types import annotate_types
from sqlglot.optimizer.qualify import qualify
from sqlglot.optimizer.scope import Scope, find_all_in_scope, traverse_scope
from sqlglot.tokenizer_core import Token, TokenType

DIALECT = "databricks"


@dataclass(frozen=True)
class Schema:
    """The tables the gate serves: one catalog and schema, and each table's column names."""

    catalog: str
    schema: str
    tables: Mapping[str, tuple[str, ...]]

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
    own qualifier is needed to read it: a self-join's two sides, or a subquery's own sources. The
    other fields belong to one kind each.
    """

    kind: CallKind
    columns: tuple[str, ...]
    sql: str
    join_type: str | None = None
    """For a join: `inner`, `left`, `right`, `full`, `left semi`, `left anti`."""
    value: str | None = None
    """For a code meaning: the code value compared with the coded column."""
    fanned_out: bool | None = None
    """For counting: whether a join, LATERAL VIEW or UNPIVOT can repeat the rows it reads."""


@dataclass(frozen=True)
class Extraction:
    """The calls a query makes, and the fragments no call could be attributed to."""

    calls: tuple[Call, ...]
    not_extracted: tuple[str, ...]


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
        _check_query(tree, tokens, schema)
        # The tree must also regenerate as the executed SQL, which recurses deeper than parsing.
        executed = executed_sql(tree, schema)
    except RecursionError as error:
        raise Refused("the query is nested too deeply to check; flatten its subqueries") from error
    # Spark can replace ${name} anywhere in the SQL text, strings and quoted names included,
    # before parsing it. The executed SQL is read too, because an escape such as '$\{x}' or
    # '${x}' is written there as ${x}.
    if "${" in sql or "${" in executed:
        raise Refused(
            "${...} is variable substitution, which the warehouse can apply before parsing; "
            "remove it, from strings and quoted names too"
        )
    return tree


def _check_query(tree: exp.Query, tokens: list[Token], schema: Schema) -> None:
    """Raise `Refused` unless a parsed SELECT reads only served tables, as one read query."""
    _check_nodes(tree)
    _check_cte_names(tree)
    try:
        tables = _schema_table_references(tree)
    except OptimizeError as error:
        raise Refused(f"the query's structure cannot be read: {error}") from error
    for table in tables:
        _served_table(table, schema)
    _check_sources(tree)
    _check_joins(tree, tokens, schema)


def executed_sql(tree: exp.Query, schema: Schema) -> str:
    """The SQL to run for a checked tree, with every served table as catalog.schema.table."""
    executed = tree.copy()
    for table in _schema_table_references(executed):
        table.set("this", exp.to_identifier(_served_table(table, schema)))
        table.set("db", exp.to_identifier(schema.schema))
        table.set("catalog", exp.to_identifier(schema.catalog))
    return executed.sql(dialect=DIALECT, comments=False)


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
        return Extraction(calls=(), not_extracted=(tree.sql(dialect=DIALECT, comments=False),))
    return _Extractor(schema, profile, scopes).run()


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
        raise Refused(
            f"{table.this.sql(dialect=DIALECT)} is not a table; read the tables in {served}"
        )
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
            raise Refused(f"{node.sql(dialect=DIALECT)} is not a built-in function")
        if isinstance(node, exp.Func):
            _check_function(node)
            continue
        name = (
            _CONSTRUCT_NAMES.get(kind) or re.sub(r"(?<=[a-z])(?=[A-Z])", " ", kind.__name__).lower()
        )
        written = node.sql(dialect=DIALECT)
        if len(written) > 60:
            written = written[:57] + "..."
        raise Refused(f"{name} is not allowed in a query: {written}")


def _check_function(node: exp.Func) -> None:
    if type(node) is exp.Anonymous:
        name = node.name.lower()
        allowed = name in _ALLOWED_ANONYMOUS_FUNCTIONS
    else:
        name = node.sql_name().lower()
        allowed = type(node) in _ALLOWED_FUNCTIONS
    if not allowed:
        raise Refused(f"function {name} is not allowed")


def _check_cte_names(tree: exp.Query) -> None:
    """Refuse a CTE name defined twice, in any WITH.

    The Databricks generator moves every nested WITH up into the statement's own, so the
    executed SQL would hold both definitions in one WITH.
    """
    seen: set[str] = set()
    for cte in tree.find_all(exp.CTE):
        name = cte.alias_or_name.lower()
        if name in seen:
            raise Refused(f"the CTE name {name} is defined twice; give each CTE its own name")
        seen.add(name)


def _check_joins(tree: exp.Query, tokens: list[Token], schema: Schema) -> None:
    """Refuse a query that pairs every row of one source with every row of another."""
    # A comma join and CROSS JOIN parse to the same node, so the written keyword is read from
    # the tokens.
    if any(
        a.token_type == TokenType.CROSS and b.token_type == TokenType.JOIN
        for a, b in pairwise(tokens)
    ):
        raise Refused("CROSS JOIN is not allowed; join on a key with JOIN ... ON")
    if tree.find(exp.Join, exp.Lateral) is None:
        return
    try:
        scopes = traverse_scope(_qualify(tree, schema))
    except OptimizeError as error:
        raise Refused(f"the query's names cannot be resolved: {error}") from error
    for scope in scopes:
        if isinstance(scope.expression, exp.Select):
            _check_linked(scope.expression)


def _check_linked(select: exp.Select) -> None:
    """Refuse a SELECT of a qualified tree whose sources are not all linked to each other.

    The sources (tables, CTEs, subqueries, VALUES and LATERAL VIEWs) are the nodes of a graph.
    Each equality (`=` or `<=>`) between two sources is an edge (see `_link`), found among the
    top-level AND terms of a join's ON (qualify writes USING and NATURAL out as ON) and of WHERE.
    A LATERAL VIEW is linked to the sources its exploded expression reads, or to all of them when
    it explodes a constant. VALUES is data the query wrote, linked only by an equality like any
    other source. A source the first one cannot reach pairs its rows with every row of the
    others.
    """
    sources = _sources(select)
    if len(sources) < 2:
        return
    names = [_source_name(source) for source in sources]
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
    for source in sources:
        if _source_name(source) not in reached:
            raise Refused(
                f"{_describe_source(source)} is not linked to {_describe_source(sources[0])} "
                "by an equality between their columns; join it on a key with "
                "ON <column> = <column>, USING (<column>) or an equality in WHERE"
            )


def _describe_source(source: exp.Expr) -> str:
    if isinstance(source, exp.Lateral):
        return f"LATERAL VIEW {source.alias_or_name}"
    if isinstance(source, exp.Subquery):
        return f"the subquery {source.alias_or_name}"
    if isinstance(source, exp.Values):
        return f"the VALUES list {source.alias_or_name}"
    return source.sql(dialect=DIALECT)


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

    Each side must read columns of exactly one source, and the two sources must differ: a bare
    column, or an expression over one source's columns such as `trim(a.k)` or `CAST(a.k AS INT)`.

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
    """The one source of `names` whose columns a side of an equality reads, if there is one.

    A side holding a subquery reads that subquery's own sources, so it names none of these.
    """
    if side.find(exp.Query) is not None:
        return None
    tables = {column.table for column in side.find_all(exp.Column)}
    if len(tables) != 1:
        return None
    (table,) = tables
    return table if table in names else None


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

    A link belongs to the join of the later of its two sources in the order written, when that
    is an inner join (a comma join, or JOIN without a side). On any other source, the equality
    filters rows the join has already made, so it stays a filter.
    """
    names = [_source_name(source) for source in _sources(select)]
    joins = {_source_name(join.this): join for join in find_all_in_scope(select, exp.Join)}
    links: dict[int, list[exp.Expr]] = {}
    for link in _where_links(select):
        join = joins.get(max(link.sources, key=names.index))
        if join is not None and _is_inner_join(join):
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


def _column_types(schema: Schema) -> dict[str, object]:
    """The schema as sqlglot reads one: every served column is a STRING."""
    return {
        schema.catalog: {
            schema.schema: {
                table: dict.fromkeys(columns, "STRING") for table, columns in schema.tables.items()
            }
        }
    }


def _qualify(tree: exp.Query, schema: Schema) -> exp.Query:
    """A copy of `tree` with every table and column qualified by sqlglot against `schema`.

    Identifiers come back lower-cased, the way Databricks compares them. qualify rewrites a
    USING or NATURAL join as ON; such a join is marked in its `meta` first, so the join check
    can still tell how it was written. `= SOME (SELECT ...)` parses its query bare, which renders
    as `ANY(SELECT ...)` and parses back inside a subquery; it is put in that subquery first, so
    a fragment renders the same from the executed SQL.
    """
    qualified = tree.copy()
    for join in qualified.find_all(exp.Join):
        if join.args.get("using") or join.text("method").upper() == "NATURAL":
            join.meta[_WRITTEN_WITH_USING] = True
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


@dataclass(frozen=True)
class _Origin:
    """Where a column's values come from.

    `direct` when the values pass through unchanged from the source columns: one column, or one
    per branch of a set operation.
    """

    columns: frozenset[str]
    direct: bool

    @property
    def column(self) -> str | None:
        """The one source column whose values these are, unchanged."""
        return next(iter(self.columns)) if self.direct and len(self.columns) == 1 else None


def _date_fragment(column: exp.Column) -> exp.Expr | None:
    """The expression that handles a date column at this reference, if any.

    The column itself when it is grouped (in ROLLUP, CUBE and GROUPING SETS too), sorted,
    clustered or partitioned on; the comparison when it is compared as written, alone or in a
    tuple, with its ESCAPE; otherwise the outermost chain of functions and subscripts around it.
    """
    grouping = column.parent
    while isinstance(grouping, exp.Rollup | exp.Cube | exp.GroupingSets | exp.Tuple | exp.Paren):
        grouping = grouping.parent
    if isinstance(grouping, exp.Group | exp.Ordered | exp.Cluster):
        return column
    parent = column.parent
    if isinstance(parent, exp.Window) and column.arg_key == "partition_by":
        return column
    if isinstance(parent, exp.Tuple) and isinstance(parent.parent, _COMPARISONS):
        parent = parent.parent
    if isinstance(parent, _COMPARISONS):
        return parent.parent if isinstance(parent.parent, exp.Escape) else parent
    node: exp.Expr = column
    while isinstance(node.parent, exp.Func | exp.Bracket) and not isinstance(
        node.parent, exp.Connector
    ):
        node = node.parent
    return None if node is column else node


def _may_hold_a_date(column: exp.Column) -> bool:
    """Whether a column computed from a date column can still hold date text or a date.

    It cannot when sqlglot types its value as a number or a boolean, as for a count of dates.
    """
    kind = column.type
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
        self.origins: dict[int, _Origin | None] = {}
        self.calls: dict[CallKind, list[Call]] = {kind: [] for kind in get_args(CallKind)}
        self.not_extracted: list[str] = []
        self.unattributed: set[int] = set()
        self.join_links: set[int] = set()

    def run(self) -> Extraction:
        for scope in self.scopes:
            # A clause on a source comes before the conditions that read the source.
            self._unmodelled(scope)
            self._joins(scope)
            self._filters(scope)
            self._counting(scope)
            self._dates(scope)
        calls = [call for kind in get_args(CallKind) for call in self.calls[kind]]
        return Extraction(tuple(dict.fromkeys(calls)), tuple(dict.fromkeys(self.not_extracted)))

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
            self._add(Call("join", tuple(sorted(columns)), sql, join_type=join_type))

    def _filters(self, scope: Scope) -> None:
        select = scope.expression
        if not isinstance(select, exp.Select):
            return
        for clause in ("where", "having", "qualify"):
            node = select.args.get(clause)
            if node is not None:
                self._predicates(node.this)

    def _predicates(self, condition: exp.Expr) -> None:
        """A filter call, with its code meanings, for each predicate of a condition."""
        for predicate in _conjuncts(condition):
            if id(predicate) in self.join_links:
                continue
            origin = self._fragment_origin(predicate)
            if origin is None:
                self._unattributed(predicate)
            elif origin.columns:
                self._add(Call("filter", self._sorted(origin), self._render(predicate)))
                self._code_meanings(predicate)

    def _code_meanings(self, predicate: exp.Expr) -> None:
        for comparison in find_all_in_scope(predicate, exp.EQ, exp.NEQ, exp.In):
            if isinstance(comparison, exp.In):
                pairs = _in_pairs(comparison)
            else:
                left, right = comparison.this, comparison.expression
                pairs = [(left, right), (right, left)]
            for column, value in pairs:
                if not (isinstance(column, exp.Column) and isinstance(value, exp.Literal)):
                    continue
                origin = self._origin(column)
                name = None if origin is None else origin.column
                if name is not None and name in self.profile.coded:
                    sql = value.sql(dialect=DIALECT)
                    self._add(Call("code meaning", (name,), sql, value=value.name))

    def _counting(self, scope: Scope) -> None:
        aggregates = [
            node
            for node in find_all_in_scope(scope.expression, exp.AggFunc)
            if type(node) in _AGGREGATES and not _in_pivot(node)
        ]
        if not aggregates:
            return
        fanned_out = self._input_fans_out(scope)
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
                self._add(Call("counting", self._sorted(origin), sql, fanned_out=fanned_out))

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
            if origin.columns & self.profile.dates and (origin.direct or _may_hold_a_date(column)):
                fragment_origin = self._fragment_origin(fragment)
                if fragment_origin is None:
                    self._unattributed(fragment)
                else:
                    self._add(Call("date", self._sorted(fragment_origin), self._render(fragment)))

    def _unmodelled(self, scope: Scope) -> None:
        """Report whole, as not extracted, the clauses no kind of call describes.

        A PIVOT or UNPIVOT names the pivoted source's columns and its own outputs in one clause,
        which the column resolution here does not model, so no call is read inside it. A
        TABLESAMPLE reads part of a source's rows.
        """
        for clause in find_all_in_scope(scope.expression, exp.Pivot, exp.TableSample):
            self._unattributed(clause)

    # Fan-out: whether the rows an aggregate reads can repeat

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
            source = scope.sources.get(_source_name(node))
            if isinstance(source, Scope) and self._output_fans_out(source):
                return True
        return False

    def _output_fans_out(self, scope: Scope) -> bool:
        """Whether the rows a scope returns can repeat what it read. Grouping restarts the count."""
        expression = scope.expression
        if isinstance(expression, exp.Lateral):
            return True
        if isinstance(expression, exp.SetOperation):
            return any(self._output_fans_out(branch) for branch in scope.set_operation_scopes)
        if not isinstance(expression, exp.Select):
            return False
        if expression.args.get("group") or expression.args.get("distinct"):
            return False
        return self._input_fans_out(scope)

    def _join_fans_out(self, scope: Scope, select: exp.Select, join: exp.Join) -> bool:
        """Whether a join can repeat rows: its key is not unique on the joined side.

        A key is a bare column of the joined side that `=` equates with an expression over
        another source, both compared as text: a cast to a number can make two distinct strings
        equal ('1' and '01'). `<=>` is no key, since it matches every row whose column is NULL.
        """
        if join.is_semi_or_anti_join:
            return False
        joined = _source_name(join.this)
        on = join.args.get("on")
        conditions = _conjuncts(on) if on is not None else []
        if _is_inner_join(join):
            conditions += [link.equality for link in _where_links(select) if joined in link.sources]
        names = {_source_name(source) for source in _sources(select)}
        keys: list[str] = []
        for condition in conditions:
            link = _link(condition, names)
            if link is None or not isinstance(condition, exp.EQ) or joined not in link.sources:
                continue
            sides = (condition.this.unnest(), condition.expression.unnest())
            if not all(side.is_type(*exp.DataType.TEXT_TYPES) for side in sides):
                continue
            for side in sides:
                if isinstance(side, exp.Column) and side.table == joined:
                    keys.append(side.name)
        source = scope.sources.get(joined)
        if source is None or not keys:
            return True
        return not any(self._unique_on(source, key) for key in keys)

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
            return _Origin(frozenset({f"{table}.{column}"}), direct=True) if column else None
        if isinstance(source.expression, exp.Lateral):
            # Every column of a LATERAL VIEW comes from the expression it explodes.
            return self._fragment_origin(source.expression.this)
        if isinstance(source.expression, exp.Values):
            # The values are written into the query; no source column backs them.
            known = name in source.expression.alias_column_names
            return _Origin(frozenset(), direct=False) if known else None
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
        return _Origin(columns, direct=all(o is not None and o.direct for o in origins))

    def _fragment_origin(self, fragment: exp.Expr) -> _Origin | None:
        """The source columns of every column in a fragment, or None if one cannot be resolved."""
        columns: set[str] = set()
        for column in fragment.find_all(exp.Column):
            origin = self._origin(column)
            if origin is None:
                return None
            columns |= origin.columns
        return _Origin(frozenset(columns), direct=False)

    # Output

    def _render(self, fragment: exp.Expr) -> str:
        """The fragment as Databricks SQL, each source column passed through as table.COLUMN.

        Such a column keeps the query's qualifier instead, with the schema's column name, when
        the qualifier names a source inside the fragment (a subquery's own FROM), or when the
        fragment reaches the column's table through more than one qualifier (a self-join), so
        that the rendered SQL still reads as one query.
        """
        rendered = fragment.copy()
        pairs = [
            (original, copied)
            for original, copied in zip(fragment.walk(), rendered.walk(), strict=True)
            if isinstance(original, exp.Column)
        ]
        sources: dict[int, tuple[str, str]] = {}
        qualifiers: dict[str, set[str]] = {}
        for original, _ in pairs:
            origin = self._origin(original)
            source = None if origin is None else origin.column
            if source is not None:
                table, name = source.split(".")
                sources[id(original)] = (table, name)
                qualifiers.setdefault(table, set()).add(original.table)
        for original, copied in pairs:
            if id(original) not in sources:
                continue
            table, name = sources[id(original)]
            if len(qualifiers[table]) > 1 or self._bound_inside(original, fragment):
                table = original.table
            replacement = exp.column(name, table)
            if copied is rendered:
                rendered = replacement
            else:
                copied.replace(replacement)
        if isinstance(rendered, exp.Pivot):
            # A PIVOT's name names the source it makes, not the clause.
            rendered.set("alias", None)
        return rendered.sql(dialect=DIALECT, comments=False)

    def _bound_inside(self, column: exp.Column, fragment: exp.Expr) -> bool:
        """Whether the source a column's qualifier names is declared inside the fragment."""
        scope = self.owners.get(id(column))
        binding = None if scope is None else _binding_scope(scope, column.table)
        if binding is None:
            return False
        declared = binding.expression
        return declared is fragment or any(node is fragment for node in _ancestors(declared))

    def _add(self, call: Call) -> None:
        self.calls[call.kind].append(call)

    def _unattributed(self, fragment: exp.Expr) -> None:
        self.unattributed.add(id(fragment))
        self.not_extracted.append(self._render(fragment))

    @staticmethod
    def _sorted(origin: _Origin) -> tuple[str, ...]:
        return tuple(sorted(origin.columns))


def _in_pairs(comparison: exp.In) -> list[tuple[exp.Expr, exp.Expr]]:
    """Each value an IN list compares with each expression on its left, position by position.

    The left side is one expression or a tuple; the list is values, tuples, or one VALUES.
    """
    left = comparison.this
    targets = left.expressions if isinstance(left, exp.Tuple) else [left]
    rows = comparison.expressions
    if len(rows) == 1 and isinstance(rows[0], exp.Values):
        rows = rows[0].expressions
    pairs: list[tuple[exp.Expr, exp.Expr]] = []
    for row in rows:
        values = row.expressions if isinstance(row, exp.Tuple) else [row]
        if len(values) == len(targets):
            pairs += zip(targets, values, strict=True)
    return pairs


def _find_source(scope: Scope, name: str) -> exp.Table | Scope | None:
    """The source a column's table qualifier names, looking outward from a correlated subquery."""
    binding = _binding_scope(scope, name)
    return None if binding is None else binding.sources[name]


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


def _join_type(join: exp.Join) -> str:
    words = [join.text("side").lower(), join.text("kind").lower()]
    return " ".join(word for word in words if word and word not in ("inner", "outer")) or "inner"


def _in_pivot(node: exp.Expr) -> bool:
    return any(isinstance(ancestor, exp.Pivot) for ancestor in _ancestors(node))


def _ancestors(node: exp.Expr) -> list[exp.Expr]:
    ancestors: list[exp.Expr] = []
    while node.parent is not None:
        node = node.parent
        ancestors.append(node)
    return ancestors
