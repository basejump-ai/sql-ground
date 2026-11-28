"""Check SQL written by an LLM before it is run.

* :mod:`sql_guardrails.security`: reject anything that is not exactly one read-only query.
* :mod:`sql_guardrails.validate`: check tables, columns, identifier case and filter values against a schema.
* :mod:`sql_guardrails.lineage`: trace each column reference, including each predicate, to its source column.

:func:`check` and :class:`Guardrails` run security and then validation in one call.
"""

from sql_guardrails.errors import (
    AnalysisError,
    CheckFailedError,
    ReadOnlySQLError,
    SchemaError,
    SQLGuardrailsError,
    UnsupportedDialectError,
)
from sql_guardrails.guardrails import Guardrails, check
from sql_guardrails.issues import CheckResult, Issue, IssueCode, Severity
from sql_guardrails.schema import Column, Schema, Table, load_dbt_schema, load_schema

__version__ = "0.1.0"

__all__ = [
    "AnalysisError",
    "CheckFailedError",
    "CheckResult",
    "Column",
    "Guardrails",
    "Issue",
    "IssueCode",
    "ReadOnlySQLError",
    "SQLGuardrailsError",
    "Schema",
    "SchemaError",
    "Severity",
    "Table",
    "UnsupportedDialectError",
    "__version__",
    "check",
    "load_dbt_schema",
    "load_schema",
]
