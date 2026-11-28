"""Auto-quoting: rewrite table and column names so the database resolves them to the schema's spelling.

In Postgres an unquoted ``CustomerID`` is folded to ``customerid``; if the column was created as
``"CustomerID"`` the query fails. :func:`quote_identifiers` finds every table and column name in a query that
refers to a schema identifier which must be spelled exactly (see :func:`exact_spelling`) and that, as written,
the database would resolve to a different spelling, and replaces just that token with the quoted schema
spelling. Everything else in the text (whitespace, comments, literals, keyword case, aliases) is left as it was,
so a query that needs no change comes back byte-identical.

The rewrite is refused, with a reason, when it cannot be shown to be safe: the query has an unknown or
ambiguous table or column, a name that needs quoting is used where the analysis cannot follow it (a
``JOIN ... USING`` list, for example), or the rewritten query does not analyse to the same lineage.
"""

from __future__ import annotations

import itertools
from dataclasses import dataclass, field

from sql_guardrails._dialects import exact_spelling, get_dialect, quote, resolved_spelling
from sql_guardrails.errors import AnalysisError
from sql_guardrails.issues import Fix, IssueCode
from sql_guardrails.lineage import QueryLineage, SpellingTarget, analyze
from sql_guardrails.schema import Schema

__all__ = ["BLOCKING_CODES", "QuotingResult", "exact_spelling", "quote_identifiers"]

BLOCKING_CODES = frozenset(
    {
        IssueCode.UNANALYSABLE,
        IssueCode.UNKNOWN_TABLE,
        IssueCode.AMBIGUOUS_TABLE,
        IssueCode.UNKNOWN_COLUMN,
        IssueCode.AMBIGUOUS_COLUMN,
    }
)
"""Issue codes that make a rewrite unsafe: while a name does not resolve, its correct spelling is unknown."""


@dataclass
class QuotingResult:
    """The outcome of :func:`quote_identifiers`.

    Attributes:
        sql: The corrected SQL (identical to the input when nothing needed quoting), or None when the rewrite
            was refused.
        fixes: One entry per token that was rewritten.
        skipped: Why the rewrite was refused, or None.
    """

    sql: str | None
    fixes: list[Fix] = field(default_factory=list)
    skipped: str | None = None


def _needs_fix(target: SpellingTarget, dialect: str) -> str | None:
    """The spelling ``target`` must have, or None when it already resolves correctly."""
    is_table = target.column is None
    identifier = target.table if target.column is None else target.column
    if not exact_spelling(identifier.name, identifier.case_sensitive, dialect, is_table):
        return None
    spelled = resolved_spelling(target.name, target.quoted, dialect, is_table)
    if spelled is None or spelled == identifier.name:
        return None
    return identifier.name


def _identifier_name(target: SpellingTarget) -> str:
    if target.column is None:
        return target.table.qualified_name
    return f"{target.table.qualified_name}.{target.column.name}"


def _untracked_spelling(lineage: QueryLineage, written: str, quoted: bool) -> str | None:
    """The schema spelling a name the analysis could not follow might have to take: that of any table in the
    query, or any column of one, with the same name, that must be spelled exactly and that ``written`` misses."""
    folded = written.casefold()
    for reference in lineage.tables:
        table = reference.table
        if table is None:
            continue
        candidates = [(table.name, table.case_sensitive, True)]
        candidates += [(column.name, column.case_sensitive, False) for column in table.columns]
        for name, flag, is_table in candidates:
            if name.casefold() != folded or not exact_spelling(name, flag, lineage.dialect, is_table):
                continue
            spelled = resolved_spelling(written, quoted, lineage.dialect, is_table)
            if spelled is not None and spelled != name:
                return name
    return None


def _plan(lineage: QueryLineage) -> tuple[list[Fix], str | None]:
    """The fixes the lineage calls for, or a reason they cannot be made."""
    dialect = lineage.dialect
    sqlglot_dialect = get_dialect(dialect)
    sql = lineage.sql
    by_span: dict[tuple[int, int], Fix] = {}
    for target in lineage.spelling_targets:
        spelling = _needs_fix(target, dialect)
        if spelling is None:
            continue
        written = sql[target.start : target.end]
        expected = quote(target.name, sqlglot_dialect) if target.quoted else target.name
        if written != expected:
            return [], (
                f"The name `{target.name}` could not be located in the query text, so `{spelling}` could not be "
                "quoted automatically."
            )
        fix = Fix(
            identifier=_identifier_name(target),
            written=written,
            replacement=quote(spelling, sqlglot_dialect),
            location=target.location,
            start=target.start,
            end=target.end,
        )
        previous = by_span.get((target.start, target.end))
        if previous is not None and previous.replacement != fix.replacement:
            return [], f"The name `{target.name}` refers to identifiers spelled differently, so it was not quoted."
        by_span[(target.start, target.end)] = fix
    untracked = [(identifier.name, identifier.quoted) for identifier in lineage.untracked_identifiers]
    untracked += [(ref.name, ref.quoted) for ref in lineage.columns if ref.unresolved == "untraceable"]
    for name, quoted in untracked:
        spelling = _untracked_spelling(lineage, name, quoted)
        if spelling is not None:
            return [], (
                f"`{name}` is used where the analysis cannot follow it (for example in JOIN ... USING), so the "
                f"query was not rewritten to quote `{spelling}`."
            )
    fixes = sorted(by_span.values(), key=lambda fix: fix.start)
    for before, after in itertools.pairwise(fixes):
        if after.start < before.end:
            return [], "Two names that need quoting overlap in the query text, so it was not rewritten."
    return fixes, None


def _apply(sql: str, fixes: list[Fix]) -> str:
    parts = []
    position = 0
    for fix in fixes:
        parts.append(sql[position : fix.start])
        parts.append(fix.replacement)
        position = fix.end
    parts.append(sql[position:])
    return "".join(parts)


def _signature(lineage: QueryLineage) -> list[object]:
    """What a rewrite must not change: tables, and per column reference its clause, sources and predicate."""
    tables = [tuple(table.qualified_name for table in ref.matches) for ref in lineage.tables]
    columns = [
        (
            ref.usage,
            ref.unresolved,
            tuple(source.qualified_name for source in ref.sources),
            (
                None
                if ref.predicate is None
                else (ref.predicate.operator, ref.predicate.values, ref.predicate.negated, ref.predicate.functions)
            ),
        )
        for ref in lineage.columns
    ]
    return [tables, columns]


def quote_identifiers(lineage: QueryLineage, schema: Schema) -> QuotingResult:
    """Rewrite the query of ``lineage`` (made by :func:`~sql_guardrails.lineage.analyze` with ``schema``) so every
    table and column name that must be spelled exactly is quoted with the schema's spelling.

    This does not check for unknown tables or columns; :func:`sql_guardrails.validate.validate` refuses the
    rewrite when there are any (see :data:`BLOCKING_CODES`).
    """
    fixes, reason = _plan(lineage)
    if reason is not None:
        return QuotingResult(sql=None, skipped=reason)
    if not fixes:
        return QuotingResult(sql=lineage.sql)
    corrected = _apply(lineage.sql, fixes)
    try:
        rewritten = analyze(corrected, lineage.dialect, schema)
    except AnalysisError as e:
        return QuotingResult(sql=None, skipped=f"The quoted query could not be analysed ({e.reason}).")
    remaining, _ = _plan(rewritten)
    if remaining or _signature(rewritten) != _signature(lineage):
        return QuotingResult(sql=None, skipped="The quoted query did not check out as equivalent, so it was not used.")
    return QuotingResult(sql=corrected, fixes=fixes)
