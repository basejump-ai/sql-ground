"""Check SQL written by an LLM before it is run.

* :mod:`sql_ground.security`: reject anything that is not exactly one read-only query.
* :mod:`sql_ground.validate`: check tables, columns, identifier case and filter values against a schema.
* :mod:`sql_ground.lineage`: trace each column reference, including each predicate, to its source column.
* :mod:`sql_ground.quoting`: quote table and column names that the database only finds spelled exactly.
* :mod:`sql_ground.compare`: say whether two queries are identical, reordered, similar or unrelated.

:func:`check` and :class:`Guardrails` run security and then validation in one call.

``sql_ground.validate`` and ``sql_ground.lineage`` are modules. Their main functions are also exported
here under names that do not hide the modules: :func:`validate_sql` is ``sql_ground.validate.validate`` and
:func:`analyze_lineage` is ``sql_ground.lineage.analyze``.
"""

from sql_ground.compare import QuerySimilarity, compare_queries
from sql_ground.errors import (
    AnalysisError,
    CheckFailedError,
    ReadOnlySQLError,
    SchemaError,
    SQLGuardrailsError,
    UnsupportedDialectError,
)
from sql_ground.guardrails import Guardrails, check
from sql_ground.issues import CheckResult, Fix, Issue, IssueCode, Severity, ValueContext, ValueDetail
from sql_ground.lineage import Predicate, QueryLineage, SourceColumn
from sql_ground.lineage import analyze as analyze_lineage
from sql_ground.schema import Column, Schema, Table, load_dbt_schema, load_schema
from sql_ground.security import check_security, ensure_read_only
from sql_ground.validate import EMPTY_COLUMN, ValueLookup, ValueSearch, ValueSignal, fuzzy_pattern
from sql_ground.validate import validate as validate_sql

__version__ = "0.1.1"

__all__ = [
    "EMPTY_COLUMN",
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
    "ValueContext",
    "ValueDetail",
    "ValueLookup",
    "ValueSearch",
    "ValueSignal",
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
