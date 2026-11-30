"""Auto-quoting: names the database only finds spelled exactly are quoted in ``corrected_sql``."""

from __future__ import annotations

import pytest

from sql_guardrails import Guardrails, IssueCode, Schema, check, validate_sql
from sql_guardrails.issues import Issue
from sql_guardrails.lineage import QueryLineage, analyze
from sql_guardrails.quoting import exact_spelling, quote_identifiers
from sql_guardrails.security import ReadOnlyPolicy, check_security
from tests.conftest import DIALECTS

SCHEMA = Schema.from_dict(
    {
        "default_schema": "app",
        "schemas": {
            "app": {
                "tables": {
                    "Orders": {
                        "columns": {
                            "OrderID": "integer",
                            "CustomerID": "integer",
                            "region": "text",
                            "Status": {"type": "text", "values": ["Open", "Closed"]},
                        }
                    },
                    "customers": {
                        "columns": {
                            "CustomerID": "integer",
                            "name": "text",
                            "legacyCode": {"type": "text", "case_sensitive": False},
                        }
                    },
                }
            }
        },
    }
)


def signature(lineage: QueryLineage) -> list[object]:
    """Everything about the lineage that quoting must not change."""
    return [
        [tuple(t.qualified_name for t in ref.matches) for ref in lineage.tables],
        [
            (
                ref.usage,
                ref.unresolved,
                tuple(s.qualified_name for s in ref.sources),
                (
                    None
                    if ref.predicate is None
                    else (ref.predicate.operator, ref.predicate.values, ref.predicate.negated)
                ),
            )
            for ref in lineage.columns
        ],
        lineage.stars,
    ]


def corrected(sql: str, dialect: str, schema: Schema = SCHEMA) -> str:
    """Check ``sql``, assert the round trip holds, and return the corrected SQL."""
    result = check(sql, dialect, schema)
    assert result.corrected_sql is not None, result.correction_skipped
    assert result.correction_skipped is None
    assert not any(issue.code is IssueCode.IDENTIFIER_CASE for issue in result.issues)
    # The corrected query passes the read-only check, parses back and has the same lineage.
    assert check_security(result.corrected_sql, dialect).ok
    assert signature(analyze(result.corrected_sql, dialect, schema)) == signature(analyze(sql, dialect, schema))
    # Quoting is idempotent: the corrected query needs no further change.
    again = check(result.corrected_sql, dialect, schema)
    assert again.corrected_sql == result.corrected_sql and again.fixes == []
    return result.corrected_sql


# Round trips. Postgres and Snowflake fold unquoted names, so mixed-case names are quoted in both.

FOLDING_CASES = [
    # needs no change: byte-identical, including comments, spacing and keyword case
    (
        "select c.name,  -- who\n       c.legacyCode\nfrom app.customers as c where c.name = 'x'",
        "select c.name,  -- who\n       c.legacyCode\nfrom app.customers as c where c.name = 'x'",
    ),
    ("SELECT CustomerID FROM app.Orders", 'SELECT "CustomerID" FROM app."Orders"'),
    ("select customerid from orders", 'select "CustomerID" from "Orders"'),
    # joins with table aliases, a comment, and literals that look like names
    (
        "SELECT o.OrderID, c.name /* CustomerID */ FROM Orders o JOIN customers c ON o.CustomerID = c.CustomerID "
        "WHERE o.Status = 'Open' AND c.name <> 'OrderID'",
        'SELECT o."OrderID", c.name /* CustomerID */ FROM "Orders" o JOIN customers c ON o."CustomerID" = '
        "c.\"CustomerID\" WHERE o.\"Status\" = 'Open' AND c.name <> 'OrderID'",
    ),
    # CTE: its name and the column alias it defines are not quoted; a passed-through column is
    (
        "WITH recent AS (SELECT CustomerID, OrderID AS id FROM Orders WHERE Status = 'Open') "
        "SELECT CustomerID, id FROM recent",
        'WITH recent AS (SELECT "CustomerID", "OrderID" AS id FROM "Orders" WHERE "Status" = \'Open\') '
        'SELECT "CustomerID", id FROM recent',
    ),
    # a column renamed to its own name keeps the unquoted alias, so the outer reference stays unquoted
    (
        "WITH s AS (SELECT CustomerID AS customerid FROM Orders) SELECT CustomerID FROM s",
        'WITH s AS (SELECT "CustomerID" AS customerid FROM "Orders") SELECT CustomerID FROM s',
    ),
    # a CTE column list defines the names
    (
        "WITH s(cid) AS (SELECT CustomerID FROM Orders) SELECT cid FROM s",
        'WITH s(cid) AS (SELECT "CustomerID" FROM "Orders") SELECT cid FROM s',
    ),
    # a star passes the stored names through
    (
        "WITH s AS (SELECT * FROM Orders) SELECT s.CustomerID FROM s",
        'WITH s AS (SELECT * FROM "Orders") SELECT s."CustomerID" FROM s',
    ),
    # derived table and UNION: names come from the first branch
    (
        "SELECT x.CustomerID FROM (SELECT CustomerID FROM Orders UNION ALL SELECT CustomerID FROM customers) x",
        'SELECT x."CustomerID" FROM (SELECT "CustomerID" FROM "Orders" UNION ALL SELECT "CustomerID" FROM '
        "customers) x",
    ),
    # a table name used as a qualifier, including for a star
    ("SELECT Orders.OrderID, Orders.* FROM Orders", 'SELECT "Orders"."OrderID", "Orders".* FROM "Orders"'),
    # already quoted correctly: unchanged; quoted with the wrong case: corrected
    ('SELECT "CustomerID" FROM "Orders"', 'SELECT "CustomerID" FROM "Orders"'),
    ('SELECT "customerid" FROM "Orders"', 'SELECT "CustomerID" FROM "Orders"'),
    # GROUP BY and ORDER BY; an output alias is left alone
    (
        "SELECT CustomerID, COUNT(*) AS n FROM Orders GROUP BY CustomerID ORDER BY n",
        'SELECT "CustomerID", COUNT(*) AS n FROM "Orders" GROUP BY "CustomerID" ORDER BY n',
    ),
    (
        "SELECT CustomerID AS c FROM Orders GROUP BY c ORDER BY c",
        'SELECT "CustomerID" AS c FROM "Orders" GROUP BY c ORDER BY c',
    ),
    # correlated subqueries
    (
        "SELECT name FROM customers c WHERE EXISTS (SELECT 1 FROM Orders o WHERE o.CustomerID = c.CustomerID)",
        'SELECT name FROM customers c WHERE EXISTS (SELECT 1 FROM "Orders" o WHERE o."CustomerID" = c."CustomerID")',
    ),
    (
        "SELECT name FROM customers WHERE CustomerID IN (SELECT CustomerID FROM Orders WHERE Orders.region = 'x')",
        'SELECT name FROM customers WHERE "CustomerID" IN (SELECT "CustomerID" FROM "Orders" WHERE "Orders".region = '
        "'x')",
    ),
]


@pytest.mark.parametrize("dialect", ["postgres", "snowflake"])
@pytest.mark.parametrize(("sql", "expected"), FOLDING_CASES)
def test_round_trip_in_folding_dialects(dialect: str, sql: str, expected: str) -> None:
    assert corrected(sql, dialect) == expected


@pytest.mark.parametrize("dialect", ["athena", "duckdb", "redshift", "tsql", "mysql", "bigquery"])
@pytest.mark.parametrize(("sql", "_"), FOLDING_CASES[:10])
def test_nothing_is_inferred_where_names_are_not_folded(dialect: str, sql: str, _: str) -> None:
    # Case-insensitive dialects never need quotes for case; MySQL and BigQuery tables only when marked.
    sql = sql.replace('"', "`") if dialect in ("mysql", "bigquery") else sql
    assert corrected(sql, dialect) == sql


MORE_FOLDING_CASES = [
    # offsets are character offsets, also after non-ASCII text; line endings are kept
    ("SELECT 'héllo 😀' AS x, CustomerID FROM Orders", 'SELECT \'héllo 😀\' AS x, "CustomerID" FROM "Orders"'),
    ("SELECT\r\n  CustomerID\r\nFROM Orders\r\n", 'SELECT\r\n  "CustomerID"\r\nFROM "Orders"\r\n'),
    (
        "SELECT CustomerID, ROW_NUMBER() OVER (PARTITION BY CustomerID ORDER BY OrderID DESC) AS rn FROM Orders",
        'SELECT "CustomerID", ROW_NUMBER() OVER (PARTITION BY "CustomerID" ORDER BY "OrderID" DESC) AS rn '
        'FROM "Orders"',
    ),
    (
        "WITH a AS (SELECT CustomerID FROM Orders), b AS (SELECT * FROM a), c AS (SELECT b.CustomerID FROM b) "
        "SELECT CustomerID FROM c",
        'WITH a AS (SELECT "CustomerID" FROM "Orders"), b AS (SELECT * FROM a), c AS (SELECT b."CustomerID" FROM b) '
        'SELECT "CustomerID" FROM c',
    ),
    (
        "SELECT CustomerID FROM Orders WHERE OrderID = (SELECT MAX(OrderID) FROM Orders)",
        'SELECT "CustomerID" FROM "Orders" WHERE "OrderID" = (SELECT MAX("OrderID") FROM "Orders")',
    ),
    ('SELECT "CUSTOMERID" FROM Orders', 'SELECT "CustomerID" FROM "Orders"'),
]


@pytest.mark.parametrize("dialect", ["postgres", "snowflake"])
@pytest.mark.parametrize(("sql", "expected"), MORE_FOLDING_CASES)
def test_more_round_trips(dialect: str, sql: str, expected: str) -> None:
    assert corrected(sql, dialect) == expected


def test_lateral_and_casts_in_postgres() -> None:
    sql = (
        "SELECT o.CustomerID::text FROM Orders AS o, LATERAL (SELECT o2.OrderID FROM Orders o2 "
        "WHERE o2.CustomerID = o.CustomerID LIMIT 1) l"
    )
    assert corrected(sql, "postgres") == (
        'SELECT o."CustomerID"::text FROM "Orders" AS o, LATERAL (SELECT o2."OrderID" FROM "Orders" o2 '
        'WHERE o2."CustomerID" = o."CustomerID" LIMIT 1) l'
    )


def test_snowflake_lateral_column_alias() -> None:
    sql = (
        "SELECT CustomerID AS c, c + 1 AS d FROM Orders "
        "QUALIFY ROW_NUMBER() OVER (PARTITION BY c ORDER BY OrderID) = 1"
    )
    assert corrected(sql, "snowflake") == (
        'SELECT "CustomerID" AS c, c + 1 AS d FROM "Orders" '
        'QUALIFY ROW_NUMBER() OVER (PARTITION BY c ORDER BY "OrderID") = 1'
    )


def test_no_change_is_byte_identical_and_reports_nothing() -> None:
    sql = "SELECT\tc.name\n  FROM app.customers   c -- trailing comment\n"
    result = check(sql, "postgres", SCHEMA)
    assert result.corrected_sql == sql and result.fixes == [] and result.ok


def test_fixes_describe_each_change() -> None:
    sql = "SELECT o.CustomerID FROM Orders o WHERE o.CustomerID > 1"
    result = check(sql, "postgres", SCHEMA)
    assert result.ok and result.issues == []
    assert [(f.identifier, f.written, f.replacement, f.location) for f in result.fixes] == [
        ("app.Orders.CustomerID", "CustomerID", '"CustomerID"', "SELECT"),
        ("app.Orders", "Orders", '"Orders"', "FROM"),
        ("app.Orders.CustomerID", "CustomerID", '"CustomerID"', "WHERE"),
    ]
    assert all(sql[f.start : f.end] == f.written for f in result.fixes)
    assert result.sql == sql  # the original stays available


# The rule for when a name must be spelled exactly


@pytest.mark.parametrize(
    ("name", "flag", "dialect", "is_table", "exact"),
    [
        ("CustomerID", None, "postgres", False, True),  # upper case cannot survive Postgres folding unquoted
        ("REGION", None, "postgres", False, True),
        ("region", None, "postgres", False, False),
        ("CustomerID", False, "postgres", False, False),  # the caller's statement wins
        ("region", True, "postgres", False, True),
        ("CustomerID", None, "snowflake", False, True),  # mixed case cannot survive Snowflake folding
        ("region", None, "snowflake", False, False),  # lower case is a common way to write folded names
        ("REGION", None, "snowflake", False, False),
        ("region", True, "snowflake", False, True),
        ("CustomerID", None, "redshift", False, False),  # folds quoted names too
        ("CustomerID", True, "redshift", False, False),
        ("CustomerID", True, "tsql", False, False),
        ("CustomerID", None, "tsql", False, False),
        ("CustomerID", None, "duckdb", False, False),
        ("CustomerID", None, "athena", False, False),
        ("Orders", None, "mysql", True, False),  # tables match as written; only marked ones are checked
        ("Orders", True, "mysql", True, True),
        ("CustomerID", True, "mysql", False, False),  # MySQL column names are never case-sensitive
        ("Orders", None, "bigquery", True, False),
        ("Orders", True, "bigquery", True, True),
    ],
)
def test_exact_spelling_rule(name: str, flag: bool | None, dialect: str, is_table: bool, exact: bool) -> None:
    assert exact_spelling(name, flag, dialect, is_table) is exact


def test_case_sensitive_false_opts_a_name_out() -> None:
    sql = "SELECT legacycode FROM customers"
    assert corrected(sql, "postgres") == sql


def test_snowflake_lowercase_names_are_quoted_only_when_marked() -> None:
    schema = Schema.from_dict({"tables": {"t": {"columns": {"code": "text", "Label": {"case_sensitive": True}}}}})
    assert corrected("SELECT code FROM t", "snowflake", schema) == "SELECT code FROM t"
    marked = Schema.from_dict({"tables": {"t": {"columns": {"code": {"case_sensitive": True}}}}})
    assert corrected("SELECT code FROM t", "snowflake", marked) == 'SELECT "code" FROM t'


@pytest.mark.parametrize(
    ("dialect", "expected"),
    [("mysql", "SELECT id FROM app.`Accounts`"), ("bigquery", "SELECT id FROM app.`Accounts`")],
)
def test_marked_tables_are_quoted_where_table_names_are_case_sensitive(dialect: str, expected: str) -> None:
    schema = Schema.from_dict(
        {"schemas": {"app": {"tables": {"Accounts": {"case_sensitive": True, "columns": {"id": "integer"}}}}}}
    )
    assert corrected("SELECT id FROM app.accounts", dialect, schema) == expected


@pytest.mark.parametrize("dialect", DIALECTS)
def test_every_dialect_round_trips(dialect: str) -> None:
    schema = Schema.from_dict(
        {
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
    )
    sql = "WITH a AS (SELECT x.id, x.plan FROM app.accounts x) SELECT a.id FROM a WHERE a.plan = 'pro'"
    result = corrected(sql, dialect, schema)
    if dialect in ("postgres", "snowflake"):
        assert result == (
            'WITH a AS (SELECT x."Id", x.plan FROM app."Accounts" x) SELECT a."Id" FROM a WHERE a.plan = \'pro\''
        )
    elif dialect in ("mysql", "bigquery"):
        assert result == sql.replace("app.accounts", "app.`Accounts`")
    else:
        assert result == sql


# When the rewrite is refused


@pytest.mark.parametrize(
    ("sql", "code"),
    [
        ("SELECT CustomerID FROM nope", "unknown_table"),
        ("SELECT CustomerID, nope FROM Orders", "unknown_column"),
        ("SELECT CustomerID FROM Orders o JOIN customers c ON o.OrderID = c.CustomerID", "ambiguous_column"),
    ],
)
def test_errors_that_make_the_rewrite_unsafe(sql: str, code: str) -> None:
    result = check(sql, "postgres", SCHEMA)
    assert result.corrected_sql is None and result.fixes == []
    assert result.correction_skipped is not None and code in result.correction_skipped


def test_refused_rewrite_reports_marked_names_as_before() -> None:
    schema = Schema.from_dict({"tables": {"t": {"columns": {"Id": {"case_sensitive": True}}}}})
    result = check("SELECT id, nope FROM t", "postgres", schema)
    assert result.corrected_sql is None
    assert result.codes() == [IssueCode.IDENTIFIER_CASE, IssueCode.UNKNOWN_COLUMN]
    assert result.codes() == check("SELECT id, nope FROM t", "postgres", schema, auto_quote=False).codes()


def test_using_column_that_needs_quotes_is_not_rewritten() -> None:
    result = check("SELECT region FROM customers JOIN Orders USING (CustomerID)", "postgres", SCHEMA)
    assert result.corrected_sql is None
    assert result.correction_skipped is not None and "USING" in result.correction_skipped
    # A USING column that needs no quotes does not stop the rewrite.
    schema = Schema.from_dict(
        {"tables": {"Orders": {"columns": {"id": "int"}}, "returns": {"columns": {"id": "int"}}}}
    )
    assert corrected("SELECT id FROM Orders JOIN returns USING (id)", "postgres", schema) == (
        'SELECT id FROM "Orders" JOIN returns USING (id)'
    )


def test_unanalysable_query_is_not_rewritten() -> None:
    result = validate_sql("SELECT (1", "postgres", SCHEMA)
    assert result.corrected_sql is None and result.correction_skipped is not None


def test_non_error_issues_do_not_stop_the_rewrite() -> None:
    result = check("SELECT CustomerID FROM Orders WHERE Status = 'open'", "postgres", SCHEMA)
    assert result.codes() == [IssueCode.UNKNOWN_VALUE]
    assert result.corrected_sql == 'SELECT "CustomerID" FROM "Orders" WHERE "Status" = \'open\''


# The convenience API


def test_off_leaves_corrected_sql_unset() -> None:
    sql = "SELECT CustomerID FROM Orders"
    result = check(sql, "postgres", SCHEMA, auto_quote=False)
    assert result.ok and result.corrected_sql is None and result.fixes == [] and result.correction_skipped is None


def test_without_schema_the_query_is_returned_as_is() -> None:
    result = check("SELECT CustomerID FROM Orders", "postgres")
    assert result.corrected_sql == "SELECT CustomerID FROM Orders"


def test_security_runs_on_the_query_as_written() -> None:
    result = check("DELETE FROM Orders", "postgres", SCHEMA)
    assert result.codes() == [IssueCode.NOT_A_QUERY]
    assert result.corrected_sql is None and result.correction_skipped is not None


def test_corrected_sql_must_pass_the_policies_too() -> None:
    class NoDoubleQuotes:
        def check(self, sql: str, dialect: str) -> list[Issue]:
            if '"' in sql:
                return [Issue(code=IssueCode.FORBIDDEN_OPERATION, message="No quoted identifiers.")]
            return []

    schema = Schema.from_dict({"tables": {"t": {"columns": {"Id": {"case_sensitive": True}}}}})
    guard = Guardrails("postgres", schema, policies=[ReadOnlyPolicy(), NoDoubleQuotes()])
    result = guard.check("SELECT id FROM t")
    assert result.corrected_sql is None
    assert result.correction_skipped is not None and "security" in result.correction_skipped
    assert result.codes() == [IssueCode.IDENTIFIER_CASE]  # reported as without auto-quoting


def test_quote_identifiers_on_a_lineage() -> None:
    lineage = analyze("SELECT CustomerID FROM Orders", "postgres", SCHEMA)
    quoted = quote_identifiers(lineage, SCHEMA)
    assert quoted.sql == 'SELECT "CustomerID" FROM "Orders"' and len(quoted.fixes) == 2 and quoted.skipped is None


def test_using_column_is_never_left_unquoted_when_only_one_side_has_it() -> None:
    # qualify keeps the USING name when the other table lacks the column; it is still not rewritten.
    schema = Schema.from_dict(
        {"tables": {"Customers": {"columns": {"CustomerID": "int"}}, "orders": {"columns": {"id": "int"}}}}
    )
    result = check("SELECT CustomerID FROM Customers JOIN orders USING (CustomerID)", "postgres", schema)
    assert result.corrected_sql is None
    assert result.correction_skipped is not None and "USING" in result.correction_skipped


def test_using_column_already_quoted_correctly_does_not_stop_the_rewrite() -> None:
    result = check('SELECT region FROM customers JOIN Orders USING ("CustomerID")', "postgres", SCHEMA)
    assert result.ok
    assert result.corrected_sql == 'SELECT region FROM customers JOIN "Orders" USING ("CustomerID")'
    assert [fix.identifier for fix in result.fixes] == ["app.Orders"]


def test_quote_identifiers_skips_unknown_tables_when_checking_untracked_names() -> None:
    # quote_identifiers does not itself refuse unknown tables (validate does); the known table still decides.
    lineage = analyze("SELECT region FROM unknown_t JOIN Orders USING (CustomerID)", "postgres", SCHEMA)
    result = quote_identifiers(lineage, SCHEMA)
    assert result.sql is None
    assert result.skipped is not None and "quote `CustomerID`" in result.skipped


def test_column_read_through_an_unknown_tables_star_is_not_a_spelling_target() -> None:
    lineage = analyze("SELECT s.Status FROM (SELECT * FROM unknown_t) s", "postgres", SCHEMA)
    [ref] = lineage.columns
    assert ref.resolved and [source.table for source in ref.sources] == ["unknown_t"]
    assert lineage.spelling_targets == []
