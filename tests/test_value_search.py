"""Value callbacks: ``value_lookup(column)`` returns all values, ``value_search(column, predicate)`` some."""

from __future__ import annotations

import functools
import sqlite3
from collections.abc import Iterable
from typing import Any

import pytest

from sql_ground import (
    EMPTY_COLUMN,
    Guardrails,
    IssueCode,
    Predicate,
    Schema,
    Severity,
    SourceColumn,
    ValueContext,
    check,
    fuzzy_pattern,
)
from sql_ground.validate import ValueSignal, validate
from tests.conftest import DIALECTS

SCHEMA = Schema.from_dict(
    {"schemas": {"crm": {"tables": {"leads": {"columns": {"id": "integer", "company": "text", "country": "text"}}}}}}
)
COMPANIES = ["Acme Corp", "ACME Inc.", "Globex", "Initech"]


def search(column: SourceColumn, predicate: Predicate) -> list[str]:
    """Return the stored values that resemble any literal, the way a narrowing query would."""
    words = [fuzzy_pattern(v).strip("%").split("%") for v in predicate.string_values]
    return [value for value in COMPANIES if any(all(w in value.lower() for w in ws) for ws in words)]


def run(sql: str, **options: Any) -> list[str]:
    return [issue.message for issue in validate(sql, "postgres", SCHEMA, **options).issues]


def test_search_receives_the_predicate() -> None:
    seen: list[tuple[str, Predicate]] = []

    def record(column: SourceColumn, predicate: Predicate) -> list[str]:
        seen.append((column.qualified_name, predicate))
        return ["acme corp"]

    validate(
        "SELECT id FROM crm.leads WHERE LOWER(TRIM(company)) NOT IN ('acme corp', 'globex')",
        "postgres",
        SCHEMA,
        value_search=record,
    )
    [(name, predicate)] = seen
    assert name == "crm.leads.company"
    assert predicate.operator == "IN" and predicate.negated
    assert predicate.values == ("acme corp", "globex")
    assert predicate.functions == ("TRIM", "LOWER")
    assert predicate.casts == ()


def test_cast_is_passed_through() -> None:
    seen: list[Predicate] = []

    def record(column: SourceColumn, predicate: Predicate) -> list[str]:
        seen.append(predicate)
        return []

    validate(
        "SELECT id FROM crm.leads WHERE CAST(company AS VARCHAR) = 'Acme'", "postgres", SCHEMA, value_search=record
    )
    assert [p.casts for p in seen] == [("VARCHAR",)]


def test_found_literal_passes_and_missing_one_is_reported_without_claiming_a_complete_list() -> None:
    assert run("SELECT id FROM crm.leads WHERE company = 'Globex'", value_search=search) == []
    [message] = run("SELECT id FROM crm.leads WHERE company = 'Acme'", value_search=search)
    assert message == (
        "In WHERE, `crm.leads.company` is compared with 'Acme', which does not match any value in the database, "
        "so the query will return no rows for it. For 'Acme' did you mean 'Acme Corp' or 'ACME Inc.'? "
        "Values found in the database: 'Acme Corp', 'ACME Inc.'."
    )
    assert "Its values are" not in message


def test_functions_are_applied_to_the_returned_raw_values() -> None:
    assert run("SELECT id FROM crm.leads WHERE LOWER(company) = 'acme corp'", value_search=search) == []
    [message] = run("SELECT id FROM crm.leads WHERE LOWER(company) = 'Acme Corp'", value_search=search)
    assert message.endswith("For 'Acme Corp' did you mean 'acme corp'? Values found in the database: 'acme corp'.")


def test_empty_search_result_means_nothing_matches() -> None:
    [message] = run("SELECT id FROM crm.leads WHERE company = 'Umbrella'", value_search=search)
    assert message == (
        "In WHERE, `crm.leads.company` is compared with 'Umbrella', which does not match any value in the "
        "database, so the query will return no rows for it. No similar value was found either; check the value, "
        "or ask the user which value they mean."
    )


def test_empty_lookup_result_means_the_column_is_empty() -> None:
    [message] = run("SELECT id FROM crm.leads WHERE company = 'Umbrella'", value_lookup=lambda column: [])
    assert message.endswith("The column has no known non-null values.")
    assert "which is not one of its values" in message


def test_negated_literal_missing_from_a_search_excludes_nothing() -> None:
    # Sound because a search must return every value the literal could match.
    [message] = run("SELECT id FROM crm.leads WHERE company NOT IN ('Globex', 'Umbrella')", value_search=search)
    assert "'Umbrella', which does not match any value in the database, so the condition excludes nothing" in message
    assert run("SELECT id FROM crm.leads WHERE company <> 'Globex'", value_search=search) == []


def test_like_pattern_against_a_search_result() -> None:
    assert run("SELECT id FROM crm.leads WHERE company LIKE 'Acme%'", value_search=search) == []
    [message] = run("SELECT id FROM crm.leads WHERE company LIKE 'Umb%'", value_search=search)
    assert "the pattern 'Umb%', which matches no value in the database" in message


def test_search_results_are_cached_per_predicate_not_per_column() -> None:
    calls: list[tuple[object, ...]] = []

    def counting(column: SourceColumn, predicate: Predicate) -> list[str]:
        calls.append(predicate.values)
        return search(column, predicate)

    sql = (
        "SELECT id FROM crm.leads WHERE company = 'Globex' OR company = 'Initech' "
        "OR id IN (SELECT id FROM crm.leads WHERE company = 'Globex')"
    )
    validate(sql, "postgres", SCHEMA, value_search=counting)
    assert calls == [("Globex",), ("Initech",)]

    lookups: list[str] = []

    def lookup(column: SourceColumn) -> list[str]:
        lookups.append(column.column)
        return COMPANIES

    validate(sql, "postgres", SCHEMA, value_lookup=lookup)
    assert lookups == ["company"]  # the one-argument form is still fetched once per column


def test_search_returning_none_skips_and_raising_warns_once() -> None:
    assert run("SELECT id FROM crm.leads WHERE company = 'x'", value_search=lambda column, predicate: None) == []

    def broken(column: SourceColumn, predicate: Predicate) -> list[str]:
        raise TimeoutError

    result = validate(
        "SELECT id FROM crm.leads WHERE company = 'x' OR company = 'y'", "postgres", SCHEMA, value_search=broken
    )
    assert result.ok and [(i.code, i.severity) for i in result.issues] == [
        (IssueCode.VALUE_LOOKUP_FAILED, Severity.WARNING)
    ]


def test_schema_values_take_precedence_over_search() -> None:
    schema = Schema.from_dict({"tables": {"t": {"columns": {"c": {"values": ["a"]}}}}})

    def never(column: SourceColumn, predicate: Predicate) -> list[str]:
        raise AssertionError("not called when the schema lists values")

    [issue] = validate("SELECT c FROM t WHERE c = 'b'", "postgres", schema, value_search=never).issues
    assert "Its values are: 'a'." in issue.message  # schema values are complete


def test_only_one_callback_form_at_a_time() -> None:
    def one(column: SourceColumn) -> list[str]:
        return []

    def two(column: SourceColumn, predicate: Predicate) -> list[str]:
        return []

    with pytest.raises(ValueError, match="not both"):
        validate("SELECT 1", "postgres", SCHEMA, value_lookup=one, value_search=two)
    with pytest.raises(ValueError, match="not both"):
        Guardrails("postgres", SCHEMA, value_lookup=one, value_search=two)
    with pytest.raises(ValueError, match="not both"):
        check("SELECT 1", "postgres", SCHEMA, value_lookup=one, value_search=two)


# How each kind of callable is called: by the parameter it is passed as, never by inspecting it.


class Source:
    def __init__(self) -> None:
        self.calls: list[int] = []

    def values(self, *args: Any) -> list[str]:
        self.calls.append(len(args))
        return COMPANIES

    def __call__(self, *args: Any) -> list[str]:
        self.calls.append(len(args))
        return COMPANIES


def _arity_of(option: str, make: Any) -> list[int]:
    calls: list[int] = []
    callback = make(calls)
    validate("SELECT id FROM crm.leads WHERE company = 'Globex'", "postgres", SCHEMA, **{option: callback})
    return calls


VARIADIC = [
    ("lambda *args", lambda calls: lambda *args: calls.append(len(args)) or COMPANIES),
    ("partial", lambda calls: functools.partial(lambda calls, *args: calls.append(len(args)) or COMPANIES, calls)),
]


@pytest.mark.parametrize(("option", "arity"), [("value_lookup", 1), ("value_search", 2)])
@pytest.mark.parametrize(("_", "make"), VARIADIC)
def test_variadic_callables(option: str, arity: int, _: str, make: Any) -> None:
    assert _arity_of(option, make) == [arity]


@pytest.mark.parametrize(("option", "arity"), [("value_lookup", 1), ("value_search", 2)])
def test_bound_methods_and_callable_objects(option: str, arity: int) -> None:
    source = Source()
    callbacks: list[dict[str, Any]] = [{option: source.values}, {option: source}]
    for callback in callbacks:
        validate("SELECT id FROM crm.leads WHERE company = 'Globex'", "postgres", SCHEMA, **callback)
    assert source.calls == [arity, arity]


def test_partial_binding_the_connection() -> None:
    def query(cursor: str, column: SourceColumn, predicate: Predicate) -> Iterable[str]:
        assert cursor == "cursor"
        return search(column, predicate)

    assert (
        run("SELECT id FROM crm.leads WHERE company = 'Globex'", value_search=functools.partial(query, "cursor")) == []
    )


def test_one_argument_lambda_keeps_working() -> None:
    assert run("SELECT id FROM crm.leads WHERE company = 'Globex'", value_lookup=lambda column: COMPANIES) == []


# fuzzy_pattern


@pytest.mark.parametrize(
    ("value", "pattern"),
    [
        ("Acme", "%acme%"),
        ("Acme, Inc.", "%acme%inc%"),
        ("  New   York ", "%new%york%"),
        ("o'brien", "%o%brien%"),
        ("50%_off\\", "%50%off%"),
        ("Ünïcode", "%ünïcode%"),
        ("--", "%"),
        ("", "%"),
    ],
)
def test_fuzzy_pattern(value: str, pattern: str) -> None:
    assert fuzzy_pattern(value) == pattern


@pytest.mark.parametrize("literal", ["Acme Corp", "acme corp", "ACME CORP", "Acme%", "A_me Corp", "Acme, Corp"])
def test_fuzzy_pattern_finds_what_the_literal_matches(literal: str) -> None:
    db = sqlite3.connect(":memory:")
    db.execute("CREATE TABLE t (v TEXT)")
    db.executemany("INSERT INTO t VALUES (?)", [("Acme Corp",), ("Globex",)])
    rows = db.execute("SELECT v FROM t WHERE LOWER(v) LIKE ?", (fuzzy_pattern(literal),)).fetchall()
    assert rows == [("Acme Corp",)]


def test_many_search_results_are_sampled() -> None:
    [message] = run(
        "SELECT id FROM crm.leads WHERE company = 'Acme'",
        value_search=lambda column, predicate: COMPANIES,
        max_listed_values=2,
    )
    assert message.endswith("Here are 2 of the 4 values found; match their format: 'Acme Corp', 'ACME Inc.'.")


# A column with no data to check against


@pytest.mark.parametrize("dialect", DIALECTS)
@pytest.mark.parametrize("form", ["search", "lookup"])
def test_empty_column_signal_gives_an_unverified_note(form: str, dialect: str) -> None:
    calls: list[str] = []

    def lookup(column: SourceColumn) -> ValueSignal:
        calls.append(column.column)
        return EMPTY_COLUMN

    options: dict[str, Any] = (
        {"value_search": lambda column, predicate: EMPTY_COLUMN} if form == "search" else {"value_lookup": lookup}
    )
    sql = "SELECT id FROM crm.leads WHERE company IN ('Acme', 'Globex') AND country != 'Narnia'"
    result = validate(sql, dialect, SCHEMA, **options)
    assert result.ok
    assert result.feedback(include_warnings=False) == ""
    assert result.codes() == [IssueCode.UNVERIFIED_VALUE, IssueCode.UNVERIFIED_VALUE]
    first, second = result.issues
    assert first.severity is Severity.WARNING
    assert first.identifier == "crm.leads.company" and first.location == "WHERE"
    assert first.message == (
        "In WHERE, `crm.leads.company` is compared with 'Acme', 'Globex', but the column has no data to check them "
        "against (it is empty or holds only NULL), so they were not checked."
    )
    assert first.value_detail is not None
    assert first.value_detail.literals == ("Acme", "Globex")
    assert (first.value_detail.missing, first.value_detail.found) == ((), ())
    assert first.value_detail.context is ValueContext.FILTER
    assert second.value_detail is not None and second.value_detail.negated
    assert second.message.endswith("so it was not checked.")
    if form == "lookup":
        assert calls == ["company", "country"]


def test_empty_column_is_distinct_from_values_that_do_not_match() -> None:
    # The column has values, and the literal is not among them: still an error.
    [issue] = validate(
        "SELECT id FROM crm.leads WHERE company = 'Umbrella'", "postgres", SCHEMA, value_lookup=lambda c: COMPANIES
    ).issues
    assert issue.code is IssueCode.UNKNOWN_VALUE and issue.severity is Severity.ERROR


def test_none_and_empty_lists_keep_their_meaning() -> None:
    sql = "SELECT id FROM crm.leads WHERE company = 'Umbrella'"
    assert validate(sql, "postgres", SCHEMA, value_search=lambda c, p: None).issues == []
    assert validate(sql, "postgres", SCHEMA, value_lookup=lambda c: None).issues == []
    # An empty list still means nothing in the column matches (search) or the column has no values (lookup).
    assert validate(sql, "postgres", SCHEMA, value_search=lambda c, p: []).codes() == [IssueCode.UNKNOWN_VALUE]
    assert validate(sql, "postgres", SCHEMA, value_lookup=lambda c: []).codes() == [IssueCode.UNKNOWN_VALUE]


def test_one_empty_branch_of_a_union_is_unverified() -> None:
    sql = (
        "SELECT x FROM (SELECT company AS x FROM crm.leads UNION ALL SELECT country FROM crm.leads) u "
        "WHERE x = 'Umbrella'"
    )

    def search(column: SourceColumn, predicate: Predicate) -> list[str] | ValueSignal:
        return EMPTY_COLUMN if column.column == "country" else COMPANIES

    result = validate(sql, "postgres", SCHEMA, value_search=search)
    assert result.codes() == [IssueCode.UNVERIFIED_VALUE]
    assert result.issues[0].identifier == "crm.leads.country"
