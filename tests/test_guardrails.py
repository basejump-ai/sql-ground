"""The convenience API that runs security and then validation."""

from __future__ import annotations

from collections.abc import Iterable

import pytest

from sql_guardrails import CheckFailedError, CheckResult, Guardrails, IssueCode, Schema, Severity, check
from sql_guardrails.issues import Issue
from sql_guardrails.lineage import SourceColumn
from sql_guardrails.security import ReadOnlyPolicy
from tests.conftest import DIALECTS


@pytest.mark.parametrize("dialect", DIALECTS)
def test_good_query_passes(dialect: str, sales_schema: Schema) -> None:
    result = check("SELECT id FROM sales.orders WHERE region = 'CA'", dialect, sales_schema)
    assert result.ok
    assert result.lineage is not None
    result.raise_for_issues()


@pytest.mark.parametrize("dialect", DIALECTS)
def test_security_runs_first_and_stops(dialect: str, sales_schema: Schema) -> None:
    result = check("DELETE FROM sales.nope WHERE region = 'Cali'", dialect, sales_schema)
    assert result.codes() == [IssueCode.NOT_A_QUERY]
    assert result.lineage is None


def test_validation_issues_are_returned(sales_schema: Schema) -> None:
    result = check("SELECT amont FROM sales.orders WHERE region = 'California'", "postgres", sales_schema)
    assert result.codes() == [IssueCode.UNKNOWN_COLUMN, IssueCode.UNKNOWN_VALUE]
    with pytest.raises(CheckFailedError) as exc_info:
        result.raise_for_issues()
    assert exc_info.value.result is result
    assert str(exc_info.value) == result.feedback()


def test_without_schema_only_security_runs() -> None:
    result = check("SELECT anything FROM anywhere WHERE x = 'y'", "postgres")
    assert result.ok
    assert result.lineage is not None
    assert [r.sql for r in result.lineage.filters()] == ["x"]


def test_guardrails_object_reuses_settings(sales_schema: Schema) -> None:
    seen: list[str] = []

    def lookup(column: SourceColumn) -> Iterable[object] | None:
        seen.append(column.qualified_name)
        return ["gold", "silver"]

    guard = Guardrails("postgres", sales_schema, value_lookup=lookup, extra_denied_functions=["pg_sleep"])
    assert guard.check("SELECT id FROM sales.customers WHERE tier = 'gold'").ok
    assert guard.check("SELECT id FROM sales.customers WHERE tier = 'bronze'").codes() == [IssueCode.UNKNOWN_VALUE]
    assert guard.check("SELECT pg_sleep(5)").codes() == [IssueCode.DENIED_FUNCTION]
    assert seen == ["sales.customers.tier", "sales.customers.tier"]  # cached per check call


def test_custom_policies_replace_the_default(sales_schema: Schema) -> None:
    class OnlyOrders:
        def check(self, sql: str, dialect: str) -> list[Issue]:
            if "customers" in sql:
                return [Issue(code=IssueCode.FORBIDDEN_OPERATION, message="Only sales.orders may be queried.")]
            return []

    guard = Guardrails("postgres", sales_schema, policies=[ReadOnlyPolicy(), OnlyOrders()])
    assert guard.check("SELECT id FROM sales.customers").codes() == [IssueCode.FORBIDDEN_OPERATION]
    assert guard.check("SELECT id FROM sales.orders").ok


def test_check_values_can_be_disabled(sales_schema: Schema) -> None:
    assert check("SELECT id FROM sales.orders WHERE region = 'Cali'", "postgres", sales_schema, check_values=False).ok


def test_top_level_functions_do_not_hide_the_modules() -> None:
    import sql_guardrails
    import sql_guardrails.lineage
    import sql_guardrails.validate
    from sql_guardrails import analyze_lineage, validate_sql

    assert validate_sql is sql_guardrails.validate.validate
    assert analyze_lineage is sql_guardrails.lineage.analyze
    assert callable(sql_guardrails.validate.validate) and callable(sql_guardrails.lineage.analyze)
    from sql_guardrails import validate

    assert validate is sql_guardrails.validate  # the module


def test_without_auto_quote_nothing_is_rewritten_or_skipped(sales_schema: Schema) -> None:
    too_long = check("SELECT id FROM sales.orders", "postgres", sales_schema, max_query_length=5, auto_quote=False)
    assert too_long.codes() == [IssueCode.QUERY_TOO_LONG]
    assert too_long.corrected_sql is None and too_long.correction_skipped is None
    unsafe = check("DELETE FROM sales.orders", "postgres", sales_schema, auto_quote=False)
    assert unsafe.codes() == [IssueCode.NOT_A_QUERY]
    assert unsafe.corrected_sql is None and unsafe.correction_skipped is None
    no_schema = check("SELECT id FROM t", "postgres", auto_quote=False)
    assert no_schema.ok and no_schema.lineage is not None
    assert no_schema.corrected_sql is None and no_schema.correction_skipped is None


def test_feedback_lists_errors_then_notes() -> None:
    error = Issue(code=IssueCode.UNKNOWN_TABLE, message="Table `x` does not exist.")
    note = Issue(code=IssueCode.UNRESOLVED_COLUMN, message="Column `y` was not checked.", severity=Severity.WARNING)
    result = CheckResult(sql="SELECT y FROM x", dialect="postgres")
    result.extend([error, note, error])
    assert result.issues == [error, note]
    assert result.errors == [error] and result.warnings == [note]
    assert result.feedback() == (
        "The SQL query has 1 problem. Fix every one and write the whole query again.\n"
        "- Table `x` does not exist.\n"
        "\n"
        "Notes:\n"
        "- Column `y` was not checked."
    )
    assert result.feedback(include_warnings=False) == (
        "The SQL query has 1 problem. Fix every one and write the whole query again.\n- Table `x` does not exist."
    )
