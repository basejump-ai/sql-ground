"""Check a query against a schema and collect every problem as an :class:`~sql_ground.issues.Issue`.

Checks, in order:

* optionally, the query is no longer than a maximum number of characters (``query_too_long``), see
  :func:`query_length_issues`; this runs before the query is parsed, and a query over the limit gets no other
  check;
* the query can be analysed at all (``unanalysable`` otherwise; never a silent pass);
* every table exists (``unknown_table``, ``ambiguous_table``);
* every column exists in the table it reads from (``unknown_column``) and is not ambiguous
  (``ambiguous_column``);
* identifiers the schema marks case-sensitive are spelled so the database resolves them (``identifier_case``);
  with auto-quoting on (the default) such names are quoted in ``CheckResult.corrected_sql`` instead of being
  reported, see :mod:`sql_ground.quoting`;
* optionally, no ``*`` in a select list (``select_star``), see :func:`star_issues`;
* value grounding: string literals compared with a column are among that column's known values
  (``unknown_value``), with close-match suggestions.

Value grounding rules:

* Known values come from the schema (``Column.values``) or, if the schema has none, from a callback:
  ``value_lookup(column)`` returns all of the column's values; ``value_search(column, predicate)`` returns the
  values that could match the predicate's literals (and may return more). A column with no known values is
  skipped. A callback that raises gives a ``value_lookup_failed`` warning and the column is skipped. A callback
  that returns :data:`EMPTY_COLUMN` (the column holds no non-null value) gives an ``unverified_value`` warning.
* In an ``IN`` list some of whose literals match, the absent literals are a warning, not an error, unless one
  has a close match the list does not hold.
* ``=``, ``!=``, ``IN`` and ``NOT IN`` need an exact match. ``LIKE`` and ``ILIKE`` patterns must match at least
  one known value (``%`` and ``_`` wildcards; ``\\`` escapes them). ``SIMILAR TO``, regular expressions, range
  comparisons, ``BETWEEN`` and ``IS`` are not checked.
* ``LOWER``, ``UPPER``, ``TRIM``, ``LTRIM`` and ``RTRIM`` around the column are applied to the known values
  before comparing, so ``LOWER(state) = 'California'`` is reported as unable to match. Any other function or
  expression around the column skips the check.
* A cast to a text type is ignored; a cast to any other type skips the check.
* Columns whose schema type is not a text type (or a user-defined type, such as a Postgres enum) are skipped.
  Columns with no type are checked.
* Comparisons are case-sensitive except for ``ILIKE`` and in the ``mysql`` and ``tsql`` dialects, whose default
  collations compare case-insensitively.
* A literal compared with a value derived from several columns (a UNION) must match the values of at least one
  of them. A literal compared with an expression alias (CASE, concatenation, most functions) is not checked.
"""

from __future__ import annotations

import difflib
import logging
import re
import string
from collections.abc import Callable, Iterable, Iterator, Sequence
from enum import Enum
from typing import Any

from sqlglot import errors as sqlglot_errors
from sqlglot import exp

from sql_ground._dialects import CASE_INSENSITIVE_COLLATION_DIALECTS, get_dialect, quote, resolved_spelling
from sql_ground.errors import AnalysisError
from sql_ground.issues import CheckResult, Issue, IssueCode, Severity, ValueContext, ValueDetail
from sql_ground.lineage import (
    PREDICATE_USAGES,
    ColumnReference,
    Predicate,
    QueryLineage,
    SourceColumn,
    TableReference,
    Usage,
    _parse_query,
    analyze,
)
from sql_ground.quoting import BLOCKING_CODES, quote_identifiers
from sql_ground.schema import Column, Schema, Table

__all__ = [
    "EMPTY_COLUMN",
    "ValueLookup",
    "ValueSearch",
    "ValueSignal",
    "fuzzy_pattern",
    "query_length_issues",
    "star_issues",
    "suggest_values",
    "validate",
    "validate_lineage",
]

logger = logging.getLogger(__name__)


class ValueSignal(Enum):
    """What a value callback can return instead of values."""

    EMPTY_COLUMN = "empty_column"
    """The column has no data to check against: the table is empty or the column holds only NULL."""


EMPTY_COLUMN = ValueSignal.EMPTY_COLUMN
"""Return this from ``value_lookup`` or ``value_search`` when the column holds no non-null value at all. The
literals compared with it are then reported as one ``unverified_value`` warning, not as ``unknown_value``."""

ValueLookup = Callable[[SourceColumn], Iterable[Any] | ValueSignal | None]
"""Called with a physical column; returns all of its distinct values, :data:`EMPTY_COLUMN` when it has none, or
None if they are unknown."""

ValueSearch = Callable[[SourceColumn, Predicate], Iterable[Any] | ValueSignal | None]
"""Called with a physical column and the predicate comparing it with literals; returns the column's values
that could equal or match any of the predicate's string literals (more are allowed), :data:`EMPTY_COLUMN` when
the column holds no non-null value at all, or None if unknown. Return the column's raw values: the predicate's
``LOWER``/``UPPER``/``TRIM`` are applied to them here."""

_EXACT_OPERATORS = frozenset({"=", "!=", "IN", "IS NOT DISTINCT FROM", "IS DISTINCT FROM"})
_PATTERN_OPERATORS = frozenset({"LIKE", "ILIKE"})
_STRING_FUNCTIONS: dict[str, Callable[[str], str]] = {
    "LOWER": str.lower,
    "UPPER": str.upper,
    "TRIM": str.strip,
    "LTRIM": str.lstrip,
    "RTRIM": str.rstrip,
}
_TEXT_TYPES = exp.DataType.TEXT_TYPES | {exp.DataType.Type.USERDEFINED}


def validate(
    sql: str,
    dialect: str,
    schema: Schema,
    *,
    value_lookup: ValueLookup | None = None,
    value_search: ValueSearch | None = None,
    check_values: bool = True,
    max_listed_values: int = 50,
    reject_star: bool = False,
    auto_quote: bool = True,
    max_query_length: int | None = None,
) -> CheckResult:
    """Validate ``sql`` against ``schema``.

    Args:
        sql: One SELECT query.
        dialect: A sqlglot dialect name.
        schema: The tables the query may use.
        value_lookup: Optional callback returning all distinct values of a column, used when the schema lists
            none. It is called at most once per column per call to ``validate``.
        value_search: Optional callback returning the values of a column that could match a predicate, used
            when the schema lists none. It is called at most once per column and predicate. Give
            ``value_lookup`` or ``value_search``, not both.
        check_values: Set False to skip value grounding.
        max_listed_values: The most known values to quote back in one message.
        reject_star: Report every ``*`` in a select list as a ``select_star`` error (see :func:`star_issues`).
        auto_quote: Quote names that must be spelled exactly, in ``corrected_sql``, instead of reporting them
            (see :mod:`sql_ground.quoting`). False keeps the query as written and reports
            ``identifier_case`` issues for names the schema marks ``case_sensitive``.
        max_query_length: The most characters ``sql`` may have. A longer query is not parsed: the result holds
            one ``query_too_long`` error and nothing else (see :func:`query_length_issues`). None, the default,
            means no limit.

    Returns:
        A result holding every issue found, the lineage when the query could be analysed and, with
        ``auto_quote``, the corrected SQL.
    """
    get_dialect(dialect)
    _check_callbacks(value_lookup, value_search)
    result = CheckResult(sql=sql, dialect=dialect)
    result.extend(query_length_issues(sql, max_query_length))
    if not result.ok:
        if auto_quote:
            result.correction_skipped = TOO_LONG_SKIPPED
        return result
    try:
        lineage = analyze(sql, dialect, schema)
    except AnalysisError as e:
        result.extend(
            [
                Issue(
                    code=IssueCode.UNANALYSABLE,
                    message=f"{e.reason} The query could not be checked; rewrite it as one valid SELECT query.",
                    location="statement",
                )
            ]
        )
        if reject_star:
            result.extend(star_issues(sql, dialect, schema, max_listed_values=max_listed_values))
        if auto_quote:
            result.correction_skipped = "The query could not be analysed, so it was not rewritten."
        return result
    result.lineage = lineage
    if reject_star:
        result.extend(star_issues(sql, dialect, schema, max_listed_values=max_listed_values))
    result.extend(
        validate_lineage(
            lineage,
            schema,
            value_lookup=value_lookup,
            value_search=value_search,
            check_values=check_values,
            max_listed_values=max_listed_values,
        )
    )
    if auto_quote:
        _auto_quote(result, lineage, schema)
    return result


TOO_LONG_SKIPPED = "The query is over the length limit, so it was not rewritten."


def check_max_query_length(max_query_length: int | None) -> None:
    """Raise ValueError unless ``max_query_length`` is None or a whole number of at least 1."""
    if max_query_length is None:
        return
    if isinstance(max_query_length, bool) or not isinstance(max_query_length, int) or max_query_length < 1:
        raise ValueError(f"max_query_length must be a positive integer or None, not {max_query_length!r}.")


def query_length_issues(sql: str, max_query_length: int | None) -> list[Issue]:
    """A ``query_too_long`` error when ``sql`` has more than ``max_query_length`` characters.

    The length is ``len(sql)``: characters of the string as given, including whitespace and comments. It is not
    a count of bytes or of tokens. A query of exactly ``max_query_length`` characters passes. None means no
    limit and gives no issues. The SQL is not parsed.
    """
    check_max_query_length(max_query_length)
    if max_query_length is None or len(sql) <= max_query_length:
        return []
    return [
        Issue(
            code=IssueCode.QUERY_TOO_LONG,
            message=(
                f"The query is {len(sql)} characters long. Queries longer than {max_query_length} characters "
                "are not allowed: write a shorter query."
            ),
            location="statement",
        )
    ]


def _check_callbacks(value_lookup: ValueLookup | None, value_search: ValueSearch | None) -> None:
    if value_lookup is not None and value_search is not None:
        raise ValueError("Give value_lookup or value_search, not both.")


def _auto_quote(result: CheckResult, lineage: QueryLineage, schema: Schema) -> None:
    blocking = sorted({issue.code.value for issue in result.issues if issue.code in BLOCKING_CODES})
    if blocking:
        result.correction_skipped = (
            f"The query was not rewritten because it has errors to fix first ({', '.join(blocking)})."
        )
        return
    quoted = quote_identifiers(lineage, schema)
    if quoted.sql is None:
        result.correction_skipped = quoted.skipped
        return
    result.corrected_sql = quoted.sql
    result.fixes = quoted.fixes
    # Every identifier_case issue is a name the rewrite quoted.
    result.issues = [issue for issue in result.issues if issue.code is not IssueCode.IDENTIFIER_CASE]


def validate_lineage(
    lineage: QueryLineage,
    schema: Schema,
    *,
    value_lookup: ValueLookup | None = None,
    value_search: ValueSearch | None = None,
    check_values: bool = True,
    max_listed_values: int = 50,
) -> list[Issue]:
    """Run the checks on an existing :class:`~sql_ground.lineage.QueryLineage` (made with the same schema).

    This reports ``identifier_case`` issues and never rewrites; use :func:`sql_ground.quoting.quote_identifiers`
    on the same lineage for that.
    """
    _check_callbacks(value_lookup, value_search)
    dialect = get_dialect(lineage.dialect)
    issues: list[Issue] = []

    def add(issue: Issue) -> None:
        if issue not in issues:
            issues.append(issue)

    for issue in _table_issues(lineage, schema, dialect):
        add(issue)
    has_unknown_tables = any(i.code in (IssueCode.UNKNOWN_TABLE, IssueCode.AMBIGUOUS_TABLE) for i in issues)
    for issue in _column_issues(lineage, dialect, has_unknown_tables):
        add(issue)
    if check_values:
        grounder = _Grounder(lineage.dialect, schema, value_lookup, value_search, max_listed_values)
        for reference in lineage.columns:
            for issue in grounder.check(reference):
                add(issue)
    return issues


# Tables and columns


def _suggest_names(name: str, candidates: Sequence[str], n: int = 3) -> tuple[str, ...]:
    folded = {candidate.casefold(): candidate for candidate in candidates}
    matches = difflib.get_close_matches(name.casefold(), list(folded), n=n, cutoff=0.6)
    return tuple(folded[match] for match in matches)


def _did_you_mean(suggestions: Sequence[str]) -> str:
    if not suggestions:
        return ""
    return " Did you mean " + " or ".join(f"`{s}`" for s in suggestions) + "?"


def _tables_named(names: Iterable[str], tables: Sequence[Table]) -> list[str]:
    """The qualified names of ``tables`` whose name is one of ``names``, in the order of ``names``."""
    return [table.qualified_name for name in names for table in tables if table.name.casefold() == name.casefold()]


def _table_suggestions(ref: TableReference, schema: Schema, n: int = 3) -> tuple[str, ...]:
    """The schema tables an unknown table reference most plausibly meant, best first: a table of the same name in
    another schema or database, then tables with a close name in the schema the reference names, then close
    qualified names (or, when there are none, close names in any schema)."""
    tables = list(schema.tables)
    ranked = _tables_named([ref.name], tables)
    if ref.schema:
        same_schema = [
            table
            for table in tables
            if (table.schema or "").casefold() == ref.schema.casefold()
            and (not ref.database or (table.database or "").casefold() == ref.database.casefold())
        ]
        ranked += _tables_named(_suggest_names(ref.name, [table.name for table in same_schema], n), same_schema)
    close = list(_suggest_names(ref.qualified_name, [table.qualified_name for table in tables], n))
    if not close:
        close = _tables_named(_suggest_names(ref.name, [table.name for table in tables], n), tables)
    ranked += close
    return tuple(dict.fromkeys(ranked))[:n]


def _table_issues(lineage: QueryLineage, schema: Schema, dialect: Any) -> list[Issue]:
    issues = []
    dialect_name = lineage.dialect
    for ref in lineage.tables:
        if not ref.matches:
            suggestions = _table_suggestions(ref, schema)
            issues.append(
                Issue(
                    code=IssueCode.UNKNOWN_TABLE,
                    message=f"Table `{ref.qualified_name}` does not exist.{_did_you_mean(suggestions)} "
                    "Use only the tables you were given.",
                    identifier=ref.qualified_name,
                    location="FROM",
                    suggestions=suggestions,
                )
            )
        elif len(ref.matches) > 1:
            options = tuple(table.qualified_name for table in ref.matches)
            issues.append(
                Issue(
                    code=IssueCode.AMBIGUOUS_TABLE,
                    message=f"Table `{ref.qualified_name}` is ambiguous: it could be "
                    + " or ".join(f"`{o}`" for o in options)
                    + ". Write the table with its schema.",
                    identifier=ref.qualified_name,
                    location="FROM",
                    suggestions=options,
                )
            )
        else:
            table = ref.matches[0]
            if table.case_sensitive:
                spelled = resolved_spelling(ref.name, ref.quoted, dialect_name, is_table=True)
                if spelled is not None and spelled != table.name:
                    written = quote(table.name, dialect)
                    issues.append(
                        Issue(
                            code=IssueCode.IDENTIFIER_CASE,
                            message=f"Table `{ref.qualified_name}` must be written as {written} (quoted, with "
                            f"exactly this capitalisation); as written the database looks for `{spelled}`.",
                            identifier=table.qualified_name,
                            location="FROM",
                            suggestions=(written,),
                        )
                    )
    return issues


_LOCATIONS = {
    Usage.PROJECTION: ("SELECT", "the SELECT list"),
    Usage.WHERE: ("WHERE", "WHERE"),
    Usage.HAVING: ("HAVING", "HAVING"),
    Usage.JOIN: ("JOIN", "a JOIN condition"),
    Usage.GROUP_BY: ("GROUP BY", "GROUP BY"),
    Usage.ORDER_BY: ("ORDER BY", "ORDER BY"),
    Usage.QUALIFY: ("QUALIFY", "QUALIFY"),
    Usage.OTHER: ("OTHER", "the query"),
}


def _location(reference: ColumnReference) -> str:
    """The clause, as a SQL keyword, for Issue.location."""
    return _LOCATIONS[reference.usage][0]


def _where(reference: ColumnReference) -> str:
    """The clause, as words, for messages."""
    return _LOCATIONS[reference.usage][1]


def _column_issues(lineage: QueryLineage, dialect: Any, has_unknown_tables: bool) -> list[Issue]:
    issues = []
    dialect_name = lineage.dialect
    for ref in lineage.columns:
        location = _location(ref)
        clause = _where(ref)
        if ref.unresolved == "ambiguous":
            options = tuple(f"{alias}.{ref.name}" for alias in ref.candidates)
            issues.append(
                Issue(
                    code=IssueCode.AMBIGUOUS_COLUMN,
                    message=f"Column `{ref.sql}` in {clause} is ambiguous: more than one table in the FROM "
                    f"clause has it. Qualify it with a table alias, for example "
                    + " or ".join(f"`{o}`" for o in options)
                    + ".",
                    identifier=ref.name,
                    location=location,
                    suggestions=options,
                )
            )
        elif ref.unresolved == "not_found":
            suggestions = _suggest_names(ref.name, ref.candidates)
            where = f"table `{ref.table.qualified_name}`" if ref.table is not None else "the tables in its FROM clause"
            issues.append(
                Issue(
                    code=IssueCode.UNKNOWN_COLUMN,
                    message=f"Column `{ref.sql}` in {clause} does not exist in {where}."
                    f"{_did_you_mean(suggestions)} Use only columns that exist.",
                    identifier=(f"{ref.table.qualified_name}.{ref.name}" if ref.table is not None else ref.sql),
                    location=location,
                    suggestions=suggestions,
                )
            )
        elif ref.unresolved == "untraceable":
            if has_unknown_tables:
                continue
            issues.append(
                Issue(
                    code=IssueCode.UNRESOLVED_COLUMN,
                    message=f"Column `{ref.sql}` in {clause} could not be traced to a table, so it was not "
                    "checked.",
                    severity=Severity.WARNING,
                    identifier=ref.sql,
                    location=location,
                )
            )
        elif ref.table is not None and ref.table.table is not None:
            column = ref.table.table.column(ref.name)
            if column is not None and column.case_sensitive:
                spelled = resolved_spelling(ref.name, ref.quoted, dialect_name, is_table=False)
                if spelled is not None and spelled != column.name:
                    written = quote(column.name, dialect)
                    identifier = f"{ref.table.table.qualified_name}.{column.name}"
                    issues.append(
                        Issue(
                            code=IssueCode.IDENTIFIER_CASE,
                            message=f"Column `{ref.sql}` in {clause} must be written as {written} (quoted, "
                            f"with exactly this capitalisation); as written the database looks for `{spelled}`.",
                            identifier=identifier,
                            location=location,
                            suggestions=(written,),
                        )
                    )
    return issues


# Stars


def _is_star(projection: exp.Expr) -> bool:
    return isinstance(projection, exp.Star) or (
        isinstance(projection, exp.Column) and isinstance(projection.this, exp.Star)
    )


def _enclosing(select: exp.Expr) -> exp.Expr | None:
    """The nearest ancestor of a SELECT that is not a set operation or an unaliased wrapper around it."""
    node = select.parent
    while isinstance(node, (exp.SetOperation, exp.Subquery, exp.Paren)):
        if isinstance(node, exp.Subquery) and node.alias:
            return node
        node = node.parent
    return node


def _star_context(select: exp.Select) -> str:
    node: exp.Expr | None = select
    while node is not None:
        if isinstance(node, exp.CTE):
            return f"CTE `{node.alias}`"
        node = node.parent
    return "query" if _enclosing(select) is None else "subquery"


def _select_stars(statement: exp.Expr) -> Iterator[tuple[exp.Select, exp.Expr]]:
    for select in statement.find_all(exp.Select):
        if isinstance(_enclosing(select), exp.Exists):
            continue  # EXISTS only tests whether a row exists; its select list is never read
        for projection in select.expressions:
            if _is_star(projection):
                yield select, projection


def _star_columns(select: exp.Select, projection: exp.Expr, schema: Schema, ctes: set[str]) -> tuple[str, list[str]]:
    """The schema table a star reads and the columns it stands for, when it reads exactly one schema table."""
    qualifier = projection.table if isinstance(projection, exp.Column) else None
    from_ = select.args.get("from_")
    sources = [from_.this] if isinstance(from_, exp.From) else []
    sources += [join.this for join in select.args.get("joins") or []]
    if qualifier:
        sources = [node for node in sources if node.alias_or_name.casefold() == qualifier.casefold()]
    if len(sources) != 1 or not isinstance(sources[0], exp.Table) or not isinstance(sources[0].this, exp.Identifier):
        return "", []
    node = sources[0]
    if not node.db and node.name.casefold() in ctes:
        return "", []
    table = schema.table(node.name, schema=node.db or None, database=node.catalog or None)
    if table is None:
        return "", []
    star = projection.this if isinstance(projection, exp.Column) else projection
    excluded = {c.name.casefold() for c in star.args.get("except_") or [] if isinstance(c, exp.Column)}
    return table.qualified_name, [c.name for c in table.columns if c.name.casefold() not in excluded]


def star_issues(sql: str, dialect: str, schema: Schema | None = None, *, max_listed_values: int = 50) -> list[Issue]:
    """Report every ``*`` in a select list as a ``select_star`` error.

    Counted: ``SELECT *`` and ``SELECT t.*``, also with ``EXCEPT``/``EXCLUDE``/``REPLACE``/``RENAME``, in the
    main query, in CTEs, in derived tables, in set-operation branches and in scalar and ``IN`` subqueries.
    Not counted: ``COUNT(*)`` and any other star that is a function argument, and the select list of an
    ``EXISTS`` subquery, which is never read. With a schema, the message lists the columns the star stands for
    when it reads a single schema table. SQL that cannot be parsed gives no issues here; :func:`validate`
    reports it as ``unanalysable``.
    """
    get_dialect(dialect)
    try:
        statement = _parse_query(sql, dialect)
    except AnalysisError:
        return []
    ctes = {cte.alias.casefold() for cte in statement.find_all(exp.CTE)}
    issues: list[Issue] = []
    for select, projection in _select_stars(statement):
        written = projection.sql(dialect=dialect)
        message = (
            f"The {_star_context(select)} selects `{written}`. Selecting columns with * is not allowed: name "
            "each column you need instead."
        )
        suggestions: tuple[str, ...] = ()
        if schema is not None:
            table, columns = _star_columns(select, projection, schema, ctes)
            if columns:
                suggestions = tuple(columns[:max_listed_values])
                listed = ", ".join(f"`{name}`" for name in suggestions)
                more = f" and {len(columns) - len(suggestions)} more" if len(columns) > len(suggestions) else ""
                message += f" The columns of `{table}` are: {listed}{more}."
        issue = Issue(
            code=IssueCode.SELECT_STAR,
            message=message,
            identifier=written,
            location="SELECT",
            suggestions=suggestions,
        )
        if issue not in issues:
            issues.append(issue)
    return issues


# Value grounding


def _is_text_type(type_: str | None, dialect: str) -> bool:
    if type_ is None:
        return True
    try:
        data_type = exp.DataType.build(type_, dialect=dialect, udt=True)
    except (sqlglot_errors.ParseError, sqlglot_errors.TokenError, ValueError):
        lowered = type_.lower()
        return any(word in lowered for word in ("char", "text", "string", "enum"))
    return data_type.this in _TEXT_TYPES


def _like_regex(pattern: str, case_insensitive: bool) -> re.Pattern[str]:
    parts = []
    i = 0
    while i < len(pattern):
        char = pattern[i]
        if char == "\\" and i + 1 < len(pattern):
            parts.append(re.escape(pattern[i + 1]))
            i += 2
            continue
        parts.append(".*" if char == "%" else "." if char == "_" else re.escape(char))
        i += 1
    return re.compile("".join(parts), re.DOTALL | (re.IGNORECASE if case_insensitive else 0))


def _initials(text: str) -> str:
    return "".join(word[0] for word in re.split(r"[\s_\-]+", text) if word)


def suggest_values(literal: str, values: Sequence[str], n: int = 3) -> tuple[str, ...]:
    """Return the known values ``literal`` most plausibly meant, best first.

    Ranks a case-only difference first, then prefixes and abbreviations in either direction ('calif' and
    'California', 'California' and 'CA', 'New York' and 'NY'), then general similarity.
    """
    target = literal.replace("%", " ").replace("_", " ").strip().casefold()
    if not target:
        return ()
    ranked: list[str] = []

    def add(value: str) -> None:
        if value not in ranked:
            ranked.append(value)

    for value in values:
        if value.casefold() == target:
            add(value)
    for value in values:
        folded = value.casefold()
        if len(folded) < 2:
            continue
        if target.startswith(folded) or folded.startswith(target) or _initials(literal).casefold() == folded:
            add(value)
    folded_map: dict[str, str] = {}
    for value in values:
        folded_map.setdefault(value.casefold(), value)
    for match in difflib.get_close_matches(target, list(folded_map), n=n, cutoff=0.6):
        add(folded_map[match])
    return tuple(ranked[:n])


_SEPARATORS = re.compile(f"[{re.escape(string.punctuation)}\\s]+")


def fuzzy_pattern(value: str) -> str:
    """Build a LIKE pattern that finds stored values resembling ``value``, for the narrowing query of a
    ``value_search`` callback.

    The value is lower-cased, every run of punctuation and whitespace becomes ``%``, and the result is wrapped
    in ``%``: ``'Acme, Inc.'`` gives ``'%acme%inc%'``. Compare it with the lower-cased column,
    ``WHERE LOWER(col) LIKE ?``. A stored value equal to ``value``, or equal to it after ``LOWER``, ``UPPER`` or
    ``TRIM``, matches the pattern (for ASCII text), and so does every value that ``value`` matches when it is
    itself a LIKE pattern, because ``%``, ``_`` and ``\\`` are punctuation. The pattern contains no quote
    characters; pass it as a query parameter all the same. A value with no letters or digits gives ``'%'``.
    """
    words = [word for word in _SEPARATORS.split(value.lower()) if word]
    return "%" + "%".join(words) + "%" if words else "%"


def _quote_values(values: Sequence[str]) -> str:
    return ", ".join("'" + value.replace("'", "''") + "'" for value in values)


_ValueKey = tuple[Any, ...]


class _Grounder:
    def __init__(
        self,
        dialect: str,
        schema: Schema,
        value_lookup: ValueLookup | None,
        value_search: ValueSearch | None,
        max_listed_values: int,
    ):
        self.dialect = dialect
        self.schema = schema
        self.value_lookup = value_lookup
        self.value_search = value_search
        self.max_listed_values = max_listed_values
        self.cache: dict[_ValueKey, list[str] | ValueSignal | None] = {}
        self.failed: set[str] = set()

    def _schema_column(self, source: SourceColumn) -> Column | None:
        table = self.schema.table(source.table, schema=source.schema, database=source.database)
        return table.column(source.column) if table is not None else None

    def _fetch(self, source: SourceColumn, predicate: Predicate) -> Iterable[Any] | ValueSignal | None:
        if self.value_search is not None:
            return self.value_search(source, predicate)
        assert self.value_lookup is not None
        return self.value_lookup(source)

    def _known_values(
        self, source: SourceColumn, column: Column, predicate: Predicate
    ) -> tuple[list[str] | ValueSignal | None, bool, Issue | None]:
        """The values to compare with (or :data:`EMPTY_COLUMN`), whether they may be only some of the column's
        values, and an issue when the callback failed."""
        if column.values is not None:
            return [str(v) for v in column.values if v is not None], False, None
        if self.value_lookup is None and self.value_search is None:
            return None, False, None
        column_key = source.qualified_name.casefold()
        partial = self.value_search is not None
        # A search depends on the literals, so its results are cached per predicate, not per column.
        key: _ValueKey = (
            (column_key, predicate.operator, predicate.values, predicate.negated, predicate.functions, predicate.casts)
            if partial
            else (column_key,)
        )
        if key not in self.cache:
            try:
                found = self._fetch(source, predicate)
            except Exception as e:  # the callback is caller code; report its failure instead of crashing
                logger.debug("Value lookup failed for %s", source.qualified_name, exc_info=True)
                self.cache[key] = None
                if column_key not in self.failed:
                    self.failed.add(column_key)
                    return (
                        None,
                        partial,
                        Issue(
                            code=IssueCode.VALUE_LOOKUP_FAILED,
                            message=f"The values of `{source.qualified_name}` could not be fetched "
                            f"({type(e).__name__}), so the literals compared with it were not checked.",
                            severity=Severity.WARNING,
                            identifier=source.qualified_name,
                        ),
                    )
                return None, partial, None
            if found is None or isinstance(found, ValueSignal):
                self.cache[key] = found
            else:
                self.cache[key] = [str(v) for v in found if v is not None]
        return self.cache[key], partial, None

    def check(self, reference: ColumnReference) -> list[Issue]:
        predicate = reference.predicate
        if predicate is None or not predicate.string_values or not reference.sources:
            return []
        if predicate.operator not in _EXACT_OPERATORS | _PATTERN_OPERATORS:
            return []
        if any(f not in _STRING_FUNCTIONS for f in predicate.functions):
            return []
        if any(not _is_text_type(cast, self.dialect) for cast in predicate.casts):
            return []
        sources = [s for s in reference.sources if s.direct]
        if len(sources) != len(reference.sources):
            return []

        issues: list[Issue] = []
        candidates: list[tuple[SourceColumn, list[str]]] = []
        partial = False
        for source in sources:
            column = self._schema_column(source)
            if column is None or not _is_text_type(column.type, self.dialect):
                return issues
            values, from_search, issue = self._known_values(source, column, predicate)
            if issue is not None:
                issues.append(issue)
            if values is None:
                return issues
            if values is ValueSignal.EMPTY_COLUMN:
                issues.append(self._unverified(reference, predicate, source))
                return issues
            partial = partial or from_search
            transformed = values
            for function in predicate.functions:
                transformed = [_STRING_FUNCTIONS[function](v) for v in transformed]
            candidates.append((source, list(dict.fromkeys(transformed))))

        case_insensitive = predicate.operator == "ILIKE" or self.dialect in CASE_INSENSITIVE_COLLATION_DIALECTS
        literals = list(dict.fromkeys(predicate.string_values))
        unmatched = [
            literal
            for literal in literals
            if not any(self._matches(literal, predicate, values, case_insensitive) for _, values in candidates)
        ]
        if unmatched:
            detail = _value_detail(
                reference, predicate, [source for source, _ in candidates], literals, missing=unmatched
            )
            issues.append(self._issue(reference, predicate, candidates, detail, partial))
        return issues

    @staticmethod
    def _unverified(reference: ColumnReference, predicate: Predicate, source: SourceColumn) -> Issue:
        literals = list(dict.fromkeys(predicate.string_values))
        target = f"`{source.qualified_name}`"
        for function in predicate.functions:
            target = f"{function}({target})"
        one = len(literals) == 1
        return Issue(
            code=IssueCode.UNVERIFIED_VALUE,
            message=f"In {_where(reference)}, {target} is compared with {_quote_values(literals)}, but the column "
            f"has no data to check {'it' if one else 'them'} against (it is empty or holds only NULL), so "
            f"{'it was' if one else 'they were'} not checked.",
            severity=Severity.WARNING,
            identifier=source.qualified_name,
            location=_location(reference),
            value_detail=_value_detail(reference, predicate, [source], literals),
        )

    @staticmethod
    def _matches(literal: str, predicate: Predicate, values: list[str], case_insensitive: bool) -> bool:
        if predicate.operator in _PATTERN_OPERATORS:
            regex = _like_regex(literal, case_insensitive)
            return any(regex.fullmatch(value) for value in values)
        if case_insensitive:
            folded = literal.casefold()
            return any(value.casefold() == folded for value in values)
        return literal in values

    def _issue(
        self,
        reference: ColumnReference,
        predicate: Predicate,
        candidates: list[tuple[SourceColumn, list[str]]],
        detail: ValueDetail,
        partial: bool,
    ) -> Issue:
        unmatched = list(detail.missing)
        location = _location(reference)
        clause = _where(reference)
        names = [source.qualified_name for source, _ in candidates]
        target = " / ".join(f"`{name}`" for name in names)
        for function in predicate.functions:
            target = f"{function}({target})"
        all_values = list(dict.fromkeys(v for _, values in candidates for v in values))
        suggestions: list[str] = []
        hints = []
        listed_already = {literal.casefold() for literal in detail.found}
        misspelled = False
        for literal in unmatched:
            found = suggest_values(literal, all_values)
            suggestions.extend(s for s in found if s not in suggestions)
            if found:
                hints.append(f"for '{literal}' did you mean {' or '.join(repr(s) for s in found)}?")
            # A close match that the list does not already hold suggests a misspelling rather than a deliberate
            # extra value.
            misspelled = misspelled or any(s.casefold() not in listed_already for s in found)
        pattern = predicate.operator in _PATTERN_OPERATORS
        listed = _quote_values(unmatched)
        one = len(unmatched) == 1
        if partial:
            # The values came from a search: they show what exists near the literals, not the whole column.
            if pattern:
                noun, verb = ("pattern", "matches") if one else ("patterns", "match")
                what = f"the {noun} {listed}, which {verb} no value in the database"
            else:
                what = f"{listed}, which {'does' if one else 'do'} not match any value in the database"
        elif pattern:
            what = (
                f"the pattern {listed}, which matches none of its values"
                if one
                else (f"the patterns {listed}, which match none of its values")
            )
        else:
            what = (
                f"{listed}, which is not one of its values" if one else (f"{listed}, which are not among its values")
            )
        severity = Severity.ERROR
        if detail.negated:
            effect = " so the condition excludes nothing"
        elif detail.partial_in_list:
            # Other literals of the list match, so the comparison still selects rows: an extra value listed
            # for data that may appear later is common in correct queries and is only a note, unless it looks
            # like a misspelling of a value the list does not hold.
            others = _quote_values(detail.found)
            effect = (
                f" but the other values in the list ({others}) match, so the query still returns rows for them"
                if detail.context is ValueContext.FILTER
                else f" but the other values in the list ({others}) match, so the comparison is still true for them"
            )
            if not misspelled:
                severity = Severity.WARNING
        elif detail.context is ValueContext.CASE:
            effect = " so that CASE condition is never true for it"
        elif detail.context is ValueContext.EXPRESSION:
            effect = " so the comparison is never true for it"
        else:
            effect = " so the query will return no rows for it"
        message = f"In {clause}, {target} is compared with {what},{effect}."
        if hints:
            message += " " + " ".join(hint[0].upper() + hint[1:] for hint in hints)
        if severity is Severity.WARNING:
            message += f" This is fine if {'it is' if one else 'they are'} listed on purpose."
        if partial:
            if not all_values:
                message += (
                    " No similar value was found either; check the value, or ask the user which value they mean."
                )
            elif len(all_values) <= self.max_listed_values:
                message += f" Values found in the database: {_quote_values(all_values)}."
            else:
                sample = all_values[: self.max_listed_values]
                message += (
                    f" Here are {len(sample)} of the {len(all_values)} values found; match their format: "
                    f"{_quote_values(sample)}."
                )
        elif not all_values:
            message += " The column has no known non-null values."
        elif len(all_values) <= self.max_listed_values:
            message += f" Its values are: {_quote_values(all_values)}."
        else:
            sample = all_values[: self.max_listed_values]
            message += (
                f" Here are {len(sample)} of its {len(all_values)} values; match their format: "
                f"{_quote_values(sample)}."
            )
        return Issue(
            code=IssueCode.UNKNOWN_VALUE,
            message=message,
            severity=severity,
            identifier=names[0] if len(names) == 1 else ", ".join(names),
            location=location,
            suggestions=tuple(suggestions),
            value_detail=detail,
        )


def _is_negated(predicate: Predicate) -> bool:
    """True when the comparison excludes the rows that match: ``!=``, ``NOT IN``, ``NOT LIKE`` and so on, but
    not ``NOT (x != 'a')``."""
    return predicate.negated != (predicate.operator in ("!=", "IS DISTINCT FROM"))


def _value_detail(
    reference: ColumnReference,
    predicate: Predicate,
    sources: Sequence[SourceColumn],
    literals: Sequence[str],
    missing: Sequence[str] = (),
) -> ValueDetail:
    if predicate.in_case:
        context = ValueContext.CASE
    elif reference.usage in PREDICATE_USAGES:
        context = ValueContext.FILTER
    else:
        context = ValueContext.EXPRESSION
    return ValueDetail(
        columns=tuple(source.qualified_name for source in sources),
        operator=predicate.operator,
        negated=_is_negated(predicate),
        context=context,
        literals=tuple(literals),
        missing=tuple(missing),
        found=tuple(literal for literal in literals if literal not in missing) if missing else (),
    )
