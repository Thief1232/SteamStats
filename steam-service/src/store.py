"""The service's own small state, in one SQLite file (on a docker volume in production):

* outbox: CCU snapshots not yet delivered to games-service;
* key_calls: calls made with the Steam key per UTC day, so a restart does not reset it;
* kv: the last Steam chart, served at once after a restart.

A buffer, not history: the history lives in games-service's database. Losing the file
loses only what was not delivered yet. Every call is tiny, so they run synchronously.
"""

import json
import sqlite3
from dataclasses import dataclass
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS outbox (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    snapshot_id TEXT NOT NULL UNIQUE,
    payload TEXT NOT NULL,
    created_at REAL NOT NULL,  -- unix time
    attempts INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS key_calls (
    day TEXT PRIMARY KEY,  -- UTC date, 2026-12-01
    used INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS kv (
    name TEXT PRIMARY KEY,
    value TEXT NOT NULL  -- JSON
);
"""


@dataclass(frozen=True)
class OutboxRow:
    id: int
    snapshot_id: str
    payload: dict
    created_at: float
    attempts: int


class Store:
    def __init__(self, path: Path | str):
        if str(path) != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.path = str(path)
        # check_same_thread=False: one process and one event loop use it, but test clients
        # may run the app in another thread.
        self._db = sqlite3.connect(self.path, isolation_level=None, check_same_thread=False)
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.execute("PRAGMA synchronous=NORMAL")
        self._db.executescript(SCHEMA)

    def close(self) -> None:
        self._db.close()

    # --- outbox ---------------------------------------------------------------------

    def add_snapshot(self, snapshot_id: str, payload: dict, created_at: float) -> None:
        self._db.execute(
            "INSERT OR IGNORE INTO outbox (snapshot_id, payload, created_at) VALUES (?, ?, ?)",
            (snapshot_id, json.dumps(payload, separators=(",", ":")), created_at),
        )

    def oldest_snapshot(self) -> OutboxRow | None:
        row = self._db.execute(
            "SELECT id, snapshot_id, payload, created_at, attempts FROM outbox ORDER BY id LIMIT 1"
        ).fetchone()
        if row is None:
            return None
        return OutboxRow(row[0], row[1], json.loads(row[2]), row[3], row[4])

    def delete_snapshot(self, row_id: int) -> None:
        self._db.execute("DELETE FROM outbox WHERE id = ?", (row_id,))

    def count_attempt(self, row_id: int) -> None:
        self._db.execute("UPDATE outbox SET attempts = attempts + 1 WHERE id = ?", (row_id,))

    def drop_snapshots_before(self, created_at: float) -> int:
        return self._db.execute("DELETE FROM outbox WHERE created_at < ?", (created_at,)).rowcount

    def outbox_stats(self) -> tuple[int, float | None]:
        """(snapshots waiting, created_at of the oldest)."""
        count, oldest = self._db.execute("SELECT COUNT(*), MIN(created_at) FROM outbox").fetchone()
        return count, oldest

    # --- the key's daily count --------------------------------------------------------

    def load_key_calls(self, day: str) -> int:
        row = self._db.execute("SELECT used FROM key_calls WHERE day = ?", (day,)).fetchone()
        return row[0] if row else 0

    def save_key_calls(self, day: str, used: int) -> None:
        self._db.execute(
            "INSERT INTO key_calls (day, used) VALUES (?, ?) ON CONFLICT(day) DO UPDATE SET used = excluded.used",
            (day, used),
        )

    # --- small JSON values ----------------------------------------------------------

    def get_json(self, name: str):
        row = self._db.execute("SELECT value FROM kv WHERE name = ?", (name,)).fetchone()
        return json.loads(row[0]) if row else None

    def put_json(self, name: str, value) -> None:
        self._db.execute(
            "INSERT INTO kv (name, value) VALUES (?, ?) ON CONFLICT(name) DO UPDATE SET value = excluded.value",
            (name, json.dumps(value, separators=(",", ":"))),
        )
