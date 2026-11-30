"""Foreign-key diagrams of a table or a whole schema.

Kept free of Textual imports (see AGENTS.md, "Import hygiene"): it only talks to
a HarlequinConnection through `execute()`, with one query flavour per dialect.

A connection that wraps others can define `relationship_source(item)`, returning
the (connection, adapter_name) that owns the item.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Callable, Mapping

if TYPE_CHECKING:
    from harlequin.adapter import HarlequinConnection
    from harlequin.catalog import CatalogItem

# type labels that the bundled and common adapters give to relations and schemas
RELATION_TYPE_LABELS = frozenset({"t", "v", "mv", "tmp", "f", "et"})
SCHEMA_TYPE_LABELS = frozenset({"sch", "db"})


class RelationshipsNotSupported(Exception):
    """The connection's dialect has no known way to list foreign keys."""


@dataclass
class Column:
    name: str
    type: str = ""
    is_pk: bool = False
    is_fk: bool = False


@dataclass
class ForeignKey:
    name: str
    from_schema: str
    from_table: str
    from_columns: list[str]
    to_schema: str
    to_table: str
    to_columns: list[str]


@dataclass
class DiagramTable:
    schema: str
    name: str
    columns: list[Column] = field(default_factory=list)

    @property
    def key(self) -> tuple[str, str]:
        return (self.schema, self.name)


@dataclass
class Diagram:
    title: str
    dialect: str
    database: str | None
    tables: list[DiagramTable]
    foreign_keys: list[ForeignKey]
    focus: tuple[str, str] | None = None


@dataclass(frozen=True)
class TableRef:
    database: str | None
    schema: str | None
    table: str


@dataclass(frozen=True)
class SchemaRef:
    database: str | None
    schema: str | None


# ---------------------------------------------------------------- identifiers

_IDENT = re.compile(
    r'"((?:[^"]|"")*)"|`((?:[^`]|``)*)`|\[((?:[^\]]|\]\])*)\]|([^."`\[\]]+)'
)


def split_identifier(qualified: str) -> list[str]:
    """Splits '"db"."schema"."t"', '`schema`.`t`' or '[db].[s].[t]' into parts."""
    parts: list[str] = []
    for match in _IDENT.finditer(qualified):
        double_quoted, backticked, bracketed, bare = match.groups()
        if double_quoted is not None:
            parts.append(double_quoted.replace('""', '"'))
        elif backticked is not None:
            parts.append(backticked.replace("``", "`"))
        elif bracketed is not None:
            parts.append(bracketed.replace("]]", "]"))
        elif bare is not None and bare.strip():
            parts.append(bare.strip())
    return parts


def table_ref(item: "CatalogItem") -> TableRef:
    parts = split_identifier(item.qualified_identifier) or [item.label]
    if len(parts) >= 3:
        return TableRef(parts[-3], parts[-2], parts[-1])
    if len(parts) == 2:
        return TableRef(None, parts[0], parts[1])
    return TableRef(None, None, parts[0])


def schema_ref(item: "CatalogItem", dialect: str) -> SchemaRef:
    """A schema node, or a database node (whose schemas are all drawn), as a ref.

    MySQL and SQLite call their schemas databases, so their "db" nodes are schemas.
    """
    parts = split_identifier(item.qualified_identifier) or [item.label]
    if item.type_label == "db" and dialect not in ("mysql", "sqlite"):
        return SchemaRef(parts[-1], None)
    if len(parts) >= 2:
        return SchemaRef(parts[-2], parts[-1])
    return SchemaRef(None, parts[-1])


def quote(dialect: str, *names: str | None) -> str:
    def quote_one(name: str) -> str:
        if dialect == "mysql":
            return "`" + name.replace("`", "``") + "`"
        if dialect == "mssql":
            return "[" + name.replace("]", "]]") + "]"
        return '"' + name.replace('"', '""') + '"'

    return ".".join(quote_one(name) for name in names if name)


def _lit(value: str | None) -> str:
    return "'" + (value or "").replace("'", "''") + "'"


# ---------------------------------------------------------------- dialects

_ADAPTER_DIALECTS = {
    "postgres": "postgres",
    "postgresql": "postgres",
    "redshift": "postgres",
    "mysql": "mysql",
    "mariadb": "mysql",
    "odbc": "mssql",
    "sqlserver": "mssql",
    "mssql": "mssql",
    "duckdb": "duckdb",
    "sqlite": "sqlite",
}


def dialect_for(
    adapter_name: str | None, connection: "HarlequinConnection | None" = None
) -> str:
    """The SQL flavour to use; falls back to the connection's package name
    (e.g. harlequin_duckdb) when the adapter name is unknown."""
    dialect = _ADAPTER_DIALECTS.get((adapter_name or "").lower())
    if dialect is None and connection is not None:
        package = type(connection).__module__.split(".")[0]
        dialect = _ADAPTER_DIALECTS.get(package.removeprefix("harlequin_"))
    return dialect or "generic"


def _rows(conn: "HarlequinConnection", query: str) -> list[tuple[Any, ...]]:
    """Runs query and returns its rows as tuples, whatever shape the cursor uses."""
    cur = conn.execute(query)
    if cur is None:
        return []
    data: Any = cur.fetchall()
    if data is None:
        return []
    if hasattr(data, "num_rows") and hasattr(data, "columns"):  # pyarrow.Table
        return list(zip(*(column.to_pylist() for column in data.columns), strict=True))
    if isinstance(data, Mapping):
        return list(zip(*data.values(), strict=True))
    return [tuple(row) for row in data]


def _csv(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, (list, tuple)):
        return [str(v) for v in value]
    return [v for v in str(value).split(",") if v]


def _fk(row: tuple[Any, ...]) -> ForeignKey:
    name, from_schema, from_table, from_cols, to_schema, to_table, to_cols = row
    return ForeignKey(
        name=str(name or ""),
        from_schema=str(from_schema or ""),
        from_table=str(from_table),
        from_columns=_csv(from_cols),
        to_schema=str(to_schema or ""),
        to_table=str(to_table),
        to_columns=_csv(to_cols),
    )


# A ColumnRow is (schema, table, column, type, is_pk).
ColumnRow = tuple[str, str, str, str, bool]


@dataclass(frozen=True)
class Scope:
    """What to read: one schema (or every user schema), optionally one table's FKs."""

    database: str | None
    schema: str | None
    table: str | None = None


def _side(scope: Scope, schema_col: str, table_col: str) -> str:
    condition = f"{schema_col} = {_lit(scope.schema)}" if scope.schema else "1 = 1"
    if scope.table is not None:
        condition += f" and {table_col} = {_lit(scope.table)}"
    return condition


# --- postgres

_PG_SYSTEM = (
    "nspname not in ('pg_catalog', 'information_schema') "
    "and nspname not like 'pg\\_toast%' and nspname not like 'pg\\_temp%'"
)


def _pg_check_database(conn: "HarlequinConnection", database: str | None) -> None:
    if not database:
        return
    current = _rows(conn, "select current_database()")
    if current and current[0][0] != database:
        raise RelationshipsNotSupported(
            f"Connected to database {current[0][0]!r}; "
            f"diagrams of {database!r} need a connection to it."
        )


def _postgres_columns(conn: "HarlequinConnection", scope: Scope) -> list[ColumnRow]:
    _pg_check_database(conn, scope.database)
    schema_filter = (
        f"n.nspname = {_lit(scope.schema)}" if scope.schema else f"n.{_PG_SYSTEM}"
    )
    rows = _rows(
        conn,
        f"""
        select n.nspname, c.relname, a.attname, format_type(a.atttypid, a.atttypmod),
               coalesce(a.attnum = any(i.indkey), false)
        from pg_class c
        join pg_namespace n on n.oid = c.relnamespace
        join pg_attribute a
          on a.attrelid = c.oid and a.attnum > 0 and not a.attisdropped
        left join pg_index i on i.indrelid = c.oid and i.indisprimary
        where c.relkind in ('r', 'p', 'v', 'm', 'f') and {schema_filter}
        order by n.nspname, c.relname, a.attnum
        """,
    )
    return [(str(r[0]), str(r[1]), str(r[2]), str(r[3]), bool(r[4])) for r in rows]


def _postgres_fks(conn: "HarlequinConnection", scope: Scope) -> list[ForeignKey]:
    _pg_check_database(conn, scope.database)
    if scope.schema is None:
        where = f"n1.{_PG_SYSTEM}"
    else:
        where = (
            f"({_side(scope, 'n1.nspname', 'c1.relname')})"
            f" or ({_side(scope, 'n2.nspname', 'c2.relname')})"
        )
    rows = _rows(
        conn,
        f"""
        select con.conname, n1.nspname, c1.relname,
               (select string_agg(a.attname, ',' order by k.ord)
                  from unnest(con.conkey) with ordinality k(attnum, ord)
                  join pg_attribute a
                    on a.attrelid = con.conrelid and a.attnum = k.attnum),
               n2.nspname, c2.relname,
               (select string_agg(a.attname, ',' order by k.ord)
                  from unnest(con.confkey) with ordinality k(attnum, ord)
                  join pg_attribute a
                    on a.attrelid = con.confrelid and a.attnum = k.attnum)
        from pg_constraint con
        join pg_class c1 on c1.oid = con.conrelid
        join pg_namespace n1 on n1.oid = c1.relnamespace
        join pg_class c2 on c2.oid = con.confrelid
        join pg_namespace n2 on n2.oid = c2.relnamespace
        where con.contype = 'f' and ({where})
        order by c1.relname, con.conname
        """,
    )
    return [_fk(r) for r in rows]


# --- mysql

_MYSQL_SYSTEM = "('mysql', 'information_schema', 'performance_schema', 'sys')"


def _mysql_columns(conn: "HarlequinConnection", scope: Scope) -> list[ColumnRow]:
    schema = scope.schema or scope.database
    where = (
        f"table_schema = {_lit(schema)}"
        if schema
        else f"table_schema not in {_MYSQL_SYSTEM}"
    )
    rows = _rows(
        conn,
        f"""
        select table_schema, table_name, column_name, column_type, column_key = 'PRI'
        from information_schema.columns
        where {where}
        order by table_schema, table_name, ordinal_position
        """,
    )
    return [(str(r[0]), str(r[1]), str(r[2]), str(r[3]), bool(r[4])) for r in rows]


def _mysql_fks(conn: "HarlequinConnection", scope: Scope) -> list[ForeignKey]:
    schema = scope.schema or scope.database
    scope = Scope(scope.database, schema, scope.table)
    if schema is None:
        where = f"table_schema not in {_MYSQL_SYSTEM}"
    else:
        where = (
            f"({_side(scope, 'table_schema', 'table_name')}) or "
            f"({_side(scope, 'referenced_table_schema', 'referenced_table_name')})"
        )
    rows = _rows(
        conn,
        f"""
        select constraint_name, table_schema, table_name,
               group_concat(column_name order by ordinal_position),
               referenced_table_schema, referenced_table_name,
               group_concat(referenced_column_name order by ordinal_position)
        from information_schema.key_column_usage
        where referenced_table_name is not null and ({where})
        group by constraint_name, table_schema, table_name,
                 referenced_table_schema, referenced_table_name
        order by table_name, constraint_name
        """,
    )
    return [_fk(r) for r in rows]


# --- sql server

_MSSQL_SYSTEM = "('sys', 'INFORMATION_SCHEMA', 'guest')"


def _mssql_prefix(scope: Scope) -> str:
    return quote("mssql", scope.database) + "." if scope.database else ""


def _mssql_columns(conn: "HarlequinConnection", scope: Scope) -> list[ColumnRow]:
    db = _mssql_prefix(scope)
    where = (
        f"sc.name = {_lit(scope.schema)}"
        if scope.schema
        else f"sc.name not in {_MSSQL_SYSTEM} and sc.name not like 'db[_]%'"
    )
    rows = _rows(
        conn,
        f"""
        select sc.name, o.name, c.name, ty.name,
               case when exists (
                   select 1 from {db}sys.index_columns ic
                   join {db}sys.indexes i
                     on i.object_id = ic.object_id and i.index_id = ic.index_id
                   where i.is_primary_key = 1 and ic.object_id = c.object_id
                     and ic.column_id = c.column_id) then 1 else 0 end
        from {db}sys.columns c
        join {db}sys.objects o on o.object_id = c.object_id
        join {db}sys.schemas sc on sc.schema_id = o.schema_id
        join {db}sys.types ty on ty.user_type_id = c.user_type_id
        where o.type in ('U', 'V') and {where}
        order by sc.name, o.name, c.column_id
        """,
    )
    return [(str(r[0]), str(r[1]), str(r[2]), str(r[3]), bool(r[4])) for r in rows]


def _mssql_fks(conn: "HarlequinConnection", scope: Scope) -> list[ForeignKey]:
    db = _mssql_prefix(scope)
    if scope.schema is None:
        where = "1 = 1"
    else:
        where = (
            f"({_side(scope, 'sp.name', 'tp.name')})"
            f" or ({_side(scope, 'sr.name', 'tr.name')})"
        )
    rows = _rows(
        conn,
        f"""
        select fk.name, sp.name, tp.name,
               stuff((select ',' + cp.name
                      from {db}sys.foreign_key_columns x
                      join {db}sys.columns cp
                        on cp.object_id = x.parent_object_id
                       and cp.column_id = x.parent_column_id
                      where x.constraint_object_id = fk.object_id
                      order by x.constraint_column_id
                      for xml path('')), 1, 1, ''),
               sr.name, tr.name,
               stuff((select ',' + cr.name
                      from {db}sys.foreign_key_columns x
                      join {db}sys.columns cr
                        on cr.object_id = x.referenced_object_id
                       and cr.column_id = x.referenced_column_id
                      where x.constraint_object_id = fk.object_id
                      order by x.constraint_column_id
                      for xml path('')), 1, 1, '')
        from {db}sys.foreign_keys fk
        join {db}sys.tables tp on tp.object_id = fk.parent_object_id
        join {db}sys.schemas sp on sp.schema_id = tp.schema_id
        join {db}sys.tables tr on tr.object_id = fk.referenced_object_id
        join {db}sys.schemas sr on sr.schema_id = tr.schema_id
        where {where}
        order by tp.name, fk.name
        """,
    )
    return [_fk(r) for r in rows]


# --- duckdb


def _duckdb_where(scope: Scope, prefix: str = "") -> str:
    conditions = []
    if scope.database:
        conditions.append(f"{prefix}database_name = {_lit(scope.database)}")
    if scope.schema:
        conditions.append(f"{prefix}schema_name = {_lit(scope.schema)}")
    return " and ".join(conditions) or "1 = 1"


def _duckdb_columns(conn: "HarlequinConnection", scope: Scope) -> list[ColumnRow]:
    rows = _rows(
        conn,
        f"""
        select c.schema_name, c.table_name, c.column_name, c.data_type,
               exists(select 1 from duckdb_constraints() k
                      where k.constraint_type = 'PRIMARY KEY'
                        and k.database_name = c.database_name
                        and k.schema_name = c.schema_name
                        and k.table_name = c.table_name
                        and list_contains(k.constraint_column_names, c.column_name))
        from duckdb_columns() c
        where not c.internal and {_duckdb_where(scope, "c.")}
        order by c.schema_name, c.table_name, c.column_index
        """,
    )
    return [(str(r[0]), str(r[1]), str(r[2]), str(r[3]), bool(r[4])) for r in rows]


def _duckdb_fks(conn: "HarlequinConnection", scope: Scope) -> list[ForeignKey]:
    table_filter = ""
    if scope.table is not None:
        table_filter = (
            f" and (table_name = {_lit(scope.table)}"
            f" or referenced_table = {_lit(scope.table)})"
        )
    rows = _rows(
        conn,
        f"""
        select coalesce(constraint_name, ''), schema_name, table_name,
               constraint_column_names, schema_name, referenced_table,
               referenced_column_names
        from duckdb_constraints()
        where constraint_type = 'FOREIGN KEY'
          and {_duckdb_where(scope)}{table_filter}
        order by table_name
        """,
    )
    return [_fk(r) for r in rows]


# --- sqlite (each attached database is a schema)


def _sqlite_schema(scope: Scope) -> str:
    return scope.schema or scope.database or "main"


def _sqlite_columns(conn: "HarlequinConnection", scope: Scope) -> list[ColumnRow]:
    schema = _sqlite_schema(scope)
    master = quote("sqlite", schema, "sqlite_master")
    rows = _rows(
        conn,
        f"""
        select m.name, p.name, p.type, p.pk
        from {master} m, pragma_table_info(m.name, {_lit(schema)}) p
        where m.type in ('table', 'view') and m.name not like 'sqlite\\_%' escape '\\'
        order by m.name, p.cid
        """,
    )
    return [(schema, str(r[0]), str(r[1]), str(r[2]), bool(r[3])) for r in rows]


def _sqlite_fks(conn: "HarlequinConnection", scope: Scope) -> list[ForeignKey]:
    schema = _sqlite_schema(scope)
    master = quote("sqlite", schema, "sqlite_master")
    table_filter = ""
    if scope.table is not None:
        table = _lit(scope.table)
        table_filter = f' and (m.name = {table} or f."table" = {table})'
    raw = _rows(
        conn,
        f"""
        select m.name, f.id, f."table", f."from", f."to"
        from {master} m, pragma_foreign_key_list(m.name, {_lit(schema)}) f
        where m.type = 'table'{table_filter}
        order by m.name, f.id, f.seq
        """,
    )
    grouped: dict[tuple[str, int], ForeignKey] = {}
    for table_name, fk_id, ref_table, from_col, to_col in raw:
        key = (str(table_name), int(fk_id))
        fk = grouped.get(key)
        if fk is None:
            fk = ForeignKey("", schema, str(table_name), [], schema, str(ref_table), [])
            grouped[key] = fk
        fk.from_columns.append(str(from_col))
        if to_col is not None:
            fk.to_columns.append(str(to_col))
    for fk in grouped.values():
        if not fk.to_columns:  # "references t" means t's primary key
            pk_rows = _rows(
                conn,
                f"select name from pragma_table_info({_lit(fk.to_table)}, "
                f"{_lit(schema)}) where pk > 0 order by pk",
            )
            fk.to_columns = [str(r[0]) for r in pk_rows]
    return list(grouped.values())


# --- anything else: ANSI information_schema, best effort


def _generic_columns(conn: "HarlequinConnection", scope: Scope) -> list[ColumnRow]:
    where = (
        f"table_schema = {_lit(scope.schema)}"
        if scope.schema
        else "table_schema not in ('information_schema', 'pg_catalog', 'sys')"
    )
    try:
        rows = _rows(
            conn,
            f"""
            select table_schema, table_name, column_name, data_type
            from information_schema.columns
            where {where}
            order by table_schema, table_name, ordinal_position
            """,
        )
    except Exception as e:  # noqa: BLE001
        raise RelationshipsNotSupported(
            "This adapter does not expose its tables through information_schema."
        ) from e
    return [(str(r[0]), str(r[1]), str(r[2]), str(r[3]), False) for r in rows]


def _generic_fks(conn: "HarlequinConnection", scope: Scope) -> list[ForeignKey]:
    if scope.schema is None:
        where = "1 = 1"
    else:
        where = (
            f"({_side(scope, 'kf.table_schema', 'kf.table_name')})"
            f" or ({_side(scope, 'kt.table_schema', 'kt.table_name')})"
        )
    try:
        rows = _rows(
            conn,
            f"""
            select rc.constraint_name, kf.table_schema, kf.table_name, kf.column_name,
                   kt.table_schema, kt.table_name, kt.column_name
            from information_schema.referential_constraints rc
            join information_schema.key_column_usage kf
              on kf.constraint_name = rc.constraint_name
             and kf.constraint_schema = rc.constraint_schema
            join information_schema.key_column_usage kt
              on kt.constraint_name = rc.unique_constraint_name
             and kt.constraint_schema = rc.unique_constraint_schema
             and kt.ordinal_position = kf.ordinal_position
            where {where}
            order by kf.table_name, rc.constraint_name, kf.ordinal_position
            """,
        )
    except Exception as e:  # noqa: BLE001
        raise RelationshipsNotSupported(
            "This adapter does not expose foreign keys through information_schema."
        ) from e
    grouped: dict[tuple[str, str, str], ForeignKey] = {}
    for name, fs, ft, fc, ts, tt, tc in rows:
        key = (str(name), str(fs), str(ft))
        fk = grouped.get(key)
        if fk is None:
            fk = ForeignKey(str(name), str(fs), str(ft), [], str(ts), str(tt), [])
            grouped[key] = fk
        fk.from_columns.append(str(fc))
        fk.to_columns.append(str(tc))
    return list(grouped.values())


Reader = Callable[["HarlequinConnection", Scope], Any]

_READERS: dict[str, tuple[Reader, Reader]] = {
    "postgres": (_postgres_columns, _postgres_fks),
    "mysql": (_mysql_columns, _mysql_fks),
    "mssql": (_mssql_columns, _mssql_fks),
    "duckdb": (_duckdb_columns, _duckdb_fks),
    "sqlite": (_sqlite_columns, _sqlite_fks),
    "generic": (_generic_columns, _generic_fks),
}


# ---------------------------------------------------------------- diagrams


def _build_tables(
    column_rows: list[ColumnRow],
    foreign_keys: list[ForeignKey],
    wanted: set[tuple[str, str]] | None,
) -> list[DiagramTable]:
    tables: dict[tuple[str, str], DiagramTable] = {}
    for schema, table, column_name, type_name, is_pk in column_rows:
        if wanted is not None and (schema, table) not in wanted:
            continue
        diagram_table = tables.setdefault((schema, table), DiagramTable(schema, table))
        diagram_table.columns.append(Column(column_name, type_name, is_pk))
    fk_columns = {
        (fk.from_schema, fk.from_table, fk_column)
        for fk in foreign_keys
        for fk_column in fk.from_columns
    }
    for diagram_table in tables.values():
        for column in diagram_table.columns:
            key = (diagram_table.schema, diagram_table.name, column.name)
            column.is_fk = key in fk_columns
    for schema, table in wanted or ():
        tables.setdefault((schema, table), DiagramTable(schema, table))
    return list(tables.values())


def table_diagram(
    connection: "HarlequinConnection", adapter_name: str | None, ref: TableRef
) -> Diagram:
    """The table, the tables it references and the tables that reference it."""
    dialect = dialect_for(adapter_name, connection)
    read_columns, read_fks = _READERS[dialect]
    schema = ref.schema
    if dialect == "sqlite":
        schema = ref.schema or ref.database or "main"
    elif dialect == "mysql":
        schema = ref.schema or ref.database
    scope = Scope(ref.database, schema, ref.table)
    foreign_keys: list[ForeignKey] = read_fks(connection, scope)
    focus = (schema or "", ref.table)
    wanted = {focus}
    for fk in foreign_keys:
        wanted.add((fk.from_schema, fk.from_table))
        wanted.add((fk.to_schema, fk.to_table))
    column_rows: list[ColumnRow] = []
    for wanted_schema in sorted({s for s, _ in wanted}):
        column_rows += read_columns(
            connection, Scope(ref.database, wanted_schema or schema)
        )
    return Diagram(
        title=f"{schema}.{ref.table}" if schema else ref.table,
        dialect=dialect,
        database=ref.database,
        tables=_build_tables(column_rows, foreign_keys, wanted),
        foreign_keys=foreign_keys,
        focus=focus,
    )


def schema_diagram(
    connection: "HarlequinConnection", adapter_name: str | None, ref: SchemaRef
) -> Diagram:
    """Every table of the schema (or of every user schema) and their FKs."""
    dialect = dialect_for(adapter_name, connection)
    read_columns, read_fks = _READERS[dialect]
    scope = Scope(ref.database, ref.schema)
    foreign_keys: list[ForeignKey] = read_fks(connection, scope)
    column_rows: list[ColumnRow] = read_columns(connection, scope)
    tables = _build_tables(column_rows, foreign_keys, None)
    keys = {t.key for t in tables}
    # FKs to tables outside the schema still draw, as columnless boxes
    for fk in foreign_keys:
        for key in ((fk.from_schema, fk.from_table), (fk.to_schema, fk.to_table)):
            if key not in keys:
                keys.add(key)
                tables.append(DiagramTable(*key))
    title = ref.schema or ref.database or "database"
    return Diagram(
        title=title,
        dialect=dialect,
        database=ref.database,
        tables=tables,
        foreign_keys=foreign_keys,
    )


def relationship_source(
    connection: "HarlequinConnection", adapter_name: str | None, item: "CatalogItem"
) -> tuple["HarlequinConnection", str | None]:
    """The connection and adapter name that can answer for this catalog item."""
    resolver = getattr(connection, "relationship_source", None)
    if callable(resolver):
        resolved = resolver(item)
        if resolved is not None:
            return resolved  # type: ignore[no-any-return]
    return connection, adapter_name


def join_sql(diagram: Diagram, fk: ForeignKey) -> str:
    """A ready-to-run SELECT joining the two tables of a foreign key."""
    dialect = diagram.dialect
    database = diagram.database if dialect in ("mssql", "duckdb") else None
    if dialect == "sqlite":
        database = None
    from_table = quote(dialect, database, fk.from_schema or None, fk.from_table)
    to_table = quote(dialect, database, fk.to_schema or None, fk.to_table)
    on = "\n  and ".join(
        f"a.{quote(dialect, fc)} = b.{quote(dialect, tc)}"
        for fc, tc in zip(fk.from_columns, fk.to_columns, strict=False)
    )
    top, limit = ("top 100 ", "") if dialect == "mssql" else ("", "\nlimit 100")
    return (
        f"select {top}*\nfrom {from_table} as a\n"
        f"join {to_table} as b\n  on {on}{limit}\n"
    )
