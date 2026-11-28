"""Dialect lookups shared by the checks."""

from __future__ import annotations

from sqlglot.dialects.dialect import Dialect, NormalizationStrategy

from sql_guardrails.errors import UnsupportedDialectError

# Dialects whose default collation compares strings case-insensitively, so 'ca' = 'CA' is true.
CASE_INSENSITIVE_COLLATION_DIALECTS = frozenset({"mysql", "tsql"})


def get_dialect(dialect: str) -> Dialect:
    """Return the sqlglot dialect for a dialect name, or raise UnsupportedDialectError."""
    if not isinstance(dialect, str) or not dialect:
        raise UnsupportedDialectError(f"A sqlglot dialect name is required, got {dialect!r}.")
    try:
        return Dialect.get_or_raise(dialect)
    except ValueError as e:
        raise UnsupportedDialectError(f"Unknown sqlglot dialect {dialect!r}.") from e


# Dialects whose column names are case-insensitive even though sqlglot treats their identifiers as
# case-sensitive (MySQL table names can be case-sensitive, depending on lower_case_table_names; columns never are).
CASE_INSENSITIVE_COLUMN_DIALECTS = frozenset({"mysql"})


def resolved_spelling(name: str, quoted: bool, dialect: str, is_table: bool) -> str | None:
    """Return the name the database looks up for an identifier written as ``name``.

    Returns None when the dialect matches this kind of identifier case-insensitively, in which case
    spelling never matters.
    """
    if not is_table and dialect in CASE_INSENSITIVE_COLUMN_DIALECTS:
        return None
    strategy = get_dialect(dialect).normalization_strategy
    if strategy is NormalizationStrategy.CASE_INSENSITIVE:
        return None
    if strategy is NormalizationStrategy.CASE_INSENSITIVE_EXCEPT_TABLES:
        return name if is_table else None
    if quoted or strategy is NormalizationStrategy.CASE_SENSITIVE:
        return name
    if strategy is NormalizationStrategy.UPPERCASE:
        return name.upper()
    return name.lower()


def quote(name: str, dialect: Dialect) -> str:
    """Render ``name`` as a quoted identifier in ``dialect``."""
    from sqlglot import exp

    return exp.to_identifier(name, quoted=True).sql(dialect=dialect)
