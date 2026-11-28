"""The read-only check, the function denylist and the policy interface."""

from __future__ import annotations

import pytest

from sql_guardrails import IssueCode, ReadOnlySQLError, UnsupportedDialectError
from sql_guardrails.issues import Issue
from sql_guardrails.security import (
    DEFAULT_DENIED_FUNCTIONS,
    ReadOnlyPolicy,
    check_security,
    ensure_read_only,
    parse_single_statement,
)
from tests.conftest import DIALECTS

ALLOWED = {
    "select": "SELECT id, name FROM sales.customers WHERE id > 10 ORDER BY name",
    "select_trailing_semicolon": "SELECT id FROM sales.customers;",
    "select_trailing_semicolon_and_comment": "SELECT id FROM sales.customers; -- done",
    "cte": "WITH recent AS (SELECT id FROM sales.orders WHERE amount > 5) SELECT id FROM recent",
    "union": "SELECT id FROM sales.a UNION SELECT id FROM sales.b",
    "union_all_with_cte": "WITH x AS (SELECT 1 AS n) SELECT n FROM x UNION ALL SELECT 2",
    "intersect": "SELECT id FROM sales.a INTERSECT SELECT id FROM sales.b",
    "except": "SELECT id FROM sales.a EXCEPT SELECT id FROM sales.b",
    "parenthesised": "(SELECT id FROM sales.a)",
    "parenthesised_union": "(SELECT id FROM sales.a) UNION (SELECT id FROM sales.b)",
    "subqueries": (
        "SELECT c.id, (SELECT COUNT(*) FROM sales.orders o WHERE o.customer_id = c.id) AS order_ct "
        "FROM (SELECT id FROM sales.customers) c WHERE c.id IN (SELECT customer_id FROM sales.returns)"
    ),
    "keywords_in_literals": (
        "SELECT 'delete from t; drop table x' AS note, deleted_at AS drop_date, update_ct "
        "FROM sales.events WHERE status = 'DROP' OR action LIKE '%insert%'"
    ),
    "keywords_in_comments": "SELECT id /* ; DROP TABLE t */ FROM sales.a -- ; DELETE FROM t",
    "optimizer_hint_comment": "SELECT /*+ hint */ id FROM sales.a",
    "count_star": "select count(*) from sales.customers",
    "limit_offset": "select * from sales.customers limit 50 offset 100",
    "fuzzy_filter": (
        "SELECT DISTINCT LOWER(sales.customers.name) FROM sales.customers "
        "WHERE LOWER(sales.customers.name) LIKE '%acme%' LIMIT 100000"
    ),
}

REJECTED = {
    "multiple_statements": "SELECT 1; DROP TABLE sales.customers",
    "two_selects": "SELECT 1; SELECT 2",
    "empty": "",
    "only_semicolon": ";",
    "only_comment": "-- nothing here",
    "insert": "INSERT INTO sales.customers (id) VALUES (1)",
    "insert_select": "INSERT INTO sales.customers SELECT * FROM sales.staging",
    "update": "UPDATE sales.customers SET name = 'x'",
    "delete": "DELETE FROM sales.customers",
    "merge": "MERGE INTO sales.t USING sales.s ON t.id = s.id WHEN MATCHED THEN DELETE",
    "data_modifying_cte_delete": "WITH d AS (DELETE FROM sales.t RETURNING *) SELECT * FROM d",
    "data_modifying_cte_insert": "WITH d AS (INSERT INTO sales.t VALUES (1) RETURNING *) SELECT * FROM d",
    "data_modifying_cte_update": "WITH d AS (UPDATE sales.t SET a = 1 RETURNING *) SELECT * FROM d",
    "select_into": "SELECT * INTO new_table FROM sales.customers",
    "select_into_variable": "SELECT id INTO @v FROM sales.customers",
    "select_for_update": "SELECT id FROM sales.customers FOR UPDATE",
    "create": "CREATE TABLE sales.t (id INT)",
    "create_as_select": "CREATE TABLE sales.t AS SELECT 1 AS id",
    "alter": "ALTER TABLE sales.t ADD COLUMN c INT",
    "drop": "DROP TABLE sales.customers",
    "truncate": "TRUNCATE TABLE sales.customers",
    "grant": "GRANT SELECT ON sales.customers TO someone",
    "revoke": "REVOKE SELECT ON sales.customers FROM someone",
    "copy": "COPY sales.customers FROM '/tmp/x.csv'",
    "unload": "UNLOAD ('select 1') TO 's3://bucket/x'",
    "call": "CALL sales.do_thing()",
    "exec": "EXEC sales.do_thing",
    "execute": "EXECUTE sales.do_thing",
    "set": "SET search_path = sales",
    "begin": "BEGIN",
    "start_transaction": "START TRANSACTION",
    "commit": "COMMIT",
    "rollback": "ROLLBACK",
    "use": "USE sales",
    "show": "SHOW TABLES",
    "describe": "DESCRIBE sales.customers",
    "explain": "EXPLAIN SELECT 1",
    "explain_analyze_delete": "EXPLAIN ANALYZE DELETE FROM sales.customers",
    "vacuum": "VACUUM",
    "values": "VALUES (1)",
    "mysql_executable_comment": "SELECT 1 /*! INTO OUTFILE '/tmp/x' */",
    "function_that_runs_sql": "SELECT * FROM OPENQUERY(srv, 'DELETE FROM t')",
    "function_with_side_effects": "SELECT setval('sales.seq', 1)",
    "function_that_reads_server_files": "SELECT pg_read_file('/etc/passwd')",
    "mysql_load_file": "SELECT LOAD_FILE('/etc/passwd')",
    "unparseable": "SELEC id FRM sales.customers",
}


# BigQuery requires UNION/INTERSECT/EXCEPT to say ALL or DISTINCT; the bare form does not parse there.
_BARE_SET_OPERATIONS = {"union", "intersect", "except", "parenthesised_union"}


@pytest.mark.parametrize("dialect", DIALECTS)
@pytest.mark.parametrize("name", ALLOWED.keys())
def test_read_only_queries_pass(dialect: str, name: str) -> None:
    sql = ALLOWED[name]
    if dialect == "bigquery" and name in _BARE_SET_OPERATIONS:
        for keyword in ("UNION", "INTERSECT", "EXCEPT"):
            sql = sql.replace(f"{keyword} ", f"{keyword} DISTINCT ")
    ensure_read_only(sql, dialect)
    assert check_security(sql, dialect).ok


def test_bigquery_bare_union_fails_closed() -> None:
    result = check_security(ALLOWED["union"], "bigquery")
    assert result.codes() == [IssueCode.PARSE_ERROR]


@pytest.mark.parametrize("dialect", DIALECTS)
@pytest.mark.parametrize("sql", REJECTED.values(), ids=REJECTED.keys())
def test_non_read_only_queries_are_rejected(dialect: str, sql: str) -> None:
    with pytest.raises(ReadOnlySQLError):
        ensure_read_only(sql, dialect)
    result = check_security(sql, dialect)
    assert not result.ok
    assert len(result.issues) == 1


def test_tsql_query_shapes_pass() -> None:
    for sql in [
        "\nselect * from sales.customers\norder by (select null)\noffset 100 rows fetch next 50 rows only;\n",
        "SELECT DISTINCT TOP 100000 lower(sales.customers.name) from sales.customers "
        "where lower(sales.customers.name) like '%acme%'",
    ]:
        ensure_read_only(sql, "tsql")


def test_rejection_message_explains_how_to_fix() -> None:
    with pytest.raises(ReadOnlySQLError) as exc_info:
        ensure_read_only("DROP TABLE t", "postgres")
    message = str(exc_info.value)
    assert "read-only" in message
    assert "DROP" in message
    assert "Rewrite it as one SELECT statement" in message
    assert exc_info.value.code == IssueCode.NOT_A_QUERY.value


@pytest.mark.parametrize(
    ("sql", "code"),
    [
        ("", IssueCode.EMPTY_QUERY),
        ("SELECT 1; SELECT 2", IssueCode.MULTIPLE_STATEMENTS),
        ("DELETE FROM t", IssueCode.NOT_A_QUERY),
        ("WITH d AS (DELETE FROM t RETURNING *) SELECT * FROM d", IssueCode.FORBIDDEN_OPERATION),
        ("SELECT 1 /*! INTO OUTFILE '/tmp/x' */", IssueCode.EXECUTABLE_COMMENT),
        ("SELECT dblink('db', 'DELETE FROM t')", IssueCode.DENIED_FUNCTION),
        ("SELECT 'unterminated", IssueCode.PARSE_ERROR),
    ],
)
def test_issue_codes(sql: str, code: IssueCode) -> None:
    result = check_security(sql, "postgres")
    assert result.codes() == [code]


@pytest.mark.parametrize(
    ("sql", "dialect"),
    [
        ("PRAGMA table_info(t)", "sqlite"),
        ("PRAGMA version", "duckdb"),
        ("KILL 12", "mysql"),
        ("PUT file:///tmp/x @stage", "snowflake"),
        ("GET @stage file:///tmp", "snowflake"),
        ("CALL p()", "snowflake"),
    ],
)
def test_dialect_specific_commands_are_rejected(sql: str, dialect: str) -> None:
    assert check_security(sql, dialect).codes() == [IssueCode.NOT_A_QUERY]


def test_parse_error_is_rejected_not_passed() -> None:
    with pytest.raises(ReadOnlySQLError) as exc_info:
        ensure_read_only("SELECT (1", "postgres")
    assert exc_info.value.code == IssueCode.PARSE_ERROR.value


def test_denied_function_identifier_is_reported() -> None:
    result = check_security("SELECT pg_terminate_backend(123)", "postgres")
    assert result.issues[0].identifier == "pg_terminate_backend"


def test_denylist_is_case_insensitive() -> None:
    with pytest.raises(ReadOnlySQLError):
        ensure_read_only("SELECT SETVAL('s', 1)", "postgres")


def test_extra_denied_functions() -> None:
    ensure_read_only("SELECT audit_and_delete(id) FROM t", "postgres")
    with pytest.raises(ReadOnlySQLError, match="audit_and_delete"):
        ensure_read_only("SELECT audit_and_delete(id) FROM t", "postgres", extra_denied_functions=["Audit_And_Delete"])
    # A schema-qualified call is matched by its bare name.
    with pytest.raises(ReadOnlySQLError, match="audit_and_delete"):
        ensure_read_only(
            "SELECT my_schema.audit_and_delete(id) FROM t", "postgres", extra_denied_functions=["audit_and_delete"]
        )


def test_denylist_can_be_replaced() -> None:
    assert "setval" in DEFAULT_DENIED_FUNCTIONS
    ensure_read_only("SELECT setval('s', 1)", "postgres", denied_functions=[])
    with pytest.raises(ReadOnlySQLError):
        ensure_read_only("SELECT upper('x')", "postgres", denied_functions=["upper"])


def test_read_only_policy_with_extra_functions() -> None:
    policy = ReadOnlyPolicy(extra_denied_functions=["pg_sleep"])
    assert policy.check("SELECT 1", "postgres") == []
    issues = policy.check("SELECT pg_sleep(10)", "postgres")
    assert [i.code for i in issues] == [IssueCode.DENIED_FUNCTION]


def test_custom_policy_runs_with_read_only() -> None:
    class NoCrossJoin:
        def check(self, sql: str, dialect: str) -> list[Issue]:
            if "cross join" in sql.lower():
                return [Issue(code=IssueCode.FORBIDDEN_OPERATION, message="CROSS JOIN is not allowed.")]
            return []

    result = check_security("SELECT 1 FROM a CROSS JOIN b", "postgres", policies=[ReadOnlyPolicy(), NoCrossJoin()])
    assert [i.message for i in result.issues] == ["CROSS JOIN is not allowed."]


def test_returns_parsed_statement() -> None:
    statement = ensure_read_only("SELECT id FROM t", "postgres")
    assert statement.sql() == "SELECT id FROM t"
    assert parse_single_statement("SELECT 1;", "postgres").sql() == "SELECT 1"


def test_unknown_dialect_raises() -> None:
    with pytest.raises(UnsupportedDialectError):
        ensure_read_only("SELECT 1", "not-a-dialect")
    with pytest.raises(UnsupportedDialectError):
        check_security("SELECT 1", "")
