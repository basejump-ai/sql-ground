"""A small schema model (databases, schemas, tables, columns) and loaders for it.

Names are matched case-insensitively when a query is checked. Mark an identifier ``case_sensitive: true`` when
the database only accepts its exact spelling (for example a Postgres column created as ``"Region"``), or
``case_sensitive: false`` when it does not. Left unset, the checks infer it from the spelling where the dialect
makes that safe (see :func:`sql_guardrails.quoting.exact_spelling`).

Three ways to build a :class:`Schema`:

* :meth:`Schema.from_dict` or :func:`load_schema` with the native format described in the README;
* :func:`load_dbt_schema` with one or more dbt ``schema.yml`` files;
* constructing :class:`Table` and :class:`Column` objects directly.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from sql_guardrails.errors import SchemaError

__all__ = ["Column", "Schema", "Table", "load_dbt_schema", "load_schema"]


@dataclass(frozen=True)
class Column:
    """A column.

    Attributes:
        name: The column name as the database stores it.
        type: The column type as text (for example ``varchar(20)``), or None if unknown.
        values: The complete set of values the column can hold, if known. Used to ground string literals
            that a query compares against this column. None means unknown, which skips grounding.
        case_sensitive: True when the database only accepts this exact spelling of the name, False when it
            does not, None when the schema does not say (auto-quoting then infers it from the spelling).
        description: Free text, not used by the checks.
    """

    name: str
    type: str | None = None
    values: tuple[Any, ...] | None = None
    case_sensitive: bool | None = None
    description: str | None = None


@dataclass(frozen=True)
class Table:
    """A table or view.

    Attributes:
        name: The table name as the database stores it.
        columns: The table's columns.
        schema: The schema (namespace) the table is in, or None.
        database: The database or catalog the schema is in, or None.
        case_sensitive: True when the database only accepts this exact spelling of the table name, False when
            it does not, None when the schema does not say.
    """

    name: str
    columns: tuple[Column, ...] = ()
    schema: str | None = None
    database: str | None = None
    case_sensitive: bool | None = None

    @property
    def qualified_name(self) -> str:
        return ".".join(part for part in (self.database, self.schema, self.name) if part)

    def column(self, name: str) -> Column | None:
        """Return the column whose name matches ``name`` case-insensitively."""
        folded = name.casefold()
        for column in self.columns:
            if column.name.casefold() == folded:
                return column
        return None


@dataclass(frozen=True)
class Schema:
    """The tables a query may use.

    Attributes:
        tables: All known tables.
        default_schema: If set, a table named without a schema in a query is looked up only in this schema (and
            among tables that have no schema). If None, an unqualified name matches a table in any schema as
            long as exactly one table has that name.
    """

    tables: tuple[Table, ...] = ()
    default_schema: str | None = None
    _index: dict[str, list[Table]] = field(default_factory=dict, init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        for table in self.tables:
            self._index.setdefault(table.name.casefold(), []).append(table)

    def find_tables(self, name: str, schema: str | None = None, database: str | None = None) -> list[Table]:
        """Return every table that a reference ``[database.][schema.]name`` could mean, matching names
        case-insensitively."""
        matches = list(self._index.get(name.casefold(), []))
        if database is not None:
            folded = database.casefold()
            matches = [t for t in matches if t.database is None or t.database.casefold() == folded]
        if schema is not None:
            folded = schema.casefold()
            matches = [t for t in matches if t.schema is not None and t.schema.casefold() == folded]
        elif self.default_schema is not None:
            folded = self.default_schema.casefold()
            matches = [t for t in matches if t.schema is None or t.schema.casefold() == folded]
        return matches

    def table(self, name: str, schema: str | None = None, database: str | None = None) -> Table | None:
        """Return the single table a reference means, or None if there is no match or more than one."""
        matches = self.find_tables(name, schema=schema, database=database)
        return matches[0] if len(matches) == 1 else None

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> Schema:
        """Build a schema from the native format (see the README)."""
        return _parse_native(data)

    @classmethod
    def from_yaml(cls, text: str) -> Schema:
        """Build a schema from native-format YAML text."""
        return _parse_native(_load_yaml_text(text, "<string>"))


# Native format


def load_schema(path: str | Path) -> Schema:
    """Load a native-format YAML schema file."""
    path = Path(path)
    return _parse_native(_load_yaml_text(path.read_text(encoding="utf-8"), str(path)))


def _load_yaml_text(text: str, source: str) -> Any:
    try:
        return yaml.safe_load(text)
    except yaml.YAMLError as e:
        raise SchemaError(f"{source} is not valid YAML: {e}") from e


_COLUMN_KEYS = {"type", "values", "case_sensitive", "description"}
_TABLE_KEYS = {"columns", "case_sensitive", "description"}


def _mapping(value: Any, where: str) -> Mapping[str, Any]:
    if value is None:
        return {}
    if not isinstance(value, Mapping):
        raise SchemaError(f"{where} must be a mapping, got {type(value).__name__}.")
    return value


def _check_keys(value: Mapping[str, Any], allowed: set[str], where: str) -> None:
    unknown = set(value) - allowed
    if unknown:
        raise SchemaError(f"{where} has unknown keys: {', '.join(sorted(map(str, unknown)))}.")


def _parse_column(name: Any, spec: Any, where: str) -> Column:
    if spec is None:
        return Column(name=str(name))
    if isinstance(spec, str):
        return Column(name=str(name), type=spec)
    spec = _mapping(spec, where)
    _check_keys(spec, _COLUMN_KEYS, where)
    values = spec.get("values")
    if values is not None and (isinstance(values, str) or not isinstance(values, Sequence)):
        raise SchemaError(f"{where}.values must be a list.")
    case_sensitive = _flag(spec, where)
    return Column(
        name=str(name),
        type=None if spec.get("type") is None else str(spec["type"]),
        values=None if values is None else tuple(values),
        case_sensitive=case_sensitive,
        description=spec.get("description"),
    )


def _flag(spec: Mapping[str, Any], where: str) -> bool | None:
    value = spec.get("case_sensitive")
    if value is not None and not isinstance(value, bool):
        raise SchemaError(f"{where}.case_sensitive must be true or false.")
    return value


def _parse_tables(
    data: Any, where: str, schema: str | None, database: str | None, default_case_sensitive: bool | None
) -> list[Table]:
    tables = []
    for table_name, table_spec in _mapping(data, where).items():
        table_where = f"{where}.{table_name}"
        table_spec = _mapping(table_spec, table_where)
        _check_keys(table_spec, _TABLE_KEYS, table_where)
        case_sensitive = _flag(table_spec, table_where)
        columns = tuple(
            _parse_column(col_name, col_spec, f"{table_where}.columns.{col_name}")
            for col_name, col_spec in _mapping(table_spec.get("columns"), f"{table_where}.columns").items()
        )
        tables.append(
            Table(
                name=str(table_name),
                columns=columns,
                schema=schema,
                database=database,
                case_sensitive=default_case_sensitive if case_sensitive is None else case_sensitive,
            )
        )
    return tables


def _parse_schemas(data: Any, where: str, database: str | None) -> list[Table]:
    tables = []
    for schema_name, schema_spec in _mapping(data, where).items():
        schema_where = f"{where}.{schema_name}"
        schema_spec = _mapping(schema_spec, schema_where)
        _check_keys(schema_spec, {"tables", "case_sensitive"}, schema_where)
        tables.extend(
            _parse_tables(
                schema_spec.get("tables"),
                f"{schema_where}.tables",
                schema=str(schema_name),
                database=database,
                default_case_sensitive=_flag(schema_spec, schema_where),
            )
        )
    return tables


def _parse_native(data: Any) -> Schema:
    data = _mapping(data, "schema")
    _check_keys(data, {"version", "default_schema", "databases", "schemas", "tables"}, "schema")
    version = data.get("version", 1)
    if version != 1:
        raise SchemaError(f"Unsupported schema version {version!r}; only version 1 is supported.")
    tables: list[Table] = []
    for db_name, db_spec in _mapping(data.get("databases"), "databases").items():
        db_spec = _mapping(db_spec, f"databases.{db_name}")
        _check_keys(db_spec, {"schemas"}, f"databases.{db_name}")
        tables.extend(_parse_schemas(db_spec.get("schemas"), f"databases.{db_name}.schemas", str(db_name)))
    tables.extend(_parse_schemas(data.get("schemas"), "schemas", None))
    tables.extend(_parse_tables(data.get("tables"), "tables", None, None, None))
    default_schema = data.get("default_schema")
    return Schema(tables=tuple(tables), default_schema=None if default_schema is None else str(default_schema))


# dbt


def load_dbt_schema(
    paths: str | Path | Iterable[str | Path],
    schema: str | None = None,
    database: str | None = None,
    default_schema: str | None = None,
) -> Schema:
    """Build a schema from dbt ``schema.yml`` files.

    Reads ``models`` and ``sources``:

    * each model becomes a table named after the model (or its ``config.alias``) in ``schema``/``database``
      as passed here, because dbt decides a model's real schema at run time from the target and
      ``generate_schema_name``;
    * each source table becomes a table in the source's ``schema`` (default: the source name) and
      ``database``, named by its ``identifier`` if set;
    * ``columns`` become columns, with ``data_type`` as the type and ``quote`` as ``case_sensitive`` (unset when
      ``quote`` is not given);
    * an ``accepted_values`` test (under ``tests`` or ``data_tests``, with ``values`` directly or under
      ``arguments``) becomes the column's known values.

    Anything else in the files (macros, Jinja, other tests, ``dbt_project.yml`` settings) is ignored.
    """
    if isinstance(paths, (str, Path)):
        paths = [paths]
    tables: list[Table] = []
    for path in paths:
        path = Path(path)
        data = _mapping(_load_yaml_text(path.read_text(encoding="utf-8"), str(path)), str(path))
        for model in _list(data.get("models"), f"{path}: models"):
            config = _mapping(model.get("config"), f"{path}: model config")
            name = config.get("alias") or model.get("name")
            if not name:
                raise SchemaError(f"{path}: a model has no name.")
            tables.append(
                Table(
                    name=str(name),
                    columns=_dbt_columns(model.get("columns"), f"{path}: model {name}"),
                    schema=schema,
                    database=database,
                )
            )
        for source in _list(data.get("sources"), f"{path}: sources"):
            source_name = source.get("name")
            if not source_name:
                raise SchemaError(f"{path}: a source has no name.")
            source_schema = source.get("schema") or source_name
            for table in _list(source.get("tables"), f"{path}: source {source_name} tables"):
                table_name = table.get("identifier") or table.get("name")
                if not table_name:
                    raise SchemaError(f"{path}: a table in source {source_name} has no name.")
                tables.append(
                    Table(
                        name=str(table_name),
                        columns=_dbt_columns(table.get("columns"), f"{path}: source {source_name}.{table_name}"),
                        schema=str(source_schema),
                        database=None if source.get("database") is None else str(source.get("database")),
                        case_sensitive=_optional_bool(
                            _mapping(table.get("quoting"), f"{path}: quoting").get("identifier")
                        ),
                    )
                )
    return Schema(tables=tuple(tables), default_schema=default_schema)


def _optional_bool(value: Any) -> bool | None:
    return None if value is None else bool(value)


def _list(value: Any, where: str) -> list[Mapping[str, Any]]:
    if value is None:
        return []
    if not isinstance(value, list) or not all(isinstance(item, Mapping) for item in value):
        raise SchemaError(f"{where} must be a list of mappings.")
    return value


def _dbt_columns(value: Any, where: str) -> tuple[Column, ...]:
    columns = []
    for col in _list(value, f"{where} columns"):
        name = col.get("name")
        if not name:
            raise SchemaError(f"{where}: a column has no name.")
        values: tuple[Any, ...] | None = None
        for test in list(col.get("tests") or []) + list(col.get("data_tests") or []):
            if isinstance(test, Mapping) and "accepted_values" in test:
                spec = _mapping(test["accepted_values"], f"{where}.{name} accepted_values")
                found = spec.get("values")
                if found is None:
                    found = _mapping(spec.get("arguments"), f"{where}.{name} accepted_values.arguments").get("values")
                if isinstance(found, list):
                    values = tuple(found) if values is None else values + tuple(found)
        columns.append(
            Column(
                name=str(name),
                type=None if col.get("data_type") is None else str(col["data_type"]),
                values=values,
                case_sensitive=_optional_bool(col.get("quote")),
                description=col.get("description"),
            )
        )
    return tuple(columns)
