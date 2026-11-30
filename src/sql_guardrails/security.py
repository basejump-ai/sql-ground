"""Check that SQL is a single read-only query before it is run.

The check parses the SQL with sqlglot and fails closed: anything that cannot be parsed, or that is not exactly
one SELECT-style query with no write, DDL or session-changing node anywhere in its tree, is rejected. It is a
static check of the SQL text. It does not replace connecting with a read-only database role.

Two ways to use it:

* :func:`ensure_read_only` raises :class:`~sql_guardrails.errors.ReadOnlySQLError` and returns the parsed
  statement on success;
* :func:`check_security` returns a :class:`~sql_guardrails.issues.CheckResult` and accepts extra
  :class:`Policy` objects, so further rules (for example table allow-lists built on
  :mod:`sql_guardrails.lineage`) can be added without changing this module.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from itertools import pairwise
from typing import Protocol

import sqlglot
from sqlglot import errors as sqlglot_errors
from sqlglot import exp
from sqlglot.dialects.dialect import Dialect
from sqlglot.dialects.mysql import MySQL
from sqlglot.dialects.oracle import Oracle
from sqlglot.dialects.snowflake import Snowflake

from sql_guardrails._dialects import get_dialect
from sql_guardrails.errors import ReadOnlySQLError
from sql_guardrails.issues import CheckResult, Issue, IssueCode

__all__ = [
    "DEFAULT_DENIED_FUNCTIONS",
    "FORBIDDEN_NODE_TYPES",
    "Policy",
    "ReadOnlyPolicy",
    "check_security",
    "ensure_read_only",
    "parse_single_statement",
]

# Root node types that are queries. Parenthesised queries (exp.Subquery) are unwrapped before this check.
_QUERY_ROOT_TYPES: tuple[type[exp.Expr], ...] = (exp.Select, exp.SetOperation)

# Nodes that write data, change the schema, change session or transaction state, or that sqlglot could not
# understand (exp.Command). Any of these anywhere in the tree rejects the query.
FORBIDDEN_NODE_TYPES: tuple[type[exp.Expr], ...] = (
    exp.DML,  # INSERT, UPDATE, DELETE, MERGE, COPY
    exp.DDL,  # CREATE and friends
    exp.Insert,
    exp.Update,
    exp.Delete,
    exp.Merge,
    exp.Copy,
    exp.Create,
    exp.Drop,
    exp.Alter,
    exp.TruncateTable,
    exp.Comment,
    exp.Grant,
    exp.Revoke,
    exp.Into,  # SELECT ... INTO creates a table or writes to variables or files
    exp.Lock,  # SELECT ... FOR UPDATE / FOR SHARE
    exp.Set,
    exp.Use,
    exp.Transaction,
    exp.Commit,
    exp.Rollback,
    exp.Command,
    exp.Describe,
    exp.Show,
    exp.Analyze,
    exp.Cache,
    exp.Uncache,
    exp.Refresh,
    exp.LoadData,
    exp.Kill,
    exp.Pragma,
    exp.Declare,
    exp.Summarize,
    exp.Export,
    exp.Put,
    exp.Get,
)

# Built-in functions that run SQL passed in as a string, or that change server or session state, even though
# they are called from a SELECT. This is a best-effort list of well-known built-ins, not a complete one:
# user-defined functions can do anything their owner allows.
DEFAULT_DENIED_FUNCTIONS: frozenset[str] = frozenset(
    {
        # SQL Server: run a statement on a linked or ad hoc server
        "openquery",
        "openrowset",
        "opendatasource",
        # Postgres: run a statement given as text
        "dblink",
        "dblink_exec",
        "dblink_open",
        "dblink_send_query",
        "query_to_xml",
        "query_to_xmlschema",
        "query_to_xml_and_xmlschema",
        # Postgres: change sequences, settings, backends or large objects
        "nextval",
        "setval",
        "set_config",
        "pg_terminate_backend",
        "pg_cancel_backend",
        "pg_reload_conf",
        "pg_rotate_logfile",
        "lo_import",
        "lo_export",
        "lo_unlink",
        "lo_creat",
        "lo_create",
        "lo_from_bytea",
        "lo_put",
        "lo_truncate",
        "lo_truncate64",
        "lowrite",
        # Postgres: take or release advisory locks, which can block other sessions
        "pg_advisory_lock",
        "pg_advisory_lock_shared",
        "pg_advisory_xact_lock",
        "pg_advisory_xact_lock_shared",
        "pg_try_advisory_lock",
        "pg_try_advisory_lock_shared",
        "pg_try_advisory_xact_lock",
        "pg_try_advisory_xact_lock_shared",
        "pg_advisory_unlock",
        "pg_advisory_unlock_shared",
        "pg_advisory_unlock_all",
        # Postgres: notify listeners, write to the WAL, reset statistics, or manage replication and backups
        "pg_notify",
        "pg_logical_emit_message",
        "pg_stat_reset",
        "pg_stat_reset_shared",
        "pg_stat_statements_reset",
        "pg_switch_wal",
        "pg_create_restore_point",
        "pg_promote",
        "pg_create_physical_replication_slot",
        "pg_create_logical_replication_slot",
        "pg_drop_replication_slot",
        "pg_replication_slot_advance",
        "pg_logical_slot_get_changes",
        "pg_logical_slot_get_binary_changes",
        "pg_backup_start",
        "pg_backup_stop",
        "pg_start_backup",
        "pg_stop_backup",
        "pg_stat_reset_single_table_counters",
        "pg_stat_reset_single_function_counters",
        "pg_stat_reset_slru",
        "pg_stat_reset_replication_slot",
        "pg_stat_reset_subscription_stats",
        "pg_copy_physical_replication_slot",
        "pg_copy_logical_replication_slot",
        "pg_replication_origin_create",
        "pg_replication_origin_drop",
        "pg_replication_origin_advance",
        "pg_replication_origin_session_setup",
        "pg_wal_replay_pause",
        "pg_wal_replay_resume",
        "pg_import_system_collations",
        # Postgres adminpack: write, rename or delete files on the server
        "pg_file_write",
        "pg_file_rename",
        "pg_file_unlink",
        # Postgres: read the server's file system
        "pg_read_file",
        "pg_read_binary_file",
        "pg_ls_dir",
        "pg_stat_file",
        # MySQL: read a file on the server
        "load_file",
        # MySQL: take or release named locks
        "get_lock",
        "release_lock",
        "release_all_locks",
        # SQL Server and Oracle: NEXT VALUE FOR advances a sequence
        "next_value_for",
        # Snowflake: cancel or abort other work
        "system$cancel_all_queries",
        "system$cancel_query",
        "system$abort_session",
        "system$abort_transaction",
        # Snowflake: change pipes, tasks or account settings
        "system$pipe_force_resume",
        "system$task_dependents_enable",
        "system$user_task_cancel_ongoing_executions",
        "system$enable_behavior_change_bundle",
        "system$disable_behavior_change_bundle",
        "system$global_account_set_parameter",
    }
)


def _parse(sql: str, dialect: str) -> list[exp.Expr]:
    try:
        statements = sqlglot.parse(sql, dialect=dialect)
    except (sqlglot_errors.ParseError, sqlglot_errors.TokenError) as e:
        raise ReadOnlySQLError(f"The query could not be parsed: {str(e)[:1000]}", IssueCode.PARSE_ERROR.value) from e
    # Empty statements, such as the one after a trailing semicolon, parse to None or to a bare semicolon
    return [
        statement for statement in statements if statement is not None and not isinstance(statement, exp.Semicolon)
    ]


def _is_dialect(dialect: str, dialect_type: type[Dialect]) -> bool:
    """Whether the dialect is ``dialect_type`` or one that sqlglot derives from it."""
    return isinstance(get_dialect(dialect), dialect_type)


_DASH_COMMENT_MESSAGE = "A -- comment must be followed by a space; without one MySQL runs the rest of the line."


def _check_comments(sql: str, dialect: str) -> None:
    """Reject text that MySQL runs as SQL but sqlglot treats as a comment: executable comments (/*! ... */ and
    /*M! ... */), and anything after a -- that is not followed by whitespace.

    Only MySQL and the dialects sqlglot derives from it (Doris, SingleStore, StarRocks) are checked: elsewhere
    these are ordinary comments.
    """
    if not _is_dialect(dialect, MySQL):
        return
    try:
        tokens = sqlglot.tokenize(sql, dialect=dialect)
    except sqlglot_errors.TokenError as e:
        raise ReadOnlySQLError(f"The query could not be parsed: {str(e)[:1000]}", IssueCode.PARSE_ERROR.value) from e
    for token, next_token in pairwise(tokens):
        # sqlglot reads such a -- as two minus signs in some of these dialects, as MySQL does. It is still
        # rejected, so the result does not depend on how sqlglot reads it.
        if (
            token.token_type == sqlglot.TokenType.DASH
            and next_token.token_type == sqlglot.TokenType.DASH
            and next_token.start == token.end + 1
        ):
            raise ReadOnlySQLError(_DASH_COMMENT_MESSAGE, IssueCode.EXECUTABLE_COMMENT.value)
    for token in tokens:
        for comment in token.comments or []:
            # The token keeps only the text inside the comment, so look in the SQL for the opening /* to tell
            # /*! from a line comment such as "-- !" or a block comment such as "/* ! */", which MySQL ignores.
            if comment.startswith(("!", "M!")) and f"/*{comment}" in sql:
                raise ReadOnlySQLError(
                    "Executable comments (/*! ... */) are not allowed.", IssueCode.EXECUTABLE_COMMENT.value
                )
            # MySQL starts a comment at -- only when whitespace or a control character follows. Otherwise it
            # reads two minus signs and runs the rest of the line, which sqlglot has dropped as a comment. MySQL
            # checks a single byte, so only ASCII whitespace and control characters count: a non-breaking or
            # other Unicode space does not start a comment there.
            if comment and ord(comment[0]) > 32 and f"--{comment}" in sql:
                raise ReadOnlySQLError(_DASH_COMMENT_MESSAGE, IssueCode.EXECUTABLE_COMMENT.value)


def function_name(node: exp.Func) -> str:
    """Return the lower-cased name a function call is written with."""
    if isinstance(node, exp.Anonymous):
        return node.name.lower()
    return node.sql_name().lower()


def _is_sequence_nextval(node: exp.Expr) -> bool:
    """Whether the node is ``seq.NEXTVAL``, which advances a sequence in Snowflake and Oracle but parses as a
    column. Elsewhere, such as in Postgres, it is just a column named nextval."""
    if isinstance(node, exp.Column):
        return bool(node.table) and node.name.lower() == "nextval"
    if isinstance(node, exp.Dot):
        return node.name.lower() == "nextval"
    return False


def _denied(denied_functions: Iterable[str] | None, extra_denied_functions: Iterable[str]) -> frozenset[str]:
    base = DEFAULT_DENIED_FUNCTIONS if denied_functions is None else frozenset(denied_functions)
    return frozenset(name.lower() for name in base) | frozenset(name.lower() for name in extra_denied_functions)


def parse_single_statement(sql: str, dialect: str) -> exp.Expr:
    """Parse ``sql`` as exactly one statement, raising ReadOnlySQLError if it is empty, unparseable or more
    than one statement. Does not check that the statement is read-only."""
    get_dialect(dialect)
    _check_comments(sql=sql, dialect=dialect)
    statements = _parse(sql=sql, dialect=dialect)
    if not statements:
        raise ReadOnlySQLError("No SQL statement was found.", IssueCode.EMPTY_QUERY.value)
    if len(statements) > 1:
        raise ReadOnlySQLError(
            f"Found {len(statements)} statements; only one statement can be run.",
            IssueCode.MULTIPLE_STATEMENTS.value,
        )
    return statements[0]


def ensure_read_only(
    sql: str,
    dialect: str,
    *,
    extra_denied_functions: Iterable[str] = (),
    denied_functions: Iterable[str] | None = None,
) -> exp.Expr:
    """Raise :class:`~sql_guardrails.errors.ReadOnlySQLError` unless ``sql`` is exactly one read-only query.

    Args:
        sql: The SQL text.
        dialect: A sqlglot dialect name, such as ``postgres`` or ``snowflake``.
        extra_denied_functions: Function names to reject in addition to the denylist.
        denied_functions: Replaces :data:`DEFAULT_DENIED_FUNCTIONS` entirely when given.

    Returns:
        The parsed statement, so callers can reuse it.
    """
    denied = _denied(denied_functions, extra_denied_functions)
    statement = parse_single_statement(sql, dialect)

    root = statement
    while isinstance(root, exp.Subquery):
        root = root.this
    if not isinstance(root, _QUERY_ROOT_TYPES):
        raise ReadOnlySQLError(
            f"The statement is not a SELECT query (it parsed as {statement.key.upper()}).",
            IssueCode.NOT_A_QUERY.value,
        )

    check_nextval = "nextval" in denied and (_is_dialect(dialect, Snowflake) or _is_dialect(dialect, Oracle))
    for node in statement.walk():
        if isinstance(node, FORBIDDEN_NODE_TYPES):
            raise ReadOnlySQLError(
                f"The query contains a {node.key.upper()} operation.", IssueCode.FORBIDDEN_OPERATION.value
            )
        if isinstance(node, exp.Func) and function_name(node) in denied:
            raise ReadOnlySQLError(
                f"The function {function_name(node)} is not allowed.", IssueCode.DENIED_FUNCTION.value
            )
        if check_nextval and _is_sequence_nextval(node):
            raise ReadOnlySQLError(
                "The function nextval is not allowed: reading seq.NEXTVAL advances the sequence.",
                IssueCode.DENIED_FUNCTION.value,
            )
    return statement


class Policy(Protocol):
    """A security rule. ``check`` returns the issues it finds; an empty list means the query passes."""

    def check(self, sql: str, dialect: str) -> list[Issue]: ...


class ReadOnlyPolicy:
    """The read-only rule as a :class:`Policy`, with a configurable function denylist."""

    def __init__(self, extra_denied_functions: Iterable[str] = (), denied_functions: Iterable[str] | None = None):
        self.denied_functions = _denied(denied_functions, extra_denied_functions)

    def check(self, sql: str, dialect: str) -> list[Issue]:
        try:
            ensure_read_only(sql, dialect, denied_functions=self.denied_functions)
        except ReadOnlySQLError as e:
            return [Issue(code=IssueCode(e.code), message=str(e), identifier=_identifier(e), location="statement")]
        return []


def _identifier(error: ReadOnlySQLError) -> str | None:
    if error.code == IssueCode.DENIED_FUNCTION.value:
        return error.reason.split("The function ", 1)[1].split(" is not allowed", 1)[0]
    return None


def check_security(
    sql: str,
    dialect: str,
    policies: Sequence[Policy] | None = None,
) -> CheckResult:
    """Run security policies and collect their issues.

    Args:
        sql: The SQL text.
        dialect: A sqlglot dialect name.
        policies: The policies to run; defaults to ``[ReadOnlyPolicy()]``.
    """
    get_dialect(dialect)
    result = CheckResult(sql=sql, dialect=dialect)
    for policy in policies if policies is not None else [ReadOnlyPolicy()]:
        result.extend(policy.check(sql, dialect))
    return result
