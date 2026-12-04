"""Table sources that are not schema tables (DuckDB file reads, table functions), and the suggestions given for an
unknown table."""

from __future__ import annotations

import pytest

from sql_ground import IssueCode, Schema, Severity, check
from sql_ground.lineage import analyze
from sql_ground.validate import validate
from tests.conftest import DIALECTS

# DuckDB file reads


@pytest.mark.parametrize(
    "source",
    [
        pytest.param("'data/nba/nba_elo.csv'", id="string-path"),
        pytest.param('"games.parquet"', id="quoted-name"),
        pytest.param("'games.csv.gz'", id="compressed"),
        pytest.param("'s3://bucket/games/*.parquet'", id="url-glob"),
        pytest.param("'GAMES.JSON'", id="upper-case-extension"),
    ],
)
def test_duckdb_file_read_is_not_an_unknown_table(source: str, sales_schema: Schema) -> None:
    sql = f"SELECT g.team FROM {source} AS g WHERE g.team = 'x'"
    result = check(sql, "duckdb", sales_schema)
    assert result.ok, result.feedback()
    assert IssueCode.UNKNOWN_TABLE not in result.codes()
    # Its columns cannot be known: they are reported as not checked, never as unknown.
    assert set(result.codes()) == {IssueCode.UNRESOLVED_COLUMN}
    assert all(issue.severity is Severity.WARNING for issue in result.issues)
    assert result.corrected_sql == sql
    lineage = analyze(sql, "duckdb", sales_schema)
    assert lineage.tables == []
    assert {ref.unresolved for ref in lineage.columns} == {"untraceable"}


def test_duckdb_file_read_without_alias_and_without_schema() -> None:
    assert check("SELECT * FROM 'data/nba/nba_elo.csv'", "duckdb", Schema(tables=())).codes() == []
    assert analyze("SELECT * FROM 'data/nba/nba_elo.csv'", "duckdb").tables == []


def test_duckdb_file_read_joined_with_a_table_keeps_the_table_checked(sales_schema: Schema) -> None:
    sql = (
        "SELECT o.id, f.x FROM sales.orders o JOIN 'data/extra.csv' f ON f.id = o.id "
        "WHERE f.x = 'a' AND o.status = 'opn' AND o.nope = 1"
    )
    result = validate(sql, "duckdb", sales_schema)
    assert IssueCode.UNKNOWN_TABLE not in result.codes()
    assert {issue.code for issue in result.errors} == {IssueCode.UNKNOWN_VALUE, IssueCode.UNKNOWN_COLUMN}
    assert {issue.identifier for issue in result.errors} == {"sales.orders.status", "sales.orders.nope"}


def test_a_schema_table_named_like_a_file_is_still_a_table() -> None:
    schema = Schema.from_dict({"tables": {"games.csv": {"columns": {"team": {"type": "text", "values": ["a"]}}}}})
    result = validate("""SELECT team FROM "games.csv" WHERE team = 'b'""", "duckdb", schema)
    assert result.codes() == [IssueCode.UNKNOWN_VALUE]
    assert [t.qualified_name for t in analyze('SELECT team FROM "games.csv"', "duckdb", schema).tables] == [
        "games.csv"
    ]


@pytest.mark.parametrize(
    ("sql", "dialect"),
    [
        pytest.param("SELECT x FROM 'missing_table'", "duckdb", id="duckdb-no-extension"),
        pytest.param("SELECT x FROM 'data/games'", "duckdb", id="duckdb-path-without-extension"),
        pytest.param("SELECT x FROM 'games.xml'", "duckdb", id="duckdb-unreadable-extension"),
        pytest.param('SELECT x FROM "missing_table"', "duckdb", id="duckdb-quoted"),
        pytest.param('SELECT x FROM sales."games.csv"', "duckdb", id="duckdb-qualified"),
        pytest.param('SELECT x FROM "games.csv"', "postgres", id="postgres"),
        pytest.param('SELECT x FROM "games.csv"', "snowflake", id="snowflake"),
        pytest.param("SELECT x FROM `games.csv`", "mysql", id="mysql"),
    ],
)
def test_unknown_tables_are_still_reported(sql: str, dialect: str, sales_schema: Schema) -> None:
    assert validate(sql, dialect, sales_schema).codes() == [IssueCode.UNKNOWN_TABLE]


@pytest.mark.parametrize(
    ("sql", "dialect"),
    [
        ("SELECT a FROM read_csv('x.csv') r WHERE a = 'x'", "duckdb"),
        ("SELECT a FROM read_parquet(['x.parquet'])", "duckdb"),
        ("SELECT u FROM unnest(['a']) AS t(u)", "duckdb"),
        ("SELECT x FROM range(10) t(x)", "duckdb"),
        ("SELECT x FROM generate_series(1, 3) AS g(x)", "postgres"),
        ("SELECT u FROM UNNEST(['a', 'b']) AS u WHERE u = 'a'", "bigquery"),
        ("SELECT u.x FROM sales.orders CROSS JOIN UNNEST(ARRAY['a']) AS u(x)", "athena"),
        ("SELECT f.value FROM TABLE(FLATTEN(input => PARSE_JSON('[1]'))) f", "snowflake"),
    ],
)
def test_table_functions_stay_unverifiable(sql: str, dialect: str, sales_schema: Schema) -> None:
    result = check(sql, dialect, sales_schema)
    assert result.ok, result.feedback()
    assert set(result.codes()) == {IssueCode.UNRESOLVED_COLUMN}


# Unknown-table suggestions

DBT = Schema.from_dict(
    {
        "databases": {
            "apple_store": {
                "schemas": {
                    "main": {
                        "tables": {
                            "apple_store_country_codes": {"columns": {"code": "text"}},
                            "app": {"columns": {"id": "integer"}},
                        }
                    },
                    "main_apple_store_source": {
                        "tables": {
                            "stg_apple_store_country": {"columns": {"id": "integer"}},
                            "stg_apple_store_app": {"columns": {"id": "integer"}},
                            "stg_apple_store_country_tmp": {"columns": {"id": "integer"}},
                            "apple_store_country_code_map": {"columns": {"id": "integer"}},
                        }
                    },
                }
            }
        }
    }
)


def suggestions_for(sql: str, schema: Schema, dialect: str = "duckdb") -> tuple[str, ...]:
    [issue] = [issue for issue in validate(sql, dialect, schema).issues if issue.code is IssueCode.UNKNOWN_TABLE]
    return issue.suggestions


@pytest.mark.parametrize(
    "table",
    [
        "main_apple_store_source.apple_store_country_codes",
        "apple_store.main_apple_store_source.apple_store_country_codes",
        '"apple_store"."main_apple_store_source"."apple_store_country_codes"',
    ],
)
def test_same_table_name_in_another_schema_is_suggested_first(table: str) -> None:
    suggestions = suggestions_for(f"SELECT code FROM {table}", DBT)
    assert suggestions[0] == "apple_store.main.apple_store_country_codes"
    # Then close names in the schema the query named.
    assert suggestions[1] == "apple_store.main_apple_store_source.apple_store_country_code_map"


@pytest.mark.parametrize("dialect", DIALECTS)
def test_same_name_in_several_schemas_comes_before_close_names(dialect: str) -> None:
    schema = Schema.from_dict(
        {
            "schemas": {
                "staging": {"tables": {"orders": {"columns": {"id": "integer"}}}},
                "archive": {"tables": {"orders": {"columns": {"id": "integer"}}}},
                "sales": {"tables": {"orders_daily": {"columns": {"id": "integer"}}}},
            }
        }
    )
    assert suggestions_for("SELECT id FROM sales.orders", schema, dialect) == (
        "staging.orders",
        "archive.orders",
        "sales.orders_daily",
    )


@pytest.mark.parametrize("dialect", DIALECTS)
def test_close_names_in_the_named_schema_come_before_other_schemas(dialect: str) -> None:
    schema = Schema.from_dict(
        {
            "schemas": {
                "mart": {"tables": {"customer_orders": {"columns": {"id": "integer"}}}},
                "mart_v2": {"tables": {"customer_order": {"columns": {"id": "integer"}}}},
            }
        }
    )
    assert suggestions_for("SELECT id FROM mart.customer_ordrs", schema, dialect) == (
        "mart.customer_orders",
        "mart_v2.customer_order",
    )


def test_suggestions_without_a_same_name_table_are_unchanged(sales_schema: Schema) -> None:
    assert suggestions_for("SELECT id FROM sales.customer", sales_schema, "postgres") == (
        "sales.customers",
        "sales.orders",
    )
    assert suggestions_for("SELECT id FROM crm.customer", sales_schema, "postgres") == ("sales.customers",)
    assert suggestions_for("SELECT id FROM nothing_like_it", sales_schema, "postgres") == ()
