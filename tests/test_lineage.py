"""Column lineage: tracing each reference, and each predicate, to its source column."""

from __future__ import annotations

import pytest

from sql_ground import AnalysisError, IssueCode, Schema, check
from sql_ground.lineage import ColumnReference, QueryLineage, SourceColumn, Usage, analyze
from tests.conftest import DIALECTS


def sources(ref: ColumnReference) -> list[str]:
    return sorted(s.qualified_name for s in ref.sources)


def filters(lineage: QueryLineage) -> dict[str, ColumnReference]:
    return {ref.sql: ref for ref in lineage.filters()}


@pytest.mark.parametrize("dialect", DIALECTS)
def test_cte_alias_filter_resolves_to_source(dialect: str) -> None:
    sql = (
        "WITH s AS (SELECT region AS r, amount FROM sales.orders) "
        "SELECT SUM(amount) FROM s WHERE LOWER(r) IN ('calif', 'texas')"
    )
    lineage = analyze(sql, dialect)
    [ref] = lineage.filters()
    assert sources(ref) == ["sales.orders.region"]
    assert ref.usage is Usage.WHERE
    assert ref.predicate is not None
    assert ref.predicate.operator == "IN"
    assert ref.predicate.values == ("calif", "texas")
    assert ref.predicate.functions == ("LOWER",)
    assert ref.sources[0].direct


@pytest.mark.parametrize("dialect", DIALECTS)
def test_nested_subqueries(dialect: str) -> None:
    sql = (
        "SELECT t.st FROM (SELECT x.state AS st FROM (SELECT c.state FROM sales.customers c) x) t "
        "WHERE t.st = 'Texas'"
    )
    ref = filters(analyze(sql, dialect))["t.st"]
    assert sources(ref) == ["sales.customers.state"]
    assert ref.predicate is not None and ref.predicate.values == ("Texas",)


@pytest.mark.parametrize("dialect", DIALECTS)
def test_join_with_table_aliases(dialect: str) -> None:
    sql = (
        "SELECT o.id, c.name FROM sales.orders o JOIN sales.customers c ON o.customer_id = c.id "
        "WHERE c.state <> 'Texas' AND o.status = 'open'"
    )
    lineage = analyze(sql, dialect)
    by_sql = {(ref.sql, ref.usage): ref for ref in lineage.columns}
    assert sources(by_sql["o.customer_id", Usage.JOIN]) == ["sales.orders.customer_id"]
    assert sources(by_sql["c.id", Usage.JOIN]) == ["sales.customers.id"]
    assert sources(by_sql["c.name", Usage.PROJECTION]) == ["sales.customers.name"]
    state = by_sql["c.state", Usage.WHERE]
    assert state.predicate is not None and state.predicate.operator == "!="
    assert [t.qualified_name for t in lineage.tables] == ["sales.orders", "sales.customers"]
    assert [t.alias for t in lineage.tables] == ["o", "c"]


@pytest.mark.parametrize("dialect", DIALECTS)
def test_set_operation_traces_every_branch(dialect: str) -> None:
    union = "UNION DISTINCT" if dialect == "bigquery" else "UNION"
    sql = (
        f"SELECT u.place FROM (SELECT region AS place FROM sales.orders {union} SELECT state FROM sales.customers) u "
        "WHERE u.place = 'CA'"
    )
    ref = filters(analyze(sql, dialect))["u.place"]
    assert sources(ref) == ["sales.customers.state", "sales.orders.region"]
    assert all(s.direct for s in ref.sources)


@pytest.mark.parametrize("dialect", DIALECTS)
def test_nested_cte(dialect: str) -> None:
    sql = (
        "WITH a AS (WITH b AS (SELECT region FROM sales.orders) SELECT region AS rr FROM b) "
        "SELECT rr FROM a WHERE rr = 'NY'"
    )
    ref = filters(analyze(sql, dialect))["rr"]
    assert sources(ref) == ["sales.orders.region"]


@pytest.mark.parametrize("dialect", DIALECTS)
def test_aggregates(dialect: str) -> None:
    sql = (
        "SELECT region, total FROM (SELECT region, SUM(amount) AS total, MAX(status) AS last_status "
        "FROM sales.orders GROUP BY region) t WHERE total > 10 AND last_status = 'open'"
    )
    by_sql = filters(analyze(sql, dialect))
    total = by_sql["total"]
    assert sources(total) == ["sales.orders.amount"]
    assert not total.sources[0].direct  # SUM changes the values
    assert total.predicate is not None and total.predicate.values == (10,)
    last_status = by_sql["last_status"]
    assert sources(last_status) == ["sales.orders.status"]
    assert last_status.sources[0].direct  # MAX returns one of the column's values


@pytest.mark.parametrize("dialect", DIALECTS)
def test_group_by_and_having_are_located(dialect: str) -> None:
    sql = "SELECT region, MAX(amount) AS m FROM sales.orders GROUP BY region HAVING MAX(status) = 'open' ORDER BY m"
    lineage = analyze(sql, dialect)
    usages = {(ref.sql, ref.usage) for ref in lineage.columns}
    assert ("region", Usage.GROUP_BY) in usages
    having = [ref for ref in lineage.columns if ref.usage is Usage.HAVING]
    assert [sources(ref) for ref in having] == [["sales.orders.status"]]
    assert having[0].predicate is not None and having[0].predicate.functions == ("MAX",)


@pytest.mark.parametrize("dialect", DIALECTS)
def test_expression_aliases_are_traced(dialect: str) -> None:
    sql = (
        "SELECT label FROM (SELECT CASE WHEN region = 'CA' THEN 'west' ELSE CONCAT(status, '-', region) END AS label "
        "FROM sales.orders) t WHERE label = 'west'"
    )
    lineage = analyze(sql, dialect)
    label = filters(lineage)["label"]
    assert sources(label) == ["sales.orders.region", "sales.orders.status"]
    assert not any(s.direct for s in label.sources)
    # The comparison inside the CASE is a predicate of its own.
    case_compare = [r for r in lineage.columns if r.predicate is not None and r.predicate.values == ("CA",)]
    assert [sources(r) for r in case_compare] == [["sales.orders.region"]]


@pytest.mark.parametrize("dialect", DIALECTS)
def test_star_is_expanded_with_a_schema(dialect: str, sales_schema: Schema) -> None:
    sql = "SELECT t.region FROM (SELECT * FROM sales.orders) t WHERE t.region = 'CA'"
    lineage = analyze(sql, dialect, sales_schema)
    assert lineage.stars == []
    assert sources(filters(lineage)["t.region"]) == ["sales.orders.region"]
    projected = {ref.name for ref in lineage.columns if ref.usage is Usage.PROJECTION}
    assert {"id", "customer_id", "region", "status", "amount", "ordered_at"} <= projected


@pytest.mark.parametrize("dialect", DIALECTS)
def test_star_over_one_table_without_schema(dialect: str) -> None:
    sql = "SELECT t.region FROM (SELECT * FROM sales.orders) t WHERE t.region = 'CA'"
    lineage = analyze(sql, dialect)
    assert lineage.stars == ["*"]
    assert sources(filters(lineage)["t.region"]) == ["sales.orders.region"]


@pytest.mark.parametrize("dialect", DIALECTS)
def test_correlated_subquery(dialect: str) -> None:
    sql = (
        "SELECT o.id FROM sales.orders o WHERE EXISTS "
        "(SELECT 1 FROM sales.returns r WHERE r.order_id = o.id AND r.reason = 'damaged')"
    )
    by_sql = filters(analyze(sql, dialect))
    assert sources(by_sql["o.id"]) == ["sales.orders.id"]
    assert sources(by_sql["r.reason"]) == ["sales.returns.reason"]


@pytest.mark.parametrize("dialect", DIALECTS)
def test_unqualified_columns_without_schema_in_a_join_are_unresolved(dialect: str) -> None:
    sql = "SELECT name FROM sales.orders o JOIN sales.customers c ON o.customer_id = c.id"
    [name] = [ref for ref in analyze(sql, dialect).columns if ref.usage is Usage.PROJECTION]
    assert name.unresolved == "untraceable"
    assert name.sources == ()


@pytest.mark.parametrize("dialect", DIALECTS)
def test_unqualified_columns_in_a_join_resolve_with_a_schema(dialect: str, sales_schema: Schema) -> None:
    sql = "SELECT name, status FROM sales.orders o JOIN sales.customers c ON o.customer_id = c.id"
    lineage = analyze(sql, dialect, sales_schema)
    projections = {ref.name: sources(ref) for ref in lineage.columns if ref.usage is Usage.PROJECTION}
    assert projections == {"name": ["sales.customers.name"], "status": ["sales.orders.status"]}


def test_ambiguous_column_with_schema(sales_schema: Schema) -> None:
    sql = "SELECT id FROM sales.orders o JOIN sales.customers c ON o.customer_id = c.id"
    [ref] = [r for r in analyze(sql, "postgres", sales_schema).columns if r.usage is Usage.PROJECTION]
    assert ref.unresolved == "ambiguous"
    assert ref.candidates == ("o", "c")


@pytest.mark.parametrize(
    ("condition", "operator", "values", "negated"),
    [
        ("status = 'open'", "=", ("open",), False),
        ("'open' = status", "=", ("open",), False),
        ("status != 'open'", "!=", ("open",), False),
        ("status IN ('open', 'shipped')", "IN", ("open", "shipped"), False),
        ("status NOT IN ('open')", "IN", ("open",), True),
        ("status LIKE 'op%'", "LIKE", ("op%",), False),
        ("NOT status LIKE 'op%'", "LIKE", ("op%",), True),
        ("amount BETWEEN 1 AND 2.5", "BETWEEN", (1, 2.5), False),
        ("amount > -3", ">", (-3,), False),
        ("status IS NULL", "IS", (None,), False),
    ],
)
def test_predicate_shapes(condition: str, operator: str, values: tuple[object, ...], negated: bool) -> None:
    [ref] = analyze(f"SELECT id FROM sales.orders WHERE {condition}", "postgres").filters()
    assert ref.predicate is not None
    assert (ref.predicate.operator, ref.predicate.values, ref.predicate.negated) == (operator, values, negated)


def test_ilike_and_casts_and_function_chains() -> None:
    sql = (
        "SELECT id FROM sales.orders WHERE CAST(region AS VARCHAR) ILIKE 'c%' "
        "AND UPPER(TRIM(status)) = 'OPEN' AND region::text = 'CA'"
    )
    refs = analyze(sql, "postgres").filters()
    predicates = [(r.predicate.operator, r.predicate.functions, r.predicate.casts) for r in refs if r.predicate]
    assert predicates == [
        ("ILIKE", (), ("VARCHAR",)),
        ("=", ("TRIM", "UPPER"), ()),
        ("=", (), ("TEXT",)),
    ]
    assert refs[0].predicate is not None and refs[0].predicate.cast == "VARCHAR"


def test_in_subquery_has_no_literals() -> None:
    sql = "SELECT id FROM sales.orders WHERE customer_id IN (SELECT id FROM sales.customers WHERE tier = 'gold')"
    by_sql = filters(analyze(sql, "postgres"))
    customer = by_sql["customer_id"]
    assert customer.predicate is not None
    assert customer.predicate.has_subquery and customer.predicate.values == ()
    assert by_sql["tier"].predicate is not None and by_sql["tier"].predicate.values == ("gold",)


def test_references_keep_the_original_spelling() -> None:
    lineage = analyze("SELECT \"Region\", Amount FROM Sales.Orders o WHERE O.Status = 'x'", "postgres")
    assert [r.sql for r in lineage.columns] == ['"Region"', "Amount", "O.Status"]
    assert lineage.columns[0].quoted
    assert [s.qualified_name for s in lineage.columns[2].sources] == ["Sales.Orders.Status"]
    predicate = lineage.filters()[0].predicate
    assert predicate is not None
    assert predicate.sql == "O.Status = 'x'"


def test_schema_spelling_is_used_for_sources(sales_schema: Schema) -> None:
    lineage = analyze("SELECT REGION FROM SALES.ORDERS", "snowflake", sales_schema)
    assert [s.qualified_name for s in lineage.source_columns()] == ["sales.orders.region"]


def test_source_columns_are_distinct() -> None:
    lineage = analyze("SELECT region, region FROM sales.orders WHERE region = 'CA'", "postgres")
    assert [s.qualified_name for s in lineage.source_columns()] == ["sales.orders.region"]


def test_cte_names_are_not_tables() -> None:
    lineage = analyze("WITH orders AS (SELECT 1 AS id) SELECT id FROM orders", "postgres")
    assert lineage.tables == []


@pytest.mark.parametrize(
    "sql",
    ["SELEC id FRM t", "SELECT 1; SELECT 2", "DELETE FROM t", "", "SELECT (1"],
)
def test_unanalysable_sql_raises(sql: str) -> None:
    with pytest.raises(AnalysisError):
        analyze(sql, "postgres")


@pytest.mark.parametrize("dialect", DIALECTS)
def test_table_name_as_qualifier(dialect: str, sales_schema: Schema) -> None:
    # In Snowflake qualify generates upper-case aliases; written qualifiers must still match them.
    lineage = analyze(
        "SELECT orders.region, ORDERS.* FROM sales.orders WHERE orders.region = 'CA'", dialect, sales_schema
    )
    assert all(ref.resolved for ref in lineage.columns)
    assert lineage.stars == []
    assert {s.qualified_name for s in lineage.source_columns()} >= {"sales.orders.region", "sales.orders.amount"}


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT a.x FROM t AS a JOIN u AS a ON true",
        "SELECT orders.id FROM sales.orders JOIN other.orders ON TRUE",
        "SELECT x FROM t a, LATERAL (SELECT a.x) a",
    ],
)
def test_two_sources_with_one_name_are_an_analysis_error(sql: str, sales_schema: Schema) -> None:
    for known in (None, sales_schema):
        with pytest.raises(AnalysisError, match="Alias already used"):
            analyze(sql, "postgres", known)
    result = check(sql, "postgres", sales_schema)
    assert not result.ok
    assert IssueCode.UNANALYSABLE in result.codes()
    assert result.corrected_sql is None
    # Without a schema there is nothing to validate against, so the query passes the security check alone
    assert check(sql, "postgres").lineage is None


def test_source_column_names() -> None:
    column = SourceColumn(table="orders", column="region", schema="sales", database="shop")
    assert column.qualified_name == "shop.sales.orders.region"
    assert column.table_name == "shop.sales.orders"
    assert SourceColumn(table="orders", column="region").table_name == "orders"


def test_parenthesised_query_is_analysed(sales_schema: Schema) -> None:
    lineage = analyze("((SELECT id FROM sales.orders WHERE region = 'CA'))", "postgres", sales_schema)
    assert [t.qualified_name for t in lineage.tables] == ["sales.orders"]
    assert [(ref.sql, sources(ref)) for ref in lineage.filters()] == [("region", ["sales.orders.region"])]


def test_table_functions_are_not_tables(sales_schema: Schema) -> None:
    lineage = analyze(
        "SELECT g.x FROM (SELECT x FROM generate_series(1, 3) AS s(x)) g WHERE g.x = 'a'", "postgres", sales_schema
    )
    assert lineage.tables == []
    assert lineage.columns
    assert all(ref.unresolved == "untraceable" and ref.sources == () for ref in lineage.columns)


@pytest.mark.parametrize(
    ("condition", "operator", "values", "functions"),
    [
        ("region = ('CA')", "=", ("CA",), ()),
        ("region = CAST('CA' AS TEXT)", "=", ("CA",), ()),
        ("(region) = 'CA'", "=", ("CA",), ()),
        ("my_func(region) = 'CA'", "=", ("CA",), ("MY_FUNC",)),
        ("TRIM('x' FROM region) = 'CA'", "=", ("CA",), ("TRIM_CHARACTERS",)),
        ("TRIM(LEADING FROM region) = 'CA'", "=", ("CA",), ("LTRIM",)),
        ("region IN ('CA', status)", "IN", ("CA",), ()),
        ("region BETWEEN 'A' AND status", "BETWEEN", ("A",), ()),
        ("region = TRUE", "=", (True,), ()),
        ("region IS NOT NULL", "IS", (None,), ()),
    ],
)
def test_more_predicate_shapes(
    condition: str, operator: str, values: tuple[object, ...], functions: tuple[str, ...]
) -> None:
    lineage = analyze(f"SELECT id FROM sales.orders WHERE {condition}", "postgres")
    ref = filters(lineage)["region"]
    assert ref.predicate is not None
    assert ref.predicate.operator == operator
    assert ref.predicate.values == values
    assert ref.predicate.functions == functions


@pytest.mark.parametrize("condition", ["'CA' IN (region, status)", "'CA' BETWEEN region AND status"])
def test_column_on_the_right_of_in_or_between_has_no_predicate(condition: str) -> None:
    lineage = analyze(f"SELECT id FROM sales.orders WHERE {condition}", "postgres")
    where = [ref for ref in lineage.columns if ref.usage is Usage.WHERE]
    assert [ref.sql for ref in where] == ["region", "status"]
    assert all(ref.predicate is None for ref in where)


def test_parenthesised_negation() -> None:
    [ref] = analyze("SELECT id FROM sales.orders WHERE NOT ((region = 'CA'))", "postgres").filters()
    assert ref.predicate is not None
    assert ref.predicate.negated
    assert ref.predicate.sql == "NOT ((region = 'CA'))"


def test_expression_over_one_column_has_one_indirect_source(sales_schema: Schema) -> None:
    lineage = analyze(
        "SELECT t.x FROM (SELECT region || region AS x FROM sales.orders) t WHERE t.x = 'CACA'",
        "postgres",
        sales_schema,
    )
    [ref] = lineage.filters()
    assert [(s.qualified_name, s.direct) for s in ref.sources] == [("sales.orders.region", False)]


def test_unparseable_schema_type_is_tolerated() -> None:
    schema = Schema.from_dict({"tables": {"t": {"columns": {"a": {"type": '"unterminated'}, "b": "text"}}}})
    lineage = analyze("SELECT a, b FROM t WHERE a = 'x'", "postgres", schema)
    assert all(ref.resolved for ref in lineage.columns)
    assert [s.qualified_name for s in lineage.source_columns()] == ["t.a", "t.b"]


def test_group_by_output_alias_is_not_a_column(sales_schema: Schema) -> None:
    # `r` names the output column; with an unknown table in FROM it must not be reported as an input column.
    lineage = analyze(
        "SELECT LOWER(o.region) AS r FROM sales.orders o, unknown_t u GROUP BY r", "postgres", sales_schema
    )
    assert [(ref.sql, ref.usage) for ref in lineage.columns] == [("o.region", Usage.PROJECTION)]


def test_unknown_qualifier_is_untraceable(sales_schema: Schema) -> None:
    [ref] = analyze("SELECT x.region FROM sales.orders o", "postgres", sales_schema).columns
    assert ref.unresolved == "untraceable"
    assert ref.sources == ()


def test_union_of_one_column_has_one_source(sales_schema: Schema) -> None:
    sql = (
        "SELECT t.r FROM (SELECT o.region AS r FROM sales.orders o UNION ALL SELECT o.region FROM sales.orders o) t "
        "WHERE t.r = 'CA'"
    )
    [ref] = analyze(sql, "postgres", sales_schema).filters()
    assert [(s.qualified_name, s.direct) for s in ref.sources] == [("sales.orders.region", True)]


def test_self_join_of_a_cte(sales_schema: Schema) -> None:
    sql = (
        "WITH c AS (SELECT region FROM sales.orders) "
        "SELECT t.x FROM (SELECT a.region || b.region AS x FROM c a, c b) t WHERE t.x = 'CATX'"
    )
    [ref] = analyze(sql, "postgres", sales_schema).filters()
    assert [(s.qualified_name, s.direct) for s in ref.sources] == [("sales.orders.region", False)]


def test_unqualified_column_in_a_scalar_subquery_without_from(sales_schema: Schema) -> None:
    lineage = analyze("SELECT (SELECT nope) FROM sales.orders", "postgres", sales_schema)
    [ref] = lineage.columns
    assert ref.unresolved == "not_found"


def test_unqualified_column_found_in_a_derived_table_next_to_an_unknown_table(sales_schema: Schema) -> None:
    sql = (
        "SELECT x FROM unknown_t WHERE EXISTS "
        "(SELECT 1 FROM (SELECT region FROM sales.orders) s, unknown_v v WHERE region = x)"
    )
    lineage = analyze(sql, "postgres", sales_schema)
    region = [ref for ref in lineage.columns if ref.sql == "region" and ref.usage is Usage.WHERE]
    assert [sources(ref) for ref in region] == [["sales.orders.region"]]
    # x could come from unknown_v or from the outer unknown_t, so it is not traced.
    assert [ref.unresolved for ref in lineage.columns if ref.sql == "x" and ref.usage is Usage.WHERE] == [
        "untraceable"
    ]


def test_unknown_table_name_as_qualifier(sales_schema: Schema) -> None:
    lineage = analyze("SELECT unknown_t.a FROM unknown_t, sales.orders", "postgres", sales_schema)
    [ref] = lineage.columns
    assert sources(ref) == ["unknown_t.a"]
    # Only the schema table's name is a spelling target; the unknown table and its qualifier are not.
    assert [(target.name, target.location) for target in lineage.spelling_targets] == [("orders", "FROM")]


# LATERAL derived tables: their columns resolve like a derived table's, with correlated references to the FROM
# items before them.

_LATERAL_QUERY = "(SELECT o.status, o.amount FROM sales.orders o WHERE o.customer_id = c.id AND o.region = 'CA')"
LATERAL_SHAPES = [
    pytest.param("duckdb", f"sales.customers c JOIN LATERAL {_LATERAL_QUERY} l ON TRUE", id="duckdb-join"),
    pytest.param("duckdb", f"sales.customers c, LATERAL {_LATERAL_QUERY} l", id="duckdb-comma"),
    pytest.param("postgres", f"sales.customers c LEFT JOIN LATERAL {_LATERAL_QUERY} AS l ON TRUE", id="postgres"),
    pytest.param("postgres", f"sales.customers c CROSS JOIN LATERAL {_LATERAL_QUERY} l", id="postgres-cross"),
    pytest.param("redshift", f"sales.customers c, LATERAL {_LATERAL_QUERY} l", id="redshift"),
    pytest.param("snowflake", f"sales.customers c, LATERAL {_LATERAL_QUERY} l", id="snowflake"),
    pytest.param("mysql", f"sales.customers c JOIN LATERAL {_LATERAL_QUERY} AS l ON TRUE", id="mysql"),
    pytest.param("athena", f"sales.customers c CROSS JOIN LATERAL {_LATERAL_QUERY} l", id="athena"),
    pytest.param("tsql", f"sales.customers c CROSS APPLY {_LATERAL_QUERY} l", id="tsql-cross-apply"),
    pytest.param("tsql", f"sales.customers c OUTER APPLY {_LATERAL_QUERY} l", id="tsql-outer-apply"),
]


@pytest.mark.parametrize(("dialect", "from_"), LATERAL_SHAPES)
def test_lateral_columns_are_traced(dialect: str, from_: str, sales_schema: Schema) -> None:
    lineage = analyze(f"SELECT c.name, l.status, status FROM {from_} WHERE l.status = 'open'", dialect, sales_schema)
    assert all(ref.resolved for ref in lineage.columns), [r for r in lineage.columns if not r.resolved]
    by_sql = {(ref.sql, ref.usage): sources(ref) for ref in lineage.columns}
    assert by_sql[("l.status", Usage.PROJECTION)] == ["sales.orders.status"]
    assert by_sql[("status", Usage.PROJECTION)] == ["sales.orders.status"]
    assert by_sql[("l.status", Usage.WHERE)] == ["sales.orders.status"]
    # The correlated reference inside the lateral resolves to the FROM item before it.
    assert by_sql[("c.id", Usage.WHERE)] == ["sales.customers.id"]


@pytest.mark.parametrize(("dialect", "from_"), LATERAL_SHAPES)
def test_lateral_columns_are_checked(dialect: str, from_: str, sales_schema: Schema) -> None:
    assert check(f"SELECT c.name, l.status FROM {from_} WHERE l.status = 'open'", dialect, sales_schema).issues == []
    result = check(f"SELECT c.name, l.status, l.nope FROM {from_} WHERE l.status = 'opn'", dialect, sales_schema)
    assert sorted(issue.code for issue in result.issues) == [IssueCode.UNKNOWN_COLUMN, IssueCode.UNKNOWN_VALUE]
    [value] = [issue for issue in result.issues if issue.code is IssueCode.UNKNOWN_VALUE]
    assert value.identifier == "sales.orders.status" and value.location == "WHERE"
    # A literal inside the lateral is still checked.
    unknown_region = from_.replace("'CA'", "'XX'")
    inner = check(f"SELECT l.status FROM {unknown_region}", dialect, sales_schema)
    assert [(issue.code, issue.identifier) for issue in inner.issues] == [
        (IssueCode.UNKNOWN_VALUE, "sales.orders.region")
    ]


@pytest.mark.parametrize("dialect", ["postgres", "duckdb", "snowflake"])
def test_lateral_column_through_an_enclosing_query(dialect: str, sales_schema: Schema) -> None:
    sql = (
        f"WITH latest AS (SELECT c.id, l.status FROM sales.customers c, LATERAL {_LATERAL_QUERY} l) "
        "SELECT x.status FROM (SELECT status FROM latest) x WHERE x.status = 'opn'"
    )
    lineage = analyze(sql, dialect, sales_schema)
    [ref] = [ref for ref in lineage.filters() if ref.sql == "x.status"]
    assert ref.resolved and sources(ref) == ["sales.orders.status"]
    assert check(sql, dialect, sales_schema).codes() == [IssueCode.UNKNOWN_VALUE]


@pytest.mark.parametrize("dialect", ["postgres", "duckdb"])
def test_lateral_aggregate_is_not_an_error(dialect: str, sales_schema: Schema) -> None:
    sql = (
        "SELECT c.id, l.n, l.top_status FROM sales.customers c "
        "LEFT JOIN LATERAL (SELECT COUNT(*) AS n, MAX(o.status) AS top_status FROM sales.orders o "
        "WHERE o.customer_id = c.id) l ON TRUE WHERE l.top_status = 'opn'"
    )
    result = check(sql, dialect, sales_schema)
    # COUNT(*) reads no column, so it is not traced; MAX passes the values through, so the literal is checked.
    assert sorted(result.codes()) == [IssueCode.UNKNOWN_VALUE, IssueCode.UNRESOLVED_COLUMN]


def test_lateral_with_a_column_list_is_untraceable(sales_schema: Schema) -> None:
    # qualify does not apply a lateral's column list, so its columns are not guessed.
    sql = f"SELECT l.s FROM sales.customers c, LATERAL {_LATERAL_QUERY} AS l(s, a) WHERE l.s = 'opn'"
    lineage = analyze(sql, "postgres", sales_schema)
    assert {(ref.unresolved, ref.sources) for ref in lineage.columns if ref.sql == "l.s"} == {("untraceable", ())}
    assert check(sql, "postgres", sales_schema).ok


def test_lateral_columns_are_auto_quoted() -> None:
    schema = Schema.from_dict({"tables": {"Orders": {"columns": {"OrderID": "integer", "CustomerID": "integer"}}}})
    sql = (
        "SELECT o.CustomerID, l.OrderID FROM Orders AS o, LATERAL (SELECT o2.OrderID FROM Orders o2 "
        "WHERE o2.CustomerID = o.CustomerID) l WHERE l.OrderID > 1"
    )
    assert check(sql, "postgres", schema).corrected_sql == (
        'SELECT o."CustomerID", l."OrderID" FROM "Orders" AS o, LATERAL (SELECT o2."OrderID" FROM "Orders" o2 '
        'WHERE o2."CustomerID" = o."CustomerID") l WHERE l."OrderID" > 1'
    )


@pytest.mark.parametrize(
    ("sql", "dialect", "ref_sql"),
    [
        (
            "SELECT f.value FROM sales.orders o, LATERAL FLATTEN(input => o.status) f WHERE f.value = 'x'",
            "snowflake",
            "f.value",
        ),
        ("SELECT u FROM sales.orders o, UNNEST(o.status) u WHERE u = 'x'", "bigquery", "u"),
    ],
)
def test_flatten_and_unnest_are_unchanged(sql: str, dialect: str, ref_sql: str, sales_schema: Schema) -> None:
    [ref] = [ref for ref in analyze(sql, dialect, sales_schema).filters() if ref.sql == ref_sql]
    assert sources(ref) == ["sales.orders.status"]
