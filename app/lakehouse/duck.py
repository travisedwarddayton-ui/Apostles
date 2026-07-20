"""DuckDB (read-only SQL engine) over the Apostles Lance tables.

Per-process, in-process connections only — never a shared writable .duckdb file
from app code. Derived/aggregate tables belong to the lakehouse catalog
(duckdb/Apostles.duckdb) and are produced by ops scripts, not the app.
"""
from pathlib import Path

import duckdb
import lance

from app.lakehouse.config import LAKEHOUSE_DIR


def sql(query: str, tables: list | None = None):
    """Run SQL with each named (or every) Lance table registered as a view."""
    con = duckdb.connect()  # in-memory, read-only over Lance files
    root = Path(LAKEHOUSE_DIR)
    names = tables or [p.name.removesuffix(".lance") for p in root.glob("*.lance")]
    for name in names:
        ds = lance.dataset(root / f"{name}.lance")
        con.register(name, ds)
    return con.execute(query).fetchall()
