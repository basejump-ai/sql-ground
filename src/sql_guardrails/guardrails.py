"""The convenience API: run the security policies, then validation, and return one result."""

from __future__ import annotations

from collections.abc import Iterable, Sequence

from sql_guardrails._dialects import get_dialect
from sql_guardrails.errors import AnalysisError
from sql_guardrails.issues import CheckResult
from sql_guardrails.lineage import analyze
from sql_guardrails.schema import Schema
from sql_guardrails.security import Policy, ReadOnlyPolicy, check_security
from sql_guardrails.validate import ValueLookup, validate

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
    ):
        """
        Args:
            dialect: A sqlglot dialect name.
            schema: The tables queries may use. Without one, only the security policies run.
            value_lookup: Called with a column to fetch its distinct values when the schema lists none.
            extra_denied_functions: Added to the read-only policy's function denylist.
            policies: Replaces the default security policies (``[ReadOnlyPolicy()]``) entirely. When given,
                ``extra_denied_functions`` is ignored; configure the ReadOnlyPolicy you pass instead.
            check_values: Set False to skip value grounding.
            max_listed_values: The most known values to quote back in one message.
        """
        get_dialect(dialect)
        self.dialect = dialect
        self.schema = schema
        self.value_lookup = value_lookup
        self.policies: list[Policy] = (
            list(policies) if policies is not None else [ReadOnlyPolicy(extra_denied_functions=extra_denied_functions)]
        )
        self.check_values = check_values
        self.max_listed_values = max_listed_values

    def check(self, sql: str) -> CheckResult:
        """Check one query. Validation runs only when every security policy passes."""
        result = check_security(sql, self.dialect, self.policies)
        if not result.ok:
            return result
        if self.schema is None:
            try:
                result.lineage = analyze(sql, self.dialect)
            except AnalysisError:
                result.lineage = None
            return result
        validated = validate(
            sql,
            self.dialect,
            self.schema,
            value_lookup=self.value_lookup,
            check_values=self.check_values,
            max_listed_values=self.max_listed_values,
        )
        result.extend(validated.issues)
        result.lineage = validated.lineage
        return result


def check(
    sql: str,
    dialect: str,
    schema: Schema | None = None,
    *,
    value_lookup: ValueLookup | None = None,
    extra_denied_functions: Iterable[str] = (),
    policies: Sequence[Policy] | None = None,
    check_values: bool = True,
) -> CheckResult:
    """Check one query: security first, then (with a schema) validation. See :class:`Guardrails`."""
    return Guardrails(
        dialect,
        schema,
        value_lookup=value_lookup,
        extra_denied_functions=extra_denied_functions,
        policies=policies,
        check_values=check_values,
    ).check(sql)
