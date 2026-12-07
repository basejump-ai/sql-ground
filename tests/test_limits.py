"""Known limits, pinned so that a change which fixes or breaks one is noticed.

Each test asserts today's behaviour. If one starts failing because a limit was lifted, update the Limits
section of the README along with the test.
"""

from __future__ import annotations

import pytest

from sql_ground import AnalysisError, IssueCode, Schema, Severity, check
from sql_ground.lineage import Usage, analyze
from sql_ground.security import check_security
from sql_ground.validate import validate

# Security


def test_user_defined_functions_pass_the_read_only_check() -> None:
    # A function can write data, and the static check cannot see what it does.
    assert check_security("SELECT app.archive_and_delete_orders()", "postgres").ok


def test_denylist_is_best_effort() -> None:
    # Denial-of-service built-ins are not on the default denylist; add them with extra_denied_functions.
    for sql, dialect in [
        ("SELECT pg_sleep(600)", "postgres"),
        ("SELECT SLEEP(600)", "mysql"),
        ("SELECT BENCHMARK(100000000, MD5('x'))", "mysql"),
        ("SELECT SYSTEM$WAIT(600)", "snowflake"),
    ]:
        assert check_security(sql, dialect).ok


def test_server_settings_that_change_tokenizing_are_not_seen() -> None:
    # sqlglot reads 'a\' as a complete string, as Postgres does with standard_conforming_strings=on (the
    # default). With that setting off, the backslash escapes the quote and the rest of the line is string text.
    assert check_security("SELECT 'a\\', 2 -- '", "postgres").ok


def test_bigquery_requires_distinct_or_all_on_set_operations() -> None:
    # Bare UNION is not valid BigQuery, so it fails closed in both modules.
    assert check_security("SELECT 1 UNION SELECT 2", "bigquery").codes() == [IssueCode.PARSE_ERROR]
    assert check_security("SELECT 1 UNION DISTINCT SELECT 2", "bigquery").ok
    with pytest.raises(AnalysisError):
        analyze("SELECT 1 UNION SELECT 2", "bigquery")


# Lineage


def test_star_over_several_tables_without_schema_is_untraceable() -> None:
    sql = (
        "SELECT region FROM (SELECT * FROM sales.orders o JOIN sales.customers c ON o.customer_id = c.id) t "
        "WHERE region = 'CA'"
    )
    [ref] = [r for r in analyze(sql, "postgres").filters() if r.usage is Usage.WHERE]
    assert ref.unresolved == "untraceable" and ref.sources == ()


def test_recursive_cte_is_only_partly_traced() -> None:
    sql = (
        "WITH RECURSIVE r AS (SELECT id FROM sales.orders UNION ALL SELECT id + 1 FROM r WHERE id < 5) "
        "SELECT id FROM r WHERE id = 3"
    )
    [outer] = [ref for ref in analyze(sql, "postgres").filters() if ref.predicate and ref.predicate.values == (3,)]
    assert outer.unresolved == "untraceable"
    assert [s.qualified_name for s in outer.sources] == ["sales.orders.id"]


def test_values_unnest_and_table_functions_are_untraceable() -> None:
    for sql in [
        "SELECT v.x FROM (VALUES ('a'), ('b')) AS v(x) WHERE v.x = 'a'",
        "SELECT u FROM sales.orders, UNNEST(ARRAY['a']) AS u WHERE u = 'a'",
    ]:
        assert {ref.unresolved for ref in analyze(sql, "postgres").filters()} == {"untraceable"}


def test_lateral_limits_are_untraceable(sales_schema: Schema) -> None:
    inner = "(SELECT o.status, c.tier FROM sales.orders o WHERE o.customer_id = c.id)"
    # A lateral's column list (qualify does not apply it to a lateral), and a lateral column that is a column of
    # a FROM item before it, are not traced.
    for sql, name in [
        (f"SELECT l.s FROM sales.customers c, LATERAL {inner} AS l(s, t) WHERE l.s = 'x'", "l.s"),
        (f"SELECT l.tier FROM sales.customers c, LATERAL {inner} l WHERE l.tier = 'x'", "l.tier"),
    ]:
        refs = [ref for ref in analyze(sql, "postgres", sales_schema).columns if ref.sql == name]
        assert refs and {ref.unresolved for ref in refs} == {"untraceable"}


def test_pivot_output_columns_are_untraceable() -> None:
    sql = "SELECT * FROM (SELECT region, amount FROM sales.orders) PIVOT (SUM(amount) FOR region IN ('CA', 'TX'))"
    lineage = analyze(sql, "snowflake")
    pivoted = [ref for ref in lineage.columns if ref.usage is Usage.PROJECTION and ref.unresolved]
    assert len(pivoted) == 2


def test_nested_field_access_is_reported_as_the_top_level_column() -> None:
    lineage = analyze("SELECT payload:city FROM sales.orders WHERE payload:city = 'x'", "snowflake")
    assert {s.qualified_name for s in lineage.source_columns()} == {"sales.orders.payload"}
    [ref] = lineage.filters()
    # The comparison is on a path into the column, which shows up as a function, so it is not grounded.
    assert ref.predicate is not None and ref.predicate.functions == ("JSON_EXTRACT",)
    # The predicate is rendered by sqlglot from the parsed query, not copied from the original text.
    assert ref.predicate.sql == "GET_PATH(payload, 'city') = 'x'"


# Validation


def test_wrong_case_inside_quotes_is_not_reported_unless_marked_case_sensitive(sales_schema: Schema) -> None:
    # Postgres would reject "Region" here, because the column is region. Only identifiers marked
    # case_sensitive get spelling checks; others are matched case-insensitively.
    assert validate('SELECT "Region" FROM sales.orders', "postgres", sales_schema).ok


def test_names_differing_only_by_case_are_merged() -> None:
    schema = Schema.from_dict({"tables": {"t": {"columns": {"Code": {"values": ["A"]}, "code": {"values": ["b"]}}}}})
    # Lookups are case-insensitive, so the first spelling wins.
    table = schema.table("t")
    assert table is not None
    column = table.column("code")
    assert column is not None and column.name == "Code"


def test_predicates_not_grounded(sales_schema: Schema) -> None:
    for condition in [
        "(status, region) IN (('opn', 'CA'))",  # row-value comparison
        "status = ANY(ARRAY['opn'])",  # ANY over an array
        "COALESCE(status, 'open') = 'opn'",  # function other than LOWER/UPPER/TRIM
        "status SIMILAR TO 'opn%'",
        "status ~ '^opn'",
    ]:
        assert validate(f"SELECT id FROM sales.orders WHERE {condition}", "postgres", sales_schema).ok, condition


def test_like_any_is_not_grounded(sales_schema: Schema) -> None:
    assert validate("SELECT id FROM sales.orders WHERE status LIKE ANY ('opn%')", "snowflake", sales_schema).ok


def test_numeric_literals_are_not_grounded() -> None:
    schema = Schema.from_dict({"tables": {"t": {"columns": {"code": {"type": "int", "values": [1, 2, 3]}}}}})
    assert validate("SELECT code FROM t WHERE code = 5", "postgres", schema).ok


def test_using_join_columns_are_not_grounded(sales_schema: Schema) -> None:
    sql = "SELECT id FROM sales.orders JOIN sales.returns USING (id) WHERE id = 1"
    assert validate(sql, "postgres", sales_schema).ok
    sql = (
        "SELECT o.id FROM sales.orders o JOIN (SELECT region FROM sales.orders) r USING (region) "
        "WHERE region = 'Cali'"
    )
    # qualify rewrites a USING column as COALESCE(left, right), which is not a value-preserving step.
    assert validate(sql, "postgres", sales_schema).ok


def test_untraceable_columns_are_warnings_not_errors(sales_schema: Schema) -> None:
    result = validate("SELECT v.x FROM (VALUES ('a')) AS v(x) WHERE v.x = 'zz'", "postgres", sales_schema)
    assert result.ok
    assert {i.code for i in result.issues} == {IssueCode.UNRESOLVED_COLUMN}
    assert all(i.severity is Severity.WARNING for i in result.issues)


# Auto-quoting


def test_inference_trusts_the_schema_spelling() -> None:
    # If the database really stores customerid, this rewrite breaks a query that worked unquoted. The caller
    # must spell the name as stored or set case_sensitive: false.
    schema = Schema.from_dict({"tables": {"orders": {"columns": {"CustomerID": "integer"}}}})
    assert check("SELECT CustomerID FROM orders", "postgres", schema).corrected_sql == (
        'SELECT "CustomerID" FROM orders'
    )
    opted_out = Schema.from_dict({"tables": {"orders": {"columns": {"CustomerID": {"case_sensitive": False}}}}})
    assert check("SELECT CustomerID FROM orders", "postgres", opted_out).corrected_sql == (
        "SELECT CustomerID FROM orders"
    )


def test_using_columns_that_need_quotes_stop_the_rewrite() -> None:
    schema = Schema.from_dict(
        {"tables": {"a": {"columns": {"CustomerID": "int"}}, "b": {"columns": {"CustomerID": "int"}}}}
    )
    result = check("SELECT CustomerID FROM a JOIN b USING (CustomerID)", "postgres", schema)
    assert result.corrected_sql is None and result.correction_skipped is not None


def test_untraceable_reference_with_a_quotable_name_stops_the_rewrite() -> None:
    schema = Schema.from_dict({"tables": {"Orders": {"columns": {"CustomerID": "int"}}}})
    # v.CustomerID is a VALUES column, not the schema's, but it cannot be told apart, so nothing is rewritten.
    sql = "SELECT v.CustomerID FROM (VALUES (1)) AS v(CustomerID) CROSS JOIN Orders"
    result = check(sql, "postgres", schema)
    assert result.corrected_sql is None and result.correction_skipped is not None


def test_bigquery_backticked_path_is_not_rewritten() -> None:
    schema = Schema.from_dict(
        {"databases": {"proj": {"schemas": {"ds": {"tables": {"Orders": {"case_sensitive": True}}}}}}}
    )
    result = check("SELECT 1 FROM `proj.ds.orders`", "bigquery", schema)
    assert result.corrected_sql is None and result.codes() == [IssueCode.IDENTIFIER_CASE]
    assert check("SELECT 1 FROM proj.ds.orders", "bigquery", schema).corrected_sql == "SELECT 1 FROM proj.ds.`Orders`"


def test_schema_names_are_not_quoted() -> None:
    schema = Schema.from_dict({"schemas": {"App": {"tables": {"Orders": {"columns": {"id": "int"}}}}}})
    assert check("SELECT id FROM App.Orders", "postgres", schema).corrected_sql == 'SELECT id FROM App."Orders"'


def test_reserved_words_are_not_quoted() -> None:
    schema = Schema.from_dict({"tables": {"accounts": {"columns": {"user": "text", "order": "integer"}}}})
    # Postgres reads the first as CURRENT_USER and rejects the second; neither is detected.
    for sql in ["SELECT user FROM accounts", "SELECT order FROM accounts"]:
        result = check(sql, "postgres", schema)
        assert result.ok and result.corrected_sql == sql
