"""Comparing two queries: the labels, alias handling, ignore_where, dialects and errors."""

from __future__ import annotations

import pytest

from sql_guardrails import (
    AnalysisError,
    QuerySimilarity,
    UnsupportedDialectError,
    compare_queries,
)
from tests.conftest import DIALECTS

IDENTICAL = QuerySimilarity.IDENTICAL
EQUIVALENT = QuerySimilarity.EQUIVALENT
SIMILAR = QuerySimilarity.SIMILAR
DIFFERENT = QuerySimilarity.DIFFERENT


def compare(a: str, b: str, dialect: str = "postgres", *, ignore_where: bool = False) -> QuerySimilarity:
    """Compare both ways round; the label must not depend on the order of the arguments."""
    forward = compare_queries(a, b, dialect, ignore_where=ignore_where)
    backward = compare_queries(b, a, dialect, ignore_where=ignore_where)
    assert forward is backward, (forward, backward)
    return forward


def test_enum_values() -> None:
    assert [label.value for label in QuerySimilarity] == ["identical", "equivalent", "similar", "different"]
    assert QuerySimilarity("identical") is IDENTICAL
    assert IDENTICAL == "identical"


# The four labels


def test_identical_ignores_formatting_comments_and_keyword_case() -> None:
    a = "SELECT id, amount FROM sales.orders WHERE status = 'open' ORDER BY id LIMIT 10"
    b = (
        "select id,\n       amount  -- the total\n"
        "from sales.orders /* all */ where status='open' order by id limit 10;"
    )
    assert compare(a, b) is IDENTICAL


def test_identical_query_with_itself() -> None:
    sql = (
        "WITH r AS (SELECT region, SUM(amount) AS total FROM sales.orders GROUP BY region) "
        "SELECT r.region, r.total FROM r WHERE r.total > (SELECT AVG(total) FROM r) ORDER BY r.total DESC"
    )
    assert compare(sql, sql) is IDENTICAL


def test_equivalent_select_list_reordered() -> None:
    assert compare("SELECT id, amount FROM sales.orders", "SELECT amount, id FROM sales.orders") is EQUIVALENT


def test_equivalent_and_operands_reordered() -> None:
    a = "SELECT id FROM sales.orders WHERE region = 'CA' AND amount > 10"
    b = "SELECT id FROM sales.orders WHERE amount > 10 AND region = 'CA'"
    assert compare(a, b) is EQUIVALENT


def test_equivalent_equality_sides_group_by_and_in_list_reordered() -> None:
    a = (
        "SELECT region, status, COUNT(*) FROM sales.orders "
        "WHERE id = customer_id AND region IN ('CA', 'TX') GROUP BY region, status"
    )
    b = (
        "SELECT region, status, COUNT(*) FROM sales.orders "
        "WHERE customer_id = id AND region IN ('TX', 'CA') GROUP BY status, region"
    )
    assert compare(a, b) is EQUIVALENT


def test_equivalent_reordering_inside_a_cte() -> None:
    a = "WITH s AS (SELECT id, amount FROM sales.orders) SELECT id FROM s"
    b = "WITH s AS (SELECT amount, id FROM sales.orders) SELECT id FROM s"
    assert compare(a, b) is EQUIVALENT


@pytest.mark.parametrize(
    ("a", "b"),
    [
        # Swapping the operands of a non-commutative operator changes the result.
        ("SELECT amount - discount FROM sales.orders", "SELECT discount - amount FROM sales.orders"),
        ("SELECT id FROM sales.orders WHERE amount > 100", "SELECT id FROM sales.orders WHERE 100 > amount"),
        # The order of ORDER BY keys matters.
        ("SELECT id FROM sales.orders ORDER BY region, id", "SELECT id FROM sales.orders ORDER BY id, region"),
        # Columns moved between clauses are not a reordering.
        ("SELECT id FROM sales.orders WHERE amount = 1", "SELECT amount FROM sales.orders WHERE id = 1"),
    ],
)
def test_reordering_that_changes_the_result_is_not_equivalent(a: str, b: str) -> None:
    assert compare(a, b) is SIMILAR


def test_similar_when_a_table_is_shared() -> None:
    a = "SELECT id FROM sales.orders"
    b = "SELECT o.id, c.name FROM sales.orders o JOIN sales.customers c ON c.id = o.customer_id"
    assert compare(a, b) is SIMILAR


def test_similar_with_different_filter_values() -> None:
    a = "SELECT id FROM sales.orders WHERE region = 'CA'"
    b = "SELECT id FROM sales.orders WHERE region = 'TX'"
    assert compare(a, b) is SIMILAR


def test_different_when_no_table_is_shared() -> None:
    assert compare("SELECT id FROM sales.orders", "SELECT id FROM sales.customers") is DIFFERENT


def test_different_without_any_tables() -> None:
    assert compare("SELECT 1", "SELECT 2") is DIFFERENT
    assert compare("SELECT 1", "SELECT 1") is IDENTICAL


# Aliases


def test_table_alias_names_do_not_matter() -> None:
    a = "SELECT o.id, c.name FROM sales.orders AS o JOIN sales.customers AS c ON c.id = o.customer_id"
    b = "SELECT ord.id, cust.name FROM sales.orders ord JOIN sales.customers cust ON cust.id = ord.customer_id"
    assert compare(a, b) is IDENTICAL


def test_table_alias_or_table_name_as_qualifier() -> None:
    assert compare("SELECT o.id FROM sales.orders o", "SELECT orders.id FROM sales.orders") is IDENTICAL


def test_column_alias_names_do_not_matter() -> None:
    a = "SELECT region, SUM(amount) AS total FROM sales.orders GROUP BY region ORDER BY total DESC"
    b = "SELECT region, SUM(amount) AS revenue FROM sales.orders GROUP BY region ORDER BY revenue DESC"
    assert compare(a, b) is IDENTICAL


def test_cte_and_column_alias_names_do_not_matter() -> None:
    a = (
        "WITH totals AS (SELECT region, SUM(amount) AS total FROM sales.orders GROUP BY region) "
        "SELECT region, total FROM totals"
    )
    b = "WITH t AS (SELECT region, SUM(amount) AS s FROM sales.orders GROUP BY region) SELECT t.region, t.s FROM t"
    # The second query qualifies its columns, which is a difference in the syntax tree.
    assert compare(a, b) is SIMILAR
    c = "WITH t AS (SELECT region, SUM(amount) AS s FROM sales.orders GROUP BY region) SELECT region, s FROM t"
    assert compare(a, c) is IDENTICAL


def test_derived_table_alias_names_do_not_matter() -> None:
    a = "SELECT x.n FROM (SELECT COUNT(*) AS n FROM sales.orders) AS x"
    b = "SELECT counts.c FROM (SELECT COUNT(*) AS c FROM sales.orders) counts"
    assert compare(a, b) is IDENTICAL


def test_alias_through_a_union_derived_table() -> None:
    a = "SELECT u.k FROM (SELECT id AS k FROM sales.orders UNION ALL SELECT id FROM sales.customers) AS u"
    b = "SELECT v.key FROM (SELECT id AS key FROM sales.orders UNION ALL SELECT id FROM sales.customers) AS v"
    assert compare(a, b) is IDENTICAL


def test_order_by_alias_of_a_set_operation() -> None:
    a = "SELECT id AS k FROM sales.orders UNION SELECT id FROM sales.customers ORDER BY k"
    b = "SELECT id AS j FROM sales.orders UNION SELECT id FROM sales.customers ORDER BY j"
    assert compare(a, b) is IDENTICAL


def test_correlated_subquery_alias() -> None:
    a = "SELECT o.id FROM sales.orders o WHERE EXISTS (SELECT 1 FROM sales.returns r WHERE r.order_id = o.id)"
    b = "SELECT x.id FROM sales.orders x WHERE EXISTS (SELECT 1 FROM sales.returns y WHERE y.order_id = x.id)"
    assert compare(a, b) is IDENTICAL


def test_correlated_reference_to_a_different_outer_table() -> None:
    join = "SELECT 1 FROM sales.orders o JOIN sales.orders p ON p.id = o.parent_id "
    a = join + "WHERE EXISTS (SELECT 1 FROM sales.returns r WHERE r.order_id = o.id)"
    b = join + "WHERE EXISTS (SELECT 1 FROM sales.returns r WHERE r.order_id = p.id)"
    assert compare(a, b) is SIMILAR


def test_self_join_aliases() -> None:
    a = "SELECT a.id FROM sales.orders a JOIN sales.orders b ON a.id = b.parent_id"
    b = "SELECT p.id FROM sales.orders p JOIN sales.orders q ON p.id = q.parent_id"
    c = "SELECT q.id FROM sales.orders p JOIN sales.orders q ON p.id = q.parent_id"
    assert compare(a, b) is IDENTICAL
    assert compare(a, c) is SIMILAR


def test_star_with_alias() -> None:
    assert compare("SELECT o.* FROM sales.orders o", "SELECT x.* FROM sales.orders x") is IDENTICAL


def test_recursive_cte() -> None:
    a = "WITH RECURSIVE r AS (SELECT 1 AS n UNION ALL SELECT n + 1 FROM r WHERE n < 5) SELECT n FROM r"
    b = "WITH RECURSIVE seq AS (SELECT 1 AS i UNION ALL SELECT i + 1 FROM seq WHERE i < 5) SELECT i FROM seq"
    c = "WITH RECURSIVE r AS (SELECT 1 AS n UNION ALL SELECT n + 1 FROM r WHERE n < 6) SELECT n FROM r"
    assert compare(a, b) is IDENTICAL
    assert compare(a, c) is DIFFERENT


# Regressions: genuinely different queries the original comparison called identical


def test_column_named_like_an_alias_is_not_renamed() -> None:
    # The original renamed every identifier spelled like any alias, so both became SUM(alias) AS alias.
    a = "SELECT SUM(amount) AS amount FROM sales.orders"
    b = "SELECT SUM(discount) AS discount FROM sales.orders"
    assert compare(a, b) is SIMILAR


def test_two_column_aliases_are_not_merged() -> None:
    a = "SELECT id AS x, amount AS y FROM sales.orders ORDER BY x"
    b = "SELECT id AS x, amount AS y FROM sales.orders ORDER BY y"
    assert compare(a, b) is SIMILAR


def test_two_table_aliases_are_not_merged() -> None:
    a = "SELECT p.id FROM sales.orders AS p JOIN sales.items AS q ON p.id = q.order_id"
    b = "SELECT q.id FROM sales.orders AS p JOIN sales.items AS q ON p.id = q.order_id"
    assert compare(a, b) is SIMILAR


def test_table_named_like_an_alias_is_not_renamed() -> None:
    a = "SELECT t.id FROM sales.orders AS t JOIN sales.x ON x.id = t.id"
    b = "SELECT t.id FROM sales.orders AS t JOIN sales.y ON y.id = t.id"
    assert compare(a, b) is SIMILAR


def test_unresolvable_qualifier_is_kept_as_written() -> None:
    a = "SELECT t.alias FROM sales.orders AS alias"
    b = "SELECT alias.alias FROM sales.orders AS alias"
    assert compare(a, b) is SIMILAR


def test_derived_table_column_list_is_not_traced() -> None:
    # With a column list, s.a is the first column (id) in both, but the names are compared as written.
    a = "SELECT s.a FROM (SELECT id AS b, amount AS a FROM sales.orders) AS s(a, b)"
    b = "SELECT s.b FROM (SELECT id AS b, amount AS a FROM sales.orders) AS s(a, b)"
    assert compare(a, b) is SIMILAR
    assert compare(a, a) is IDENTICAL


def test_cte_column_list_is_not_traced() -> None:
    a = "WITH s(a, b) AS (SELECT id AS b, amount AS a FROM sales.orders) SELECT a FROM s"
    b = "WITH s(a, b) AS (SELECT id AS b, amount AS a FROM sales.orders) SELECT b FROM s"
    assert compare(a, b) is SIMILAR
    assert compare(a, a) is IDENTICAL


def test_unqualified_column_next_to_a_physical_table_is_not_traced() -> None:
    # `total` may be a column of sales.customers, so it cannot be traced to the CTE's alias.
    a = "WITH s AS (SELECT SUM(amount) AS total FROM sales.orders) SELECT total FROM s, sales.customers"
    b = "WITH s AS (SELECT SUM(amount) AS sum FROM sales.orders) SELECT sum FROM s, sales.customers"
    assert compare(a, b) is SIMILAR


def test_unqualified_column_over_a_star_is_not_traced() -> None:
    a = "WITH s AS (SELECT *, amount AS total FROM sales.orders) SELECT total FROM s"
    b = "WITH s AS (SELECT *, amount AS value FROM sales.orders) SELECT value FROM s"
    assert compare(a, b) is SIMILAR


def test_qualified_column_over_a_star_is_traced() -> None:
    a = "WITH s AS (SELECT *, amount AS total FROM sales.orders) SELECT s.total FROM s"
    b = "WITH s AS (SELECT *, amount AS value FROM sales.orders) SELECT s.value FROM s"
    assert compare(a, b) is IDENTICAL


def test_ambiguous_output_name_is_not_traced() -> None:
    a = "SELECT s.x FROM (SELECT id AS x, amount AS x FROM sales.orders) s"
    b = "SELECT s.y FROM (SELECT id AS y, amount AS y FROM sales.orders) s"
    assert compare(a, b) is SIMILAR


def test_unqualified_column_in_two_derived_tables_is_not_traced() -> None:
    a = "SELECT n FROM (SELECT id AS n FROM sales.orders) a, (SELECT id AS n FROM sales.items) b"
    b = "SELECT n FROM (SELECT id AS n FROM sales.orders) a, (SELECT id AS m FROM sales.items) b"
    assert compare(a, b) is SIMILAR


def test_database_qualified_column_is_kept_as_written() -> None:
    a = "SELECT sales.orders.id FROM sales.orders"
    b = "SELECT o.id FROM sales.orders o"
    assert compare(a, b) is SIMILAR
    assert compare(a, a) is IDENTICAL


def test_unnest_and_values_sources_are_kept_as_written() -> None:
    a = "SELECT u.x FROM UNNEST(ARRAY[1, 2]) AS u(x)"
    b = "SELECT v.x FROM UNNEST(ARRAY[1, 2]) AS v(x)"
    assert compare(a, b) is DIFFERENT
    assert compare(a, a) is IDENTICAL
    c = "SELECT v.a FROM (VALUES (1), (2)) AS v(a)"
    assert compare(c, c) is IDENTICAL


def test_order_by_name_that_is_not_an_output() -> None:
    a = "SELECT o.id FROM sales.orders o ORDER BY amount"
    b = "SELECT x.id FROM sales.orders x ORDER BY amount"
    assert compare(a, b) is IDENTICAL
    c = "SELECT x.id FROM sales.orders x ORDER BY x.amount"
    assert compare(a, c) is SIMILAR


def test_order_by_name_from_a_union() -> None:
    a = "SELECT id FROM sales.orders UNION SELECT id FROM sales.items ORDER BY id"
    b = "SELECT id FROM sales.orders UNION SELECT id FROM sales.items ORDER BY 1"
    assert compare(a, a) is IDENTICAL
    assert compare(a, b) is SIMILAR


# String literals and identifiers


def test_string_literals_are_compared_exactly() -> None:
    a = "SELECT id FROM sales.orders WHERE region = 'CA'"
    b = "SELECT id FROM sales.orders WHERE region = 'ca'"
    assert compare(a, b) is SIMILAR
    assert compare(a, b, "mysql") is SIMILAR


@pytest.mark.parametrize(
    ("dialect", "a", "b", "expected"),
    [
        # Postgres folds unquoted names to lower case: Region and "region" are the same column, "Region" is not.
        ("postgres", "SELECT Region FROM Sales.Orders", 'SELECT "region" FROM "sales"."orders"', IDENTICAL),
        ("postgres", 'SELECT "Region" FROM sales.orders', "SELECT region FROM sales.orders", SIMILAR),
        # Snowflake folds to upper case.
        ("snowflake", "SELECT region FROM sales.orders", 'SELECT "REGION" FROM sales.orders', IDENTICAL),
        ("snowflake", 'SELECT "region" FROM sales.orders', "SELECT region FROM sales.orders", SIMILAR),
        # Case-insensitive dialects ignore case and quoting.
        ("duckdb", 'SELECT "Region" FROM sales.orders', "SELECT region FROM SALES.ORDERS", IDENTICAL),
        ("tsql", "SELECT [Region] FROM sales.orders", "SELECT region FROM sales.orders", IDENTICAL),
        # MySQL column names are case-insensitive, table names are compared exactly.
        ("mysql", "SELECT Region FROM sales.orders", "SELECT `region` FROM sales.orders", IDENTICAL),
        ("mysql", "SELECT region FROM sales.Orders", "SELECT region FROM sales.orders", DIFFERENT),
        # BigQuery column names are case-insensitive, table names are not.
        ("bigquery", "SELECT Region FROM sales.orders", "SELECT region FROM sales.orders", IDENTICAL),
        ("bigquery", "SELECT region FROM sales.Orders", "SELECT region FROM sales.orders", DIFFERENT),
    ],
)
def test_identifier_case_follows_the_dialect(dialect: str, a: str, b: str, expected: QuerySimilarity) -> None:
    assert compare(a, b, dialect) is expected


# Tables


def test_schema_qualified_and_unqualified_table_share_a_table() -> None:
    assert compare("SELECT id FROM sales.orders", "SELECT region FROM orders") is SIMILAR
    assert compare("SELECT id FROM sales.orders", "SELECT id FROM orders") is SIMILAR


def test_tables_in_different_schemas_are_different() -> None:
    assert compare("SELECT id FROM sales.orders", "SELECT id FROM crm.orders") is DIFFERENT
    assert compare("SELECT id FROM db1.sales.orders", "SELECT id FROM db2.sales.orders") is DIFFERENT
    assert compare("SELECT id FROM db1.sales.orders", "SELECT region FROM sales.orders") is SIMILAR


def test_cte_names_are_not_tables() -> None:
    a = "WITH orders AS (SELECT 1 AS id) SELECT id FROM orders"
    b = "SELECT id FROM orders"
    assert compare(a, b) is DIFFERENT
    c = "WITH x AS (SELECT 1 AS id) SELECT id FROM x"
    d = "WITH x AS (SELECT 2 AS id) SELECT id FROM x"
    assert compare(c, d) is DIFFERENT


def test_table_read_inside_a_cte_of_the_same_name_is_a_table() -> None:
    a = "WITH orders AS (SELECT id FROM orders WHERE amount > 0) SELECT id FROM orders"
    assert compare(a, "SELECT region FROM orders") is SIMILAR


def test_tables_in_subqueries_count() -> None:
    a = "SELECT id FROM sales.orders WHERE customer_id IN (SELECT id FROM sales.customers)"
    assert compare(a, "SELECT name FROM sales.customers") is SIMILAR


def test_set_operations() -> None:
    a = "SELECT id FROM sales.orders UNION SELECT id FROM sales.returns"
    assert compare(a, "SELECT id FROM sales.orders UNION SELECT id FROM sales.returns") is IDENTICAL
    assert compare(a, "SELECT id FROM sales.orders UNION ALL SELECT id FROM sales.returns") is SIMILAR
    assert compare(a, "SELECT id FROM sales.orders INTERSECT SELECT id FROM sales.returns") is SIMILAR
    assert compare(a, "SELECT id FROM sales.returns UNION SELECT id FROM sales.orders") is SIMILAR
    assert compare(a, "SELECT id FROM sales.items EXCEPT SELECT id FROM sales.stock") is DIFFERENT


def test_parenthesised_query() -> None:
    assert compare("(SELECT o.id FROM sales.orders o)", "(SELECT x.id FROM sales.orders x)") is IDENTICAL


def test_table_function_is_not_a_table() -> None:
    a = "SELECT g FROM generate_series(1, 3) AS g"
    assert compare(a, a) is IDENTICAL
    assert compare(a, "SELECT g FROM generate_series(1, 4) AS g") is DIFFERENT


# ignore_where


def test_ignore_where_different_literals_are_identical() -> None:
    a = (
        "SELECT region, SUM(amount) AS total FROM sales.orders "
        "WHERE status = 'open' AND ordered_at >= '2024-01-01' GROUP BY region"
    )
    b = "SELECT region, SUM(amount) AS revenue FROM sales.orders WHERE status = 'shipped' GROUP BY region"
    assert compare(a, b) is SIMILAR
    assert compare(a, b, ignore_where=True) is IDENTICAL


def test_ignore_where_query_without_where() -> None:
    a = "SELECT id FROM sales.orders WHERE region = 'CA'"
    b = "SELECT id FROM sales.orders"
    assert compare(a, b, ignore_where=True) is IDENTICAL


def test_ignore_where_different_shape_is_not_identical() -> None:
    a = "SELECT id FROM sales.orders WHERE region = 'CA'"
    b = "SELECT id, amount FROM sales.orders WHERE region = 'TX'"
    assert compare(a, b, ignore_where=True) is SIMILAR
    c = "SELECT region, COUNT(*) FROM sales.orders WHERE status = 'open' GROUP BY region"
    d = "SELECT region, COUNT(*) FROM sales.orders WHERE status = 'shipped' GROUP BY region LIMIT 5"
    assert compare(c, d, ignore_where=True) is SIMILAR


def test_ignore_where_nested_subqueries() -> None:
    a = (
        "WITH big AS (SELECT id FROM sales.orders WHERE amount > 100) "
        "SELECT b.id FROM big b JOIN (SELECT id FROM sales.customers WHERE region = 'CA') c ON c.id = b.id "
        "WHERE b.id IN (SELECT order_id FROM sales.returns WHERE reason = 'late')"
    )
    b = (
        "WITH large AS (SELECT id FROM sales.orders WHERE amount > 500) "
        "SELECT l.id FROM large l JOIN (SELECT id FROM sales.customers WHERE region = 'TX') x ON x.id = l.id"
    )
    assert compare(a, b) is SIMILAR
    assert compare(a, b, ignore_where=True) is IDENTICAL


def test_ignore_where_removes_where_inside_a_correlated_subquery() -> None:
    a = "SELECT o.id, (SELECT COUNT(*) FROM sales.returns r WHERE r.order_id = o.id) FROM sales.orders o"
    b = "SELECT o.id, (SELECT COUNT(*) FROM sales.returns r WHERE r.reason = 'late') FROM sales.orders o"
    assert compare(a, b, ignore_where=True) is IDENTICAL


@pytest.mark.parametrize(
    ("a", "b"),
    [
        (
            "SELECT region FROM sales.orders GROUP BY region HAVING SUM(amount) > 100",
            "SELECT region FROM sales.orders GROUP BY region HAVING SUM(amount) > 500",
        ),
        (
            "SELECT o.id FROM sales.orders o JOIN sales.customers c ON c.id = o.customer_id AND c.region = 'CA'",
            "SELECT o.id FROM sales.orders o JOIN sales.customers c ON c.id = o.customer_id AND c.region = 'TX'",
        ),
        (
            "SELECT COUNT(*) FILTER (WHERE status = 'open') FROM sales.orders",
            "SELECT COUNT(*) FILTER (WHERE status = 'shipped') FROM sales.orders",
        ),
        ("SELECT id FROM sales.orders LIMIT 10", "SELECT id FROM sales.orders LIMIT 20"),
    ],
)
def test_ignore_where_keeps_having_join_on_filter_and_limit(a: str, b: str) -> None:
    assert compare(a, b, ignore_where=True) is SIMILAR


def test_ignore_where_keeps_qualify() -> None:
    a = "SELECT id FROM sales.orders WHERE amount > 1 QUALIFY ROW_NUMBER() OVER (PARTITION BY region ORDER BY id) = 1"
    b = "SELECT id FROM sales.orders WHERE amount > 2 QUALIFY ROW_NUMBER() OVER (PARTITION BY region ORDER BY id) = 2"
    assert compare(a, b, "snowflake", ignore_where=True) is SIMILAR


def test_ignore_where_drops_tables_only_used_in_where() -> None:
    a = "SELECT id FROM sales.orders WHERE customer_id IN (SELECT id FROM sales.customers)"
    assert compare(a, "SELECT name FROM sales.customers") is SIMILAR
    assert compare(a, "SELECT name FROM sales.customers", ignore_where=True) is DIFFERENT


def test_ignore_where_uses_the_dialect() -> None:
    # The original re-rendered both queries without a dialect, dropping ClickHouse's SETTINGS clause.
    a = "SELECT id FROM orders WHERE region = 'CA' SETTINGS max_threads = 1"
    b = "SELECT id FROM orders WHERE region = 'TX' SETTINGS max_threads = 8"
    assert compare(a, b, "clickhouse", ignore_where=True) is SIMILAR
    c = "SELECT id FROM orders FINAL WHERE region = 'CA'"
    assert compare(c, c, "clickhouse", ignore_where=True) is IDENTICAL


# Dialects


@pytest.mark.parametrize("dialect", DIALECTS)
def test_every_dialect(dialect: str) -> None:
    a = (
        "WITH t AS (SELECT o.region, SUM(o.amount) AS total FROM sales.orders o WHERE o.status = 'open' "
        "GROUP BY o.region) SELECT t.region, t.total FROM t ORDER BY t.total DESC"
    )
    b = (
        "WITH x AS (SELECT ord.region, SUM(ord.amount) AS s FROM sales.orders AS ord WHERE ord.status = 'shipped' "
        "GROUP BY ord.region) SELECT x.region, x.s FROM x ORDER BY x.s DESC"
    )
    reordered = (
        "WITH t AS (SELECT SUM(o.amount) AS total, o.region FROM sales.orders o WHERE o.status = 'open' "
        "GROUP BY o.region) SELECT t.region, t.total FROM t ORDER BY t.total DESC"
    )
    assert compare(a, a, dialect) is IDENTICAL
    assert compare(a, b, dialect) is SIMILAR
    assert compare(a, b, dialect, ignore_where=True) is IDENTICAL
    assert compare(a, reordered, dialect) is EQUIVALENT
    assert compare(a, "SELECT name FROM sales.customers", dialect) is DIFFERENT


def test_dialect_specific_syntax() -> None:
    assert compare("SELECT TOP 5 id FROM sales.orders", "SELECT TOP 5 o.id FROM sales.orders o", "tsql") is SIMILAR
    assert (
        compare("SELECT TOP 5 o.id FROM sales.orders o", "SELECT TOP 5 x.id FROM sales.orders x", "tsql") is IDENTICAL
    )
    assert compare("SELECT TOP 5 id FROM sales.orders", "SELECT TOP 10 id FROM sales.orders", "tsql") is SIMILAR
    a = "SELECT `o`.`id` FROM `proj`.`sales`.`orders` AS `o`"
    b = "SELECT x.id FROM proj.sales.orders AS x"
    assert compare(a, b, "bigquery") is IDENTICAL
    # sqlglot keeps a path written in one pair of backticks as such, so it renders differently: not identical.
    assert compare("SELECT id FROM `proj.sales.orders`", "SELECT id FROM proj.sales.orders", "bigquery") is EQUIVALENT


# Errors


def test_unknown_dialect() -> None:
    with pytest.raises(UnsupportedDialectError):
        compare_queries("SELECT 1", "SELECT 1", "not-a-dialect")
    with pytest.raises(UnsupportedDialectError):
        compare_queries("SELECT 1", "SELECT 1", "")


@pytest.mark.parametrize(
    "bad",
    [
        "",
        "   ",
        "-- nothing",
        "SELECT FROM WHERE (",
        "SELECT 1; SELECT 2",
        "DELETE FROM sales.orders",
        "SELECT 'unterminated",
    ],
)
def test_bad_sql_raises_analysis_error(bad: str) -> None:
    with pytest.raises(AnalysisError):
        compare_queries(bad, "SELECT 1", "postgres")
    with pytest.raises(AnalysisError):
        compare_queries("SELECT 1", bad, "postgres", ignore_where=True)


def test_duplicate_alias_raises_analysis_error() -> None:
    with pytest.raises(AnalysisError, match="could not be analysed"):
        compare_queries("SELECT 1 FROM sales.orders a JOIN sales.customers a ON 1 = 1", "SELECT 1", "postgres")


def test_trailing_semicolon_is_one_statement() -> None:
    assert compare("SELECT id FROM sales.orders;", "SELECT id FROM sales.orders") is IDENTICAL


def test_inputs_are_not_logged(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level("DEBUG"):
        compare_queries("SELECT secret_column FROM sales.orders", "SELECT 1", "postgres", ignore_where=True)
    assert "secret_column" not in caplog.text
