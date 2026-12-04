"""``Issue.value_detail``: the comparison behind a value finding, in fields a caller can read without parsing
the message."""

from __future__ import annotations

import dataclasses

import pytest

from sql_ground import Issue, IssueCode, Schema, Severity, ValueContext, ValueDetail
from sql_ground.validate import validate
from tests.conftest import DIALECTS


def value_issue(sql: str, dialect: str, schema: Schema) -> Issue:
    [issue] = [issue for issue in validate(sql, dialect, schema).issues if issue.code is IssueCode.UNKNOWN_VALUE]
    return issue


def detail_of(sql: str, dialect: str, schema: Schema) -> ValueDetail:
    detail = value_issue(sql, dialect, schema).value_detail
    assert detail is not None
    return detail


@pytest.mark.parametrize("dialect", DIALECTS)
def test_filter_detail(dialect: str, sales_schema: Schema) -> None:
    detail = detail_of("SELECT id FROM sales.orders WHERE status = 'opn'", dialect, sales_schema)
    assert detail == ValueDetail(
        columns=("sales.orders.status",),
        operator="=",
        negated=False,
        context=ValueContext.FILTER,
        literals=("opn",),
        missing=("opn",),
        found=(),
    )
    assert not detail.partial_in_list


@pytest.mark.parametrize("dialect", DIALECTS)
@pytest.mark.parametrize(
    ("condition", "operator", "literal"),
    [
        pytest.param("status != 'opn'", "!=", "opn", id="bang-equals"),
        pytest.param("status <> 'opn'", "!=", "opn", id="angle-brackets"),
        pytest.param("status NOT IN ('open', 'opn')", "IN", "opn", id="not-in"),
        pytest.param("status NOT LIKE 'opn%'", "LIKE", "opn%", id="not-like"),
        pytest.param("NOT (status = 'opn')", "=", "opn", id="not-equals"),
    ],
)
def test_negated_comparisons(condition: str, operator: str, literal: str, dialect: str, sales_schema: Schema) -> None:
    # NOT LIKE used to be reported as returning no rows: sqlglot parses it with negate=True, not inside a NOT.
    issue = value_issue(f"SELECT id FROM sales.orders WHERE {condition}", dialect, sales_schema)
    assert issue.value_detail is not None
    assert issue.value_detail.negated
    assert issue.value_detail.operator == operator
    assert issue.value_detail.missing == (literal,)
    assert "excludes nothing" in issue.message


@pytest.mark.parametrize("dialect", ["postgres", "duckdb", "snowflake"])
def test_is_distinct_from_is_negated_and_double_negation_is_not(dialect: str, sales_schema: Schema) -> None:
    assert detail_of("SELECT id FROM sales.orders WHERE status IS DISTINCT FROM 'opn'", dialect, sales_schema).negated
    # NOT (x != 'a') keeps the rows equal to 'a': a missing 'a' returns no rows rather than excluding nothing.
    issue = value_issue("SELECT id FROM sales.orders WHERE NOT (status != 'opn')", dialect, sales_schema)
    assert issue.value_detail is not None and not issue.value_detail.negated
    assert "will return no rows" in issue.message


@pytest.mark.parametrize("dialect", DIALECTS)
@pytest.mark.parametrize(
    ("sql", "location"),
    [
        pytest.param(
            "SELECT CASE WHEN status = 'opn' THEN 1 ELSE 0 END AS f FROM sales.orders", "SELECT", id="select"
        ),
        pytest.param(
            "SELECT SUM(CASE WHEN status IN ('opn', 'shiped') THEN amount END) AS f FROM sales.orders",
            "SELECT",
            id="aggregate",
        ),
        pytest.param(
            "SELECT id FROM sales.orders WHERE CASE WHEN status = 'opn' THEN 1 ELSE 0 END = 1", "WHERE", id="where"
        ),
        pytest.param(
            "SELECT region FROM sales.orders GROUP BY region "
            "HAVING SUM(CASE WHEN status = 'opn' THEN 1 ELSE 0 END) > 0",
            "HAVING",
            id="having",
        ),
    ],
)
def test_case_condition(sql: str, location: str, dialect: str, sales_schema: Schema) -> None:
    issue = value_issue(sql, dialect, sales_schema)
    assert issue.value_detail is not None
    assert issue.value_detail.context is ValueContext.CASE
    assert issue.location == location
    assert "so that CASE condition is never true for it" in issue.message
    assert "return no rows" not in issue.message


@pytest.mark.parametrize(
    ("sql", "dialect"),
    [
        ("SELECT IF(status = 'opn', 1, 0) AS f FROM sales.orders", "mysql"),
        ("SELECT IF(status = 'opn', 1, 0) AS f FROM sales.orders", "bigquery"),
        ("SELECT IFF(status = 'opn', 1, 0) AS f FROM sales.orders", "snowflake"),
        ("SELECT IIF(status = 'opn', 1, 0) AS f FROM sales.orders", "tsql"),
    ],
)
def test_if_functions_count_as_case(sql: str, dialect: str, sales_schema: Schema) -> None:
    assert detail_of(sql, dialect, sales_schema).context is ValueContext.CASE


@pytest.mark.parametrize("dialect", DIALECTS)
def test_comparison_in_the_then_value_is_not_a_case_condition(dialect: str, sales_schema: Schema) -> None:
    sql = "SELECT CASE WHEN amount > 0 THEN status = 'opn' END AS f FROM sales.orders"
    assert detail_of(sql, dialect, sales_schema).context is ValueContext.EXPRESSION


@pytest.mark.parametrize("dialect", DIALECTS)
def test_other_expression(dialect: str, sales_schema: Schema) -> None:
    issue = value_issue("SELECT status = 'opn' AS f FROM sales.orders", dialect, sales_schema)
    assert issue.value_detail is not None and issue.value_detail.context is ValueContext.EXPRESSION
    assert "so the comparison is never true for it" in issue.message


@pytest.mark.parametrize("dialect", DIALECTS)
@pytest.mark.parametrize(
    "condition",
    [
        "o.status = 'opn'",
        "o.status = 'opn' AND o.region = 'CA'",
        "o.status = 'opn' OR o.amount > 1",
    ],
)
def test_join_and_compound_conditions_are_filters(condition: str, dialect: str, sales_schema: Schema) -> None:
    sql = f"SELECT o.id FROM sales.orders o JOIN sales.customers c ON c.id = o.customer_id AND {condition}"
    issue = value_issue(sql, dialect, sales_schema)
    assert issue.location == "JOIN"
    assert issue.value_detail is not None and issue.value_detail.context is ValueContext.FILTER


@pytest.mark.parametrize("dialect", DIALECTS)
def test_in_list_records_found_and_missing_literals(dialect: str, sales_schema: Schema) -> None:
    detail = detail_of(
        "SELECT id FROM sales.orders WHERE status IN ('open', 'opn', 'shipped', 'open')", dialect, sales_schema
    )
    assert detail.literals == ("open", "opn", "shipped")
    assert detail.missing == ("opn",)
    assert detail.found == ("open", "shipped")
    assert detail.partial_in_list
    none_found = detail_of("SELECT id FROM sales.orders WHERE status IN ('opn', 'shiped')", dialect, sales_schema)
    assert none_found.found == () and none_found.missing == ("opn", "shiped")
    assert not none_found.partial_in_list


def test_union_detail_names_every_column(sales_schema: Schema) -> None:
    sql = (
        "SELECT x FROM (SELECT status AS x FROM sales.orders UNION ALL SELECT state FROM sales.customers) u "
        "WHERE x = 'nope'"
    )
    detail = detail_of(sql, "postgres", sales_schema)
    assert detail.columns == ("sales.orders.status", "sales.customers.state")


def test_other_issues_have_no_value_detail(sales_schema: Schema) -> None:
    result = validate("SELECT idd FROM sales.orders WHERE status = 'open'", "postgres", sales_schema)
    assert result.codes() == [IssueCode.UNKNOWN_COLUMN]
    assert result.issues[0].value_detail is None


def test_issue_stays_backward_compatible() -> None:
    # Existing positional and keyword constructors, equality and asdict keep working.
    issue = Issue(IssueCode.UNKNOWN_VALUE, "m", Severity.ERROR, "t.c", "WHERE", ("a",))
    assert issue == Issue(
        code=IssueCode.UNKNOWN_VALUE, message="m", identifier="t.c", location="WHERE", suggestions=("a",)
    )
    assert issue.value_detail is None
    detail = ValueDetail(columns=("t.c",), operator="=", negated=False, context=ValueContext.FILTER, literals=("x",))
    assert dataclasses.asdict(dataclasses.replace(issue, value_detail=detail))["value_detail"]["context"] == "filter"


@pytest.mark.parametrize("dialect", DIALECTS)
@pytest.mark.parametrize(
    ("condition", "negated", "in_case"),
    [
        ("status NOT LIKE 'o%'", True, False),
        ("NOT (status NOT LIKE 'o%')", False, False),
        ("status NOT IN ('open')", True, False),
        ("CASE WHEN status = 'open' THEN 1 ELSE 0 END = 1", False, True),
    ],
)
def test_predicate_negated_and_in_case(
    condition: str, negated: bool, in_case: bool, dialect: str, sales_schema: Schema
) -> None:
    lineage = validate(f"SELECT id FROM sales.orders WHERE {condition}", dialect, sales_schema).lineage
    assert lineage is not None
    [predicate] = [ref.predicate for ref in lineage.filters() if ref.name == "status" and ref.predicate is not None]
    assert (predicate.negated, predicate.in_case) == (negated, in_case)
