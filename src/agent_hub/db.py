import sqlite3
import time

from .config import DB_PATH

_conn = sqlite3.connect(DB_PATH, check_same_thread=False, isolation_level=None)
_conn.row_factory = sqlite3.Row
_conn.executescript(
    """
    CREATE TABLE IF NOT EXISTS workers (
        name TEXT PRIMARY KEY,
        kind TEXT NOT NULL,
        model TEXT,
        cwd TEXT NOT NULL,
        permission_mode TEXT,
        session_id TEXT,
        status TEXT NOT NULL,          -- running | idle | error | interrupted | killed
        turn INTEGER NOT NULL DEFAULT 0,
        last_task TEXT,
        last_result TEXT,
        updated REAL
    );
    CREATE TABLE IF NOT EXISTS kv (k TEXT PRIMARY KEY, v TEXT);
    """
)
# Columns added after the first release.
_cols = {r[1] for r in _conn.execute("PRAGMA table_info(workers)")}
if "recoveries" not in _cols:  # automatic resumes of the current task (reset when a new task is sent)
    _conn.execute("ALTER TABLE workers ADD COLUMN recoveries INTEGER NOT NULL DEFAULT 0")


def get_worker(name: str) -> dict | None:
    row = _conn.execute("SELECT * FROM workers WHERE name=?", (name,)).fetchone()
    return dict(row) if row else None


def list_workers(include_killed: bool = False) -> list[dict]:
    q = "SELECT * FROM workers" + ("" if include_killed else " WHERE status!='killed'")
    return [dict(r) for r in _conn.execute(q + " ORDER BY updated DESC")]


def upsert_worker(name: str, **fields) -> None:
    fields["updated"] = time.time()
    if get_worker(name):
        sets = ", ".join(f"{k}=?" for k in fields)
        _conn.execute(f"UPDATE workers SET {sets} WHERE name=?", (*fields.values(), name))
    else:
        cols = ", ".join(["name", *fields])
        marks = ", ".join("?" * (len(fields) + 1))
        _conn.execute(f"INSERT INTO workers ({cols}) VALUES ({marks})", (name, *fields.values()))


def kv_get(k: str) -> str | None:
    row = _conn.execute("SELECT v FROM kv WHERE k=?", (k,)).fetchone()
    return row[0] if row else None


def kv_set(k: str, v: str | None) -> None:
    if v is None:
        _conn.execute("DELETE FROM kv WHERE k=?", (k,))
    else:
        _conn.execute("INSERT OR REPLACE INTO kv (k, v) VALUES (?, ?)", (k, v))
