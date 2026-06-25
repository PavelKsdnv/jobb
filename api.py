#!/usr/bin/env python3
"""A small search service over the scraped dev.bg SQLite database.

Filters are first-class, persisted resources with full CRUD. A filter is a
little tree of operations:

    AND          - all children must match        {"op": "AND", "children": [...]}
    OR           - any child must match           {"op": "OR",  "children": [...]}
    NOT          - negate a single child          {"op": "NOT", "child": {...}}
    CONTAINS     - column contains a substring    {"op": "CONTAINS", "column": "skills", "value": "Java"}
    NOT_CONTAINS - column lacks a substring        {"op": "NOT_CONTAINS", "column": "skills", "value": "PHP"}
    EQ           - column equals a value          {"op": "EQ", "column": "seniority", "value": "Senior"}
    GT           - column greater than a value     {"op": "GT", "column": "salary_min", "value": "5000"}
    LT           - column less than a value        {"op": "LT", "column": "salary_min", "value": "9000"}

Searching takes only a filter id: the stored tree is compiled into a
parameterized SQL WHERE clause and run against `jobs` LEFT JOIN `companies`.

This deliberately exposes table columns to the API (a "bad" design the user
asked for) but keeps it safe: column names are validated against a whitelist
derived from the live schema, and all values are passed as bound parameters.

Run it:
    python -m pip install -r requirements.txt
    uvicorn api:app --reload
Then open http://127.0.0.1:8000/docs to click around.
"""

from __future__ import annotations

import datetime as dt
import json
import os
import sqlite3
from typing import Annotated, Literal, Optional

from fastapi import Depends, FastAPI, HTTPException, Response
from fastapi.responses import RedirectResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, model_validator

DB_PATH = os.environ.get("DEVBG_DB", "devbg_jobs.db")


# --------------------------------------------------------------------------- #
# Schema introspection: build the searchable-column whitelist from the DB.
# --------------------------------------------------------------------------- #
def _table_columns(conn: sqlite3.Connection, table: str) -> list[str]:
    return [row[1] for row in conn.execute(f"PRAGMA table_info({table})")]


def build_column_map(conn: sqlite3.Connection) -> dict[str, str]:
    """Map public column names -> qualified SQL expressions.

    `jobs` columns keep their name; `companies` columns are prefixed with
    `company_` so the join never produces ambiguous or colliding names.
    """
    columns: dict[str, str] = {}
    for col in _table_columns(conn, "jobs"):
        columns[col] = f"jobs.{col}"
    for col in _table_columns(conn, "companies"):
        public = f"company_{col}"
        if public not in columns:
            columns[public] = f"companies.{col}"
    return columns


def init_filters_table(conn: sqlite3.Connection) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS filters (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            name        TEXT NOT NULL,
            definition  TEXT NOT NULL,
            created_at  TEXT NOT NULL,
            updated_at  TEXT NOT NULL
        )
        """
    )
    conn.commit()


# Connection used at import time for schema introspection + setup.
with sqlite3.connect(DB_PATH) as _setup_conn:
    COLUMNS: dict[str, str] = build_column_map(_setup_conn)
    init_filters_table(_setup_conn)


def get_conn():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    try:
        yield conn
    finally:
        conn.close()


# --------------------------------------------------------------------------- #
# Filter model: a recursive tree validated per-operation.
# --------------------------------------------------------------------------- #
class FilterNode(BaseModel):
    """One node of a filter tree. Shape depends on `op`."""

    op: Literal[
        "AND", "OR", "NOT",
        "CONTAINS", "NOT_CONTAINS", "EQ", "GT", "LT",
    ]
    # Leaf (comparison) ops:
    column: Optional[str] = Field(
        default=None, description="Column for leaf ops (see GET /columns)."
    )
    value: Optional[str] = Field(
        default=None, description="Value to match/compare for leaf ops."
    )
    # AND / OR branches:
    children: Optional[list["FilterNode"]] = None
    # NOT branch:
    child: Optional["FilterNode"] = None

    @model_validator(mode="after")
    def _check_shape(self) -> "FilterNode":
        if self.op in LEAF_OPS:
            if not self.column or self.value is None:
                raise ValueError(f"{self.op} requires 'column' and 'value'")
            if self.column not in COLUMNS:
                raise ValueError(
                    f"unknown column '{self.column}'; see GET /columns"
                )
            if self.children or self.child:
                raise ValueError(f"{self.op} must not have children")
        elif self.op in ("AND", "OR"):
            if not self.children:
                raise ValueError(f"{self.op} requires a non-empty 'children' list")
            if self.column or self.value is not None or self.child:
                raise ValueError(f"{self.op} only takes 'children'")
        elif self.op == "NOT":
            if not self.child:
                raise ValueError("NOT requires a single 'child'")
            if self.column or self.value is not None or self.children:
                raise ValueError("NOT only takes 'child'")
        return self


FilterNode.model_rebuild()


# Leaf ops compile to `<column> <sql> ?`. LIKE ops wrap the value in `%…%`.
LEAF_SQL = {
    "CONTAINS": "LIKE",
    "NOT_CONTAINS": "NOT LIKE",
    "EQ": "=",
    "GT": ">",
    "LT": "<",
}
LIKE_OPS = {"CONTAINS", "NOT_CONTAINS"}
LEAF_OPS = set(LEAF_SQL)


def compile_where(node: FilterNode, params: list) -> str:
    """Compile a validated filter tree into a parameterized WHERE fragment."""
    if node.op in LEAF_OPS:
        params.append(f"%{node.value}%" if node.op in LIKE_OPS else node.value)
        return f"{COLUMNS[node.column]} {LEAF_SQL[node.op]} ?"
    if node.op == "NOT":
        return f"(NOT {compile_where(node.child, params)})"
    joiner = f" {node.op} "
    return "(" + joiner.join(compile_where(c, params) for c in node.children) + ")"


# --------------------------------------------------------------------------- #
# Request/response schemas for the filter resource.
# --------------------------------------------------------------------------- #
class FilterCreate(BaseModel):
    name: str = Field(..., min_length=1, description="Human-friendly label.")
    definition: FilterNode


class Filter(FilterCreate):
    id: int
    created_at: str
    updated_at: str


def _row_to_filter(row: sqlite3.Row) -> Filter:
    return Filter(
        id=row["id"],
        name=row["name"],
        definition=json.loads(row["definition"]),
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )


# --------------------------------------------------------------------------- #
# App + routes.
# --------------------------------------------------------------------------- #
app = FastAPI(
    title="dev.bg Job Search API",
    description=__doc__,
    version="1.0.0",
)

ConnDep = Annotated[sqlite3.Connection, Depends(get_conn)]


@app.get("/", include_in_schema=False)
def index() -> RedirectResponse:
    """Send browsers to the little web UI."""
    return RedirectResponse(url="/ui/")


@app.get("/columns", tags=["meta"])
def list_columns() -> dict[str, str]:
    """The searchable columns: public name -> underlying SQL column."""
    return COLUMNS


@app.post("/filters", response_model=Filter, status_code=201, tags=["filters"])
def create_filter(payload: FilterCreate, conn: ConnDep) -> Filter:
    now = dt.datetime.now().isoformat(timespec="seconds")
    definition = payload.definition.model_dump(exclude_none=True)
    cur = conn.execute(
        "INSERT INTO filters (name, definition, created_at, updated_at) "
        "VALUES (?, ?, ?, ?)",
        (payload.name, json.dumps(definition), now, now),
    )
    conn.commit()
    row = conn.execute(
        "SELECT * FROM filters WHERE id = ?", (cur.lastrowid,)
    ).fetchone()
    return _row_to_filter(row)


@app.get("/filters", response_model=list[Filter], tags=["filters"])
def list_filters(conn: ConnDep) -> list[Filter]:
    rows = conn.execute("SELECT * FROM filters ORDER BY id").fetchall()
    return [_row_to_filter(r) for r in rows]


def _get_filter_row(conn: sqlite3.Connection, filter_id: int) -> sqlite3.Row:
    row = conn.execute(
        "SELECT * FROM filters WHERE id = ?", (filter_id,)
    ).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail=f"filter {filter_id} not found")
    return row


@app.get("/filters/{filter_id}", response_model=Filter, tags=["filters"])
def get_filter(filter_id: int, conn: ConnDep) -> Filter:
    return _row_to_filter(_get_filter_row(conn, filter_id))


@app.put("/filters/{filter_id}", response_model=Filter, tags=["filters"])
def update_filter(filter_id: int, payload: FilterCreate, conn: ConnDep) -> Filter:
    _get_filter_row(conn, filter_id)  # 404 if missing
    now = dt.datetime.now().isoformat(timespec="seconds")
    definition = payload.definition.model_dump(exclude_none=True)
    conn.execute(
        "UPDATE filters SET name = ?, definition = ?, updated_at = ? WHERE id = ?",
        (payload.name, json.dumps(definition), now, filter_id),
    )
    conn.commit()
    return _row_to_filter(_get_filter_row(conn, filter_id))


@app.delete("/filters/{filter_id}", status_code=204, tags=["filters"])
def delete_filter(filter_id: int, conn: ConnDep) -> Response:
    _get_filter_row(conn, filter_id)  # 404 if missing
    conn.execute("DELETE FROM filters WHERE id = ?", (filter_id,))
    conn.commit()
    return Response(status_code=204)


@app.get("/search/{filter_id}", tags=["search"])
def search(
    filter_id: int,
    conn: ConnDep,
    limit: int = 50,
    offset: int = 0,
) -> dict:
    """Run a stored filter against jobs (LEFT JOIN companies)."""
    row = _get_filter_row(conn, filter_id)
    node = FilterNode.model_validate(json.loads(row["definition"]))

    params: list = []
    where = compile_where(node, params)

    select_cols = ["jobs.*"]
    for public, sql_col in COLUMNS.items():
        if sql_col.startswith("companies."):
            select_cols.append(f"{sql_col} AS {public}")
    select_clause = ", ".join(select_cols)

    base = (
        f"FROM jobs LEFT JOIN companies "
        f"ON jobs.company_id = companies.company_id WHERE {where}"
    )
    total = conn.execute(f"SELECT COUNT(*) {base}", params).fetchone()[0]
    rows = conn.execute(
        f"SELECT {select_clause} {base} "
        f"ORDER BY jobs.posted_date DESC LIMIT ? OFFSET ?",
        [*params, limit, offset],
    ).fetchall()

    return {
        "filter_id": filter_id,
        "total": total,
        "limit": limit,
        "offset": offset,
        "results": [dict(r) for r in rows],
    }


# Serve the static single-page UI at /ui (index.html). Mounted last so it never
# shadows the JSON API routes above.
app.mount("/ui", StaticFiles(directory="static", html=True), name="ui")


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host="127.0.0.1", port=8000)
