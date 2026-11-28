"""The convenience API: run the security policies, then validation, and return one result."""

from __future__ import annotations

from collections.abc import Iterable, Sequence

from sql_guardrails._dialects import get_dialect
from sql_guardrails.errors import AnalysisError
from sql_guardrails.issues import CheckResult
from sql_guardrails.lineage import analyze
from sql_guardrails.schema import Schema
from sql_guardrails.security import Policy, ReadOnlyPolicy, check_security
from sql_guardrails.validate import (
    TOO_LONG_SKIPPED,
    ValueLookup,
    ValueSearch,
    check_max_query_length,
    query_length_issues,
    star_issues,
    validate,
)

__all__ = ["Guardrails", "check"]


class Guardrails:
    """Holds a dialect, schema and settings so each query can be checked with one call.

    Example::

        guard = Guardrails("postgres", schema=load_schema("schema.yml"))
        result = guard.check(llm_sql)
        if not result.ok:
            reply_to_llm(result.feedback())
    """

    def __init__(
        self,
        dialect: str,
        schema: Schema | None = None,
        *,
        value_lookup: ValueLookup | None = None,
        extra_denied_functions: Iterable[str] = (),
        policies: Sequence[Policy] | None = None,
        check_values: bool = True,
        max_listed_values: int = 50,
        value_search: ValueSearch | None = None,
        reject_star: bool = False,
        auto_quote: bool = True,
        max_query_length: int | None = None,
    ):
        """
        Args:
            dialect: A sqlglot dialect name.
            schema: The tables queries may use. Without one, only the security policies (and ``reject_star``)
                run.
            value_lookup: Called with a column to fetch all its distinct values when the schema lists none.
            extra_denied_functions: Added to the read-only policy's function denylist.
            policies: Replaces the default security policies (``[ReadOnlyPolicy()]``) entirely. When given,
                ``extra_denied_functions`` is ignored; configure the ReadOnlyPolicy you pass instead.
            check_values: Set False to skip value grounding.
            max_listed_values: The most known values to quote back in one message.
            value_search: Called with a column and a predicate to fetch the values that could match the
                predicate's literals, when the schema lists none. Give this or ``value_lookup``, not both.
            reject_star: Report every ``*`` in a select list as an error.
            auto_quote: Return the query with names that must be spelled exactly quoted, in
                ``CheckResult.corrected_sql``, instead of reporting them.
            max_query_length: The most characters a query may have. A longer query is reported as a
                ``query_too_long`` error and is not parsed or checked further. None, the default, means no
                limit.
        """
        get_dialect(dialect)
        check_max_query_length(max_query_length)
        if value_lookup is not None and value_search is not None:
            raise ValueError("Give value_lookup or value_search, not both.")
        self.dialect = dialect
        self.schema = schema
        self.value_lookup = value_lookup
        self.value_search = value_search
        self.reject_star = reject_star
        self.auto_quote = auto_quote
        self.max_query_length = max_query_length
        self.policies: list[Policy] = (
            list(policies) if policies is not None else [ReadOnlyPolicy(extra_denied_functions=extra_denied_functions)]
        )
        self.check_values = check_values
        self.max_listed_values = max_listed_values

    def check(self, sql: str) -> CheckResult:
        """Check one query. Validation runs only when every security policy passes.

        With ``max_query_length`` set, a query over the limit is rejected first, before anything parses it, and
        the result holds only that error.

        With auto-quoting on, ``corrected_sql`` holds the query to run. It passes the same security policies.
        """
        too_long = query_length_issues(sql, self.max_query_length)
        if too_long:
            result = CheckResult(sql=sql, dialect=self.dialect, issues=too_long)
            if self.auto_quote:
                result.correction_skipped = TOO_LONG_SKIPPED
            return result
        result = check_security(sql, self.dialect, self.policies)
        if not result.ok:
            if self.auto_quote:
                result.correction_skipped = "The query failed the security check, so it was not rewritten."
            return result
        if self.schema is None:
            try:
                result.lineage = analyze(sql, self.dialect)
            except AnalysisError:
                result.lineage = None
            if self.reject_star:
                result.extend(star_issues(sql, self.dialect, max_listed_values=self.max_listed_values))
            if self.auto_quote:
                result.corrected_sql = sql  # without a schema no name is known to need quotes
            return result
        validated = self._validate(sql, self.auto_quote)
        corrected = validated.corrected_sql
        if (
            corrected is not None
            and corrected != sql
            and not check_security(corrected, self.dialect, self.policies).ok
        ):
            validated = self._validate(sql, auto_quote=False)
            validated.correction_skipped = "The quoted query did not pass the security check, so it was not used."
        result.extend(validated.issues)
        result.lineage = validated.lineage
        result.corrected_sql = validated.corrected_sql
        result.fixes = validated.fixes
        result.correction_skipped = validated.correction_skipped
        return result

    def _validate(self, sql: str, auto_quote: bool) -> CheckResult:
        assert self.schema is not None
        return validate(
            sql,
            self.dialect,
            self.schema,
            value_lookup=self.value_lookup,
            value_search=self.value_search,
            check_values=self.check_values,
            max_listed_values=self.max_listed_values,
            reject_star=self.reject_star,
            auto_quote=auto_quote,
        )


def check(
    sql: str,
    dialect: str,
    schema: Schema | None = None,
    *,
    value_lookup: ValueLookup | None = None,
    extra_denied_functions: Iterable[str] = (),
    policies: Sequence[Policy] | None = None,
    check_values: bool = True,
    max_listed_values: int = 50,
    value_search: ValueSearch | None = None,
    reject_star: bool = False,
    auto_quote: bool = True,
    max_query_length: int | None = None,
) -> CheckResult:
    """Check one query: security first, then (with a schema) validation. See :class:`Guardrails`."""
    return Guardrails(
        dialect,
        schema,
        value_lookup=value_lookup,
        extra_denied_functions=extra_denied_functions,
        policies=policies,
        check_values=check_values,
        max_listed_values=max_listed_values,
        value_search=value_search,
        reject_star=reject_star,
        auto_quote=auto_quote,
        max_query_length=max_query_length,
    ).check(sql)
