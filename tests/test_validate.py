"""Validation against a schema: existence, ambiguity, identifier case and value grounding."""

from __future__ import annotations

from collections.abc import Iterable

import pytest

from sql_ground import IssueCode, Schema, Severity
from sql_ground.lineage import SourceColumn, Usage
from sql_ground.validate import suggest_values, validate
from tests.conftest import DIALECTS


def codes(sql: str, dialect: str, schema: Schema) -> list[IssueCode]:
    return validate(sql, dialect, schema).codes()


@pytest.mark.parametrize("dialect", DIALECTS)
def test_valid_query_passes(dialect: str, sales_schema: Schema) -> None:
    sql = (
        "SELECT o.region, SUM(o.amount) AS total FROM sales.orders o JOIN sales.customers c ON o.customer_id = c.id "
        "WHERE o.status IN ('open', 'shipped') AND c.state = 'Texas' GROUP BY o.region"
    )
    result = validate(sql, dialect, sales_schema)
    assert result.ok, result.feedback()
    assert result.issues == []
    assert result.feedback() == ""
    assert result.lineage is not None


@pytest.mark.parametrize("dialect", DIALECTS)
def test_every_issue_is_collected(dialect: str, sales_schema: Schema) -> None:
    sql = (
        "SELECT o.regin, id FROM sales.orders o JOIN sales.customers c ON o.customer_id = c.id "
        "WHERE o.status = 'Open' AND c.state = 'California'"
    )
    result = validate(sql, dialect, sales_schema)
    expected = [IssueCode.UNKNOWN_COLUMN, IssueCode.AMBIGUOUS_COLUMN]
    if dialect not in ("mysql", "tsql"):  # case-insensitive default collations: 'Open' matches 'open'
        expected.append(IssueCode.UNKNOWN_VALUE)
    assert result.codes() == expected
    feedback = result.feedback()
    expected_count = len(expected)
    assert feedback.startswith(f"The SQL query has {expected_count} problems.")
    assert feedback.count("\n- ") == expected_count


@pytest.mark.parametrize("dialect", DIALECTS)
def test_unknown_table_with_suggestion(dialect: str, sales_schema: Schema) -> None:
    result = validate("SELECT id FROM sales.order", dialect, sales_schema)
    [issue] = result.issues
    assert issue.code is IssueCode.UNKNOWN_TABLE
    assert issue.identifier == "sales.order"
    assert issue.suggestions[0] == "sales.orders"
    assert "Did you mean `sales.orders`" in issue.message


def test_unknown_table_without_schema_name(sales_schema: Schema) -> None:
    [issue] = validate("SELECT id FROM custmers", "postgres", sales_schema).issues
    assert issue.code is IssueCode.UNKNOWN_TABLE
    assert issue.suggestions == ("sales.customers",)


def test_unknown_table_does_not_cascade_into_column_noise(sales_schema: Schema) -> None:
    sql = "SELECT x.a, b FROM sales.nope x JOIN sales.orders o ON x.id = o.id"
    assert codes(sql, "postgres", sales_schema) == [IssueCode.UNKNOWN_TABLE]


@pytest.mark.parametrize("dialect", DIALECTS)
def test_unknown_column_with_suggestion(dialect: str, sales_schema: Schema) -> None:
    [issue] = validate("SELECT amont FROM sales.orders", dialect, sales_schema).issues
    assert issue.code is IssueCode.UNKNOWN_COLUMN
    assert issue.identifier == "sales.orders.amont"
    assert issue.location == "SELECT"
    assert issue.suggestions == ("amount",)
    assert "Did you mean `amount`" in issue.message


def test_unknown_column_through_cte(sales_schema: Schema) -> None:
    sql = "WITH s AS (SELECT region FROM sales.orders) SELECT s.regon FROM s"
    [issue] = validate(sql, "postgres", sales_schema).issues
    assert issue.code is IssueCode.UNKNOWN_COLUMN
    assert issue.suggestions == ("region",)


def test_unknown_unqualified_column_in_join(sales_schema: Schema) -> None:
    sql = "SELECT nme FROM sales.orders o JOIN sales.customers c ON o.customer_id = c.id"
    [issue] = validate(sql, "postgres", sales_schema).issues
    assert issue.code is IssueCode.UNKNOWN_COLUMN
    assert issue.suggestions == ("name",)


@pytest.mark.parametrize("dialect", DIALECTS)
def test_ambiguous_column(dialect: str, sales_schema: Schema) -> None:
    sql = "SELECT id FROM sales.orders o JOIN sales.customers c ON o.customer_id = c.id"
    [issue] = validate(sql, dialect, sales_schema).issues
    assert issue.code is IssueCode.AMBIGUOUS_COLUMN
    assert issue.suggestions == ("o.id", "c.id")


def test_ambiguous_table() -> None:
    schema = Schema.from_dict({"schemas": {"a": {"tables": {"t": {}}}, "b": {"tables": {"t": {}}}}})
    [issue] = validate("SELECT 1 FROM t", "postgres", schema).issues
    assert issue.code is IssueCode.AMBIGUOUS_TABLE
    assert issue.suggestions == ("a.t", "b.t")


CASE_SCHEMA = {
    "schemas": {
        "app": {
            "tables": {
                "Accounts": {
                    "case_sensitive": True,
                    "columns": {"Id": {"case_sensitive": True}, "plan": "text"},
                }
            }
        }
    }
}


@pytest.mark.parametrize(
    ("dialect", "quote_open", "quote_close", "flags_unquoted_table", "flags_unquoted_column"),
    [
        ("postgres", '"', '"', True, True),
        ("snowflake", '"', '"', True, True),
        ("mysql", "`", "`", True, False),
        ("bigquery", "`", "`", True, False),
        ("tsql", "[", "]", False, False),
        ("redshift", '"', '"', False, False),
        ("athena", '"', '"', False, False),
        ("duckdb", '"', '"', False, False),
    ],
)
def test_identifier_case(
    dialect: str, quote_open: str, quote_close: str, flags_unquoted_table: bool, flags_unquoted_column: bool
) -> None:
    schema = Schema.from_dict(CASE_SCHEMA)
    quoted = f"SELECT {quote_open}Id{quote_close} FROM app.{quote_open}Accounts{quote_close}"
    assert codes(quoted, dialect, schema) == []

    result = validate("SELECT id FROM app.accounts", dialect, schema, auto_quote=False)
    expected = [IssueCode.IDENTIFIER_CASE] * (int(flags_unquoted_table) + int(flags_unquoted_column))
    assert result.codes() == expected
    assert result.corrected_sql is None and result.fixes == [] and result.correction_skipped is None
    if flags_unquoted_column:
        column_issue = result.issues[-1]
        assert column_issue.identifier == "app.Accounts.Id"
        assert column_issue.suggestions == (f"{quote_open}Id{quote_close}",)

    # With auto-quoting (the default) the same names are quoted instead of reported.
    fixed = validate("SELECT id FROM app.accounts", dialect, schema)
    assert fixed.issues == [] and fixed.ok
    column = f"{quote_open}Id{quote_close}" if flags_unquoted_column else "id"
    table = f"{quote_open}Accounts{quote_close}" if flags_unquoted_table else "accounts"
    assert fixed.corrected_sql == f"SELECT {column} FROM app.{table}"
    assert len(fixed.fixes) == len(expected)


# Value grounding


@pytest.mark.parametrize("dialect", DIALECTS)
def test_value_grounding_with_abbreviation_suggestion(dialect: str, sales_schema: Schema) -> None:
    result = validate("SELECT id FROM sales.orders WHERE region = 'California'", dialect, sales_schema)
    [issue] = result.issues
    assert issue.code is IssueCode.UNKNOWN_VALUE
    assert issue.identifier == "sales.orders.region"
    assert issue.location == "WHERE"
    assert issue.suggestions == ("CA",)
    assert "'CA', 'TX', 'NY'" in issue.message


@pytest.mark.parametrize("dialect", DIALECTS)
def test_value_grounding_with_prefix_suggestion(dialect: str, sales_schema: Schema) -> None:
    [issue] = validate(
        "SELECT id FROM sales.customers WHERE state IN ('calif', 'Texas')", dialect, sales_schema
    ).issues
    assert issue.code is IssueCode.UNKNOWN_VALUE
    assert issue.suggestions == ("California",)
    assert "'calif'" in issue.message and "'Texas'" not in issue.message.split("compared with")[1].split(",")[0]


def test_value_grounding_through_cte_and_lower(sales_schema: Schema) -> None:
    sql = (
        "WITH s AS (SELECT region AS r, amount FROM sales.orders) "
        "SELECT SUM(amount) FROM s WHERE LOWER(r) IN ('calif', 'tx')"
    )
    [issue] = validate(sql, "postgres", sales_schema).issues
    assert issue.code is IssueCode.UNKNOWN_VALUE
    assert "LOWER(`sales.orders.region`)" in issue.message
    assert issue.suggestions == ("ca",)


def test_lower_compared_with_uppercase_literal_can_never_match(sales_schema: Schema) -> None:
    [issue] = validate("SELECT id FROM sales.orders WHERE LOWER(status) = 'Open'", "postgres", sales_schema).issues
    assert issue.suggestions == ("open",)


def test_upper_and_trim_are_applied(sales_schema: Schema) -> None:
    assert codes("SELECT id FROM sales.orders WHERE UPPER(TRIM(status)) = 'OPEN'", "postgres", sales_schema) == []


@pytest.mark.parametrize(
    ("condition", "ok"),
    [
        ("status LIKE 'ship%'", True),
        ("status LIKE '%ance%'", True),
        ("status LIKE 's_ipped'", True),
        ("status LIKE 'Ship%'", False),
        ("status ILIKE 'Ship%'", True),
        ("status LIKE 'closed%'", False),
        ("status NOT LIKE 'zzz%'", False),
    ],
)
def test_like_patterns(condition: str, ok: bool, sales_schema: Schema) -> None:
    result = validate(f"SELECT id FROM sales.orders WHERE {condition}", "postgres", sales_schema)
    assert result.ok is ok, result.feedback()


def test_like_is_case_insensitive_in_mysql(sales_schema: Schema) -> None:
    assert codes("SELECT id FROM sales.orders WHERE status LIKE 'Ship%'", "mysql", sales_schema) == []


def test_negated_comparison_is_reported_as_excluding_nothing(sales_schema: Schema) -> None:
    [issue] = validate("SELECT id FROM sales.orders WHERE status <> 'canceled'", "postgres", sales_schema).issues
    assert "excludes nothing" in issue.message
    assert issue.suggestions == ("cancelled",)


@pytest.mark.parametrize(
    "condition",
    [
        "CAST(status AS INT) = '1'",  # cast to a non-text type
        "SUBSTRING(status, 1, 2) = 'zz'",  # function whose output is unknown
        "CONCAT(status, region) = 'zz'",
        "status > 'zz'",  # range comparison
        "status BETWEEN 'a' AND 'b'",
        "status SIMILAR TO 'z%'",
        "amount = '12'",  # non-text column
        "ordered_at = '2024-01-01'",
        "customer_id IN (SELECT id FROM sales.customers)",
    ],
)
def test_comparisons_that_are_not_grounded(condition: str, sales_schema: Schema) -> None:
    assert codes(f"SELECT id FROM sales.orders WHERE {condition}", "postgres", sales_schema) == []


def test_text_cast_is_grounded(sales_schema: Schema) -> None:
    sql = "SELECT id FROM sales.orders WHERE CAST(status AS VARCHAR) = 'opened'"
    assert codes(sql, "postgres", sales_schema) == [IssueCode.UNKNOWN_VALUE]


def test_column_without_known_values_is_skipped(sales_schema: Schema) -> None:
    assert codes("SELECT id FROM sales.customers WHERE tier = 'platinum'", "postgres", sales_schema) == []


def test_expression_alias_is_not_grounded(sales_schema: Schema) -> None:
    sql = (
        "SELECT x FROM (SELECT CASE WHEN region = 'CA' THEN 'west' ELSE 'other' END AS x FROM sales.orders) t "
        "WHERE x = 'west'"
    )
    assert codes(sql, "postgres", sales_schema) == []


def test_literal_in_case_condition_is_grounded(sales_schema: Schema) -> None:
    sql = "SELECT CASE WHEN region = 'Cali' THEN 1 ELSE 0 END AS is_ca FROM sales.orders"
    [issue] = validate(sql, "postgres", sales_schema).issues
    assert issue.code is IssueCode.UNKNOWN_VALUE
    assert issue.location == "SELECT"


def test_union_literal_must_match_one_branch(sales_schema: Schema) -> None:
    template = (
        "SELECT u.place FROM (SELECT region AS place FROM sales.orders UNION SELECT state FROM sales.customers) u "
        "WHERE u.place = '{}'"
    )
    assert codes(template.format("CA"), "postgres", sales_schema) == []
    assert codes(template.format("Texas"), "postgres", sales_schema) == []
    assert codes(template.format("Ohio"), "postgres", sales_schema) == [IssueCode.UNKNOWN_VALUE]


def test_many_values_are_sampled() -> None:
    values = [f"v{i:03d}" for i in range(200)]
    schema = Schema.from_dict({"tables": {"t": {"columns": {"c": {"values": values}}}}})
    [issue] = validate("SELECT c FROM t WHERE c = 'v999'", "postgres", schema, max_listed_values=10).issues
    assert "Here are 10 of its 200 values" in issue.message
    assert "'v009'" in issue.message and "'v010'" not in issue.message


def test_value_callback() -> None:
    schema = Schema.from_dict({"schemas": {"crm": {"tables": {"leads": {"columns": {"country": "text"}}}}}})
    calls: list[str] = []

    def lookup(column: SourceColumn) -> Iterable[object] | None:
        calls.append(column.qualified_name)
        return ["United States", "Canada", None]

    sql = "SELECT 1 FROM crm.leads WHERE country = 'USA' OR country = 'United States' OR country = 'Canda'"
    result = validate(sql, "postgres", schema, value_lookup=lookup)
    assert calls == ["crm.leads.country"]  # fetched once and cached
    assert result.codes() == [IssueCode.UNKNOWN_VALUE, IssueCode.UNKNOWN_VALUE]
    assert result.issues[1].suggestions == ("Canada",)


def test_schema_values_take_precedence_over_callback(sales_schema: Schema) -> None:
    def lookup(column: SourceColumn) -> Iterable[object] | None:
        raise AssertionError("must not be called for a column with values in the schema")

    assert validate(
        "SELECT id FROM sales.orders WHERE region = 'CA'", "postgres", sales_schema, value_lookup=lookup
    ).ok


def test_callback_returning_none_skips() -> None:
    schema = Schema.from_dict({"tables": {"t": {"columns": {"c": "text"}}}})
    assert validate("SELECT c FROM t WHERE c = 'x'", "postgres", schema, value_lookup=lambda column: None).ok


def test_callback_failure_is_a_warning() -> None:
    schema = Schema.from_dict({"tables": {"t": {"columns": {"c": "text"}}}})

    def lookup(column: SourceColumn) -> Iterable[object] | None:
        raise ConnectionError("database is down")

    result = validate("SELECT c FROM t WHERE c = 'x' OR c = 'y'", "postgres", schema, value_lookup=lookup)
    assert result.ok
    [warning] = result.warnings
    assert warning.code is IssueCode.VALUE_LOOKUP_FAILED and warning.severity is Severity.WARNING
    assert "ConnectionError" in warning.message
    assert result.feedback().startswith("The SQL query passed, with these notes:")


def test_check_values_off(sales_schema: Schema) -> None:
    result = validate(
        "SELECT id FROM sales.orders WHERE region = 'Cali'", "postgres", sales_schema, check_values=False
    )
    assert result.ok


@pytest.mark.parametrize("sql", ["SELEC id FRM t", "SELECT 1; SELECT 2", "DELETE FROM sales.orders", "SELECT (1"])
def test_unanalysable_query_is_reported_not_passed(sql: str, sales_schema: Schema) -> None:
    result = validate(sql, "postgres", sales_schema)
    assert not result.ok
    assert result.codes() == [IssueCode.UNANALYSABLE]
    assert result.lineage is None


def test_suggest_values() -> None:
    assert suggest_values("California", ["CA", "TX"]) == ("CA",)
    assert suggest_values("calif", ["California", "Colorado"]) == ("California",)
    assert suggest_values("New York", ["NY", "NJ"]) == ("NY",)
    assert suggest_values("cancelled", ["Cancelled", "canceled"]) == ("Cancelled", "canceled")
    assert suggest_values("%ship%", ["shipped", "open"]) == ("shipped",)
    assert suggest_values("zzz", ["open"]) == ()


def test_suggest_values_for_a_literal_without_text() -> None:
    assert suggest_values("%", ["open", "shipped"]) == ()
    assert suggest_values(" _ ", ["open"]) == ()


def test_like_escapes() -> None:
    schema = Schema.from_dict({"tables": {"t": {"columns": {"c": {"type": "text", "values": ["50%", "500", "5_0"]}}}}})
    assert validate("SELECT c FROM t WHERE c LIKE '50\\%'", "postgres", schema).ok
    assert validate("SELECT c FROM t WHERE c LIKE '5\\_0'", "postgres", schema).ok
    # Escaped, % and _ match only themselves.
    result = validate("SELECT c FROM t WHERE c LIKE '\\%5'", "postgres", schema)
    assert result.codes() == [IssueCode.UNKNOWN_VALUE]


def test_unparseable_column_type_falls_back_to_its_name() -> None:
    schema = Schema.from_dict(
        {
            "tables": {
                "t": {
                    "columns": {
                        "label": {"type": '"odd varchar', "values": ["a", "b"]},
                        "code": {"type": '"odd number', "values": ["1", "2"]},
                    }
                }
            }
        }
    )
    # A type that does not parse is still treated as text when its name says so...
    assert validate("SELECT label FROM t WHERE label = 'z'", "postgres", schema).codes() == [IssueCode.UNKNOWN_VALUE]
    # ...and otherwise is not grounded.
    assert validate("SELECT code FROM t WHERE code = 'z'", "postgres", schema).ok


def test_repeated_issue_is_reported_once(sales_schema: Schema) -> None:
    result = validate("SELECT 1 FROM sales.nope a JOIN sales.nope b ON TRUE", "postgres", sales_schema)
    assert result.codes() == [IssueCode.UNKNOWN_TABLE]


def test_without_auto_quote_nothing_is_rewritten_or_skipped(sales_schema: Schema) -> None:
    too_long = validate("SELECT id FROM sales.orders", "postgres", sales_schema, max_query_length=5, auto_quote=False)
    assert too_long.codes() == [IssueCode.QUERY_TOO_LONG]
    assert too_long.corrected_sql is None and too_long.correction_skipped is None
    broken = validate("SELEC id FRM t", "postgres", sales_schema, auto_quote=False, reject_star=True)
    assert broken.codes() == [IssueCode.UNANALYSABLE]
    assert broken.corrected_sql is None and broken.correction_skipped is None


# Output column names in ORDER BY, GROUP BY and HAVING. Both sales.orders and sales.customers have `id`.

_JOIN = "FROM sales.orders o JOIN sales.customers c ON o.customer_id = c.id"


@pytest.mark.parametrize("dialect", DIALECTS)
@pytest.mark.parametrize(
    "sql",
    [
        pytest.param(f"SELECT c.id, c.name {_JOIN} ORDER BY id", id="output-name"),
        pytest.param(
            f"SELECT c.id, c.name, COUNT(o.id) AS n {_JOIN} GROUP BY c.id, c.name ORDER BY id", id="group-by"
        ),
        pytest.param(f"SELECT c.id AS id, c.name {_JOIN} ORDER BY id", id="alias-same-name"),
        pytest.param(f"SELECT o.amount AS id {_JOIN} ORDER BY id", id="alias-other-name"),
        pytest.param(f"SELECT c.id, c.name {_JOIN} ORDER BY 1", id="position"),
        pytest.param(f"SELECT c.id, COUNT(o.id) AS n {_JOIN} GROUP BY c.id ORDER BY 1", id="position-group-by"),
        pytest.param(f"SELECT DISTINCT c.id, c.name {_JOIN} ORDER BY id", id="distinct"),
        pytest.param(f"SELECT c.id, c.name {_JOIN} ORDER BY id DESC NULLS LAST, name", id="desc-nulls-last"),
        pytest.param(f"SELECT c.id, c.id {_JOIN} ORDER BY id", id="same-column-twice"),
        pytest.param(f"WITH t AS (SELECT c.id, c.name {_JOIN} ORDER BY id LIMIT 5) SELECT t.id FROM t", id="cte"),
        pytest.param(f"SELECT x.id FROM (SELECT c.id, c.name {_JOIN} ORDER BY id LIMIT 5) x", id="subquery"),
        pytest.param(f"SELECT c.id {_JOIN} UNION ALL SELECT o.id FROM sales.orders o ORDER BY id", id="union"),
        pytest.param(f"SELECT c.id {_JOIN} UNION ALL SELECT o.id {_JOIN} ORDER BY 1", id="union-position"),
    ],
)
def test_order_by_output_column_is_not_ambiguous(sql: str, dialect: str, sales_schema: Schema) -> None:
    # A bare name or position in ORDER BY names an output column before an input column, in every dialect.
    result = validate(sql, dialect, sales_schema)
    assert result.ok, result.feedback()
    assert result.issues == []


def test_order_by_output_column_is_traced_to_its_projection(sales_schema: Schema) -> None:
    lineage = validate(f"SELECT c.id, c.name {_JOIN} ORDER BY id", "postgres", sales_schema).lineage
    assert lineage is not None
    [ref] = [ref for ref in lineage.columns if ref.usage is Usage.ORDER_BY]
    assert ref.sql == "id"
    assert [s.qualified_name for s in ref.sources] == ["sales.customers.id"]


@pytest.mark.parametrize("dialect", DIALECTS)
@pytest.mark.parametrize(
    ("sql", "location"),
    [
        pytest.param(f"SELECT c.name {_JOIN} ORDER BY id", "ORDER BY", id="not-an-output"),
        pytest.param(f"SELECT o.id, c.id {_JOIN} ORDER BY id", "ORDER BY", id="two-outputs"),
        pytest.param(f"SELECT c.id {_JOIN} ORDER BY COUNT(id)", "ORDER BY", id="inside-aggregate"),
        pytest.param(
            f"SELECT c.id, COUNT(o.id) AS n {_JOIN} GROUP BY c.id HAVING COUNT(id) > 1",
            "HAVING",
            id="having-aggregate",
        ),
        pytest.param(f"SELECT c.id, MAX(c.name) OVER (ORDER BY id) AS m {_JOIN}", "SELECT", id="window-order-by"),
    ],
)
def test_ambiguous_order_by_is_still_reported(sql: str, location: str, dialect: str, sales_schema: Schema) -> None:
    result = validate(sql, dialect, sales_schema)
    assert IssueCode.AMBIGUOUS_COLUMN in result.codes(), result.feedback()
    assert location in [issue.location for issue in result.issues if issue.code is IssueCode.AMBIGUOUS_COLUMN]


@pytest.mark.parametrize("dialect", [d for d in DIALECTS if d != "bigquery"])
@pytest.mark.parametrize(
    ("sql", "location"),
    [
        # An ORDER BY expression reads input columns (Postgres; T-SQL does not see aliases in expressions).
        pytest.param(f"SELECT c.id, c.name {_JOIN} ORDER BY id + 1", "ORDER BY", id="order-by-expression"),
        pytest.param(f"SELECT c.id {_JOIN} ORDER BY -id", "ORDER BY", id="order-by-negation"),
        # GROUP BY prefers input columns (Postgres, MySQL, Snowflake) or sees no aliases (T-SQL, Trino).
        pytest.param(f"SELECT c.id, COUNT(o.id) AS n {_JOIN} GROUP BY id", "GROUP BY", id="group-by"),
        # HAVING reads input columns.
        pytest.param(f"SELECT c.id, COUNT(o.id) AS n {_JOIN} GROUP BY c.id HAVING id > 1", "HAVING", id="having"),
    ],
)
def test_input_column_clauses_stay_ambiguous(sql: str, location: str, dialect: str, sales_schema: Schema) -> None:
    [issue] = validate(sql, dialect, sales_schema).issues
    assert issue.code is IssueCode.AMBIGUOUS_COLUMN
    assert issue.location == location


@pytest.mark.parametrize(
    "sql",
    [
        pytest.param(f"SELECT c.id, c.name {_JOIN} ORDER BY id + 1", id="order-by-expression"),
        pytest.param(f"SELECT c.id, COUNT(o.id) AS n {_JOIN} GROUP BY id", id="group-by"),
        pytest.param(f"SELECT c.id, COUNT(o.id) AS n {_JOIN} GROUP BY c.id HAVING id > 1", id="having"),
    ],
)
def test_bigquery_aliases_override_input_columns(sql: str, sales_schema: Schema) -> None:
    # BigQuery: "If a query contains aliases in the SELECT clause, those aliases override names in the
    # corresponding FROM clause" in GROUP BY, ORDER BY and HAVING; a column path's implicit alias is its name.
    result = validate(sql, "bigquery", sales_schema)
    assert result.ok, result.feedback()


@pytest.mark.parametrize("dialect", DIALECTS)
def test_union_order_by_unknown_name_is_reported(dialect: str, sales_schema: Schema) -> None:
    sql = f"SELECT c.id {_JOIN} UNION ALL SELECT o.id FROM sales.orders o ORDER BY name"
    assert IssueCode.UNKNOWN_COLUMN in validate(sql, dialect, sales_schema).codes()


def test_order_by_output_column_keeps_its_spelling_checked() -> None:
    # Postgres folds ORDER BY Id to id, which matches neither the output column "Id" nor an input column; the
    # name is resolved as the projected column, so auto-quoting still corrects it.
    schema = Schema.from_dict(CASE_SCHEMA)
    sql = 'SELECT a."Id" FROM app."Accounts" a JOIN app."Accounts" b ON a.plan = b.plan ORDER BY Id'
    result = validate(sql, "postgres", schema)
    assert result.corrected_sql == sql.replace("ORDER BY Id", 'ORDER BY "Id"')
    assert validate(sql, "postgres", schema, auto_quote=False).codes() == [IssueCode.IDENTIFIER_CASE]
