"""Check SQL written by an LLM before it is run.

* :mod:`sql_guardrails.security`: reject anything that is not exactly one read-only query.
* :mod:`sql_guardrails.validate`: check tables, columns, identifier case and filter values against a schema.
* :mod:`sql_guardrails.lineage`: trace each column reference, including each predicate, to its source column.
* :mod:`sql_guardrails.quoting`: quote table and column names that the database only finds spelled exactly.
* :mod:`sql_guardrails.compare`: say whether two queries are identical, reordered, similar or unrelated.

:func:`check` and :class:`Guardrails` run security and then validation in one call.

``sql_guardrails.validate`` and ``sql_guardrails.lineage`` are modules. Their main functions are also exported
here under names that do not hide the modules: :func:`validate_sql` is ``sql_guardrails.validate.validate`` and
:func:`analyze_lineage` is ``sql_guardrails.lineage.analyze``.
"""

from sql_guardrails.compare import QuerySimilarity, compare_queries
from sql_guardrails.errors import (
    AnalysisError,
    CheckFailedError,
    ReadOnlySQLError,
    SchemaError,
    SQLGuardrailsError,
    UnsupportedDialectError,
)
from sql_guardrails.guardrails import Guardrails, check
from sql_guardrails.issues import CheckResult, Fix, Issue, IssueCode, Severity
from sql_guardrails.lineage import Predicate, QueryLineage, SourceColumn
from sql_guardrails.lineage import analyze as analyze_lineage
from sql_guardrails.schema import Column, Schema, Table, load_dbt_schema, load_schema
from sql_guardrails.security import check_security, ensure_read_only
from sql_guardrails.validate import ValueLookup, ValueSearch, fuzzy_pattern
from sql_guardrails.validate import validate as validate_sql

__version__ = "0.1.0"

__all__ = [
    "AnalysisError",
    "CheckFailedError",
    "CheckResult",
    "Column",
    "Fix",
    "Guardrails",
    "Issue",
    "IssueCode",
    "Predicate",
    "QueryLineage",
    "QuerySimilarity",
    "ReadOnlySQLError",
    "SQLGuardrailsError",
    "Schema",
    "SchemaError",
    "Severity",
    "SourceColumn",
    "Table",
    "UnsupportedDialectError",
    "ValueLookup",
    "ValueSearch",
    "__version__",
    "analyze_lineage",
    "check",
    "check_security",
    "compare_queries",
    "ensure_read_only",
    "fuzzy_pattern",
    "load_dbt_schema",
    "load_schema",
    "validate_sql",
]
