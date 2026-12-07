"""Column lineage at the level of individual predicates.

:func:`analyze` returns, for every column reference in a query, the physical ``schema.table.column`` it comes
from (traced through table aliases, CTEs, derived tables, ``LATERAL`` subqueries, set operations and expression
aliases), where in the query it is used, and, when it is compared in a predicate, the operator, the literal values,
any cast and the functions wrapped around it.

How it works: every identifier is case-folded (the original spelling is kept), tables are matched against the
schema, and sqlglot's ``qualify`` pass qualifies columns, expands aliases and, with a schema, expands ``*``.
Scopes come from ``sqlglot.optimizer.scope`` and references into CTEs or subqueries are traced with
``sqlglot.lineage``. Unqualified columns that ``qualify`` leaves alone are resolved here: to the only source
in scope, or by looking the name up in the schema, which also detects ambiguity.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field, replace
from enum import Enum
from typing import Any, cast

import sqlglot
from sqlglot import errors as sqlglot_errors
from sqlglot import exp
from sqlglot.lineage import Node, to_node
from sqlglot.optimizer.qualify import qualify
from sqlglot.optimizer.scope import Scope, build_scope, find_all_in_scope
from sqlglot.schema import MappingSchema

from sql_ground._dialects import get_dialect
from sql_ground.errors import AnalysisError
from sql_ground.schema import Column, Schema, Table

__all__ = [
    "PREDICATE_USAGES",
    "ColumnReference",
    "LiteralValue",
    "Predicate",
    "QueryLineage",
    "SourceColumn",
    "SpellingTarget",
    "TableReference",
    "Usage",
    "WrittenIdentifier",
    "analyze",
]

logger = logging.getLogger(__name__)

LiteralValue = str | int | float | bool | None

_ORIGINAL = "sql_ground_original"
_TABLE_INDEX = "sql_ground_table"
_WRITTEN_QUALIFIED = "sql_ground_qualified"
_COLUMN_LIST = "sql_ground_column_list"


class Usage(str, Enum):
    """The clause a column reference appears in, relative to its own SELECT."""

    PROJECTION = "projection"
    WHERE = "where"
    HAVING = "having"
    JOIN = "join"
    GROUP_BY = "group_by"
    ORDER_BY = "order_by"
    QUALIFY = "qualify"
    OTHER = "other"


PREDICATE_USAGES = frozenset({Usage.WHERE, Usage.HAVING, Usage.JOIN, Usage.QUALIFY})

_USAGE_BY_ARG = {
    "expressions": Usage.PROJECTION,
    "where": Usage.WHERE,
    "having": Usage.HAVING,
    "joins": Usage.JOIN,
    "group": Usage.GROUP_BY,
    "order": Usage.ORDER_BY,
    "qualify": Usage.QUALIFY,
}

_OPERATORS: dict[type[exp.Expr], str] = {
    exp.EQ: "=",
    exp.NEQ: "!=",
    exp.NullSafeEQ: "IS NOT DISTINCT FROM",
    exp.NullSafeNEQ: "IS DISTINCT FROM",
    exp.GT: ">",
    exp.GTE: ">=",
    exp.LT: "<",
    exp.LTE: "<=",
    exp.In: "IN",
    exp.Like: "LIKE",
    exp.ILike: "ILIKE",
    exp.SimilarTo: "SIMILAR TO",
    exp.RegexpLike: "REGEXP",
    exp.RegexpILike: "REGEXP ILIKE",
    exp.Glob: "GLOB",
    exp.Between: "BETWEEN",
    exp.Is: "IS",
}

# Walking up from a column stops at these: a predicate above them is not about this column's value.
_BOUNDARIES: tuple[type[exp.Expr], ...] = (
    exp.Query,
    exp.Subquery,
    exp.Where,
    exp.Having,
    exp.Qualify,
    exp.Join,
    exp.Connector,
    exp.Group,
    exp.Order,
    exp.Ordered,
    exp.Alias,
    exp.Window,
    exp.Not,
    exp.Tuple,
)

# Projections that pass a column's values through unchanged, so a literal compared with the projection can be
# checked against the underlying column's values.
_VALUE_PRESERVING_AGGREGATES: tuple[type[exp.Expr], ...] = (exp.Max, exp.Min, exp.AnyValue)


@dataclass(frozen=True)
class SourceColumn:
    """A physical column a reference reads from.

    Attributes:
        table: Table name (the schema's spelling when the table is in the schema, else as written).
        column: Column name, spelled the same way.
        schema: Schema name, if known.
        database: Database or catalog name, if known.
        direct: True when values pass from this column to the reference unchanged (through aliases, CTEs,
            subqueries, UNION branches, MIN or MAX); False when an expression such as CASE, a function or
            arithmetic sits in between.
    """

    table: str
    column: str
    schema: str | None = None
    database: str | None = None
    direct: bool = True

    @property
    def qualified_name(self) -> str:
        return ".".join(part for part in (self.database, self.schema, self.table, self.column) if part)

    @property
    def table_name(self) -> str:
        return ".".join(part for part in (self.database, self.schema, self.table) if part)


@dataclass(frozen=True)
class Predicate:
    """A comparison a column takes part in.

    Attributes:
        operator: ``=``, ``!=``, ``IN``, ``LIKE``, ``ILIKE``, ``BETWEEN``, ``>``, ``IS`` and so on.
        values: The literals on the other side, in order. Strings stay strings; numbers become int or float;
            NULL becomes None. Empty when the other side is a column, expression or subquery.
        negated: The comparison is wrapped in NOT (``NOT IN``, ``NOT LIKE``).
        functions: Functions and operators between the column and the comparison, innermost first, for example
            ``("TRIM", "LOWER")`` for ``LOWER(TRIM(col))``. Casts are listed in ``casts`` instead.
        casts: Types the column is cast to on the way, innermost first.
        sql: The comparison as written.
        has_subquery: The other side is a subquery (``IN (SELECT ...)``).
        in_case: The comparison is (part of) the condition of a ``CASE WHEN`` branch, or of ``IF``, ``IFF`` or
            ``IIF``, so it picks a branch rather than filtering rows.
    """

    operator: str
    values: tuple[LiteralValue, ...]
    negated: bool = False
    functions: tuple[str, ...] = ()
    casts: tuple[str, ...] = ()
    sql: str = ""
    has_subquery: bool = False
    in_case: bool = False

    @property
    def cast(self) -> str | None:
        """The outermost cast applied to the column, if any."""
        return self.casts[-1] if self.casts else None

    @property
    def string_values(self) -> tuple[str, ...]:
        return tuple(value for value in self.values if isinstance(value, str))


@dataclass(frozen=True)
class TableReference:
    """A physical table named in the query (CTE names, table functions and DuckDB file reads are not included).

    Attributes:
        name, schema, database: The name as written in the query.
        alias: The alias, if any.
        sql: The reference as written.
        matches: Tables in the schema this reference could mean (empty without a schema).
    """

    name: str
    schema: str | None
    database: str | None
    alias: str | None
    sql: str
    quoted: bool = False
    matches: tuple[Table, ...] = field(default=(), compare=False, repr=False)

    @property
    def table(self) -> Table | None:
        """The schema table this reference means, if there is exactly one."""
        return self.matches[0] if len(self.matches) == 1 else None

    @property
    def qualified_name(self) -> str:
        return ".".join(part for part in (self.database, self.schema, self.name) if part)


@dataclass(frozen=True)
class ColumnReference:
    """One column reference in the query.

    Attributes:
        name: The column name as written.
        sql: The reference as written, for example ``o.region``.
        usage: The clause it appears in.
        sources: The physical columns it reads from. Empty when it could not be resolved.
        predicate: The comparison it is part of, if any.
        table: The physical table it reads from directly, when it names a table in its own FROM clause rather
            than a CTE or subquery.
        quoted: The name was written as a quoted identifier.
        unresolved: None when resolved; otherwise ``"ambiguous"``, ``"not_found"`` or ``"untraceable"``.
        candidates: For ``"ambiguous"``, the sources that have the column; for ``"not_found"``, all column names
            available in scope.
    """

    name: str
    sql: str
    usage: Usage
    sources: tuple[SourceColumn, ...] = ()
    predicate: Predicate | None = None
    table: TableReference | None = None
    quoted: bool = False
    unresolved: str | None = None
    candidates: tuple[str, ...] = ()

    @property
    def resolved(self) -> bool:
        return self.unresolved is None


@dataclass(frozen=True)
class SpellingTarget:
    """A table or column name, as written in the query, that names a schema identifier.

    Used by auto-quoting to decide which names to rewrite. ``start`` and ``end`` are offsets into
    ``QueryLineage.sql`` (``end`` exclusive) of the name token as written, including any quotes.

    Attributes:
        start, end: Where the token is.
        name: The name as written, without quotes.
        quoted: The name was written quoted.
        table: The schema table the name refers to, or whose column it refers to.
        column: The schema column, for a column name; None for a table name or a table name used as a
            column qualifier (``orders.id``).
        location: The clause, as a SQL keyword (``FROM`` for table names).
    """

    start: int
    end: int
    name: str
    quoted: bool
    table: Table
    column: Column | None
    location: str


@dataclass(frozen=True)
class WrittenIdentifier:
    """A table or column name token as written, by offset into the SQL (``end`` exclusive)."""

    start: int
    end: int
    name: str
    quoted: bool


@dataclass
class QueryLineage:
    """The result of :func:`analyze`."""

    sql: str
    dialect: str
    tables: list[TableReference]
    columns: list[ColumnReference]
    stars: list[str]
    """``*`` projections that could not be expanded (no schema, or the table is not in it)."""
    spelling_targets: list[SpellingTarget] = field(default_factory=list, repr=False)
    """Every name token that resolves to a schema table or column (empty without a schema)."""
    untracked_identifiers: list[WrittenIdentifier] = field(default_factory=list, repr=False)
    """Table and column name tokens whose meaning the analysis could not follow, for example the columns
    of a ``JOIN ... USING`` list, which sqlglot rewrites into new expressions."""

    def filters(self) -> list[ColumnReference]:
        """Column references compared in a WHERE, HAVING, JOIN or QUALIFY predicate."""
        return [c for c in self.columns if c.predicate is not None and c.usage in PREDICATE_USAGES]

    def source_columns(self) -> list[SourceColumn]:
        """Every distinct physical column the query reads, in first-seen order."""
        seen: dict[str, SourceColumn] = {}
        for ref in self.columns:
            for source in ref.sources:
                seen.setdefault(source.qualified_name.casefold(), source)
        return list(seen.values())


# Parsing and normalisation


def _parse_query(sql: str, dialect: str) -> exp.Expr:
    try:
        statements = [
            s for s in sqlglot.parse(sql, dialect=dialect) if s is not None and not isinstance(s, exp.Semicolon)
        ]
    except (sqlglot_errors.ParseError, sqlglot_errors.TokenError) as e:
        raise AnalysisError(f"The query could not be parsed: {str(e)[:500]}") from e
    if len(statements) != 1:
        raise AnalysisError(f"Expected exactly one SQL statement, found {len(statements)}.")
    root = statements[0]
    while isinstance(root, exp.Subquery):
        root = root.this
    if not isinstance(root, (exp.Select, exp.SetOperation)):
        raise AnalysisError(f"Only queries can be analysed; the statement parsed as {statements[0].key.upper()}.")
    return statements[0]


def _fold_identifiers(tree: exp.Expr) -> None:
    """Quote and case-fold every identifier so names resolve the same way in every dialect, keeping the
    original spelling in the node's meta."""
    for column in tree.find_all(exp.Column):
        column.meta[_WRITTEN_QUALIFIED] = column.args.get("table") is not None
    for alias in tree.find_all(exp.TableAlias):
        alias.meta[_COLUMN_LIST] = bool(alias.columns)
    for identifier in tree.find_all(exp.Identifier):
        identifier.meta[_ORIGINAL] = (identifier.name, bool(identifier.quoted))
        identifier.set("this", identifier.name.casefold())
        identifier.set("quoted", True)


def _original(identifier: Any) -> tuple[str, bool] | None:
    if isinstance(identifier, exp.Identifier):
        value = identifier.meta.get(_ORIGINAL)
        if isinstance(value, tuple):
            return value[0], value[1]
    return None


def _original_name(identifier: Any) -> str | None:
    original = _original(identifier)
    if original is not None:
        return original[0]
    if isinstance(identifier, exp.Identifier):
        return identifier.name
    return None


def _restore(node: exp.Expr, dialect: str) -> str:
    """Render a node of the normalised tree as the user wrote it."""
    copy = node.copy()
    for column in list(copy.find_all(exp.Column)):
        if column.args.get("table") is not None and not column.meta.get(_WRITTEN_QUALIFIED):
            # Qualifiers added by qualify were not written by the user.
            for part in ("table", "db", "catalog"):
                column.set(part, None)
    for identifier in copy.find_all(exp.Identifier):
        original = _original(identifier)
        if original is not None:
            identifier.set("this", original[0])
            identifier.set("quoted", original[1])
    return copy.sql(dialect=dialect)


def _schema_key(table: Table) -> str:
    return f"{table.database or ''}|{table.schema or ''}".casefold()


def _type_for_mapping(type_: str | None, dialect: str) -> str:
    if type_:
        try:
            return exp.DataType.build(type_, dialect=dialect, udt=True).sql(dialect=dialect)
        except (sqlglot_errors.ParseError, sqlglot_errors.TokenError, ValueError):
            pass
    return "UNKNOWN"


def _mapping_schema(schema: Schema | None, dialect: str) -> MappingSchema:
    mapping: dict[str, dict[str, dict[str, str]]] = {}
    if schema is not None:
        for table in schema.tables:
            columns = mapping.setdefault(_schema_key(table), {}).setdefault(table.name.casefold(), {})
            for column in table.columns:
                columns.setdefault(column.name.casefold(), _type_for_mapping(column.type, dialect))
    return MappingSchema(cast(dict[str, object], mapping), dialect=dialect, normalize=False)


def _collect_tables(tree: exp.Expr, schema: Schema | None, dialect: str) -> list[TableReference]:
    cte_names = {cte.alias_or_name for cte in tree.find_all(exp.CTE)}
    tables: list[TableReference] = []
    for node in list(tree.find_all(exp.Table)):
        if not isinstance(node.this, exp.Identifier):
            continue  # table functions, UNNEST and similar
        if not node.args.get("db") and node.name in cte_names:
            continue
        name = _original_name(node.this) or node.name
        db = _original_name(node.args.get("db"))
        catalog = _original_name(node.args.get("catalog"))
        alias_node = node.args.get("alias")
        alias = _original_name(alias_node.this) if isinstance(alias_node, exp.TableAlias) else None
        original = _original(node.this)
        matches = tuple(schema.find_tables(name, schema=db, database=catalog)) if schema is not None else ()
        if not matches and _is_file_read(name, db, catalog, dialect):
            continue  # a file read, like read_csv(...): not a table, and its columns are unknown
        reference = TableReference(
            name=name,
            schema=db,
            database=catalog,
            alias=alias,
            sql=_restore(node, dialect),
            quoted=original[1] if original else False,
            matches=matches,
        )
        node.meta[_TABLE_INDEX] = len(tables)
        tables.append(reference)
        if len(matches) == 1:
            # Point the reference at the schema's own key so qualify can find the columns.
            table = matches[0]
            node.set("catalog", None)
            node.set("db", exp.to_identifier(_schema_key(table), quoted=True))
            node.this.set("this", table.name.casefold())
    return tables


# DuckDB reads a file named in FROM, quoted or as a string literal, when no table has that name and the name ends
# in a data-file extension it can read (a replacement scan): FROM 'data/games.csv', FROM "events.parquet",
# FROM 's3://bucket/*.parquet'.
_FILE_READ_DIALECTS = frozenset({"duckdb"})
_FILE_EXTENSION = re.compile(r"\.(csv|tsv|parquet|json|jsonl|ndjson|xlsx|avro|arrow)(\.(gz|zst))?$", re.IGNORECASE)


def _is_file_read(name: str, db: str | None, catalog: str | None, dialect: str) -> bool:
    """True when a one-part table name is a file the dialect reads directly."""
    return dialect in _FILE_READ_DIALECTS and not db and not catalog and bool(_FILE_EXTENSION.search(name))


# Scope helpers


def _selected_sources(scope: Scope) -> dict[str, Any]:
    return {alias: _lateral_query(source) for alias, (_, source) in scope.selected_sources.items()}


def _lateral_query(source: Any) -> Any:
    """For a ``LATERAL (SELECT ...)`` (or T-SQL ``APPLY``) source, the scope of its query, so its columns resolve
    like those of an ordinary derived table. sqlglot gives the source a table-function scope, whose columns are
    unknown, with the query as its child. Any other source, ``LATERAL FLATTEN`` included, is returned as is."""
    if isinstance(source, Scope):
        query = _lateral_subquery(source.expression)
        if query is not None:
            for child in source.subquery_scopes:
                if child.expression is query:
                    return child
    return source


def _is_query_lateral(node: Any) -> bool:
    """True for ``LATERAL (SELECT ...)`` and T-SQL ``APPLY (SELECT ...)``, not for ``LATERAL FLATTEN(...)``."""
    return isinstance(node, exp.Lateral) and isinstance(node.this, exp.Subquery)


def _lateral_subquery(node: Any) -> exp.Expr | None:
    """The query of a ``LATERAL (SELECT ...)`` whose output columns are its projections' names, else None.

    A column list (``LATERAL (...) AS l(x)``) renames them, and qualify does not apply the renaming to a lateral as
    it does to a derived table, so such a lateral is left unresolved."""
    if not _is_query_lateral(node):
        return None
    for alias in (node.args.get("alias"), node.this.args.get("alias")):
        if isinstance(alias, exp.TableAlias) and alias.columns:
            return None
    query: exp.Expr = node.this.this
    return query


def _find_source(scope: Scope, alias: str) -> Any:
    current: Scope | None = scope
    while current is not None:
        sources = _selected_sources(current)
        if alias in sources:
            return sources[alias]
        current = current.parent
    return None


def _usage(column: exp.Column, scope: Scope) -> Usage:
    child: exp.Expr = column
    parent = column.parent
    while parent is not None:
        if parent is scope.expression:
            return _USAGE_BY_ARG.get(child.arg_key or "", Usage.OTHER)
        child, parent = parent, parent.parent
    return Usage.OTHER


def _projection_names(scope: Scope) -> set[str]:
    expression = scope.expression
    if isinstance(expression, (exp.Select, exp.SetOperation)):
        return {select.alias_or_name for select in expression.selects}
    return set()


def _alias_names(scope: Scope) -> set[str]:
    """Names of projections that rename something other than a same-named column."""
    names = set()
    expression = scope.expression
    if isinstance(expression, (exp.Select, exp.SetOperation)):
        for select in expression.selects:
            inner = select.this if isinstance(select, exp.Alias) else select
            if not (isinstance(inner, exp.Column) and inner.name == select.alias_or_name):
                names.add(select.alias_or_name)
    return names


# Dialects in which a SELECT-list alias, including a column's implicit one, overrides a FROM column of the same
# name anywhere in ORDER BY, GROUP BY and HAVING (outside aggregate arguments), not only as a whole ORDER BY key.
_ALIAS_FIRST_DIALECTS = frozenset({"bigquery"})


def _output_projection(column: exp.Column, scope: Scope, usage: Usage, dialect: str) -> exp.Expr | None:
    """The projection an unqualified column names when it refers to an output column of its own query rather
    than to an input column, else None.

    In every dialect, an ORDER BY key that is just a name (or a position, which qualify rewrites to the output
    name) means the output column of that name first, as in standard SQL. An ORDER BY expression, GROUP BY and
    HAVING read input columns first, except in ``_ALIAS_FIRST_DIALECTS``. A name shared by several different
    projections is left to the input-column lookup, which still reports it when it is ambiguous there.
    """
    expression = scope.expression
    if column.table or not isinstance(expression, (exp.Select, exp.SetOperation)):
        return None
    order = expression.args.get("order")
    is_sort_key = isinstance(column.parent, exp.Ordered) and order is not None and column.parent.parent is order
    alias_first = (
        dialect in _ALIAS_FIRST_DIALECTS
        and isinstance(expression, exp.Select)
        and usage in (Usage.ORDER_BY, Usage.GROUP_BY, Usage.HAVING)
        and not _in_aggregate(column, expression)
    )
    if not (is_sort_key and usage is Usage.ORDER_BY) and not alias_first:
        return None
    matches = [select for select in expression.selects if select.alias_or_name == column.name]
    if not matches or any(match != matches[0] for match in matches[1:]):
        return None
    return matches[0]


def _in_aggregate(column: exp.Column, query: exp.Expr) -> bool:
    parent = column.parent
    while parent is not None and parent is not query:
        if isinstance(parent, exp.AggFunc):
            return True
        parent = parent.parent
    return False


def _scope_has_unexpanded_star(scope: Scope) -> bool:
    """True when the scope's output columns are not all known: an unexpanded ``*``, or a source that is not a
    query (VALUES, UNNEST, table functions)."""
    expression = scope.expression
    if isinstance(expression, (exp.Select, exp.SetOperation)):
        return any(
            isinstance(select, exp.Star) or (isinstance(select, exp.Column) and isinstance(select.this, exp.Star))
            for select in expression.selects
        )
    return True


# Predicates


def _literal(node: Any) -> tuple[bool, LiteralValue]:
    while isinstance(node, exp.Paren):
        node = node.this
    if isinstance(node, (exp.Cast, exp.TryCast)) and isinstance(node.this, exp.Literal):
        node = node.this
    if isinstance(node, exp.Literal):
        if node.is_string:
            return True, node.this
        text = node.this
        try:
            return True, int(text)
        except ValueError:
            try:
                return True, float(text)
            except ValueError:
                return True, text
    if isinstance(node, exp.Neg) and isinstance(node.this, exp.Literal) and not node.this.is_string:
        found, value = _literal(node.this)
        if found and isinstance(value, (int, float)) and not isinstance(value, bool):
            return True, -value
    if isinstance(node, exp.Boolean):
        return True, bool(node.this)
    if isinstance(node, exp.Null):
        return True, None
    return False, None


def _step_name(node: exp.Expr) -> str:
    if isinstance(node, exp.Anonymous):
        return str(node.name).upper()
    if isinstance(node, exp.Trim):
        if node.args.get("expression") is not None:
            return "TRIM_CHARACTERS"
        position = str(node.args.get("position") or "").upper()
        return {"LEADING": "LTRIM", "TRAILING": "RTRIM"}.get(position, "TRIM")
    if isinstance(node, exp.Func):
        return node.sql_name().upper()
    return node.key.upper()


def _predicate(column: exp.Column, dialect: str) -> Predicate | None:
    functions: list[str] = []
    casts: list[str] = []
    child: exp.Expr = column
    parent = column.parent
    while parent is not None:
        if isinstance(parent, _BOUNDARIES):
            return None
        operator = next((op for cls, op in _OPERATORS.items() if type(parent) is cls), None)
        if operator is not None:
            break
        if isinstance(parent, (exp.Cast, exp.TryCast)):
            casts.append(parent.to.sql(dialect=dialect))
        elif not isinstance(parent, exp.Paren):
            functions.append(_step_name(parent))
        child, parent = parent, parent.parent
    if parent is None or operator is None:
        return None

    values: list[LiteralValue] = []
    has_subquery = False
    on_left = child.arg_key == "this"
    if isinstance(parent, exp.In):
        if not on_left:
            return None
        has_subquery = parent.args.get("query") is not None
        for item in parent.expressions:
            found, value = _literal(item)
            if found:
                values.append(value)
    elif isinstance(parent, exp.Between):
        if not on_left:
            return None
        for key in ("low", "high"):
            found, value = _literal(parent.args.get(key))
            if found:
                values.append(value)
    else:
        other = parent.args.get("expression") if on_left else parent.this
        found, value = _literal(other)
        if found:
            values.append(value)
        elif isinstance(other, (exp.Subquery, exp.Query)):
            has_subquery = True

    # sqlglot parses NOT LIKE and NOT ILIKE as the comparison with negate=True in some dialects and inside a NOT
    # in others; each NOT around the comparison flips it again.
    negated = bool(parent.args.get("negate"))
    rendered: exp.Expr = parent
    outer = parent.parent
    while isinstance(outer, (exp.Paren, exp.Not)):
        if isinstance(outer, exp.Not):
            negated = not negated
            rendered = outer
        outer = outer.parent
    return Predicate(
        operator=operator,
        values=tuple(values),
        negated=negated,
        functions=tuple(functions),
        casts=tuple(casts),
        sql=_restore(rendered, dialect),
        has_subquery=has_subquery,
        in_case=_in_case_condition(parent),
    )


def _in_case_condition(comparison: exp.Expr) -> bool:
    """True when ``comparison`` is, or is part of, the condition of a CASE WHEN branch or of IF/IFF/IIF (sqlglot
    parses all of them as ``exp.If``) in its own query."""
    child: exp.Expr = comparison
    parent = comparison.parent
    while parent is not None and not isinstance(parent, (exp.Query, exp.Subquery)):
        if isinstance(parent, exp.If) and child.arg_key == "this":
            return True
        child, parent = parent, parent.parent
    return False


# Tracing


class _Context:
    def __init__(self, dialect: str, schema: Schema | None, mapping: MappingSchema, tables: list[TableReference]):
        self.dialect = dialect
        self.schema = schema
        self.mapping = mapping
        self.tables = tables
        self.spellings: dict[tuple[int, str], str] = {}

    def table_reference(self, node: exp.Table) -> TableReference | None:
        index = node.meta.get(_TABLE_INDEX)
        return self.tables[index] if isinstance(index, int) else None

    def source_column(self, node: exp.Table, column: str, direct: bool) -> SourceColumn | None:
        """``column`` is the case-folded name."""
        reference = self.table_reference(node)
        if reference is None:
            return None
        table = reference.table
        if table is not None:
            schema_column = table.column(column)
            spelled = schema_column.name if schema_column is not None else None
            index = node.meta[_TABLE_INDEX]
            return SourceColumn(
                table=table.name,
                column=spelled or self.spellings.get((index, column), column),
                schema=table.schema,
                database=table.database,
                direct=direct,
            )
        return SourceColumn(
            table=reference.name,
            column=self.spellings.get((node.meta[_TABLE_INDEX], column), column),
            schema=reference.schema,
            database=reference.database,
            direct=direct,
        )


def _is_direct_step(node: Node) -> bool:
    if isinstance(node.source, exp.SetOperation):
        return True
    expression = node.expression
    if isinstance(expression, exp.Alias):
        expression = expression.this
    if isinstance(expression, (exp.Column, exp.Star)):
        return True
    return isinstance(expression, _VALUE_PRESERVING_AGGREGATES) and isinstance(expression.this, exp.Column)


def _is_star_leaf(node: Node) -> bool:
    return not node.downstream and (node.name == "*" or node.name.endswith(".*"))


def _lateral_scope(node: Any, scope: Scope) -> Scope | None:
    """The scope of the query of a ``LATERAL (SELECT ...)`` node, if it is one, found from the root of the scope
    tree ``scope`` belongs to (a lateral can sit in a CTE that ``scope`` reads)."""
    query = _lateral_subquery(node)
    if query is None:
        return None
    root = scope
    while root.parent is not None:
        root = root.parent
    return next((child for child in root.traverse() if child.expression is query), None)


def _column_name(node_name: str) -> str:
    """The column of a lineage node name such as ``"l"."t"``."""
    try:
        return sqlglot.parse_one(node_name, into=exp.Column).name
    except sqlglot_errors.ParseError:
        return node_name.rsplit(".", 1)[-1]


def _trace(column_name: str, scope: Scope, context: _Context, depth: int = 0) -> tuple[list[SourceColumn], bool]:
    """Trace output column ``column_name`` of ``scope`` to physical columns. Returns the sources and whether
    every path could be followed to a physical table."""
    if depth > 100 or _is_query_lateral(scope.expression):
        return [], False  # a lateral _lateral_query could not open: its columns are unknown
    try:
        root = to_node(column_name, scope=scope, dialect=context.dialect, schema=context.mapping)
    except (sqlglot_errors.SqlglotError, ValueError, KeyError) as e:
        logger.debug("Lineage could not trace %s: %s", column_name, e)
        return [], False

    sources: list[SourceColumn] = []
    complete = True
    seen: set[tuple[int, bool]] = set()

    def walk(node: Node, parent: Node | None, direct: bool) -> None:
        nonlocal complete
        key = (id(node), direct)
        if key in seen:
            return
        seen.add(key)
        if _is_query_lateral(node.source):
            # sqlglot.lineage treats a lateral like a table function, fed by every column inside it; trace the
            # column through the lateral's query instead.
            lateral = _lateral_scope(node.source, scope)
            if lateral is None:
                complete = False
                return
            traced, traced_complete = _trace(_column_name(node.name), lateral, context, depth + 1)
            complete = complete and traced_complete and bool(traced)
            for found in traced:
                found = found if direct else replace(found, direct=False)
                if found not in sources:
                    sources.append(found)
            return
        if node.downstream:
            step_direct = direct and _is_direct_step(node)
            star_tables = [c for c in node.downstream if _is_star_leaf(c)]
            if len(star_tables) > 1:
                # A * over several tables: without their columns, it is unknown which one has this column.
                complete = False
            for child in node.downstream:
                if len(star_tables) > 1 and child in star_tables:
                    continue
                walk(child, node, step_direct)
            return
        if not isinstance(node.source, exp.Table):
            complete = False
            return
        if node.name == "*" or node.name.endswith(".*"):
            # A star over a table: the column has the same name as the one requested from the star.
            if parent is None:
                complete = False
                return
            name = parent.name.rsplit(".", 1)[-1]
        else:
            try:
                parsed = sqlglot.parse_one(node.name, into=exp.Column)
            except sqlglot_errors.ParseError:
                complete = False
                return
            name = parsed.name
        source = context.source_column(node.source, name.casefold(), direct)
        if source is None:
            complete = False
            return
        if source not in sources:
            sources.append(source)

    walk(root, None, True)
    return sources, complete


def _available_names(sources: dict[str, Any], context: _Context) -> tuple[list[str], bool]:
    """All column names visible from ``sources`` and whether the list is complete."""
    names: list[str] = []
    complete = True
    for source in sources.values():
        if isinstance(source, exp.Table):
            reference = context.table_reference(source)
            table = reference.table if reference is not None else None
            if table is None:
                complete = False
            else:
                names.extend(column.name for column in table.columns)
        elif isinstance(source, Scope):
            if _scope_has_unexpanded_star(source):
                complete = False
            names.extend(sorted(_projection_names(source)))
        else:
            complete = False
    return names, complete


def _source_has(source: Any, name: str, context: _Context) -> bool | None:
    """Whether ``source`` has a column ``name``; None if unknown."""
    if isinstance(source, exp.Table):
        reference = context.table_reference(source)
        table = reference.table if reference is not None else None
        if table is None:
            return None
        return table.column(name) is not None
    if isinstance(source, Scope):
        if name in _projection_names(source):
            return True
        return None if _scope_has_unexpanded_star(source) else False
    return None


def _resolve_unqualified(
    column: exp.Column, scope: Scope, context: _Context
) -> tuple[str | None, str, list[str], bool]:
    """Find the source alias for an unqualified column.

    Returns (alias, reason, candidates, certain). ``certain`` is False when the alias was chosen only because it
    is the sole source and its columns are unknown.
    """
    name = column.name
    current: Scope | None = scope
    while current is not None:
        sources = _selected_sources(current)
        if sources:
            has = {alias: _source_has(source, name, context) for alias, source in sources.items()}
            matches = [alias for alias, found in has.items() if found]
            if len(matches) == 1:
                return matches[0], "", [], True
            if len(matches) > 1:
                return None, "ambiguous", matches, True
            if len(sources) == 1 and next(iter(has.values())) is None:
                return next(iter(sources)), "", [], False
            if any(found is None for found in has.values()):
                return None, "untraceable", [], False
        current = current.parent
    names, _ = _available_names(_selected_sources(scope), context)
    return None, "not_found", names, True


# Spelling targets

_CLAUSE_KEYWORDS = {
    Usage.PROJECTION: "SELECT",
    Usage.WHERE: "WHERE",
    Usage.HAVING: "HAVING",
    Usage.JOIN: "JOIN",
    Usage.GROUP_BY: "GROUP BY",
    Usage.ORDER_BY: "ORDER BY",
    Usage.QUALIFY: "QUALIFY",
    Usage.OTHER: "OTHER",
}

_Span = tuple[int, int]


def _span(identifier: Any) -> _Span | None:
    """Where the token of an identifier is in the original SQL, if the parser recorded it."""
    if isinstance(identifier, exp.Identifier):
        start, end = identifier.meta.get("start"), identifier.meta.get("end")
        if isinstance(start, int) and isinstance(end, int):
            return start, end + 1
    return None


def _is_name_token(identifier: exp.Identifier) -> bool:
    """True for identifiers that name a table or column (not aliases, CTE names or function names)."""
    parent = identifier.parent
    if isinstance(parent, exp.Column):
        return identifier.arg_key in ("this", "table")
    if isinstance(parent, exp.Table):
        return identifier.arg_key == "this"
    return isinstance(parent, exp.Join) and identifier.arg_key == "using"


def _using_identifiers(tree: exp.Expr) -> list[exp.Identifier]:
    return [
        identifier
        for join in tree.find_all(exp.Join)
        for identifier in join.args.get("using") or []
        if isinstance(identifier, exp.Identifier)
    ]


def _written_identifiers(tree: exp.Expr) -> dict[_Span, WrittenIdentifier]:
    found: dict[_Span, WrittenIdentifier] = {}
    for identifier in tree.find_all(exp.Identifier):
        span = _span(identifier)
        original = _original(identifier)
        if span is not None and original is not None and _is_name_token(identifier):
            found[span] = WrittenIdentifier(span[0], span[1], original[0], original[1])
    return found


def _target(identifier: Any, table: Table, column: Column | None, location: str) -> SpellingTarget | None:
    span = _span(identifier)
    original = _original(identifier)
    if span is None or original is None:
        return None
    return SpellingTarget(span[0], span[1], original[0], original[1], table, column, location)


def _table_targets(tree: exp.Expr, context: _Context) -> tuple[list[SpellingTarget], set[_Span]]:
    """Targets for table names and for table names used as column qualifiers, found before qualify, which
    replaces some of them (``orders.*`` is expanded, for example). Also returns the qualifier tokens that were
    followed, whether or not they are targets."""
    targets: list[SpellingTarget] = []
    followed: set[_Span] = set()
    for node in tree.find_all(exp.Table):
        reference = context.table_reference(node)
        if reference is not None and reference.table is not None:
            target = _target(node.this, reference.table, None, "FROM")
            if target is not None:
                targets.append(target)
    try:
        root = build_scope(tree)
    except (sqlglot_errors.SqlglotError, ValueError, KeyError) as e:
        logger.debug("Scopes could not be built before qualify: %s", e)
        return targets, followed
    if root is None:
        return targets, followed
    for scope in root.traverse():
        for column in find_all_in_scope(scope.expression, exp.Column):
            qualifier = column.args.get("table")
            span = _span(qualifier)
            if span is None:
                continue
            source = _find_source(scope, column.table)
            if source is None:
                continue
            followed.add(span)
            if isinstance(source, exp.Table) and source.args.get("alias") is None:
                reference = context.table_reference(source)
                if reference is not None and reference.table is not None:
                    target = _target(qualifier, reference.table, None, _CLAUSE_KEYWORDS[_usage(column, scope)])
                    if target is not None:
                        targets.append(target)
    return targets, followed


def _schema_column(source: Any, name: str, context: _Context, depth: int = 0) -> tuple[Table, Column] | None:
    """The schema column whose stored name a reference to output column ``name`` of ``source`` must match:
    the column itself for a table, or, for a CTE or subquery, the column its output passes through unchanged
    and unrenamed. None when the name is defined by the query (an alias or a column list) or unknown."""
    if isinstance(source, exp.Table):
        reference = context.table_reference(source)
        table = reference.table if reference is not None else None
        column = table.column(name) if table is not None else None
        return (table, column) if table is not None and column is not None else None
    if not isinstance(source, Scope) or depth > 100:
        return None
    expression = source.expression
    alias = expression.parent.args.get("alias") if isinstance(expression.parent, (exp.CTE, exp.Subquery)) else None
    if isinstance(alias, exp.TableAlias) and alias.meta.get(_COLUMN_LIST):
        return None
    if isinstance(expression, exp.SetOperation):
        branches = source.set_operation_scopes
        return _schema_column(branches[0], name, context, depth + 1) if branches else None
    if not isinstance(expression, exp.Select):
        return None
    for projection in expression.selects:
        if projection.alias_or_name != name:
            continue
        inner = projection
        if isinstance(projection, exp.Alias):
            if _span(projection.args.get("alias")) is not None:
                return None  # renamed in the query
            inner = projection.this
        if not isinstance(inner, exp.Column) or isinstance(inner.this, exp.Star) or inner.name != name:
            return None
        if not inner.table:
            return None
        return _schema_column(_find_source(source, inner.table), inner.name, context, depth + 1)
    return None


def _column_target(column: exp.Column, scope: Scope, context: _Context) -> SpellingTarget | None:
    if not column.table or _span(column.this) is None:
        return None
    found = _schema_column(_find_source(scope, column.table), column.name, context)
    if found is None:
        return None
    return _target(column.this, found[0], found[1], _CLAUSE_KEYWORDS[_usage(column, scope)])


def _alias_tables(tree: exp.Expr) -> None:
    """Give every unaliased table an alias equal to its folded name, as qualify would, but folded like every
    written identifier. qualify's own aliases are normalised for the dialect, so in dialects that upper-case
    unquoted names (Snowflake) a written ``orders.id`` or ``orders.*`` would not match them."""
    for node in tree.find_all(exp.Table):
        if isinstance(node.this, exp.Identifier) and node.args.get("alias") is None:
            node.set("alias", exp.TableAlias(this=exp.to_identifier(node.name, quoted=True)))


def _qualify(tree: exp.Expr, dialect: str, mapping: MappingSchema, qualify_columns: bool) -> exp.Expr:
    return qualify(
        tree,
        dialect=dialect,
        schema=mapping,
        qualify_columns=qualify_columns,
        validate_qualify_columns=False,
        quote_identifiers=False,
        identify=False,
    )


def analyze(sql: str, dialect: str, schema: Schema | None = None) -> QueryLineage:
    """Trace every column reference in ``sql`` to its source columns.

    Args:
        sql: One SELECT query (with CTEs, subqueries and set operations as needed).
        dialect: A sqlglot dialect name.
        schema: Optional. With a schema, ``*`` is expanded, unqualified columns in joins are resolved, and
            names are reported in the schema's spelling.

    Raises:
        AnalysisError: The SQL cannot be parsed, is not a single query, or sqlglot cannot qualify it.
    """
    get_dialect(dialect)
    statement = _parse_query(sql, dialect)
    try:
        return _analyze(sql, dialect, schema, statement)
    except sqlglot_errors.OptimizeError as e:
        # sqlglot reads a scope's sources lazily and refuses, for example, two sources with one alias
        raise AnalysisError(f"The query could not be analysed: {str(e)[:500]}") from e


def _analyze(sql: str, dialect: str, schema: Schema | None, statement: exp.Expr) -> QueryLineage:
    tree = statement.copy()
    _fold_identifiers(tree)
    tables = _collect_tables(tree, schema, dialect)
    mapping = _mapping_schema(schema, dialect)
    context = _Context(dialect, schema, mapping, tables)
    written = _written_identifiers(tree)
    # JOIN ... USING names are never rewritten, so they count as untracked even where qualify keeps them.
    using = {span for span in map(_span, _using_identifiers(tree)) if span is not None}
    targets: list[SpellingTarget] = []
    followed: set[_Span] = set()
    if schema is not None:
        targets, followed = _table_targets(tree, context)
    _alias_tables(tree)
    try:
        tree = _qualify(tree.copy(), dialect, mapping, qualify_columns=True)
    except (sqlglot_errors.SqlglotError, ValueError, KeyError) as first_error:
        # qualify refuses some queries it cannot fully resolve without a schema, such as an unqualified column
        # in a correlated subquery. Qualifying only the tables still lets the columns be resolved below.
        logger.debug("Full qualification failed, qualifying tables only: %s", first_error)
        try:
            tree = _qualify(tree, dialect, mapping, qualify_columns=False)
        except (sqlglot_errors.SqlglotError, ValueError, KeyError) as e:
            raise AnalysisError(f"The query could not be analysed: {str(e)[:500]}") from e
    root = build_scope(tree)
    if root is None:
        raise AnalysisError("The query could not be analysed: sqlglot found no query scope.")

    references: list[ColumnReference] = []
    stars: list[str] = []
    for scope in root.traverse():
        if isinstance(scope.expression, exp.Select):
            for select in scope.expression.selects:
                if isinstance(select, exp.Star) or (
                    isinstance(select, exp.Column) and isinstance(select.this, exp.Star)
                ):
                    stars.append(_restore(select, dialect))
        for column in list(find_all_in_scope(scope.expression, exp.Column)):
            if isinstance(column.this, exp.Star):
                continue
            reference = _reference(column, scope, context)
            if reference is not None:
                references.append(reference)
                if schema is not None and reference.resolved:
                    target = _column_target(column, scope, context)
                    if target is not None:
                        targets.append(target)
    seen = {span for span in map(_span, tree.find_all(exp.Identifier)) if span is not None}
    untracked = [
        identifier
        for span, identifier in written.items()
        if span in using or (span not in seen and span not in followed)
    ]
    return QueryLineage(
        sql=sql,
        dialect=dialect,
        tables=tables,
        columns=references,
        stars=stars,
        spelling_targets=targets,
        untracked_identifiers=sorted(untracked, key=lambda identifier: identifier.start),
    )


def _reference(column: exp.Column, scope: Scope, context: _Context) -> ColumnReference | None:
    usage = _usage(column, scope)
    projection = _output_projection(column, scope, usage, context.dialect)
    if projection is not None:
        inner = projection.this if isinstance(projection, exp.Alias) else projection
        if not (
            isinstance(scope.expression, exp.Select)
            and isinstance(inner, exp.Column)
            and inner.name == column.name
            and inner.args.get("table") is not None
            and _original(column.this) is not None
        ):
            return None  # an output column defined by an expression, a set operation or a position
        # The output column is a plain column: resolve the name as that column, so its case is still checked.
        column.set("table", inner.args["table"].copy())
    refers_to_alias = (
        not column.table
        and usage in (Usage.ORDER_BY, Usage.GROUP_BY, Usage.HAVING, Usage.QUALIFY)
        and column.name in _alias_names(scope)
    )
    if refers_to_alias and usage is Usage.ORDER_BY:
        return None  # ORDER BY names an output column; its sources are recorded at the projection
    original = _original(column.this)
    name, quoted = original if original is not None else (column.name, False)
    predicate = _predicate(column, context.dialect)
    sql = _restore(column, context.dialect)

    def build(**extra: Any) -> ColumnReference:
        return ColumnReference(name=name, sql=sql, usage=usage, predicate=predicate, quoted=quoted, **extra)

    if not column.table:
        alias, reason, candidates, certain = _resolve_unqualified(column, scope, context)
        if refers_to_alias and (alias is None or not certain):
            return None  # not known to be an input column, so it names an output column
        if alias is None:
            only = list(_selected_sources(scope).values())
            table_ref = context.table_reference(only[0]) if len(only) == 1 and isinstance(only[0], exp.Table) else None
            return build(unresolved=reason, candidates=tuple(candidates), table=table_ref)
        column.set("table", exp.to_identifier(alias, quoted=True))

    source = _find_source(scope, column.table)
    if isinstance(source, exp.Table):
        reference = context.table_reference(source)
        if reference is None:
            return build(unresolved="untraceable")
        context.spellings.setdefault((source.meta[_TABLE_INDEX], column.name), name)
        table = reference.table
        if table is not None and table.column(column.name) is None:
            return build(table=reference, unresolved="not_found", candidates=tuple(c.name for c in table.columns))
        source_column = context.source_column(source, column.name, True)
        sources = (source_column,) if source_column is not None else ()
        return build(sources=sources, table=reference)
    if isinstance(source, Scope):
        if column.name not in _projection_names(source) and not _scope_has_unexpanded_star(source):
            names, _ = _available_names({column.table: source}, context)
            return build(unresolved="not_found", candidates=tuple(names))
        traced, complete = _trace(column.name, source, context)
        if not traced or not complete:
            return build(sources=tuple(traced), unresolved="untraceable")
        return build(sources=tuple(traced))
    return build(unresolved="untraceable")
