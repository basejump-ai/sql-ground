"""The optional rejection of ``*`` in select lists."""

from __future__ import annotations

import pytest

from sql_guardrails import Guardrails, IssueCode, Schema, check, validate_sql
from sql_guardrails.validate import star_issues
from tests.conftest import DIALECTS


@pytest.mark.parametrize(
    ("sql", "dialect", "stars"),
    [
        ("SELECT * FROM sales.orders", "postgres", ["*"]),
        ("SELECT o.* FROM sales.orders o", "postgres", ["o.*"]),
        ("SELECT o.id, c.* FROM sales.orders o JOIN sales.customers c ON o.customer_id = c.id", "postgres", ["c.*"]),
        ("WITH s AS (SELECT * FROM sales.orders) SELECT id FROM s", "postgres", ["*"]),
        ("SELECT id FROM (SELECT * FROM sales.orders) t", "postgres", ["*"]),
        ("SELECT id FROM sales.orders UNION ALL SELECT * FROM sales.returns", "postgres", ["*"]),
        ("SELECT id FROM sales.orders WHERE id IN (SELECT * FROM sales.returns)", "postgres", ["*"]),
        ("SELECT (SELECT * FROM sales.returns LIMIT 1) AS r FROM sales.orders", "postgres", ["*"]),
        # EXCEPT / EXCLUDE still leave the output columns to the table definition
        ("SELECT * EXCEPT (amount) FROM sales.orders", "bigquery", ["* EXCEPT (amount)"]),
        ("SELECT * EXCLUDE (amount) FROM sales.orders", "snowflake", ["* EXCLUDE (amount)"]),
        ("SELECT o.* EXCLUDE (amount) FROM sales.orders o", "duckdb", ["o.* EXCLUDE (amount)"]),
        # not counted: a star that is a function argument, and the never-read select list of EXISTS
        ("SELECT COUNT(*) FROM sales.orders", "postgres", []),
        ("SELECT region, COUNT(*) AS n FROM sales.orders GROUP BY region", "postgres", []),
        (
            "SELECT id FROM sales.orders o WHERE EXISTS (SELECT * FROM sales.returns r WHERE r.order_id = o.id)",
            "postgres",
            [],
        ),
        (
            "SELECT id FROM sales.orders o WHERE NOT EXISTS (SELECT * FROM sales.returns r WHERE r.order_id = o.id)",
            "postgres",
            [],
        ),
        # but a star in a CTE or derived table inside EXISTS is read, so it is counted
        (
            "SELECT id FROM sales.orders o WHERE EXISTS (SELECT 1 FROM (SELECT * FROM sales.returns) r "
            "WHERE r.order_id = o.id)",
            "postgres",
            ["*"],
        ),
    ],
)
def test_what_counts_as_a_star(sql: str, dialect: str, stars: list[str], sales_schema: Schema) -> None:
    for schema in (sales_schema, None):
        issues = star_issues(sql, dialect, schema)
        assert [issue.identifier for issue in issues] == stars
        assert all(issue.code is IssueCode.SELECT_STAR and issue.location == "SELECT" for issue in issues)
        result = check(sql, dialect, schema, reject_star=True)
        assert [i.identifier for i in result.issues if i.code is IssueCode.SELECT_STAR] == stars


@pytest.mark.parametrize("dialect", DIALECTS)
def test_off_by_default(dialect: str, sales_schema: Schema) -> None:
    assert check("SELECT * FROM sales.orders", dialect, sales_schema).ok
    assert check("SELECT * FROM sales.orders", dialect).ok
    assert validate_sql("SELECT * FROM sales.orders", dialect, sales_schema).ok


@pytest.mark.parametrize("dialect", DIALECTS)
def test_available_from_every_entry_point(dialect: str, sales_schema: Schema) -> None:
    sql = "SELECT * FROM sales.returns"
    assert validate_sql(sql, dialect, sales_schema, reject_star=True).codes() == [IssueCode.SELECT_STAR]
    assert check(sql, dialect, sales_schema, reject_star=True).codes() == [IssueCode.SELECT_STAR]
    assert check(sql, dialect, reject_star=True).codes() == [IssueCode.SELECT_STAR]
    assert Guardrails(dialect, sales_schema, reject_star=True).check(sql).codes() == [IssueCode.SELECT_STAR]
    assert Guardrails(dialect, reject_star=True).check(sql).codes() == [IssueCode.SELECT_STAR]


def test_message_names_the_columns_with_a_schema(sales_schema: Schema) -> None:
    [issue] = check("SELECT * FROM sales.returns", "postgres", sales_schema, reject_star=True).issues
    assert issue.message == (
        "The query selects `*`. Selecting columns with * is not allowed: name each column you need instead. "
        "The columns of `sales.returns` are: `id`, `order_id`, `reason`."
    )
    assert issue.suggestions == ("id", "order_id", "reason")
    [issue] = check("SELECT * FROM sales.returns", "postgres", reject_star=True).issues
    assert issue.message == (
        "The query selects `*`. Selecting columns with * is not allowed: name each column you need instead."
    )


def test_message_says_where_the_star_is(sales_schema: Schema) -> None:
    sql = "WITH s AS (SELECT * FROM sales.returns) SELECT r.* FROM (SELECT id FROM s) r"
    messages = sorted(i.message.split(". Selecting")[0] for i in star_issues(sql, "postgres", sales_schema))
    assert messages == ["The CTE `s` selects `*`", "The query selects `r.*`"]
    assert star_issues("SELECT id FROM (SELECT * FROM sales.returns) t", "postgres")[0].message.startswith(
        "The subquery selects `*`."
    )


def test_qualified_star_lists_that_tables_columns(sales_schema: Schema) -> None:
    sql = "SELECT o.id, c.* FROM sales.orders o JOIN sales.customers c ON o.customer_id = c.id"
    [issue] = star_issues(sql, "postgres", sales_schema)
    assert issue.suggestions == ("id", "name", "state", "tier")


def test_except_removes_columns_from_the_list(sales_schema: Schema) -> None:
    [issue] = star_issues("SELECT * EXCEPT (reason) FROM sales.returns", "bigquery", sales_schema)
    assert issue.suggestions == ("id", "order_id")


def test_star_over_a_join_or_cte_lists_no_columns(sales_schema: Schema) -> None:
    sql = "SELECT * FROM sales.orders o JOIN sales.customers c ON o.customer_id = c.id"
    assert star_issues(sql, "postgres", sales_schema)[0].suggestions == ()
    sql = "WITH returns AS (SELECT 1 AS x) SELECT * FROM returns"
    assert star_issues(sql, "postgres", sales_schema)[0].suggestions == ()


def test_listed_columns_are_capped() -> None:
    schema = Schema.from_dict({"tables": {"wide": {"columns": {f"c{i}": "int" for i in range(8)}}}})
    [issue] = star_issues("SELECT * FROM wide", "postgres", schema, max_listed_values=3)
    assert issue.message.endswith("are: `c0`, `c1`, `c2` and 5 more.")


def test_star_does_not_stop_auto_quoting() -> None:
    schema = Schema.from_dict({"tables": {"Orders": {"columns": {"id": "int"}}}})
    result = check("SELECT * FROM Orders", "postgres", schema, reject_star=True)
    assert result.codes() == [IssueCode.SELECT_STAR]
    assert result.corrected_sql == 'SELECT * FROM "Orders"'


def test_unparseable_sql_gives_no_star_issue(sales_schema: Schema) -> None:
    assert star_issues("SELECT * FROM (", "postgres") == []
    assert validate_sql("SELECT * FROM (", "postgres", sales_schema, reject_star=True).codes() == [
        IssueCode.UNANALYSABLE
    ]


def test_star_over_a_table_missing_from_the_schema(sales_schema: Schema) -> None:
    [issue] = star_issues("SELECT * FROM sales.nope", "postgres", sales_schema)
    assert issue.code is IssueCode.SELECT_STAR
    assert issue.suggestions == ()
    assert "The columns of" not in issue.message


def test_identical_stars_are_reported_once() -> None:
    issues = star_issues("SELECT * FROM a UNION ALL SELECT * FROM a", "postgres")
    assert [issue.identifier for issue in issues] == ["*"]
