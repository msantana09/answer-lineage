"""Reading an agent's SQL: the statement check that runs before anything reaches the warehouse."""

import sqlglot
from sqlglot import exp
from sqlglot.errors import ParseError

DIALECT = "databricks"

# Node types that change data, change the session or run arbitrary commands. A read query never
# contains one, so any of them anywhere in the tree refuses the statement.
_REFUSED_NODES: tuple[type[exp.Expression], ...] = (
    exp.Insert,
    exp.Update,
    exp.Delete,
    exp.Merge,
    exp.Create,
    exp.Drop,
    exp.Command,
    exp.Set,
    exp.Use,
)


class Refused(Exception):
    """The statement is not one read query; `reason` says why, in words an agent can act on."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def check_statement(sql: str) -> exp.Query:
    """Parse `sql` and return its tree when it is exactly one read query, else raise `Refused`."""
    try:
        statements = [s for s in sqlglot.parse(sql, dialect=DIALECT) if s is not None]
    except ParseError as error:
        raise Refused(f"the SQL does not parse: {error}") from error
    if len(statements) != 1:
        raise Refused(f"send exactly one statement; this has {len(statements)}")
    tree = statements[0]
    if not isinstance(tree, exp.Select | exp.SetOperation):
        raise Refused(f"only a SELECT is allowed, not {tree.key.upper()}")
    for node in tree.walk():
        if isinstance(node, _REFUSED_NODES):
            raise Refused(f"{node.key.upper()} is not allowed inside a query")
    return tree
