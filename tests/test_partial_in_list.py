"""An IN list some of whose literals occur in the column still returns rows: its absent literals are a note, not
an error, unless one looks like a misspelling."""

from __future__ import annotations

import pytest

from sql_ground import IssueCode, Predicate, Schema, Severity, SourceColumn, ValueContext
from sql_ground.validate import validate
from tests.conftest import DIALECTS

SCHEMA = Schema.from_dict(
    {
        "schemas": {
            "main": {
                "tables": {
                    "payments": {
                        "columns": {
                            "id": "integer",
                            "kind": {"type": "varchar", "values": ["sale", "capture"]},
                            "status": "varchar",
                        }
                    }
                }
            }
        }
    }
)
DEFENSIVE = "SELECT id FROM main.payments WHERE kind IN ('sale', 'capture', 'refund')"


@pytest.mark.parametrize("dialect", DIALECTS)
def test_defensive_extra_value_is_a_warning(dialect: str) -> None:
    result = validate(DEFENSIVE, dialect, SCHEMA)
    [issue] = result.issues
    assert issue.code is IssueCode.UNKNOWN_VALUE
    assert issue.severity is Severity.WARNING
    assert result.ok
    assert result.feedback(include_warnings=False) == ""
    assert issue.value_detail is not None and issue.value_detail.partial_in_list
    assert issue.value_detail.missing == ("refund",)
    assert issue.value_detail.found == ("sale", "capture")
    assert issue.message == (
        "In WHERE, `main.payments.kind` is compared with 'refund', which is not one of its values, but the other "
        "values in the list ('sale', 'capture') match, so the query still returns rows for them. This is fine if it "
        "is listed on purpose. Its values are: 'sale', 'capture'."
    )
    assert "return no rows" not in issue.message


def test_several_extra_values_and_the_feedback_notes() -> None:
    result = validate("SELECT id FROM main.payments WHERE kind IN ('sale', 'refund', 'void')", "duckdb", SCHEMA)
    [issue] = result.issues
    assert issue.severity is Severity.WARNING
    assert "'refund', 'void', which are not among its values, but the other values in the list ('sale')" in (
        issue.message
    )
    assert "This is fine if they are listed on purpose." in issue.message
    assert result.feedback().startswith("The SQL query passed, with these notes:")


@pytest.mark.parametrize("dialect", DIALECTS)
def test_list_with_no_value_present_is_still_an_error(dialect: str) -> None:
    result = validate("SELECT id FROM main.payments WHERE kind IN ('refund', 'void')", dialect, SCHEMA)
    [issue] = result.issues
    assert issue.severity is Severity.ERROR and not result.ok
    assert issue.value_detail is not None and not issue.value_detail.partial_in_list
    assert "so the query will return no rows for it" in issue.message


@pytest.mark.parametrize("dialect", DIALECTS)
def test_likely_misspelling_in_a_partial_list_is_still_an_error(dialect: str, sales_schema: Schema) -> None:
    result = validate("SELECT id FROM sales.orders WHERE status IN ('open', 'shiped')", dialect, sales_schema)
    [issue] = result.issues
    assert issue.severity is Severity.ERROR and not result.ok
    assert issue.value_detail is not None and issue.value_detail.partial_in_list
    assert issue.suggestions == ("shipped",)
    assert "but the other values in the list ('open') match" in issue.message
    assert "did you mean 'shipped'?" in issue.message


@pytest.mark.parametrize("dialect", ["postgres", "duckdb", "snowflake", "bigquery"])
def test_case_variant_of_a_listed_value_is_a_warning(dialect: str, sales_schema: Schema) -> None:
    # Case-sensitive dialects: 'Open' suggests 'open', which the list already holds.
    [issue] = validate("SELECT id FROM sales.orders WHERE status IN ('open', 'Open')", dialect, sales_schema).issues
    assert issue.severity is Severity.WARNING


@pytest.mark.parametrize("dialect", DIALECTS)
def test_not_in_with_some_values_present_is_unchanged(dialect: str) -> None:
    [issue] = validate(DEFENSIVE.replace(" IN ", " NOT IN "), dialect, SCHEMA).issues
    assert issue.severity is Severity.ERROR
    assert issue.value_detail is not None and issue.value_detail.negated and not issue.value_detail.partial_in_list
    assert "so the condition excludes nothing" in issue.message


@pytest.mark.parametrize("dialect", DIALECTS)
def test_partial_list_in_a_case_condition(dialect: str) -> None:
    sql = "SELECT CASE WHEN kind IN ('sale', 'refund') THEN 1 ELSE 0 END AS f FROM main.payments"
    [issue] = validate(sql, dialect, SCHEMA).issues
    assert issue.severity is Severity.WARNING
    assert issue.value_detail is not None and issue.value_detail.context is ValueContext.CASE
    assert "but the other values in the list ('sale') match, so the comparison is still true for them" in (
        issue.message
    )


def test_partial_list_against_searched_values() -> None:
    stored = ["sale", "capture"]

    def search(column: SourceColumn, predicate: Predicate) -> list[str]:
        return [value for value in stored if value in predicate.string_values]

    result = validate(DEFENSIVE.replace("kind", "status"), "duckdb", SCHEMA, value_search=search)
    [issue] = result.issues
    assert issue.severity is Severity.WARNING and result.ok
    assert issue.message.startswith(
        "In WHERE, `main.payments.status` is compared with 'refund', which does not match any value in the "
        "database, but the other values in the list ('sale', 'capture') match"
    )
