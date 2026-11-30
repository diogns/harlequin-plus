"""Renders a relationships `Diagram` as a self-contained HTML page and opens it.

The page has no external dependencies, so it works offline and sends the schema
nowhere: the data is embedded as JSON and drawn as SVG by the script below.
"""

from __future__ import annotations

import json
import re
import webbrowser
from importlib import resources
from pathlib import Path
from typing import Any

from harlequin.relationships import Diagram, join_sql


def diagram_data(diagram: Diagram) -> dict[str, Any]:
    def table_id(schema: str, name: str) -> str:
        return f"{schema}.{name}" if schema else name

    return {
        "title": diagram.title,
        "dialect": diagram.dialect,
        "focus": table_id(*diagram.focus) if diagram.focus else None,
        "tables": [
            {
                "id": table_id(table.schema, table.name),
                "schema": table.schema,
                "name": table.name,
                "columns": [
                    {
                        "name": column.name,
                        "type": column.type,
                        "pk": column.is_pk,
                        "fk": column.is_fk,
                    }
                    for column in table.columns
                ],
            }
            for table in diagram.tables
        ],
        "fks": [
            {
                "name": fk.name,
                "from": table_id(fk.from_schema, fk.from_table),
                "fromCols": fk.from_columns,
                "to": table_id(fk.to_schema, fk.to_table),
                "toCols": fk.to_columns,
                "sql": join_sql(diagram, fk),
            }
            for fk in diagram.foreign_keys
        ],
    }


def render_html(diagram: Diagram) -> str:
    payload = json.dumps(diagram_data(diagram), ensure_ascii=True)
    # a table named "</script>" must not end (or open) a script block
    for char, escaped in (("<", "\\u003c"), (">", "\\u003e"), ("&", "\\u0026")):
        payload = payload.replace(char, escaped)
    title = (
        diagram.title.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    )
    template = (
        resources.files("harlequin").joinpath("erd_template.html").read_text("utf-8")
    )
    return template.replace("__TITLE__", title).replace("__DATA__", payload)


def write_diagram(diagram: Diagram, directory: Path) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    safe_name = re.sub(r"[^A-Za-z0-9_.-]+", "_", diagram.title).strip("_") or "diagram"
    path = directory / f"{safe_name}.html"
    path.write_text(render_html(diagram), encoding="utf-8")
    return path


def diagram_directory() -> Path:
    from platformdirs import user_cache_dir

    return Path(user_cache_dir(appname="harlequin")) / "diagrams"


def open_diagram(diagram: Diagram) -> Path:
    """Writes the diagram's page into Harlequin's cache dir and opens it."""
    path = write_diagram(diagram, diagram_directory())
    webbrowser.open(path.resolve().as_uri())
    return path
