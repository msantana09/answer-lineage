"""Reading an agent's SQL: the statement check, the executed SQL, and the calls a query makes.

`check_statement` parses the SQL and refuses anything that is not one read query over the served
tables. `executed_sql` regenerates a checked tree with every table fully qualified, so the
warehouse resolves exactly the names that were checked. `extract_calls` lists the judgment calls
the query makes (filters, code meanings, joins, date handling, counting), read from the parsed
tree only.
"""

from collections.abc import Mapping
from dataclasses import dataclass
from itertools import pairwise
from typing import Literal, get_args

from sqlglot import exp
from sqlglot.dialects.dialect import Dialect
from sqlglot.errors import OptimizeError, ParseError, TokenError
from sqlglot.optimizer.qualify import qualify
from sqlglot.optimizer.scope import Scope, find_all_in_scope, traverse_scope
from sqlglot.tokenizer_core import TokenType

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
    source column passed through unchanged written as `table.COLUMN`. The other fields belong to
    one kind each.
    """

    kind: CallKind
    columns: tuple[str, ...]
    sql: str
    join_type: str | None = None
    """For a join: `inner`, `left`, `right`, `full`, `left semi`, `left anti`."""
    value: str | None = None
    """For a code meaning: the code value compared with the coded column."""
    fanned_out: bool | None = None
    """For counting: whether a join or LATERAL VIEW can repeat the rows the aggregate reads."""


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


# Statement nodes: a read query never contains one, so any of them anywhere refuses the query.
_STATEMENT_NODES: tuple[type[exp.Expr], ...] = (
    exp.Insert,  # including INSERT OVERWRITE and WITH ... INSERT
    exp.Update,
    exp.Delete,
    exp.Merge,
    exp.Copy,
    exp.Create,  # including CREATE TABLE ... AS SELECT
    exp.Drop,
    exp.Alter,
    exp.TruncateTable,
    exp.Command,  # what sqlglot makes of statements it does not model, e.g. EXECUTE IMMEDIATE
    exp.Set,
    exp.Use,
    exp.Block,
    exp.Execute,
    exp.Declare,
    exp.Transaction,
    exp.Commit,
    exp.Grant,
    exp.Refresh,
    exp.Cache,
    exp.Uncache,
    exp.LoadData,
    exp.Analyze,
    exp.Describe,
    exp.Show,
    exp.Pragma,
    exp.Kill,
    exp.Into,  # SELECT ... INTO a table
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
        # Aggregates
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
        # Window functions
        exp.RowNumber,
        exp.Rank,
        exp.DenseRank,
        exp.Lag,
        exp.Lead,
        exp.Ntile,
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
        exp.TsOrDsAdd,  # date_add, date_sub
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
    except (ParseError, TokenError) as error:
        raise Refused(f"the SQL does not parse: {error}") from error
    if len(statements) != 1:
        raise Refused(f"send exactly one statement; this has {len(statements)}")
    tree = statements[0]
    if not isinstance(tree, exp.Select | exp.SetOperation):
        raise Refused(f"only a SELECT is allowed, not {tree.key.upper()}")
    for node in tree.walk():
        if isinstance(node, _STATEMENT_NODES):
            raise Refused(f"{node.key.upper()} is not allowed inside a query")
    try:
        tables = _schema_table_references(tree)
    except OptimizeError as error:
        raise Refused(f"the query's structure cannot be read: {error}") from error
    for table in tables:
        _served_table(table, schema)
    _check_sources(tree)
    _check_functions(tree)
    # A comma join and CROSS JOIN parse to the same node, so the written keyword is read from
    # the tokens.
    if any(
        a.token_type == TokenType.CROSS and b.token_type == TokenType.JOIN
        for a, b in pairwise(tokens)
    ):
        raise Refused("CROSS JOIN is not allowed; join on a key with JOIN ... ON")
    _check_joins(tree, schema)
    return tree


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
        qualified = _qualify(tree, schema)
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
    """Rows come only from tables, CTEs, subqueries and LATERAL VIEW explode or posexplode."""
    for clause in tree.find_all(exp.From, exp.Join):
        source = clause.this
        if not isinstance(source, exp.Table | exp.Subquery):
            raise Refused(f"cannot read from {source.key.upper()}; read tables, CTEs or subqueries")
    for lateral in tree.find_all(exp.Lateral):
        if not (lateral.args.get("view") and type(lateral.this) in (exp.Explode, exp.Posexplode)):
            raise Refused(
                "the only lateral source allowed is LATERAL VIEW explode(...) or posexplode(...)"
            )


def _check_functions(tree: exp.Query) -> None:
    for node in tree.find_all(exp.Func):
        if isinstance(node.parent, exp.Dot) and node.arg_key == "expression":
            # schema.function(...) names a user-defined function, whatever it is called.
            raise Refused(f"{node.parent.sql(dialect=DIALECT)} is not a built-in function")
        if type(node) is exp.Anonymous:
            name = node.name.lower()
            allowed = name in _ALLOWED_ANONYMOUS_FUNCTIONS
        else:
            name = node.sql_name().lower()
            allowed = type(node) in _ALLOWED_FUNCTIONS
        if not allowed:
            raise Refused(f"function {name} is not allowed")


def _check_joins(tree: exp.Query, schema: Schema) -> None:
    """Refuse a join that pairs every row with every row."""
    comma_joins = False
    for join in tree.find_all(exp.Join):
        on = join.args.get("on")
        if isinstance(on, exp.Boolean) and on.this is True:
            raise Refused(f"the join to {join.this.sql(dialect=DIALECT)} has no condition; add ON")
        comma_joins = comma_joins or _is_comma_join(join)
    if not comma_joins:
        return
    try:
        scopes = traverse_scope(_qualify(tree, schema))
    except OptimizeError as error:
        raise Refused(f"the query's names cannot be resolved: {error}") from error
    for scope in scopes:
        for join in find_all_in_scope(scope.expression, exp.Join):
            if _is_comma_join(join) and not _comma_join_links(scope, join):
                raise Refused(
                    f"the comma join to {join.this.sql(dialect=DIALECT)} needs a WHERE equality "
                    "between its columns and another table's"
                )


def _is_comma_join(join: exp.Join) -> bool:
    """A comma join; CROSS JOIN parses to the same node and is refused before this is asked."""
    return join.text("kind").upper() == "CROSS"


def _comma_join_links(scope: Scope, join: exp.Join) -> list[exp.EQ]:
    """The WHERE equalities that join a comma-joined source to another source of its scope."""
    joined = join.this.alias_or_name
    others = {name for name, _ in scope.references} - {joined}
    where = scope.expression.args.get("where")
    if where is None:
        return []
    links: list[exp.EQ] = []
    for predicate in _conjuncts(where.this):
        if isinstance(predicate, exp.EQ):
            left, right = predicate.this, predicate.expression
            if isinstance(left, exp.Column) and isinstance(right, exp.Column):
                if {left.table, right.table} & {joined} and {left.table, right.table} & others:
                    links.append(predicate)
    return links


def _conjuncts(condition: exp.Expr) -> list[exp.Expr]:
    """A condition split at each AND; an OR stays whole."""
    condition = condition.unnest()
    if isinstance(condition, exp.And):
        return [*_conjuncts(condition.this), *_conjuncts(condition.expression)]
    return [condition]


def _qualify(tree: exp.Query, schema: Schema) -> exp.Query:
    """A copy of `tree` with every table and column qualified by sqlglot against `schema`.

    Identifiers come back lower-cased, the way Databricks compares them.
    """
    mapping: dict[str, object] = {
        schema.catalog: {
            schema.schema: {
                table: dict.fromkeys(columns, "STRING") for table, columns in schema.tables.items()
            }
        }
    }
    return qualify(
        tree.copy(),
        dialect=DIALECT,
        schema=mapping,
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

    The column itself when it is grouped, sorted or partitioned on; the comparison when it is
    compared as written; otherwise the outermost chain of functions around it.
    """
    parent = column.parent
    if isinstance(parent, exp.Group | exp.Ordered):
        return column
    if isinstance(parent, exp.Window) and column.arg_key == "partition_by":
        return column
    if isinstance(parent, _COMPARISONS):
        return parent
    node: exp.Expr = column
    while isinstance(node.parent, exp.Func) and not isinstance(node.parent, exp.Connector):
        node = node.parent
    return None if node is column else node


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
            self._joins(scope)
            self._filters(scope)
            self._counting(scope)
            self._dates(scope)
        calls = [call for kind in get_args(CallKind) for call in self.calls[kind]]
        return Extraction(tuple(dict.fromkeys(calls)), tuple(dict.fromkeys(self.not_extracted)))

    # The five kinds of call

    def _joins(self, scope: Scope) -> None:
        for join in find_all_in_scope(scope.expression, exp.Join):
            if _is_comma_join(join):
                links = _comma_join_links(scope, join)
                self.join_links.update(id(link) for link in links)
                origins = [self._fragment_origin(link) for link in links]
                if not links or None in origins:
                    self._unattributed(join)
                    continue
                columns = frozenset().union(*(o.columns for o in origins if o is not None))
                sql = " AND ".join(self._render(link) for link in links)
                self._add(Call("join", tuple(sorted(columns)), sql, join_type="inner"))
                continue
            on = join.args.get("on")
            origin = None if on is None else self._fragment_origin(on)
            if on is None or origin is None:
                self._unattributed(on or join)
                continue
            self._add(
                Call("join", self._sorted(origin), self._render(on), join_type=_join_type(join))
            )

    def _filters(self, scope: Scope) -> None:
        select = scope.expression
        if not isinstance(select, exp.Select):
            return
        for clause in ("where", "having", "qualify"):
            node = select.args.get(clause)
            if node is None:
                continue
            for predicate in _conjuncts(node.this):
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
                pairs = [(comparison.this, value) for value in comparison.expressions]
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
        aggregates = list(find_all_in_scope(scope.expression, exp.AggFunc))
        if not aggregates:
            return
        fanned_out = self._input_fans_out(scope)
        for aggregate in aggregates:
            origin = self._fragment_origin(aggregate)
            if origin is None:
                self._unattributed(aggregate)
            else:
                sql = self._render(aggregate)
                self._add(Call("counting", self._sorted(origin), sql, fanned_out=fanned_out))

    def _dates(self, scope: Scope) -> None:
        for column in find_all_in_scope(scope.expression, exp.Column):
            fragment = _date_fragment(column)
            if fragment is None:
                continue
            origin = self._origin(column)
            if origin is None:
                # A column that cannot be resolved may be a date; report where it is handled,
                # unless a filter, join or aggregate around it was reported already.
                if not any(id(node) in self.unattributed for node in _ancestors(column)):
                    self._unattributed(fragment)
                continue
            if origin.direct and origin.columns & self.profile.dates:
                fragment_origin = self._fragment_origin(fragment)
                if fragment_origin is None:
                    self._unattributed(fragment)
                else:
                    self._add(Call("date", self._sorted(fragment_origin), self._render(fragment)))

    # Fan-out: whether the rows an aggregate reads can repeat

    def _input_fans_out(self, scope: Scope) -> bool:
        """Whether the rows a scope reads can repeat through its joins, laterals or sources."""
        select = scope.expression
        if not isinstance(select, exp.Select):
            return False
        if select.args.get("laterals"):
            return True
        joins = list(find_all_in_scope(select, exp.Join))
        if any(self._join_fans_out(scope, join) for join in joins):
            return True
        from_ = select.args.get("from_")
        nodes = [from_.this] if from_ else []
        nodes += [join.this for join in joins if not join.is_semi_or_anti_join]
        for node in nodes:
            source = scope.sources.get(node.alias_or_name)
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

    def _join_fans_out(self, scope: Scope, join: exp.Join) -> bool:
        """Whether a join can repeat rows: its key is not unique on the joined side."""
        if join.is_semi_or_anti_join:
            return False
        joined = join.this.alias_or_name
        if _is_comma_join(join):
            conditions: list[exp.Expr] = list(_comma_join_links(scope, join))
        else:
            on = join.args.get("on")
            conditions = _conjuncts(on) if on is not None else []
        keys: list[str] = []
        for condition in conditions:
            if not isinstance(condition, exp.EQ):
                continue
            sides = (condition.this, condition.expression)
            if not all(isinstance(side, exp.Column) for side in sides):
                continue
            for side, other in (sides, sides[::-1]):
                if side.text("table") == joined and other.text("table") != joined:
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
        ((_, expression),) = projected
        group = select.args.get("group")
        if group is not None:
            return group.expressions == [expression]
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
        projected = _projections(source, name)
        return None if projected is None else self._projected_origin(projected)

    def _projected_origin(self, projected: list[tuple[Scope, exp.Expr]]) -> _Origin | None:
        origins = [
            self._origin(expression)
            if isinstance(expression, exp.Column)
            else self._fragment_origin(expression)
            for _, expression in projected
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
        """The fragment as Databricks SQL, each source column passed through as table.COLUMN."""
        rendered = fragment.copy()
        pairs = list(zip(fragment.walk(), rendered.walk(), strict=True))
        for original, copied in pairs:
            if not isinstance(original, exp.Column):
                continue
            origin = self._origin(original)
            source = None if origin is None else origin.column
            if source is None:
                continue
            table, name = source.split(".")
            replacement = exp.column(name, table)
            if copied is rendered:
                rendered = replacement
            else:
                copied.replace(replacement)
        return rendered.sql(dialect=DIALECT, comments=False)

    def _add(self, call: Call) -> None:
        self.calls[call.kind].append(call)

    def _unattributed(self, fragment: exp.Expr) -> None:
        self.unattributed.add(id(fragment))
        self.not_extracted.append(self._render(fragment))

    @staticmethod
    def _sorted(origin: _Origin) -> tuple[str, ...]:
        return tuple(sorted(origin.columns))


def _find_source(scope: Scope, name: str) -> exp.Table | Scope | None:
    """The source a column's table qualifier names, looking outward from a correlated subquery."""
    current: Scope | None = scope
    while current is not None:
        if name in current.sources:
            return current.sources[name]
        current = current.parent if current.can_be_correlated else None
    return None


def _projections(scope: Scope, name: str) -> list[tuple[Scope, exp.Expr]] | None:
    """The expressions a scope selects under an output name; one per branch of a set operation."""
    expression = scope.expression
    if not isinstance(expression, exp.Query):
        return None
    names = expression.named_selects
    if name not in names:
        return None
    return _projections_at(scope, names.index(name))


def _projections_at(scope: Scope, index: int) -> list[tuple[Scope, exp.Expr]] | None:
    expression = scope.expression
    if isinstance(expression, exp.SetOperation):
        projected: list[tuple[Scope, exp.Expr]] = []
        for branch in scope.set_operation_scopes:
            branch_projected = _projections_at(branch, index)
            if branch_projected is None:
                return None
            projected += branch_projected
        return projected
    if isinstance(expression, exp.Select) and index < len(expression.expressions):
        return [(scope, expression.expressions[index].unalias())]
    return None


def _join_type(join: exp.Join) -> str:
    words = [join.text("side").lower(), join.text("kind").lower()]
    return " ".join(word for word in words if word and word not in ("inner", "outer")) or "inner"


def _ancestors(node: exp.Expr) -> list[exp.Expr]:
    ancestors: list[exp.Expr] = []
    while node.parent is not None:
        node = node.parent
        ancestors.append(node)
    return ancestors
