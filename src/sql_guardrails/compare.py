"""Compare two SQL queries syntactically.

:func:`compare_queries` labels a pair of queries with a :class:`QuerySimilarity`: ``identical``,
``equivalent``, ``similar`` or ``different``. It is meant for two jobs in an LLM agent: noticing that the model
wrote the same query again (``identical`` or ``equivalent``), and deciding whether a query has the same shape as
an earlier, human-verified one apart from its filter values (``identical`` with ``ignore_where=True``).

It is a comparison of syntax trees, not a proof that two queries return the same rows. Both queries are parsed
and put into a canonical form first, so that differences which cannot change the result are ignored:

* identifiers are compared the way the dialect looks them up (folded where the dialect folds them unquoted,
  case-insensitively where it matches them case-insensitively, exactly otherwise), so quoting a name that needs
  no quotes makes no difference. String literals are always compared exactly;
* alias names do not matter. Each table alias, derived-table alias and CTE name is replaced by a label for what
  it refers to, and every reference that sqlglot's scope analysis binds to it is rewritten to the same label.
  Column aliases are replaced by a label made from the aliased expression, and references to them from an outer
  query or from a bare ``ORDER BY`` name are rewritten too. A name is never merged with a different name: what
  cannot be bound is left as written;
* comments and formatting are ignored.

Whenever the canonical form cannot tell, the result errs towards *less* similar.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from enum import Enum
from typing import cast

from sqlglot import errors as sqlglot_errors
from sqlglot import exp
from sqlglot.diff import Keep, Move, Update, diff
from sqlglot.optimizer.scope import Scope, ScopeType, find_all_in_scope, traverse_scope

from sql_guardrails._dialects import get_dialect, resolved_spelling
from sql_guardrails.errors import AnalysisError
from sql_guardrails.lineage import _parse_query

__all__ = ["QuerySimilarity", "compare_queries"]


class QuerySimilarity(str, Enum):
    """How alike two queries are, from most to least alike. See :func:`compare_queries`."""

    IDENTICAL = "identical"
    EQUIVALENT = "equivalent"
    SIMILAR = "similar"
    DIFFERENT = "different"


# Prefixes that keep identifiers as written apart from the labels that replace aliases, so no identifier can
# be spelled like a label.
_WRITTEN = "="
_LABEL = "@"

# Scopes that can refer to the sources of the scope around them (correlated subqueries and set operation
# branches). Derived tables and CTEs cannot.
_CORRELATED_SCOPES = frozenset({ScopeType.SUBQUERY, ScopeType.SET_OPERATION})

# Nodes whose children can be listed in another order without changing the query's rows. A reordering of
# anything else (``a - b``, ``x < 10``, ``ORDER BY a, b``) is a real difference.
_REORDERABLE: tuple[type[exp.Expr], ...] = (
    exp.And,
    exp.Or,
    exp.EQ,
    exp.NEQ,
    exp.NullSafeEQ,
    exp.NullSafeNEQ,
    exp.Mul,
    exp.In,
    exp.Group,
)


@dataclass(frozen=True)
class _Binding:
    """What a source name in a scope refers to.

    ``label`` is None when the source is of a kind the comparison does not relabel (``UNNEST``, ``LATERAL``,
    ``VALUES``), and ``scope`` is the derived table or CTE whose output columns references can be traced into.
    """

    label: str | None
    scope: Scope | None


@dataclass(frozen=True)
class _Outputs:
    """The output column names of a SELECT: each name as written mapped to its canonical name.

    Names that more than one column has are left out. ``complete`` is False when some output column has no
    name that can be known from the SQL alone (``*``, an expression without an alias).
    """

    names: dict[str, str]
    complete: bool


@dataclass(frozen=True)
class _Canonical:
    tree: exp.Expr
    sql: str
    tables: frozenset[tuple[str, ...]]


def compare_queries(sql_a: str, sql_b: str, dialect: str, *, ignore_where: bool = False) -> QuerySimilarity:
    """Compare two queries and say how alike they are.

    Labels, checked in this order:

    * ``IDENTICAL``: the canonical forms are the same. The queries differ at most in alias names (so output
      column names can differ), identifier quoting or case that the dialect ignores, comments and formatting.
    * ``EQUIVALENT``: the only differences are children listed in another order under a node where order does
      not change the rows: the select list (so the column order can differ), ``AND``/``OR`` operands, both
      sides of ``=``, ``<>`` and ``*``, ``IN`` lists and ``GROUP BY`` keys. Also used when the syntax trees
      match but sqlglot spells them differently, as for a BigQuery path in one pair of backticks.
    * ``SIMILAR``: anything else, when the queries read at least one table in common. Table names match when
      every part both names spell out agrees, so ``orders`` matches ``sales.orders`` but ``sales.orders`` does
      not match ``crm.orders``. CTE names are not tables.
    * ``DIFFERENT``: no table in common.

    With ``ignore_where=True`` the ``WHERE`` clause of every ``SELECT`` (top level, CTEs, derived tables and
    subqueries) is removed from both queries first, including any subqueries inside it. Nothing else is
    removed: ``JOIN ... ON``, ``HAVING``, ``QUALIFY``, aggregate ``FILTER (WHERE ...)`` and ``LIMIT`` are still
    compared.

    The comparison is syntactic. ``IDENTICAL`` and ``EQUIVALENT`` do not prove that two queries return the
    same rows, and two queries that do return the same rows (``a + b`` and ``b + a``, ``x > 1`` and ``1 < x``,
    a join written two ways) can be labelled ``SIMILAR``. Where the canonical form cannot tell, the label errs
    towards less similar.

    Args:
        sql_a: The first query.
        sql_b: The second query.
        dialect: The sqlglot dialect both queries are written in.
        ignore_where: Remove every ``WHERE`` clause before comparing.

    Raises:
        UnsupportedDialectError: The dialect is not one sqlglot knows.
        AnalysisError: A query is empty, does not parse, is more than one statement or is not a query.
    """
    get_dialect(dialect)
    a = _canonicalize(sql_a, dialect, ignore_where)
    b = _canonicalize(sql_b, dialect, ignore_where)
    if a.sql == b.sql and a.tree == b.tree:
        return QuerySimilarity.IDENTICAL
    if _only_reordered(a.tree, b.tree):
        return QuerySimilarity.EQUIVALENT
    if _share_table(a.tables, b.tables):
        return QuerySimilarity.SIMILAR
    return QuerySimilarity.DIFFERENT


def _only_reordered(a: exp.Expr, b: exp.Expr) -> bool:
    """Whether the edit script from ``a`` to ``b`` only reorders children of reorderable nodes."""
    edits = diff(a, b)
    matched = {(id(e.source), id(e.target)) for e in edits if isinstance(e, (Keep, Update))}
    for edit in edits:
        if isinstance(edit, Keep):
            continue
        if not isinstance(edit, Move):
            return False
        source_parent, target_parent = edit.source.parent, edit.target.parent
        if (id(source_parent), id(target_parent)) not in matched or not (
            isinstance(source_parent, _REORDERABLE)
            or (isinstance(source_parent, exp.Select) and edit.source.arg_key == "expressions")
        ):
            return False
    return True


def _share_table(a: frozenset[tuple[str, ...]], b: frozenset[tuple[str, ...]]) -> bool:
    """Whether a table in ``a`` and one in ``b`` can be the same: every part both spell out agrees."""
    return any(all(x == y for x, y in zip(reversed(left), reversed(right), strict=False)) for left in a for right in b)


def _canonicalize(sql: str, dialect: str, ignore_where: bool) -> _Canonical:
    tree = _parse_query(sql, dialect)
    if ignore_where:
        for where in [select.args["where"] for select in tree.find_all(exp.Select) if select.args.get("where")]:
            where.pop()
    _normalize_identifiers(tree, dialect)
    try:
        tables = _Labeller(dialect).run(tree)
    except sqlglot_errors.OptimizeError as e:
        raise AnalysisError(f"The query could not be analysed: {str(e)[:500]}") from e
    return _Canonical(tree=tree, sql=_render(tree, dialect), tables=tables)


def _render(node: exp.Expr, dialect: str) -> str:
    return node.sql(dialect=dialect, identify=True, comments=False)


def _identifier(name: str) -> exp.Identifier:
    return exp.Identifier(this=name, quoted=True)


def _normalize_identifiers(tree: exp.Expr, dialect: str) -> None:
    """Respell every identifier as the database looks it up, quoted, with the written-name prefix.

    Column names use the dialect's rule for columns; every other identifier (tables, schemas, aliases,
    qualifiers) uses its rule for tables, which is the stricter one where they differ.
    """
    for identifier in tree.find_all(exp.Identifier):
        is_column = isinstance(identifier.parent, exp.Column) and identifier.arg_key == "this"
        spelling = resolved_spelling(identifier.name, identifier.quoted, dialect, is_table=not is_column)
        identifier.set("this", _WRITTEN + (identifier.name.lower() if spelling is None else spelling))
        identifier.set("quoted", True)


def _leftmost_select(query: exp.Expr) -> exp.Expr:
    """The SELECT whose column names a query's output takes: the first branch of a set operation."""
    while isinstance(query, (exp.SetOperation, exp.Subquery)):
        query = query.this
    return query


class _Labeller:
    """Replaces alias names with labels, in place, for one parsed query."""

    def __init__(self, dialect: str):
        self.dialect = dialect
        self.counts: Counter[str] = Counter()
        self.bindings: dict[int, dict[str, _Binding]] = {}
        self.outputs: dict[int, _Outputs] = {}
        self.tables: set[tuple[str, ...]] = set()

    def run(self, tree: exp.Expr) -> frozenset[tuple[str, ...]]:
        """Relabel ``tree`` and return the physical tables it reads, as tuples of name parts."""
        scopes = traverse_scope(tree)
        # Read every scope's sources before any alias changes, since sqlglot finds sources by alias.
        sources = [(scope, list(scope.selected_sources.items())) for scope in scopes]
        # CTE body (and, for the self-reference of a recursive CTE, its first branch) -> label, column list.
        ctes: dict[int, tuple[str, bool]] = {}
        for scope in scopes:
            if scope.is_cte:
                label = self._label("cte")
                alias = cast(exp.TableAlias, cast(exp.CTE, scope.expression.parent).args["alias"])
                alias.set("this", _identifier(label))
                ctes[id(scope.expression)] = ctes[id(_leftmost_select(scope.expression))] = (
                    label,
                    bool(alias.columns),
                )
        for scope, items in sources:
            self.bindings[id(scope)] = {name: self._bind(node, source, ctes) for name, (node, source) in items}
        # traverse_scope lists inner scopes first, so a scope's sources are relabelled before it is.
        for scope in scopes:
            self._relabel_columns(scope)
        return frozenset(self.tables)

    def _label(self, base: str) -> str:
        self.counts[base] += 1
        return f"{_LABEL}{base}#{self.counts[base]}"

    def _bind(self, node: exp.Expr, source: exp.Table | Scope, ctes: dict[int, tuple[str, bool]]) -> _Binding:
        """Label one source of a scope and set its alias to the label."""
        traced: Scope | None = None
        if isinstance(source, exp.Table):
            parts = tuple(part.name for part in source.parts)
            if isinstance(source.this, exp.Identifier):
                self.tables.add(parts)
            label = self._label(".".join(parts))
            holder = node
        elif isinstance(node, exp.Table) and id(source.expression) in ctes:
            cte_label, has_column_list = ctes[id(source.expression)]
            node.set("this", _identifier(cte_label))
            label = self._label(cte_label)
            holder = node
            if not has_column_list:
                traced = source
        elif isinstance(node.parent, exp.Subquery):
            label = self._label("subquery")
            holder = node.parent
            traced = source
        else:
            return _Binding(label=None, scope=None)
        alias = holder.args.get("alias")
        if alias is None:
            holder.set("alias", exp.TableAlias(this=_identifier(label)))
        else:
            alias.set("this", _identifier(label))
            if alias.columns:
                traced = None
        return _Binding(label=label, scope=traced)

    def _lookup(self, scope: Scope, name: str) -> _Binding | None:
        """The source ``name`` refers to from ``scope``, looking outwards from correlated subqueries."""
        current = scope
        while True:
            binding = self.bindings[id(current)].get(name)
            if binding is not None or current.parent is None or current.scope_type not in _CORRELATED_SCOPES:
                return binding
            current = current.parent

    def _outputs_of(self, scope: Scope | None) -> _Outputs | None:
        return None if scope is None else self.outputs.get(id(_leftmost_select(scope.expression)))

    def _relabel_columns(self, scope: Scope) -> None:
        query = scope.expression
        order = query.args.get("order")
        # A bare name in ORDER BY refers to an output column first, so it is resolved after the outputs.
        bare_order = [
            o.this for o in (order.expressions if order else []) if isinstance(o.this, exp.Column) and not o.this.table
        ]
        bare_ids = {id(column) for column in bare_order}
        projections = query.expressions if isinstance(query, exp.Select) else []
        written = [projection.alias_or_name for projection in projections]
        for column in find_all_in_scope(query, exp.Column):
            if id(column) not in bare_ids:
                self._relabel_column(scope, column)
        if isinstance(query, exp.Select):
            self._label_outputs(query, written)
        outputs = self.outputs.get(id(_leftmost_select(query)))
        for column in bare_order:
            if outputs is not None and column.name in outputs.names:
                column.set("this", _identifier(outputs.names[column.name]))
            else:
                self._relabel_column(scope, column)

    def _relabel_column(self, scope: Scope, column: exp.Column) -> None:
        if column.args.get("db") or column.args.get("catalog"):
            return
        if column.table:
            binding = self._lookup(scope, column.table)
            if binding is None or binding.label is None:
                return
            column.set("table", _identifier(binding.label))
            candidates = [self._outputs_of(binding.scope)]
            complete_required = False
        else:
            candidates = [self._outputs_of(binding.scope) for binding in self.bindings[id(scope)].values()]
            complete_required = True
        known = [outputs for outputs in candidates if outputs is not None]
        if complete_required and (not known or len(known) < len(candidates) or not all(o.complete for o in known)):
            # An unqualified name can only be traced when every source's columns are known.
            return
        hits = [outputs.names[column.name] for outputs in known if column.name in outputs.names]
        if len(hits) == 1:
            column.set("this", _identifier(hits[0]))

    def _label_outputs(self, select: exp.Select, written: list[str]) -> None:
        """Label the column aliases of ``select`` and record its output names."""
        canonical = []
        named = []
        for projection in select.expressions:
            if isinstance(projection, exp.Alias):
                projection.set("alias", _identifier(self._label(_render(projection.this, self.dialect))))
            canonical.append(projection.alias_or_name)
            named.append(
                isinstance(projection, exp.Alias) or (isinstance(projection, exp.Column) and not projection.is_star)
            )
        counts = Counter(written)
        names = {
            name: new
            for name, new, is_named in zip(written, canonical, named, strict=True)
            if is_named and counts[name] == 1
        }
        self.outputs[id(select)] = _Outputs(names=names, complete=all(named))
