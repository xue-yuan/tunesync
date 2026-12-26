"""SQLite record of jobs (one per URL) and the items each one discovered.

Live progress (stage, percentage, speed) is not stored: it changes many times
a second and lives in memory in the engine. Rows change only on state
transitions, so plain synchronous sqlite3 calls are cheap enough to make from
the event loop.
"""

from __future__ import annotations

import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

from .paths import data_dir

SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    input       TEXT NOT NULL,
    kind        TEXT,
    title       TEXT,
    subtitle    TEXT,
    artwork     TEXT,
    status      TEXT NOT NULL,
    error       TEXT,
    created_at  REAL NOT NULL,
    started_at  REAL,
    finished_at REAL
);
CREATE TABLE IF NOT EXISTS items (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id      INTEGER REFERENCES jobs(id) ON DELETE SET NULL,
    position    INTEGER NOT NULL,
    media_id    TEXT NOT NULL,
    media_type  TEXT,
    title       TEXT,
    artist      TEXT,
    album       TEXT,
    artwork     TEXT,
    duration_ms INTEGER,
    status      TEXT NOT NULL,
    path        TEXT,
    codec       TEXT,
    bytes       INTEGER,
    error       TEXT,
    created_at  REAL NOT NULL,
    finished_at REAL,
    UNIQUE (job_id, position)
);
CREATE INDEX IF NOT EXISTS items_media ON items(media_id);
CREATE INDEX IF NOT EXISTS items_status ON items(status);
"""

# Job statuses
QUEUED, RUNNING, DONE, FAILED, CANCELLED = (
    "queued",
    "running",
    "done",
    "failed",
    "cancelled",
)
JOB_ACTIVE = (QUEUED, RUNNING)

# Item statuses. "skipped" means gamdl found the file already on disk;
# "unavailable" means Apple Music would not serve it (region, rights).
PENDING, ITEM_RUNNING = "pending", "running"
DOWNLOADED, OVERWRITTEN, SKIPPED = "downloaded", "overwritten", "skipped"
UNAVAILABLE, ITEM_FAILED, ITEM_CANCELLED = "unavailable", "failed", "cancelled"
ON_DISK = (DOWNLOADED, OVERWRITTEN, SKIPPED)
ITEM_OPEN = (PENDING, ITEM_RUNNING)

JOB_FIELDS = ("kind", "title", "subtitle", "artwork")
ITEM_META = ("media_type", "title", "artist", "album", "artwork", "duration_ms")


def _row(cursor: sqlite3.Cursor, row: tuple) -> dict[str, Any]:
    return {col[0]: value for col, value in zip(cursor.description, row)}


class Store:
    def __init__(self, path: Path | None = None) -> None:
        self.path = path or data_dir() / "manager.sqlite3"
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(self.path, check_same_thread=False)
        self._db.row_factory = _row
        self._db.execute("PRAGMA journal_mode = WAL")
        self._db.executescript(SCHEMA)
        self._migrate()
        self._db.execute("PRAGMA foreign_keys = ON")
        self._lock = threading.Lock()

    def _migrate(self) -> None:
        """Older databases deleted a job's items with the job, so clearing the
        queue emptied the library. Rebuild ``items`` with a nullable job_id
        that is set to NULL instead. Runs with foreign keys off, as SQLite
        requires for a table rebuild."""
        job_id = next(
            r for r in self._db.execute("PRAGMA table_info(items)") if r["name"] == "job_id"
        )
        if not job_id["notnull"]:
            return
        create = SCHEMA[SCHEMA.index("CREATE TABLE IF NOT EXISTS items") :]
        create = create[: create.index(");") + 2].replace("items (", "items_new (", 1)
        columns = ", ".join(r["name"] for r in self._db.execute("PRAGMA table_info(items)"))
        with self._db:
            self._db.execute("DROP TABLE IF EXISTS items_new")
            self._db.execute(create.replace("IF NOT EXISTS ", ""))
            self._db.execute(f"INSERT INTO items_new ({columns}) SELECT {columns} FROM items")
            self._db.execute("DROP TABLE items")
            self._db.execute("ALTER TABLE items_new RENAME TO items")
        self._db.executescript(SCHEMA)  # the indexes went with the old table

    def close(self) -> None:
        self._db.close()

    def _exec(self, sql: str, params: tuple | dict = ()) -> sqlite3.Cursor:
        with self._lock, self._db:
            return self._db.execute(sql, params)

    def _all(self, sql: str, params: tuple | dict = ()) -> list[dict]:
        with self._lock:
            return self._db.execute(sql, params).fetchall()

    def _one(self, sql: str, params: tuple | dict = ()) -> dict | None:
        with self._lock:
            return self._db.execute(sql, params).fetchone()

    # ---- startup -----------------------------------------------------------

    def recover(self) -> list[int]:
        """After a restart, re-queue unfinished jobs; returns their ids.

        Items that were mid-download go back to pending. gamdl publishes files
        atomically, so a half-written file never counts as downloaded.
        """
        self._exec(
            f"UPDATE items SET status = ? WHERE status IN ({_marks(ITEM_OPEN)})",
            (PENDING, *ITEM_OPEN),
        )
        self._exec(
            "UPDATE jobs SET status = ?, started_at = NULL WHERE status = ?",
            (QUEUED, RUNNING),
        )
        rows = self._all("SELECT id FROM jobs WHERE status = ? ORDER BY id", (QUEUED,))
        return [r["id"] for r in rows]

    # ---- jobs --------------------------------------------------------------

    def add_job(self, input: str, **hints: Any) -> dict:
        fields = {k: hints.get(k) for k in JOB_FIELDS}
        cur = self._exec(
            "INSERT INTO jobs (input, kind, title, subtitle, artwork, status, created_at)"
            " VALUES (:input, :kind, :title, :subtitle, :artwork, :status, :now)",
            {"input": input, "status": QUEUED, "now": time.time(), **fields},
        )
        return self.job(cur.lastrowid)

    def job(self, job_id: int) -> dict | None:
        return self._one(_JOB_SELECT + " WHERE j.id = ? GROUP BY j.id", (job_id,))

    def jobs(self, *, active: bool | None = None, limit: int = 200) -> list[dict]:
        where = ""
        if active is True:
            where = f" WHERE j.status IN ({_marks(JOB_ACTIVE)})"
        elif active is False:
            where = f" WHERE j.status NOT IN ({_marks(JOB_ACTIVE)})"
        params = JOB_ACTIVE if active is not None else ()
        return self._all(
            _JOB_SELECT + where + " GROUP BY j.id ORDER BY j.id DESC LIMIT ?",
            (*params, limit),
        )

    def describe_job(self, job_id: int, **fields: Any) -> None:
        """Fill in display fields the job did not have yet."""
        fields = {k: v for k, v in fields.items() if k in JOB_FIELDS and v}
        if not fields:
            return
        sets = ", ".join(f"{k} = COALESCE({k}, :{k})" for k in fields)
        self._exec(f"UPDATE jobs SET {sets} WHERE id = :id", {**fields, "id": job_id})

    def start_job(self, job_id: int) -> None:
        self._exec(
            "UPDATE jobs SET status = ?, error = NULL, started_at = ?, finished_at = NULL"
            " WHERE id = ?",
            (RUNNING, time.time(), job_id),
        )

    def finish_job(self, job_id: int, status: str, error: str | None = None) -> None:
        self._exec(
            "UPDATE jobs SET status = ?, error = ?, finished_at = ? WHERE id = ?",
            (status, error, time.time(), job_id),
        )
        if status in (CANCELLED, FAILED):
            self._exec(
                f"UPDATE items SET status = ?, finished_at = ? WHERE job_id = ?"
                f" AND status IN ({_marks(ITEM_OPEN)})",
                (ITEM_CANCELLED, time.time(), job_id, *ITEM_OPEN),
            )

    def requeue_job(self, job_id: int) -> None:
        self._exec(
            "UPDATE jobs SET status = ?, error = NULL, started_at = NULL,"
            " finished_at = NULL WHERE id = ?",
            (QUEUED, job_id),
        )

    def _delete_jobs(self, where: str, params: tuple) -> int:
        """Delete jobs and the items they did not download.

        Downloaded items stay, detached (job_id NULL): they are the library,
        and clearing the queue's history must not empty it.
        """
        with self._lock, self._db:
            self._db.execute(
                f"DELETE FROM items WHERE job_id IN (SELECT id FROM jobs WHERE {where})"
                f" AND (status NOT IN ({_marks(ON_DISK)}) OR path IS NULL)",
                (*params, *ON_DISK),
            )
            return self._db.execute(f"DELETE FROM jobs WHERE {where}", params).rowcount

    def delete_job(self, job_id: int) -> None:
        self._delete_jobs("id = ?", (job_id,))

    def clear_finished(self) -> int:
        return self._delete_jobs(f"status NOT IN ({_marks(JOB_ACTIVE)})", JOB_ACTIVE)

    # ---- items -------------------------------------------------------------

    def upsert_item(self, job_id: int, position: int, media_id: str, **meta: Any) -> dict:
        """Record a discovered item, reusing its row when a job is re-run."""
        meta = {k: meta.get(k) for k in ITEM_META}
        existing = self._one(
            "SELECT * FROM items WHERE job_id = ? AND position = ?", (job_id, position)
        )
        if existing is not None and existing["media_id"] == media_id:
            sets = ", ".join(f"{k} = COALESCE(:{k}, {k})" for k in meta)
            self._exec(f"UPDATE items SET {sets} WHERE id = :id", {**meta, "id": existing["id"]})
            return self.item(existing["id"])
        if existing is not None:
            # The source changed underneath (a playlist was reordered).
            self._exec("DELETE FROM items WHERE id = ?", (existing["id"],))
        cur = self._exec(
            "INSERT INTO items (job_id, position, media_id, media_type, title, artist,"
            " album, artwork, duration_ms, status, created_at) VALUES (:job_id,"
            " :position, :media_id, :media_type, :title, :artist, :album, :artwork,"
            " :duration_ms, :status, :now)",
            {
                "job_id": job_id,
                "position": position,
                "media_id": media_id,
                "status": PENDING,
                "now": time.time(),
                **meta,
            },
        )
        return self.item(cur.lastrowid)

    def item(self, item_id: int) -> dict | None:
        return self._one("SELECT * FROM items WHERE id = ?", (item_id,))

    def items(self, job_id: int) -> list[dict]:
        return self._all(
            "SELECT * FROM items WHERE job_id = ? ORDER BY position", (job_id,)
        )

    def trim_items(self, job_id: int, count: int) -> None:
        """Drop rows past ``count`` after a re-run found fewer items."""
        self._exec(
            "DELETE FROM items WHERE job_id = ? AND position >= ?", (job_id, count)
        )

    def set_item(self, item_id: int, status: str, **fields: Any) -> dict:
        allowed = {"path", "codec", "bytes", "error"}
        fields = {k: v for k, v in fields.items() if k in allowed}
        finished = None if status in ITEM_OPEN else time.time()
        if status == ITEM_RUNNING:
            fields.setdefault("error", None)
        sets = "".join(f", {k} = :{k}" for k in fields)
        self._exec(
            f"UPDATE items SET status = :status, finished_at = :finished{sets}"
            " WHERE id = :id",
            {"status": status, "finished": finished, "id": item_id, **fields},
        )
        return self.item(item_id)

    def library(self, query: str = "", limit: int = 500, offset: int = 0) -> list[dict]:
        """Newest copy of each media item that is on disk, newest first."""
        params: list[Any] = list(ON_DISK)
        where = f"status IN ({_marks(ON_DISK)}) AND path IS NOT NULL"
        if query:
            where += " AND (title LIKE ? OR artist LIKE ? OR album LIKE ?)"
            like = f"%{query}%"
            params += [like, like, like]
        return self._all(
            f"SELECT * FROM items WHERE id IN (SELECT MAX(id) FROM items WHERE {where}"
            " GROUP BY media_id) ORDER BY finished_at DESC LIMIT ? OFFSET ?",
            (*params, limit, offset),
        )

    def on_disk(self, media_ids: list[str]) -> dict[str, str]:
        """media_id -> path for the ids already downloaded."""
        if not media_ids:
            return {}
        rows = self._all(
            f"SELECT media_id, path FROM items WHERE media_id IN ({_marks(media_ids)})"
            f" AND status IN ({_marks(ON_DISK)}) AND path IS NOT NULL",
            (*media_ids, *ON_DISK),
        )
        return {r["media_id"]: r["path"] for r in rows}


def _marks(values) -> str:
    return ", ".join("?" for _ in values)


_JOB_SELECT = f"""
SELECT j.*,
       COUNT(i.id) AS total,
       SUM(i.status IN ('{DOWNLOADED}', '{OVERWRITTEN}')) AS downloaded,
       SUM(i.status = '{SKIPPED}') AS skipped,
       SUM(i.status IN ('{ITEM_FAILED}', '{UNAVAILABLE}')) AS failed,
       SUM(i.status IN ('{PENDING}', '{ITEM_RUNNING}')) AS remaining
FROM jobs j LEFT JOIN items i ON i.job_id = j.id
"""
