"""LanceDB connection singleton for the Apostles tenant of Deathstar-Lakehouse."""
import threading

import lancedb

from app.lakehouse.config import LAKEHOUSE_DIR

_lock = threading.RLock()  # open_table -> get_db nests; plain Lock self-deadlocks
_db = None
_tables = {}


def get_db():
    global _db
    with _lock:
        if _db is None:
            _db = lancedb.connect(LAKEHOUSE_DIR)
        return _db


def open_table(name: str):
    """Cached table handle, refreshed to the latest committed version on every
    access. Raises if the table does not exist (fail closed — a missing canon
    table means the confession is not provisioned).

    The refresh is REQUIRED for correctness: Lance readers see the snapshot the
    handle was opened at (MVCC), so a long-lived process (the web container)
    would never see the worker's live G5 writes without it. ``checkout_latest``
    is a cheap manifest read; a stale/invalid handle is reopened."""
    with _lock:
        tbl = _tables.get(name)
        if tbl is None:
            _tables[name] = get_db().open_table(name)
            return _tables[name]
        try:
            tbl.checkout_latest()
        except Exception:
            _tables[name] = get_db().open_table(name)
        return _tables[name]


def table_exists(name: str) -> bool:
    db = get_db()
    names = db.table_names() if hasattr(db, "table_names") else db.list_tables().tables
    return name in set(names)
