"""The issue and result types shared by the security and validation checks."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field
from enum import Enum
from typing import TYPE_CHECKING

from sql_ground.errors import CheckFailedError

if TYPE_CHECKING:
    from sql_ground.lineage import QueryLineage


class Severity(str, Enum):
    """How serious an issue is. Errors make a result fail; warnings do not."""

    ERROR = "error"
    WARNING = "warning"


class IssueCode(str, Enum):
    """Machine-readable issue codes."""

    # before parsing
    QUERY_TOO_LONG = "query_too_long"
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
    SELECT_STAR = "select_star"
    UNKNOWN_VALUE = "unknown_value"
    UNRESOLVED_COLUMN = "unresolved_column"
    VALUE_LOOKUP_FAILED = "value_lookup_failed"
    UNVERIFIED_VALUE = "unverified_value"


class ValueContext(str, Enum):
    """What a comparison with a literal decides, for :attr:`ValueDetail.context`."""

    FILTER = "filter"
    """Which rows a WHERE, JOIN ... ON, HAVING or QUALIFY condition keeps."""
    CASE = "case"
    """Which branch of a ``CASE WHEN`` (or ``IF``, ``IFF``, ``IIF``) is taken, in any clause."""
    EXPRESSION = "expression"
    """A value elsewhere, for example ``SELECT status = 'open' AS is_open``."""


@dataclass(frozen=True)
class ValueDetail:
    """The comparison behind an ``unknown_value`` or ``unverified_value`` issue, in fields rather than prose.

    Attributes:
        columns: The physical columns the literals were checked against, qualified (several for a ``UNION``).
        operator: The comparison operator as :class:`~sql_ground.lineage.Predicate` names it: ``=``, ``!=``,
            ``IN``, ``LIKE``, ``ILIKE``, ``IS NOT DISTINCT FROM`` or ``IS DISTINCT FROM``.
        negated: The comparison excludes the rows that match: ``!=``, ``<>``, ``NOT IN``, ``NOT LIKE``,
            ``IS DISTINCT FROM``. A missing literal then excludes nothing.
        context: Whether the comparison filters rows, picks a ``CASE`` branch or is some other expression.
        literals: The comparison's distinct string literals, in order.
        missing: The literals that match no known value (empty for ``unverified_value``).
        found: The literals that do match a known value (empty for ``unverified_value``).
    """

    columns: tuple[str, ...]
    operator: str
    negated: bool
    context: ValueContext
    literals: tuple[str, ...]
    missing: tuple[str, ...] = ()
    found: tuple[str, ...] = ()

    @property
    def partial_in_list(self) -> bool:
        """True for an ``IN`` list (not ``NOT IN``) of which some literals match and others do not: it still
        matches rows."""
        return self.operator == "IN" and not self.negated and bool(self.found) and bool(self.missing)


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
        value_detail: For ``unknown_value`` and ``unverified_value``, the comparison in structured form; None
            for every other code.
    """

    code: IssueCode
    message: str
    severity: Severity = Severity.ERROR
    identifier: str | None = None
    location: str | None = None
    suggestions: tuple[str, ...] = ()
    value_detail: ValueDetail | None = None


@dataclass(frozen=True)
class Fix:
    """A change auto-quoting made to the query text.

    Attributes:
        identifier: The schema table or column the name refers to, for example ``app.Accounts.Id``.
        written: The token as written, for example ``Id``.
        replacement: What it was replaced with, for example ``"Id"``.
        location: The clause, for example ``SELECT`` or ``FROM``.
        start, end: Where ``written`` is in :attr:`CheckResult.sql` (``end`` exclusive).
    """

    identifier: str
    written: str
    replacement: str
    location: str | None
    start: int
    end: int


@dataclass
class CheckResult:
    """The outcome of checking one query. Collects every issue found rather than stopping at the first.

    Attributes:
        sql: The query as given.
        dialect: The dialect it was checked in.
        issues: Every problem found.
        lineage: The query's lineage, when it could be analysed.
        corrected_sql: With auto-quoting on, the query to run: ``sql`` itself when no name needed quoting, ``sql``
            with the names in ``fixes`` quoted otherwise. None when auto-quoting is off, the query failed the
            security check, or the rewrite was refused (see ``correction_skipped``).
        fixes: The names auto-quoting rewrote. They are not reported as issues.
        correction_skipped: Why auto-quoting did not produce ``corrected_sql``, when it was on and did not.
    """

    sql: str
    dialect: str
    issues: list[Issue] = field(default_factory=list)
    lineage: QueryLineage | None = None
    corrected_sql: str | None = None
    fixes: list[Fix] = field(default_factory=list)
    correction_skipped: str | None = None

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
        """Raise :class:`~sql_ground.errors.CheckFailedError` if any issue is an error."""
        if not self.ok:
            raise CheckFailedError(self)
