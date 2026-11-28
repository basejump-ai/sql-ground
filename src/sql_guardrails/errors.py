"""Exceptions raised by sql_guardrails.

Every exception derives from :class:`SQLGuardrailsError`, so callers can catch the whole family at once.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from sql_guardrails.issues import CheckResult


class SQLGuardrailsError(Exception):
    """Base class for every exception raised by this library."""


class UnsupportedDialectError(SQLGuardrailsError, ValueError):
    """The dialect name is not one sqlglot knows."""


class SchemaError(SQLGuardrailsError, ValueError):
    """A schema file or dict is malformed."""


class AnalysisError(SQLGuardrailsError):
    """The SQL could not be parsed or analysed.

    ``reason`` is a short explanation suitable for showing to an LLM.
    """

    def __init__(self, reason: str):
        self.reason = reason
        super().__init__(reason)


READ_ONLY_MESSAGE = (
    "Only a single read-only query can be run: one SELECT statement, optionally with CTEs or "
    "UNION/INTERSECT/EXCEPT. {reason} Rewrite it as one SELECT statement that only reads data."
)


class ReadOnlySQLError(SQLGuardrailsError):
    """The SQL is not exactly one read-only query.

    ``reason`` says what was found, ``code`` is the machine-readable issue code, and ``str(error)`` is a full
    message an LLM can act on.
    """

    def __init__(self, reason: str, code: str = "not_read_only"):
        self.reason = reason
        self.code = code
        super().__init__(READ_ONLY_MESSAGE.format(reason=reason))


class CheckFailedError(SQLGuardrailsError):
    """Raised by :meth:`CheckResult.raise_for_issues` when a check found errors."""

    def __init__(self, result: CheckResult):
        self.result = result
        super().__init__(result.feedback())
