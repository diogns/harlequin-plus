from __future__ import annotations

from pathlib import Path
from typing import Awaitable, Callable

import duckdb
import pytest
from textual.widgets._tree import TreeNode

from harlequin import Harlequin
from harlequin.adapter import HarlequinAdapter
from harlequin.catalog import CatalogItem
from tests.functional_tests.helpers import (
    expand_catalog_node,
    wait_for_catalog_tree,
    wait_for_editor,
)
from tests.waiting import wait_for


@pytest.fixture
def fk_duck(tmp_path: Path) -> Path:
    path = tmp_path / "fk.duckdb"
    conn = duckdb.connect(str(path))
    conn.execute("create table poliza (id integer primary key, numero varchar)")
    conn.execute(
        "create table certificado (id integer primary key, "
        "poliza_id integer references poliza(id), numero integer)"
    )
    conn.execute(
        "create table alta (id integer primary key, "
        "certificado_id integer references certificado(id))"
    )
    conn.close()
    return path


def _child(node: TreeNode[CatalogItem], label: str) -> TreeNode[CatalogItem]:
    for child in node.children:
        if child.data is not None and child.data.label == label:
            return child
    raise AssertionError(f"no {label!r} under {node.label}")


@pytest.mark.asyncio
async def test_diagrams_open_in_the_browser(
    duckdb_adapter: type[HarlequinAdapter],
    fk_duck: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    wait_for_workers: Callable[[Harlequin], Awaitable[None]],
) -> None:
    opened: list[str] = []
    diagrams = tmp_path / "diagrams"
    monkeypatch.setattr("harlequin.erd_html.diagram_directory", lambda: diagrams)
    monkeypatch.setattr("harlequin.erd_html.webbrowser.open", opened.append)

    app = Harlequin(duckdb_adapter([str(fk_duck)], no_init=True), connection_hash="fk")
    async with app.run_test(size=(140, 40)) as pilot:
        await wait_for_workers(app)
        await wait_for_editor(pilot, app)
        tree = await wait_for_catalog_tree(pilot, app)
        db_node = _child(tree.root, "fk")
        await expand_catalog_node(pilot, db_node)
        schema_node = _child(db_node, "main")
        await expand_catalog_node(pilot, schema_node)
        table_node = _child(schema_node, "certificado")
        await expand_catalog_node(pilot, table_node)
        menu = app.data_catalog.database_context_menu

        async def choose(node: TreeNode[CatalogItem], option: str | None) -> list[str]:
            tree.focus()
            tree.move_cursor(node)
            await pilot.press("full_stop")
            await wait_for(pilot, lambda: menu.option_count > 0, description="menu")
            labels = [
                str(menu.get_option_at_index(i).prompt)
                for i in range(menu.option_count)
            ]
            if option is None:
                await pilot.press("escape")
                return labels
            for _ in range(labels.index(option)):
                await pilot.press("down")
            await pilot.press("enter")
            return labels

        # a column is not a relation, even when its type label could be one
        column_labels = await choose(table_node.children[0], None)
        assert "View Relationships" not in column_labels
        assert "View ER Diagram" not in column_labels

        await choose(table_node, "View Relationships")
        await wait_for(pilot, lambda: len(opened) == 1, description="table diagram")
        await choose(schema_node, "View ER Diagram")
        await wait_for(pilot, lambda: len(opened) == 2, description="schema diagram")

    pages = sorted(diagrams.glob("*.html"))
    assert [p.name for p in pages] == ["main.certificado.html", "main.html"]
    assert all(url.startswith("file://") for url in opened)
    table_page = (diagrams / "main.certificado.html").read_text(encoding="utf-8")
    assert '"focus": "main.certificado"' in table_page
    assert '"name": "alta"' in table_page and '"name": "poliza"' in table_page
