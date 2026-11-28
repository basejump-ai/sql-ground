from __future__ import annotations

from pathlib import Path

import pytest

from sql_guardrails import Schema

# Every dialect the test suite covers.
DIALECTS = ["athena", "bigquery", "duckdb", "mysql", "postgres", "redshift", "snowflake", "tsql"]

DATA = Path(__file__).parent / "data"

SALES = {
    "schemas": {
        "sales": {
            "tables": {
                "orders": {
                    "columns": {
                        "id": "integer",
                        "customer_id": "integer",
                        "region": {"type": "varchar(2)", "values": ["CA", "TX", "NY"]},
                        "status": {"type": "text", "values": ["open", "shipped", "cancelled"]},
                        "amount": "numeric(10, 2)",
                        "ordered_at": "date",
                    }
                },
                "customers": {
                    "columns": {
                        "id": "integer",
                        "name": "text",
                        "state": {"type": "text", "values": ["California", "Texas", "New York"]},
                        "tier": "text",
                    }
                },
                "returns": {"columns": {"id": "integer", "order_id": "integer", "reason": "text"}},
            }
        }
    }
}


@pytest.fixture
def sales_schema() -> Schema:
    return Schema.from_dict(SALES)
