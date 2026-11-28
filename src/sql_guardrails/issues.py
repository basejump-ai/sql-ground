"""The issue and result types shared by the security and validation checks."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field
from enum import Enum
from typing import TYPE_CHECKING

from sql_guardrails.errors import CheckFailedError

if TYPE_CHECKING:
    from sql_guardrails.lineage import QueryLineage


class Severity(str, Enum):
    """How serious an issue is. Errors make a result fail; warnings do not."""

    ERROR = "error"
    WARNING = "warning"


class IssueCode(str, Enum):
    """Machine-readable issue codes."""

    # security
    PARSE_ERROR = "parse_error"
    EMPTY_QUERY = "empty_query"
    MULTIPLE_STATEMENTS = "multiple_statements"
    NOT_A_QUERY = "not_a_query"
    FORBIDDEN_OPERATION = "forbidden_operation"
    EXECUTABLE_COMMENT = "executable_comment"
    DENIED_FUNCTION = "denied_function"
    # validation
    UNANALYSABLE = "unanalysable"
    UNKNOWN_TABLE = "unknown_table"
    AMBIGUOUS_TABLE = "ambiguous_table"
    UNKNOWN_COLUMN = "unknown_column"
    AMBIGUOUS_COLUMN = "ambiguous_column"
    IDENTIFIER_CASE = "identifier_case"
    UNKNOWN_VALUE = "unknown_value"
    UNRESOLVED_COLUMN = "unresolved_column"
    VALUE_LOOKUP_FAILED = "value_lookup_failed"


@dataclass(frozen=True)
class Issue:
    """One problem found in a query.

    Attributes:
        code: What kind of problem this is.
        message: A sentence written for an LLM to act on.
        severity: Errors fail the check; warnings are informational.
        identifier: The table, column or function concerned, for example ``sales.orders.region``.
        location: Where in the query it occurs, for example ``WHERE`` or ``FROM``.
        suggestions: Close matches the query may have meant, best first.
    """

    code: IssueCode
    message: str
    severity: Severity = Severity.ERROR
    identifier: str | None = None
    location: str | None = None
    suggestions: tuple[str, ...] = ()


@dataclass
class CheckResult:
    """The outcome of checking one query. Collects every issue found rather than stopping at the first."""

    sql: str
    dialect: str
    issues: list[Issue] = field(default_factory=list)
    lineage: QueryLineage | None = None

    @property
    def ok(self) -> bool:
        """True when no issue has error severity."""
        return not self.errors

    @property
    def errors(self) -> list[Issue]:
        return [issue for issue in self.issues if issue.severity is Severity.ERROR]

    @property
    def warnings(self) -> list[Issue]:
        return [issue for issue in self.issues if issue.severity is Severity.WARNING]

    def codes(self) -> list[IssueCode]:
        return [issue.code for issue in self.issues]

    def extend(self, issues: Iterable[Issue]) -> None:
        for issue in issues:
            if issue not in self.issues:
                self.issues.append(issue)

    def feedback(self, include_warnings: bool = True) -> str:
        """Render every issue as one message that can be sent back to the LLM that wrote the query.

        Returns an empty string when there is nothing to report.
        """
        issues = self.issues if include_warnings else self.errors
        if not issues:
            return ""
        errors = [issue for issue in issues if issue.severity is Severity.ERROR]
        warnings = [issue for issue in issues if issue.severity is Severity.WARNING]
        lines: list[str] = []
        if errors:
            noun = "problem" if len(errors) == 1 else "problems"
            lines.append(f"The SQL query has {len(errors)} {noun}. Fix every one and write the whole query again.")
            lines.extend(f"- {issue.message}" for issue in errors)
        if warnings:
            if lines:
                lines.append("")
            lines.append("Notes:" if errors else "The SQL query passed, with these notes:")
            lines.extend(f"- {issue.message}" for issue in warnings)
        return "\n".join(lines)

    def raise_for_issues(self) -> None:
        """Raise :class:`~sql_guardrails.errors.CheckFailedError` if any issue is an error."""
        if not self.ok:
            raise CheckFailedError(self)
