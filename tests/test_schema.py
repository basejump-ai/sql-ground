"""The schema model and its loaders."""

from __future__ import annotations

from pathlib import Path

import pytest

from sql_guardrails import Column, Schema, SchemaError, Table, load_dbt_schema, load_schema
from tests.conftest import DATA


def test_native_yaml() -> None:
    schema = load_schema(DATA / "schema.yml")
    assert schema.default_schema == "sales"
    names = sorted(t.qualified_name for t in schema.tables)
    assert names == ["audit_log", "sales.customers", "sales.orders", "warehouse.finance.invoices"]
    orders = schema.table("orders", schema="sales")
    assert orders is not None
    region = orders.column("REGION")
    assert region == Column(name="region", type="varchar(2)", values=("CA", "TX", "NY"))
    status = orders.column("status")
    assert status is not None and status.description == "Order lifecycle state"
    customers = schema.table("customers")
    assert customers is not None
    state = customers.column("state")
    assert state is not None and state.case_sensitive and state.name == "State"
    invoices = schema.table("invoices", schema="finance", database="warehouse")
    assert invoices is not None and invoices.case_sensitive and invoices.database == "warehouse"


def test_from_dict_and_yaml_text_agree() -> None:
    data = {"tables": {"t": {"columns": {"a": None, "b": "int", "c": {"values": [1, 2]}}}}}
    from_dict = Schema.from_dict(data)
    from_yaml = Schema.from_yaml("tables:\n  t:\n    columns:\n      a:\n      b: int\n      c: {values: [1, 2]}\n")
    assert from_dict == from_yaml
    assert from_dict.tables[0].columns == (
        Column(name="a"),
        Column(name="b", type="int"),
        Column(name="c", values=(1, 2)),
    )


def test_built_directly() -> None:
    schema = Schema(tables=(Table(name="t", schema="s", columns=(Column(name="a"),)),))
    assert schema.table("T", schema="S") is not None
    assert schema.table("t", schema="other") is None


def test_unqualified_lookup_without_default_schema() -> None:
    schema = Schema.from_dict({"schemas": {"a": {"tables": {"t": {}, "only_a": {}}}, "b": {"tables": {"t": {}}}}})
    assert len(schema.find_tables("t")) == 2
    assert schema.table("t") is None  # ambiguous
    assert schema.table("only_a") is not None


def test_default_schema_limits_unqualified_lookup() -> None:
    schema = Schema.from_dict(
        {"default_schema": "b", "schemas": {"a": {"tables": {"t": {}, "only_a": {}}}, "b": {"tables": {"t": {}}}}}
    )
    table = schema.table("t")
    assert table is not None and table.schema == "b"
    assert schema.table("only_a") is None
    assert schema.table("only_a", schema="a") is not None


@pytest.mark.parametrize(
    ("data", "message"),
    [
        ({"schemas": {"s": {"tables": {"t": {"colums": {}}}}}}, "unknown keys: colums"),
        ({"tables": {"t": {"columns": {"c": {"values": "CA"}}}}}, "must be a list"),
        ({"tables": {"t": {"columns": {"c": {"case_sensitive": "yes"}}}}}, "true or false"),
        ({"tables": ["t"]}, "must be a mapping"),
        ({"version": 2}, "Unsupported schema version"),
        ({"bogus": 1}, "unknown keys: bogus"),
    ],
)
def test_malformed_native_schema(data: dict[str, object], message: str) -> None:
    with pytest.raises(SchemaError, match=message):
        Schema.from_dict(data)


def test_invalid_yaml(tmp_path: Path) -> None:
    path = tmp_path / "bad.yml"
    path.write_text("tables: [unclosed")
    with pytest.raises(SchemaError, match="not valid YAML"):
        load_schema(path)


def test_dbt_models_and_sources() -> None:
    schema = load_dbt_schema([DATA / "dbt" / "schema.yml", DATA / "dbt" / "sources.yml"], schema="analytics")
    names = sorted(t.qualified_name for t in schema.tables)
    assert names == ["analytics.customers", "analytics.stg_orders", "lake.raw.payments", "lake.raw.raw_orders"]
    orders = schema.table("stg_orders")
    assert orders is not None
    assert [c.name for c in orders.columns] == ["order_id", "status", "payment_method", "amount"]
    order_id = orders.column("order_id")
    assert order_id is not None and order_id.type == "integer" and order_id.values is None
    status = orders.column("status")
    assert status is not None and status.values == ("placed", "shipped", "completed", "returned")
    payment = orders.column("payment_method")
    assert payment is not None and payment.values == ("credit_card", "coupon", "bank_transfer")
    customers = schema.table("customers")
    assert customers is not None
    region = customers.column("region")
    assert region is not None and region.case_sensitive and region.name == "Region"
    raw_orders = schema.table("raw_orders", schema="raw", database="lake")
    assert raw_orders is not None
    state = raw_orders.column("state")
    assert state is not None and state.values == ("CA", "TX")


def test_dbt_without_schema_argument() -> None:
    schema = load_dbt_schema(DATA / "dbt" / "schema.yml")
    assert sorted(t.qualified_name for t in schema.tables) == ["customers", "stg_orders"]


def test_dbt_malformed(tmp_path: Path) -> None:
    path = tmp_path / "schema.yml"
    path.write_text("models:\n  - columns: []\n")
    with pytest.raises(SchemaError, match="has no name"):
        load_dbt_schema(path)
    path.write_text("models: {a: 1}\n")
    with pytest.raises(SchemaError, match="list of mappings"):
        load_dbt_schema(path)


def test_case_sensitive_is_unset_unless_stated() -> None:
    schema = Schema.from_dict(
        {
            "schemas": {
                "a": {"case_sensitive": True, "tables": {"t": {}, "u": {"case_sensitive": False}}},
                "b": {"tables": {"v": {"columns": {"x": "int", "Y": {"case_sensitive": False}, "Z": {}}}}},
            }
        }
    )
    t, u, v = (schema.table(name) for name in ("t", "u", "v"))
    assert t is not None and t.case_sensitive is True  # inherited from the schema
    assert u is not None and u.case_sensitive is False  # the table's own setting wins
    assert v is not None and v.case_sensitive is None
    assert [c.case_sensitive for c in v.columns] == [None, False, None]
    assert Column(name="x").case_sensitive is None and Table(name="t").case_sensitive is None


def test_dbt_quote_is_unset_unless_given(tmp_path: Path) -> None:
    path = tmp_path / "schema.yml"
    path.write_text(
        "models:\n  - name: m\n    columns:\n      - name: A\n      - name: B\n        quote: false\n"
        "      - name: C\n        quote: true\n"
    )
    [table] = load_dbt_schema(path).tables
    assert [c.case_sensitive for c in table.columns] == [None, False, True]


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ("sources:\n  - schema: raw\n", "a source has no name"),
        ("sources:\n  - name: raw\n    tables:\n      - columns: []\n", "a table in source raw has no name"),
        ("models:\n  - name: m\n    columns:\n      - data_type: int\n", "model m: a column has no name"),
    ],
)
def test_dbt_missing_names(tmp_path: Path, text: str, message: str) -> None:
    path = tmp_path / "schema.yml"
    path.write_text(text)
    with pytest.raises(SchemaError, match=message):
        load_dbt_schema(path)


def test_dbt_accepted_values_are_combined_and_other_tests_ignored(tmp_path: Path) -> None:
    path = tmp_path / "schema.yml"
    path.write_text(
        "models:\n"
        "  - name: m\n"
        "    columns:\n"
        "      - name: status\n"
        "        tests:\n"
        "          - not_null\n"
        "          - accepted_values: {values: [a, b]}\n"
        "          - accepted_values: {quote: false}\n"
        "        data_tests:\n"
        "          - accepted_values: {arguments: {values: [c]}}\n"
        "      - name: other\n"
        "        tests:\n"
        "          - accepted_values: {}\n"
    )
    [table] = load_dbt_schema(path).tables
    assert [(c.name, c.values) for c in table.columns] == [("status", ("a", "b", "c")), ("other", None)]
