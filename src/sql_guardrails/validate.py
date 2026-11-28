"""Check a query against a schema and collect every problem as an :class:`~sql_guardrails.issues.Issue`.

Checks, in order:

* the query can be analysed at all (``unanalysable`` otherwise; never a silent pass);
* every table exists (``unknown_table``, ``ambiguous_table``);
* every column exists in the table it reads from (``unknown_column``) and is not ambiguous
  (``ambiguous_column``);
* identifiers the schema marks case-sensitive are spelled so the database resolves them (``identifier_case``);
* value grounding: string literals compared with a column are among that column's known values
  (``unknown_value``), with close-match suggestions.

Value grounding rules:

* Known values come from the schema (``Column.values``) or, if the schema has none, from the ``value_lookup``
  callback. A column with no known values is skipped. A callback that raises gives a ``value_lookup_failed``
  warning and the column is skipped.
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
from collections.abc import Callable, Iterable, Sequence
from typing import Any

from sqlglot import errors as sqlglot_errors
from sqlglot import exp

from sql_guardrails._dialects import CASE_INSENSITIVE_COLLATION_DIALECTS, get_dialect, quote, resolved_spelling
from sql_guardrails.errors import AnalysisError
from sql_guardrails.issues import CheckResult, Issue, IssueCode, Severity
from sql_guardrails.lineage import ColumnReference, Predicate, QueryLineage, SourceColumn, Usage, analyze
from sql_guardrails.schema import Column, Schema

__all__ = ["ValueLookup", "validate", "validate_lineage"]

logger = logging.getLogger(__name__)

ValueLookup = Callable[[SourceColumn], Iterable[Any] | None]
"""Called with a physical column; returns its distinct values, or None if they are unknown."""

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
    check_values: bool = True,
    max_listed_values: int = 50,
) -> CheckResult:
    """Validate ``sql`` against ``schema``.

    Args:
        sql: One SELECT query.
        dialect: A sqlglot dialect name.
        schema: The tables the query may use.
        value_lookup: Optional callback returning the distinct values of a column, used when the schema lists
            none. It is called at most once per column per call to ``validate``.
        check_values: Set False to skip value grounding.
        max_listed_values: The most known values to quote back in one message.

    Returns:
        A result holding every issue found, and the lineage when the query could be analysed.
    """
    get_dialect(dialect)
    result = CheckResult(sql=sql, dialect=dialect)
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
        return result
    result.lineage = lineage
    result.extend(
        validate_lineage(
            lineage,
            schema,
            value_lookup=value_lookup,
            check_values=check_values,
            max_listed_values=max_listed_values,
        )
    )
    return result


def validate_lineage(
    lineage: QueryLineage,
    schema: Schema,
    *,
    value_lookup: ValueLookup | None = None,
    check_values: bool = True,
    max_listed_values: int = 50,
) -> list[Issue]:
    """Run the checks on an existing :class:`~sql_guardrails.lineage.QueryLineage` (made with the same schema)."""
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
        grounder = _Grounder(lineage.dialect, schema, value_lookup, max_listed_values)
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


def _table_issues(lineage: QueryLineage, schema: Schema, dialect: Any) -> list[Issue]:
    issues = []
    dialect_name = lineage.dialect
    qualified = [table.qualified_name for table in schema.tables]
    for ref in lineage.tables:
        if not ref.matches:
            suggestions = _suggest_names(ref.qualified_name, qualified)
            if not suggestions:
                close_names = {name.casefold() for name in _suggest_names(ref.name, [t.name for t in schema.tables])}
                suggestions = tuple(t.qualified_name for t in schema.tables if t.name.casefold() in close_names)[:3]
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


def _quote_values(values: Sequence[str]) -> str:
    return ", ".join("'" + value.replace("'", "''") + "'" for value in values)


class _Grounder:
    def __init__(self, dialect: str, schema: Schema, value_lookup: ValueLookup | None, max_listed_values: int):
        self.dialect = dialect
        self.schema = schema
        self.value_lookup = value_lookup
        self.max_listed_values = max_listed_values
        self.cache: dict[str, list[str] | None] = {}
        self.failed: set[str] = set()

    def _schema_column(self, source: SourceColumn) -> Column | None:
        table = self.schema.table(source.table, schema=source.schema, database=source.database)
        return table.column(source.column) if table is not None else None

    def _known_values(self, source: SourceColumn, column: Column) -> tuple[list[str] | None, Issue | None]:
        if column.values is not None:
            return [str(v) for v in column.values if v is not None], None
        if self.value_lookup is None:
            return None, None
        key = source.qualified_name.casefold()
        if key not in self.cache:
            try:
                found = self.value_lookup(source)
            except Exception as e:  # the callback is caller code; report its failure instead of crashing
                logger.debug("Value lookup failed for %s", source.qualified_name, exc_info=True)
                self.cache[key] = None
                if key not in self.failed:
                    self.failed.add(key)
                    return None, Issue(
                        code=IssueCode.VALUE_LOOKUP_FAILED,
                        message=f"The values of `{source.qualified_name}` could not be fetched "
                        f"({type(e).__name__}), so the literals compared with it were not checked.",
                        severity=Severity.WARNING,
                        identifier=source.qualified_name,
                    )
                return None, None
            self.cache[key] = None if found is None else [str(v) for v in found if v is not None]
        return self.cache[key], None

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
        for source in sources:
            column = self._schema_column(source)
            if column is None or not _is_text_type(column.type, self.dialect):
                return issues
            values, issue = self._known_values(source, column)
            if issue is not None:
                issues.append(issue)
            if values is None:
                return issues
            transformed = values
            for function in predicate.functions:
                transformed = [_STRING_FUNCTIONS[function](v) for v in transformed]
            candidates.append((source, list(dict.fromkeys(transformed))))

        case_insensitive = predicate.operator == "ILIKE" or self.dialect in CASE_INSENSITIVE_COLLATION_DIALECTS
        unmatched = [
            literal
            for literal in dict.fromkeys(predicate.string_values)
            if not any(self._matches(literal, predicate, values, case_insensitive) for _, values in candidates)
        ]
        if unmatched:
            issues.append(self._issue(reference, predicate, candidates, unmatched))
        return issues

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
        unmatched: list[str],
    ) -> Issue:
        location = _location(reference)
        clause = _where(reference)
        names = [source.qualified_name for source, _ in candidates]
        target = " / ".join(f"`{name}`" for name in names)
        for function in predicate.functions:
            target = f"{function}({target})"
        all_values = list(dict.fromkeys(v for _, values in candidates for v in values))
        suggestions: list[str] = []
        hints = []
        for literal in unmatched:
            found = suggest_values(literal, all_values)
            suggestions.extend(s for s in found if s not in suggestions)
            if found:
                hints.append(f"for '{literal}' did you mean {' or '.join(repr(s) for s in found)}?")
        pattern = predicate.operator in _PATTERN_OPERATORS
        listed = _quote_values(unmatched)
        if pattern:
            what = (
                f"the pattern {listed}, which matches none of its values"
                if len(unmatched) == 1
                else (f"the patterns {listed}, which match none of its values")
            )
        else:
            what = (
                f"{listed}, which is not one of its values"
                if len(unmatched) == 1
                else (f"{listed}, which are not among its values")
            )
        effect = (
            " so the condition excludes nothing"
            if predicate.negated or predicate.operator in ("!=", "IS DISTINCT FROM")
            else " so the query will return no rows for it"
        )
        message = f"In {clause}, {target} is compared with {what},{effect}."
        if hints:
            message += " " + " ".join(hint[0].upper() + hint[1:] for hint in hints)
        if not all_values:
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
            identifier=names[0] if len(names) == 1 else ", ".join(names),
            location=location,
            suggestions=tuple(suggestions),
        )
