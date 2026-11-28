# sql-guardrails

Check the SQL an LLM writes before you run it.

If you are building a text-to-SQL agent, the model's SQL fails in predictable ways. It filters on values that
are not in the data (`region = 'California'` when the column holds `CA`), so the query runs, returns nothing,
and the agent reports "no results". It writes a `DELETE` inside a CTE, or two statements where you expected one.
It invents columns, mixes up tables and drops the quotes a case-sensitive identifier needs. `sql-guardrails`
catches these statically, from the SQL text and a description of your schema, and returns feedback worded so you
can hand it straight back to the model for another attempt.

What it does, most useful first:

- **Value grounding.** Every string literal compared with a column (`=`, `IN`, `LIKE`, through CTEs, subqueries
  and `LOWER()`) is checked against that column's known values, with suggestions: `'California'` → `'CA'`,
  `'calif'` → `'California'`, `'canceled'` → `'cancelled'`. Known values come from your schema file or from a
  callback that queries your own database.
- **Read-only enforcement.** Exactly one SELECT-style statement, with no write, DDL or session-changing operation
  anywhere in the tree (including data-modifying CTEs and `SELECT ... INTO`), no MySQL executable comments, and
  no calls to a denylist of built-ins that run SQL or change server state. Anything that does not parse is
  rejected.
- **Predicate-level lineage.** For every column reference: the physical `schema.table.column` it comes from
  (through aliases, CTEs, subqueries, `UNION` branches and expression aliases), where it is used, and for
  comparisons the operator, literal values, casts and wrapping functions.
- **Existence checks.** Unknown tables and columns (with close-match suggestions), ambiguous columns, and
  identifier-case problems in dialects that care.

It never connects to a database and has no LLM client. Runtime dependencies are
[sqlglot](https://github.com/tobymao/sqlglot) and PyYAML.

## Install

The package is not on PyPI yet. Install it from a checkout:

```bash
pip install .
```

Python 3.10 or newer. Tested with sqlglot 30.35.0 (the dependency is pinned to `>=30.35,<31`, because sqlglot's
optimizer internals change between major versions).

## Quick start

```python
from sql_guardrails import Schema, check

schema = Schema.from_dict(
    {
        "schemas": {
            "sales": {
                "tables": {
                    "orders": {
                        "columns": {
                            "id": "integer",
                            "region": {"type": "varchar(2)", "values": ["CA", "TX", "NY"]},
                            "status": {"type": "text", "values": ["open", "shipped", "cancelled"]},
                            "amount": "numeric",
                        }
                    }
                }
            }
        }
    }
)

sql = "SELECT SUM(amount) FROM sales.orders WHERE region = 'California' AND status = 'canceled'"
result = check(sql, dialect="postgres", schema=schema)
print(result.ok)
print(result.feedback())
```

```text
False
The SQL query has 2 problems. Fix every one and write the whole query again.
- In WHERE, `sales.orders.region` is compared with 'California', which is not one of its values, so the query will return no rows for it. For 'California' did you mean 'CA'? Its values are: 'CA', 'TX', 'NY'.
- In WHERE, `sales.orders.status` is compared with 'canceled', which is not one of its values, so the query will return no rows for it. For 'canceled' did you mean 'cancelled'? Its values are: 'open', 'shipped', 'cancelled'.
```

`check()` runs the security policies first and stops there if any fail; otherwise, when a schema is given, it
runs validation. `Guardrails(dialect, schema, ...)` holds the same settings for repeated use. Every result is a
`CheckResult` with `ok`, `issues`, `errors`, `warnings`, `lineage`, `feedback()` and `raise_for_issues()`.

In an agent loop:

```python
from sql_guardrails import Guardrails, Schema

guard = Guardrails("postgres", Schema.from_dict({"tables": {"t": {"columns": {"x": "text"}}}}))


def run_tool(sql: str) -> str:
    result = guard.check(sql)
    if not result.ok:
        return result.feedback()  # send this back to the model as the tool result
    return "...run the query here, with a read-only database role..."


print(run_tool("SELECT y FROM t"))
```

```text
The SQL query has 1 problem. Fix every one and write the whole query again.
- Column `y` in the SELECT list does not exist in table `t`. Use only columns that exist.
```

## `sql_guardrails.security`

Needs only the SQL and a dialect, no schema.

```python
from sql_guardrails import ReadOnlySQLError
from sql_guardrails.security import ensure_read_only

queries = [
    "SELECT id FROM sales.orders WHERE amount > 10",
    "WITH d AS (DELETE FROM sales.orders RETURNING *) SELECT * FROM d",
    "SELECT 1; DROP TABLE sales.orders",
    "SELECT pg_sleep(600)",
]
for sql in queries:
    try:
        ensure_read_only(sql, "postgres", extra_denied_functions=["pg_sleep"])
        print("allowed  ", sql)
    except ReadOnlySQLError as e:
        print("rejected ", sql, "->", e.code)

try:
    ensure_read_only("DROP TABLE sales.orders", "postgres")
except ReadOnlySQLError as e:
    print(e)
```

```text
allowed   SELECT id FROM sales.orders WHERE amount > 10
rejected  WITH d AS (DELETE FROM sales.orders RETURNING *) SELECT * FROM d -> forbidden_operation
rejected  SELECT 1; DROP TABLE sales.orders -> multiple_statements
rejected  SELECT pg_sleep(600) -> denied_function
Only a single read-only query can be run: one SELECT statement, optionally with CTEs or UNION/INTERSECT/EXCEPT. The statement is not a SELECT query (it parsed as DROP). Rewrite it as one SELECT statement that only reads data.
```

- `ensure_read_only(sql, dialect, *, extra_denied_functions=(), denied_functions=None)` raises
  `ReadOnlySQLError` (with `.code` and `.reason`) or returns the parsed sqlglot statement.
  `denied_functions` replaces the default list `DEFAULT_DENIED_FUNCTIONS`; `extra_denied_functions` adds to it.
  Names are matched case-insensitively, also when schema-qualified.
- `check_security(sql, dialect, policies=None)` returns a `CheckResult`. A policy is any object with
  `check(sql, dialect) -> list[Issue]`; the default is `[ReadOnlyPolicy()]`. That is the extension point for
  further rules, such as table allow-lists built on the lineage module.

Rejected: more than one statement, empty input, anything that does not parse, any root that is not a
`SELECT`/set operation, and any of these anywhere in the tree: `INSERT`, `UPDATE`, `DELETE`, `MERGE`, `COPY`,
DDL, `TRUNCATE`, `COMMENT`, `GRANT`/`REVOKE`, `SELECT ... INTO`, `FOR UPDATE`/`FOR SHARE`, `SET`, `USE`,
transactions, `CALL`/`EXEC`, `SHOW`, `DESCRIBE`, `EXPLAIN`, `ANALYZE`, `VACUUM`, `VALUES` as a statement,
`PRAGMA`, `KILL`, `PUT`/`GET`, `UNLOAD`, and anything else sqlglot can only parse as an opaque command.
`SHOW`, `DESCRIBE` and `EXPLAIN` are rejected on purpose: they are not data queries, `EXPLAIN ANALYZE` executes
its statement, and an agent can be given the schema another way.

The default denylist covers functions that run SQL from a string (`dblink`, `openquery`, `openrowset`,
`query_to_xml`, ...), change server or session state (`setval`, `nextval`, `set_config`,
`pg_terminate_backend`, Snowflake `system$cancel_*`/`system$abort_*`, ...), or read server files
(`pg_read_file`, `pg_ls_dir`, MySQL `load_file`, ...). See `DEFAULT_DENIED_FUNCTIONS` for the full list.

## `sql_guardrails.lineage`

```python
from sql_guardrails.lineage import analyze

sql = """
WITH s AS (SELECT region AS r, amount FROM sales.orders)
SELECT SUM(amount) FROM s WHERE LOWER(r) IN ('calif', 'texas')
"""
lineage = analyze(sql, dialect="postgres")
for ref in lineage.filters():
    print(ref.sql, ref.usage.value, [source.qualified_name for source in ref.sources])
    print(ref.predicate)
```

```text
r where ['sales.orders.region']
Predicate(operator='IN', values=('calif', 'texas'), negated=False, functions=('LOWER',), casts=(), sql="LOWER(r) IN ('calif', 'texas')", has_subquery=False)
```

`analyze(sql, dialect, schema=None)` returns a `QueryLineage` with:

- `columns`: a `ColumnReference` per column reference: `name` and `sql` as written, `usage` (`projection`,
  `where`, `having`, `join`, `group_by`, `order_by`, `qualify`, `other`), `sources` (`SourceColumn`s with
  `database`, `schema`, `table`, `column` and `direct`), `predicate`, and `unresolved` (`None`, `"ambiguous"`,
  `"not_found"` or `"untraceable"`).
- `tables`: the physical tables named (CTE names excluded), with alias and schema matches.
- `stars`: `*` projections that could not be expanded.
- `filters()`: references compared in `WHERE`, `HAVING`, `JOIN ... ON` or `QUALIFY`; `source_columns()`: every
  distinct physical column read.

`SourceColumn.direct` is True when values pass through unchanged (aliases, CTEs, subqueries, `UNION` branches,
`MIN`/`MAX`) and False when an expression sits in between (`CASE`, `CONCAT`, `SUM`, arithmetic). A predicate
lists `functions` innermost first, so `LOWER(TRIM(x))` gives `("TRIM", "LOWER")`; casts are in `casts`.
A predicate's `sql` is rendered by sqlglot from the parsed query, so it can differ in formatting from the
original text.

How it works: identifiers are case-folded (keeping their original spelling), tables are matched to the schema,
and sqlglot's own optimizer does the structural work: `qualify` qualifies columns, expands alias references
and, with a schema, expands `*`; `optimizer.scope` builds the scopes; `sqlglot.lineage` traces references into
CTEs, subqueries and set operations. The library adds what sqlglot does not do: resolving unqualified columns
that `qualify` leaves alone (to the only source in scope, or by schema lookup, which also detects ambiguity),
the `direct` flag, and predicate and literal extraction. Without a schema, a `*` over a single table is still
traced by name; a `*` over a join is not.

## `sql_guardrails.validate`

```python
from sql_guardrails import Schema
from sql_guardrails.validate import validate

schema = Schema.from_dict(
    {
        "schemas": {
            "sales": {
                "tables": {
                    "orders": {"columns": {"id": "integer", "customer_id": "integer", "amount": "numeric"}},
                    "customers": {
                        "columns": {
                            "id": "integer",
                            "state": {"type": "text", "values": ["California", "Texas", "New York"]},
                        }
                    },
                }
            }
        }
    }
)

sql = """
SELECT id, SUM(o.amont)
FROM sales.orders o JOIN sales.customer c ON o.customer_id = c.id
WHERE c.state = 'calif'
GROUP BY id
"""
print("First attempt:")
for issue in validate(sql, "postgres", schema).issues:
    print(" ", issue.code.value, issue.identifier, issue.suggestions)

print("With the table name fixed:")
result = validate(sql.replace("sales.customer ", "sales.customers "), "postgres", schema)
for issue in result.issues:
    print(" ", issue.code.value, issue.identifier, issue.suggestions)
print(result.feedback())
```

```text
First attempt:
  unknown_table sales.customer ('sales.customers', 'sales.orders')
  unknown_column sales.orders.amont ('amount',)
With the table name fixed:
  ambiguous_column id ('o.id', 'c.id')
  unknown_column sales.orders.amont ('amount',)
  ambiguous_column id ('o.id', 'c.id')
  unknown_value sales.customers.state ('California',)
The SQL query has 4 problems. Fix every one and write the whole query again.
- Column `id` in the SELECT list is ambiguous: more than one table in the FROM clause has it. Qualify it with a table alias, for example `o.id` or `c.id`.
- Column `o.amont` in the SELECT list does not exist in table `sales.orders`. Did you mean `amount`? Use only columns that exist.
- Column `id` in GROUP BY is ambiguous: more than one table in the FROM clause has it. Qualify it with a table alias, for example `o.id` or `c.id`.
- In WHERE, `sales.customers.state` is compared with 'calif', which is not one of its values, so the query will return no rows for it. For 'calif' did you mean 'California'? Its values are: 'California', 'Texas', 'New York'.
```

While a table is unknown, columns that might belong to it are not reported, to keep the feedback focused.

`validate(sql, dialect, schema, *, value_lookup=None, check_values=True, max_listed_values=50)` returns a
`CheckResult`. Each `Issue` has a `code`, a `message` written for the LLM, a `severity` (`error` or
`warning`; only errors make `ok` false), an `identifier`, a `location` (`SELECT`, `WHERE`, `JOIN`, `FROM`, ...)
and `suggestions`. A query that cannot be parsed or analysed gives an `unanalysable` error: it is never passed
silently.

| Code | Severity | Meaning |
| --- | --- | --- |
| `unanalysable` | error | The SQL could not be parsed or analysed |
| `unknown_table` / `ambiguous_table` | error | No table, or several tables, match the name |
| `unknown_column` / `ambiguous_column` | error | No source, or several sources, have the column |
| `identifier_case` | error | A case-sensitive identifier is spelled so the database would not find it |
| `unknown_value` | error | A literal compared with a column is not among its known values |
| `unresolved_column` | warning | A reference could not be traced to a table (for example `VALUES`, `UNNEST`) |
| `value_lookup_failed` | warning | The value callback raised; that column was not grounded |

Security issues use `parse_error`, `empty_query`, `multiple_statements`, `not_a_query`, `forbidden_operation`,
`executable_comment` and `denied_function`.

### How value grounding decides

- **Which comparisons.** `=`, `!=`/`<>`, `IN` and `NOT IN` need an exact match. `LIKE` and `ILIKE` patterns
  must match at least one known value (`%`, `_`, backslash escapes). Range comparisons, `BETWEEN`, `IS`,
  `SIMILAR TO`, regular expressions, `= ANY(ARRAY[...])`, `LIKE ANY` and row-value `IN` are not checked.
  Literals in a `CASE WHEN` condition are checked like any other comparison.
- **Negation.** A value that does not exist in `!=` or `NOT IN` is reported too, as a condition that excludes
  nothing.
- **Case-insensitive comparisons.** `LOWER`, `UPPER`, `TRIM`, `LTRIM` and `RTRIM` around the column are applied
  to the known values first, so `LOWER(status) = 'Open'` is reported (it can never match) with the suggestion
  `'open'`. `ILIKE` ignores case. In `mysql` and `tsql`, whose default collations are case-insensitive, all
  comparisons ignore case; elsewhere they are case-sensitive.
- **Other functions and expressions.** Any other function around the column (`COALESCE`, `SUBSTRING`,
  `CONCAT`, ...), or a comparison with an expression alias (a `CASE` in a CTE, say), skips the check.
- **Casts.** A cast to a text type is ignored; a cast to anything else skips the check.
- **Column types.** Columns whose schema type is not a text type are skipped (numbers, dates). Columns with no
  type, or a user-defined type such as a Postgres enum, are checked. Only string literals are checked.
- **Set operations.** A literal compared with a `UNION` output must match the values of at least one branch.
- **No known values.** Skipped, never failed.

### Supplying values from your database

When the schema lists no values for a column, `value_lookup` is called with a `SourceColumn` and returns its
distinct values (or `None` for "unknown"). It is called at most once per column per check. If it raises, you get
a `value_lookup_failed` warning and the column is skipped.

```python
import sqlite3

from sql_guardrails import Schema
from sql_guardrails.lineage import SourceColumn
from sql_guardrails.validate import validate

# Stand-in for your own database.
db = sqlite3.connect(":memory:")
db.execute("CREATE TABLE leads (id INTEGER, country TEXT)")
db.executemany("INSERT INTO leads VALUES (?, ?)", [(1, "United States"), (2, "Canada"), (3, "Mexico")])

schema = Schema.from_dict({"tables": {"leads": {"columns": {"id": "integer", "country": "text"}}}})


def distinct_values(column: SourceColumn) -> list[str] | None:
    # Only look up columns from your own schema; the names are spelled as the schema spells them.
    table = schema.table(column.table, schema=column.schema)
    if table is None or table.column(column.column) is None:
        return None
    rows = db.execute(f'SELECT DISTINCT "{column.column}" FROM "{column.table}" LIMIT 1000')
    return [row[0] for row in rows]


result = validate("SELECT COUNT(*) FROM leads WHERE country = 'USA'", "sqlite", schema, value_lookup=distinct_values)
print(result.feedback())
```

```text
The SQL query has 1 problem. Fix every one and write the whole query again.
- In WHERE, `leads.country` is compared with 'USA', which is not one of its values, so the query will return no rows for it. Its values are: 'United States', 'Canada', 'Mexico'.
```

For high-cardinality columns, return a capped sample or `None`; with more than `max_listed_values` values the
message quotes a sample.

## Schema format

A YAML file (or the same structure as a Python dict for `Schema.from_dict`):

```yaml schema.yml
version: 1
default_schema: sales        # unqualified table names resolve here
schemas:
  sales:
    tables:
      orders:
        columns:
          id: integer                  # shorthand: just the type
          region:
            type: varchar(2)
            values: [CA, TX, NY]       # the complete set of values, used for grounding
          status:
            type: text
            values: [open, shipped, cancelled]
            description: Order lifecycle state
          amount: numeric(10, 2)
          note:                        # no type, no values
      customers:
        columns:
          id: integer
          State:
            type: text
            case_sensitive: true       # created as "State"; the database needs this exact spelling
tables:                                # tables with no schema
  audit_log:
    columns:
      event: text
```

```python
from sql_guardrails import Guardrails, load_schema

guard = Guardrails("postgres", load_schema("schema.yml"))
result = guard.check("SELECT state FROM customers WHERE state = 'Texas'")
print(result.feedback())
```

```text
The SQL query has 2 problems. Fix every one and write the whole query again.
- Column `state` in the SELECT list must be written as "State" (quoted, with exactly this capitalisation); as written the database looks for `state`.
- Column `state` in WHERE must be written as "State" (quoted, with exactly this capitalisation); as written the database looks for `state`.
```

- Top-level keys: `version` (1), `default_schema`, `schemas`, `tables` (tables with no schema) and `databases`
  (`databases: {warehouse: {schemas: {...}}}` for three-part names).
- A table has `columns` and optionally `case_sensitive`. A schema can set `case_sensitive` for all its tables.
- A column is `null`, a type string, or a mapping with `type`, `values`, `case_sensitive` and `description`.
- Names match case-insensitively. Mark an identifier `case_sensitive: true` when the database only accepts its
  exact spelling (for example created quoted with capitals in Postgres or Snowflake); then the validator checks
  how the dialect resolves the spelling in the query. Dialects that sqlglot treats as case-insensitive
  (`tsql`, `redshift`, `athena`, `duckdb`, and BigQuery and MySQL column names) never get case issues.
- Without `default_schema`, an unqualified table name matches a table in any schema if exactly one has that
  name; if several do, you get `ambiguous_table`.
- You can also build `Schema(tables=(Table(...), ...))` directly from `Table` and `Column` dataclasses.

## dbt

`load_dbt_schema(paths, schema=None, database=None, default_schema=None)` reads dbt `schema.yml` files:

```yaml models/schema.yml
version: 2
models:
  - name: stg_orders
    columns:
      - name: order_id
        data_type: integer
        tests: [unique, not_null]
      - name: status
        tests:
          - accepted_values:
              values: ['placed', 'shipped', 'completed', 'returned']
```

```python
from sql_guardrails import check, load_dbt_schema

schema = load_dbt_schema(["models/schema.yml"], schema="analytics")
print([table.qualified_name for table in schema.tables])
result = check("SELECT order_id FROM analytics.stg_orders WHERE status = 'complete'", "snowflake", schema)
print(result.feedback())
```

```text
['analytics.stg_orders']
The SQL query has 1 problem. Fix every one and write the whole query again.
- In WHERE, `analytics.stg_orders.status` is compared with 'complete', which is not one of its values, so the query will return no rows for it. For 'complete' did you mean 'completed'? Its values are: 'placed', 'shipped', 'completed', 'returned'.
```

What it reads: `models` (a table named by the model, or its `config.alias`) and `sources` (a table in the
source's `schema`, defaulting to the source name, and `database`, named by `identifier` if set); `columns` with
`data_type` and `quote: true` (case-sensitive); and `accepted_values` tests under `tests` or `data_tests`, with
`values` directly or under `arguments`, which become known values.

What it does not do: run dbt, read `dbt_project.yml`, `manifest.json` or `catalog.json`, render Jinja, or work
out a model's real schema. dbt picks that at run time from the target and `generate_schema_name`, so pass the
schema your models are built in as `schema=`; a model's `config.schema` is ignored. Columns not documented in
YAML are unknown to it, so a query using them gets `unknown_column`.

## Dialects

Any sqlglot dialect name is accepted. The test suite runs every module on `athena`, `bigquery`, `duckdb`,
`mysql`, `postgres`, `redshift`, `snowflake` and `tsql`. All eight work without special handling, with one
dialect rule to know: BigQuery requires `UNION ALL` or `UNION DISTINCT`, and sqlglot rejects a bare `UNION`
there, so such a query fails both the security check and analysis.

## Limits

Read these before relying on the library for safety.

- **The security check is a static check of SQL text.** It does not replace connecting with a database role
  that can only read. Use both: the role is the control, this check gives the model a clear message before the
  database refuses and stops obvious mistakes early.
- **A SELECT that calls a user-defined function can do anything.** `SELECT app.archive_orders()` passes,
  because nothing in the text says what the function does.
- **The function denylist is best-effort.** It lists well-known built-ins, not all of them. For example
  `pg_sleep`, MySQL `SLEEP` and `BENCHMARK`, and Snowflake `SYSTEM$WAIT` pass by default; add what matters to you
  with `extra_denied_functions`.
- **sqlglot and a database can tokenize edge cases differently.** The check sees the text as sqlglot reads it.
  Server settings it cannot see change how the same text reads: with Postgres `standard_conforming_strings=off`
  a backslash escapes a quote, and MySQL's `NO_BACKSLASH_ESCAPES` and `ANSI_QUOTES` modes change strings and
  identifiers. sqlglot fails closed on what it cannot tokenize, but where both tokenize successfully and
  differently, the check can be wrong. (These setting behaviours come from the databases' documentation; the
  test suite only pins what sqlglot does.)
- **Lineage gaps.** These are reported as `untraceable` (a warning in validation), never guessed:
  a `*` over a join when no schema is given; recursive CTEs (only partly traced); `VALUES`, `UNNEST` and table
  functions; `PIVOT` output columns. Paths into semi-structured columns (`payload:city`) are attributed to the
  top-level column and not grounded.
- **Grounding gaps.** Not checked: numeric literals, functions other than `LOWER`/`UPPER`/`TRIM`, expression
  aliases, `USING` join columns (sqlglot rewrites them as `COALESCE`), `= ANY(ARRAY[...])`, `LIKE ANY`,
  row-value `IN`, `SIMILAR TO` and regular expressions. Collation is assumed to be the dialect default.
- **Case checks need `case_sensitive`.** An identifier not marked case-sensitive is matched case-insensitively,
  so a quoted `"Region"` for a Postgres column named `region` is not reported, though Postgres would reject it.
  Two schema names that differ only by case (`Code` and `code` in one table) are treated as one; the first wins.
- **Suggestions are heuristics** (case-only differences, prefixes, word initials, then string similarity). They
  can miss, as in `'USA'` against `'United States'` above, or suggest the wrong value. Nothing here has been
  measured for accuracy on real LLM output.

## Development

```bash
python3 -m venv .venv
.venv/bin/pip install -e ".[dev]"
.venv/bin/pytest
.venv/bin/mypy
.venv/bin/ruff check .
.venv/bin/black --check .
```

The tests run offline and include `tests/test_readme.py`, which runs every Python example in this README and
compares the output with what is shown here. `tests/test_limits.py` pins the limits above, so a change that
lifts one shows up as a failing test.

The library was extracted from the SQL agent in [Basejump](https://github.com/Basejump-AI/Basejump).

## License

MIT. See [LICENSE](LICENSE).
