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
    """Cached table handle; raises if the table does not exist (fail closed —
    a missing canon table means the confession is not provisioned)."""
    with _lock:
        if name not in _tables:
            _tables[name] = get_db().open_table(name)
        return _tables[name]


def table_exists(name: str) -> bool:
    db = get_db()
    names = db.table_names() if hasattr(db, "table_names") else db.list_tables().tables
    return name in set(names)
