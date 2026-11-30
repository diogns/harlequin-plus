from __future__ import annotations

import json
import re
import sqlite3
from pathlib import Path

import duckdb
import pytest

from harlequin.adapter import HarlequinConnection
from harlequin.catalog import CatalogItem
from harlequin.erd_html import diagram_data, render_html, write_diagram
from harlequin.relationships import (
    Diagram,
    DiagramTable,
    ForeignKey,
    SchemaRef,
    TableRef,
    join_sql,
    relationship_source,
    schema_diagram,
    schema_ref,
    split_identifier,
    table_diagram,
    table_ref,
)
from harlequin_duckdb import DuckDbAdapter
from harlequin_sqlite import HarlequinSqliteAdapter

SCHEMA_SQL = [
    "create table poliza (id integer primary key, numero varchar)",
    "create table carga (id integer primary key)",
    """create table certificado (
        id integer primary key,
        poliza_id integer references poliza(id),
        carga_id integer references carga(id),
        numero integer
    )""",
    """create table alta (
        id integer primary key,
        certificado_id integer references certificado(id)
    )""",
    "create table suelta (id integer primary key)",
]


@pytest.fixture
def sqlite_path(tmp_path: Path) -> Path:
    path = tmp_path / "rel.db"
    conn = sqlite3.connect(path)
    for statement in SCHEMA_SQL:
        conn.execute(statement)
    conn.commit()
    conn.close()
    return path


@pytest.fixture
def duckdb_path(tmp_path: Path) -> Path:
    path = tmp_path / "rel.duckdb"
    conn = duckdb.connect(str(path))
    for statement in SCHEMA_SQL:
        conn.execute(statement)
    conn.close()
    return path


def _names(diagram: Diagram) -> set[str]:
    return {table.name for table in diagram.tables}


@pytest.mark.parametrize(
    "qualified,expected",
    [
        ('"db"."schema"."t"', ["db", "schema", "t"]),
        ("`schema`.`t`", ["schema", "t"]),
        ("[db].[my schema].[t]", ["db", "my schema", "t"]),
        ('"we""ird"."t"', ['we"ird', "t"]),
    ],
)
def test_split_identifier(qualified: str, expected: list[str]) -> None:
    assert split_identifier(qualified) == expected


def test_refs() -> None:
    assert table_ref(CatalogItem('"db"."s"."t"', "", "t", "t")) == TableRef(
        "db", "s", "t"
    )
    assert table_ref(CatalogItem("`s`.`t`", "", "t", "t")) == TableRef(None, "s", "t")
    schema_item = CatalogItem('"db"."s"', "", "s", "sch")
    assert schema_ref(schema_item, "postgres") == SchemaRef("db", "s")
    db_item = CatalogItem('"db"', "", "db", "db")
    assert schema_ref(db_item, "postgres") == SchemaRef("db", None)
    mysql_db = CatalogItem("`shop`", "", "shop", "db")
    assert schema_ref(mysql_db, "mysql") == SchemaRef(None, "shop")


@pytest.mark.parametrize("engine", ["sqlite", "duckdb"])
def test_table_diagram(engine: str, sqlite_path: Path, duckdb_path: Path) -> None:
    conn: HarlequinConnection
    if engine == "sqlite":
        conn = HarlequinSqliteAdapter(conn_str=(str(sqlite_path),)).connect()
        ref = TableRef(None, "main", "certificado")
    else:
        conn = DuckDbAdapter(conn_str=(str(duckdb_path),)).connect()
        ref = TableRef("rel", "main", "certificado")
    diagram = table_diagram(conn, engine, ref)
    assert diagram.focus == ("main", "certificado")
    assert _names(diagram) == {"certificado", "poliza", "carga", "alta"}
    links = {(fk.from_table, fk.to_table) for fk in diagram.foreign_keys}
    assert links == {
        ("certificado", "poliza"),
        ("certificado", "carga"),
        ("alta", "certificado"),
    }
    certificado = next(t for t in diagram.tables if t.name == "certificado")
    flags = {c.name: (c.is_pk, c.is_fk) for c in certificado.columns}
    assert flags["id"] == (True, False)
    assert flags["poliza_id"] == (False, True)
    # neighbours carry their columns too, so their boxes are not empty
    poliza = next(t for t in diagram.tables if t.name == "poliza")
    assert [c.name for c in poliza.columns] == ["id", "numero"]


@pytest.mark.parametrize("engine", ["sqlite", "duckdb"])
def test_schema_diagram(engine: str, sqlite_path: Path, duckdb_path: Path) -> None:
    conn: HarlequinConnection
    if engine == "sqlite":
        conn = HarlequinSqliteAdapter(conn_str=(str(sqlite_path),)).connect()
        ref = SchemaRef(None, "main")
    else:
        conn = DuckDbAdapter(conn_str=(str(duckdb_path),)).connect()
        ref = SchemaRef("rel", "main")
    diagram = schema_diagram(conn, engine, ref)
    assert diagram.focus is None
    assert _names(diagram) == {"certificado", "poliza", "carga", "alta", "suelta"}
    assert len(diagram.foreign_keys) == 3


def test_join_sql_runs(duckdb_path: Path) -> None:
    conn = DuckDbAdapter(conn_str=(str(duckdb_path),)).connect()
    diagram = table_diagram(conn, "duckdb", TableRef("rel", "main", "certificado"))
    fk = next(fk for fk in diagram.foreign_keys if fk.to_table == "poliza")
    sql = join_sql(diagram, fk)
    assert 'from "rel"."main"."certificado" as a' in sql
    assert 'a."poliza_id" = b."id"' in sql
    cursor = conn.execute(sql)
    assert cursor is not None
    cursor.fetchall()
    diagram.dialect = "mssql"
    assert join_sql(diagram, fk).startswith("select top 100 *")
    diagram.dialect = "mysql"
    assert "`poliza_id`" in join_sql(diagram, fk)


def test_relationship_source_delegates() -> None:
    class Wrapper:
        def relationship_source(self, item: CatalogItem) -> tuple[str, str]:
            return ("inner-connection", "postgres")

    item = CatalogItem("t", "t", "t", "t")
    source: object = relationship_source(Wrapper(), "multi", item)  # type: ignore[arg-type]
    assert source == ("inner-connection", "postgres")


def test_html_embeds_the_diagram_safely(tmp_path: Path) -> None:
    hostile = "</script><script>alert(1)</script>"
    diagram = Diagram(
        title="s.<t>",
        dialect="postgres",
        database=None,
        tables=[DiagramTable("s", hostile), DiagramTable("s", "other")],
        foreign_keys=[ForeignKey("fk", "s", hostile, ["a"], "s", "other", ["id"])],
    )
    html = render_html(diagram)
    assert "<script>alert(1)" not in html
    assert "<title>s.&lt;t&gt; · ER diagram</title>" in html
    block = re.search(
        r'<script id="data" type="application/json">(.*?)</script>', html, re.S
    )
    assert block is not None
    assert json.loads(block.group(1)) == diagram_data(diagram)

    path = write_diagram(diagram, tmp_path)
    assert path.parent == tmp_path and path.suffix == ".html"
    assert path.read_text(encoding="utf-8") == html
