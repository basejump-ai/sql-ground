"""The optional limit on how many characters a query may have."""

from __future__ import annotations

from typing import Any

import pytest
import sqlglot

from sql_guardrails import CheckFailedError, Guardrails, IssueCode, Schema, check, validate_sql
from sql_guardrails.validate import query_length_issues
from tests.conftest import DIALECTS

SQL = "SELECT id FROM sales.orders WHERE region = 'CA'"


def _padded(length: int) -> str:
    """A valid query of exactly ``length`` characters."""
    return SQL + " " * (length - len(SQL))


def _very_long() -> str:
    sql = "SELECT id FROM sales.orders WHERE id IN (" + ", ".join(str(i) for i in range(20_000)) + ")"
    assert len(sql) > 100_000
    return sql


@pytest.mark.parametrize("dialect", DIALECTS)
def test_off_by_default(dialect: str, sales_schema: Schema) -> None:
    sql = _very_long()
    assert check(sql, dialect, sales_schema).ok
    assert check(sql, dialect).ok
    assert validate_sql(sql, dialect, sales_schema).ok
    assert Guardrails(dialect, sales_schema).check(sql).ok
    assert Guardrails(dialect).max_query_length is None
    assert query_length_issues(sql, None) == []


@pytest.mark.parametrize(("length", "ok"), [(len(SQL), True), (99, True), (100, True), (101, False), (5000, False)])
def test_under_at_and_over_the_limit(length: int, ok: bool, sales_schema: Schema) -> None:
    sql = _padded(length)
    assert len(sql) == length
    expected = [] if ok else [IssueCode.QUERY_TOO_LONG]
    assert [issue.code for issue in query_length_issues(sql, 100)] == expected
    assert check(sql, "postgres", sales_schema, max_query_length=100).codes() == expected
    assert check(sql, "postgres", max_query_length=100).codes() == expected
    assert validate_sql(sql, "postgres", sales_schema, max_query_length=100).codes() == expected
    assert check(sql, "postgres", sales_schema, max_query_length=100).ok is ok


@pytest.mark.parametrize("dialect", DIALECTS)
def test_available_from_every_entry_point(dialect: str, sales_schema: Schema) -> None:
    sql = _padded(101)
    assert validate_sql(sql, dialect, sales_schema, max_query_length=100).codes() == [IssueCode.QUERY_TOO_LONG]
    assert check(sql, dialect, sales_schema, max_query_length=100).codes() == [IssueCode.QUERY_TOO_LONG]
    assert check(sql, dialect, max_query_length=100).codes() == [IssueCode.QUERY_TOO_LONG]
    assert Guardrails(dialect, sales_schema, max_query_length=100).check(sql).codes() == [IssueCode.QUERY_TOO_LONG]
    assert Guardrails(dialect, max_query_length=100).check(sql).codes() == [IssueCode.QUERY_TOO_LONG]


def test_message_states_the_length_and_the_limit(sales_schema: Schema) -> None:
    result = check(_padded(1234), "postgres", sales_schema, max_query_length=1000)
    [issue] = result.issues
    assert issue.message == (
        "The query is 1234 characters long. Queries longer than 1000 characters are not allowed: "
        "write a shorter query."
    )
    assert issue.location == "statement"
    assert result.feedback() == (
        "The SQL query has 1 problem. Fix every one and write the whole query again.\n" + f"- {issue.message}"
    )


def test_length_is_counted_in_characters_not_bytes() -> None:
    sql = "SELECT 'ééééé' AS x"
    assert len(sql) == 19
    assert len(sql.encode("utf-8")) == 24
    assert check(sql, "postgres", max_query_length=19).ok
    assert check(sql, "postgres", max_query_length=18).codes() == [IssueCode.QUERY_TOO_LONG]


def test_whitespace_and_comments_count() -> None:
    sql = "  SELECT 1 -- one\n"
    assert check(sql, "postgres", max_query_length=len(sql)).ok
    assert check(sql, "postgres", max_query_length=len(sql) - 1).codes() == [IssueCode.QUERY_TOO_LONG]


def test_over_limit_query_gets_no_other_check(sales_schema: Schema) -> None:
    # Each of these fails another check when it is short enough to be looked at.
    for sql in (
        "DROP TABLE sales.orders",
        "SELECT * FROM (",
        "SELECT nope FROM sales.orders",
        "SELECT * FROM sales.returns",
    ):
        assert not check(sql, "postgres", sales_schema, reject_star=True).ok
        result = check(sql, "postgres", sales_schema, reject_star=True, max_query_length=5)
        assert result.codes() == [IssueCode.QUERY_TOO_LONG]
        assert result.lineage is None
        assert result.corrected_sql is None
        assert result.fixes == []
        assert result.correction_skipped == "The query is over the length limit, so it was not rewritten."
        assert check(sql, "postgres", sales_schema, max_query_length=5, auto_quote=False).correction_skipped is None
        validated = validate_sql(sql, "postgres", sales_schema, max_query_length=5)
        assert validated.codes() == [IssueCode.QUERY_TOO_LONG]
        assert validated.lineage is None
        assert validated.corrected_sql is None


def test_over_limit_query_is_not_parsed(sales_schema: Schema, monkeypatch: pytest.MonkeyPatch) -> None:
    def fail(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("the SQL parser was called")

    for name in ("parse", "parse_one", "tokenize"):
        monkeypatch.setattr(sqlglot, name, fail)
    monkeypatch.setattr(sqlglot.Dialect, "parse", fail)
    monkeypatch.setattr(sqlglot.Dialect, "tokenize", fail)
    sql = _padded(101)
    assert check(sql, "postgres", sales_schema, max_query_length=100).codes() == [IssueCode.QUERY_TOO_LONG]
    assert check(sql, "postgres", max_query_length=100, reject_star=True).codes() == [IssueCode.QUERY_TOO_LONG]
    assert validate_sql(sql, "postgres", sales_schema, max_query_length=100).codes() == [IssueCode.QUERY_TOO_LONG]
    # The same query within the limit does reach the parser.
    with pytest.raises(AssertionError, match="the SQL parser was called"):
        check(sql, "postgres", sales_schema, max_query_length=101)
    with pytest.raises(AssertionError, match="the SQL parser was called"):
        validate_sql(sql, "postgres", sales_schema, max_query_length=101)


def test_raise_for_issues_carries_the_message() -> None:
    with pytest.raises(CheckFailedError, match="Queries longer than 10 characters are not allowed"):
        check(SQL, "postgres", max_query_length=10).raise_for_issues()


@pytest.mark.parametrize("value", [0, -1, -100, 1.5, 100.0, "100", True, False, [100]])
def test_invalid_limit_is_rejected(value: Any, sales_schema: Schema) -> None:
    message = "max_query_length must be a positive integer or None"
    with pytest.raises(ValueError, match=message):
        Guardrails("postgres", sales_schema, max_query_length=value)
    with pytest.raises(ValueError, match=message):
        check(SQL, "postgres", sales_schema, max_query_length=value)
    with pytest.raises(ValueError, match=message):
        validate_sql(SQL, "postgres", sales_schema, max_query_length=value)
    with pytest.raises(ValueError, match=message):
        query_length_issues(SQL, value)


def test_smallest_limit_is_one() -> None:
    assert Guardrails("postgres", max_query_length=1).check("SELECT 1").codes() == [IssueCode.QUERY_TOO_LONG]
