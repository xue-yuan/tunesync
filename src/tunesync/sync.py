"""Spotify sync: Spotify says what to download, this program knows what is done.

The user picks *source* playlists on Spotify (the API cannot see folders, so
they are chosen once in the UI, from a list or by link). A source is either
"download" (tracks wanted) or "reference" (tracks believed to be downloaded
already, such as the old "Downloaded" playlists: never downloaded
automatically, only checked against the library). A sync:

1. reads the source playlists and records each track once (by Spotify ID),
   with which sources contain it. A reference source is read once and kept
   until the user asks to read it again; an unchanged download source is
   not read again either (see ``_read_sources``);
2. scans the library folder (set in Settings) for music already on
   disk (library_scan.py);
3. decides for each track whether it is downloaded: a manager download
   whose file still exists, or a scanned file with the same Apple Music ID,
   ISRC, or title and artist;
4. matches the tracks not on disk against Apple Music (ISRC first, then
   search; matching.py), keeping both halves side by side for review;
5. for sources with "remove after download" on, removes the downloaded
   tracks from that Spotify playlist.

Downloading is separate and explicit: it queues one job whose items are the
matched songs, each tagged with its source playlist's name, so the
``{playlist_title}`` path templates give one folder per source playlist. A
track in several sources is downloaded once, for the first source listed.

Tracks no longer in any source stay recorded. Downloaded ones remain the
program's own "Downloaded" list. One never downloaded that the user took out
of its Spotify playlist is no longer wanted and is hidden; one whose source
the user stopped syncing keeps its state (``kept_role``) until discarded,
since stopping a source is not a verdict on its tracks.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import sqlite3
import threading
import time
from collections import defaultdict
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

from gamdl.download import PlaylistTags

from . import store as st
from .catalog import artwork_url
from .engine import Engine, short_error
from .hub import Hub
from .library_scan import LocalIndex, scan
from .matching import classify, is_compilation, rank, score, search_terms
from .paths import data_dir
from .settings import SettingsStore
from .spotify import SpotifyAccount, SpotifyAuthRequired, SpotifyError

log = logging.getLogger(__name__)

SCHEMA = """
CREATE TABLE IF NOT EXISTS sp_sources (
    playlist_id           TEXT PRIMARY KEY,
    name                  TEXT,
    owner                 TEXT,
    artwork               TEXT,
    url                   TEXT,
    snapshot_id           TEXT,
    remove_after_download INTEGER NOT NULL DEFAULT 0,
    file_to               TEXT,
    file_to_name          TEXT,
    role                  TEXT NOT NULL DEFAULT 'download',
    position              INTEGER NOT NULL,
    synced_at             REAL,
    error                 TEXT,
    added_at              REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS sp_tracks (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    key             TEXT NOT NULL UNIQUE,
    sp_id           TEXT,
    sp_uri          TEXT,
    sp_title        TEXT NOT NULL,
    sp_artists      TEXT,
    sp_album        TEXT,
    sp_artwork      TEXT,
    sp_duration_ms  INTEGER,
    sp_isrc         TEXT,
    sp_explicit     INTEGER,
    sp_url          TEXT,
    status          TEXT NOT NULL,
    method          TEXT,
    score           REAL,
    am_id           TEXT,
    am_title        TEXT,
    am_artist       TEXT,
    am_album        TEXT,
    am_artwork      TEXT,
    am_duration_ms  INTEGER,
    am_url          TEXT,
    am_isrc         TEXT,
    am_explicit     INTEGER,
    candidates      TEXT,
    error           TEXT,
    matched_at      REAL,
    path            TEXT,
    found_by        TEXT,
    downloaded_at   REAL,
    origin_name     TEXT,
    removed_from    TEXT,
    removed_at      REAL,
    discarded_at    REAL,
    kept_role       TEXT,
    first_seen      REAL NOT NULL,
    updated_at      REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS sp_tracks_am ON sp_tracks(am_id);
CREATE TABLE IF NOT EXISTS sp_members (
    playlist_id TEXT NOT NULL REFERENCES sp_sources(playlist_id) ON DELETE CASCADE,
    position    INTEGER NOT NULL,
    track_id    INTEGER NOT NULL REFERENCES sp_tracks(id) ON DELETE CASCADE,
    PRIMARY KEY (playlist_id, position)
);
CREATE INDEX IF NOT EXISTS sp_members_track ON sp_members(track_id);
CREATE TABLE IF NOT EXISTS sp_filed (
    track_id    INTEGER NOT NULL REFERENCES sp_tracks(id) ON DELETE CASCADE,
    playlist_id TEXT NOT NULL,
    filed_at    REAL NOT NULL,
    PRIMARY KEY (track_id, playlist_id)
);
CREATE TABLE IF NOT EXISTS local_files (
    path     TEXT PRIMARY KEY,
    size     INTEGER,
    mtime    REAL,
    title    TEXT,
    artist   TEXT,
    album    TEXT,
    isrc     TEXT,
    title_id TEXT
);
"""

# Match statuses. matched: found with confidence; uncertain: found, needs a
# look; confirmed: uncertain, accepted; manual: picked by the user; rejected:
# the user said the match is wrong; not_found: nothing close on Apple Music.
PENDING, MATCHED, UNCERTAIN = "pending", "matched", "uncertain"
CONFIRMED, MANUAL, REJECTED = "confirmed", "manual", "rejected"
NOT_FOUND, ERROR = "not_found", "error"
INCLUDED = (MATCHED, CONFIRMED, MANUAL)
MISSING = (NOT_FOUND, REJECTED)

# Track states shown in the UI, derived from match status and the file.
DOWNLOADED, FILE_MISSING, TO_DOWNLOAD = "downloaded", "missing", "to_download"
REVIEW, NOT_ON_AM, UNMATCHED, FAILED, DROPPED = (
    "review", "not_on_am", "pending", "error", "dropped",
)
# Given up by the user (deleted after listening, say): never downloaded again.
DISCARDED = "discarded"
STATES = (
    TO_DOWNLOAD, REVIEW, NOT_ON_AM, FILE_MISSING, DOWNLOADED, UNMATCHED, FAILED, DISCARDED,
)

SOURCE_FIELDS = (
    "sp_id", "sp_uri", "sp_title", "sp_artists", "sp_album", "sp_artwork",
    "sp_duration_ms", "sp_isrc", "sp_explicit", "sp_url",
)
AM_FIELDS = {
    "id": "am_id",
    "name": "am_title",
    "artist": "am_artist",
    "album": "am_album",
    "artwork": "am_artwork",
    "duration_ms": "am_duration_ms",
    "url": "am_url",
    "isrc": "am_isrc",
    "explicit": "am_explicit",
}
MATCH_FIELDS = (
    "status", "method", "score", *AM_FIELDS.values(), "candidates", "error", "matched_at",
)
LOCAL_COLUMNS = ("path", "size", "mtime", "title", "artist", "album", "isrc", "title_id")

# Source roles.
DOWNLOAD_ROLE, REFERENCE_ROLE = "download", "reference"
ROLES = (DOWNLOAD_ROLE, REFERENCE_ROLE)

DOWNLOAD_PREFIX = "spotify:"
DOWNLOAD_KINDS = {TO_DOWNLOAD: "Spotify 待下載", FILE_MISSING: "Spotify 重新下載（檔案缺漏）"}
TRACK_KIND = "track:"

MATCH_CONCURRENCY = 4
SEARCH_LIMIT = 10
MAX_CANDIDATES = 5
NOT_FOUND_RETRY = 3 * 86400  # Apple Music adds music; look again after this
PUBLISH_INTERVAL = 0.4
REMOVAL_DELAY = 3.0
AUTO_TICK = 30.0  # how often the automatic-sync scheduler looks at the clock

_PLAYLIST_REF = re.compile(r"playlist[/:]([A-Za-z0-9]{22})(?![A-Za-z0-9])")
_PLAYLIST_ID = re.compile(r"[A-Za-z0-9]{22}")


def playlist_id_from(text: str) -> str | None:
    """A playlist ID from a share link, a spotify: URI or the bare ID."""
    text = text.strip()
    if _PLAYLIST_ID.fullmatch(text):
        return text
    match = _PLAYLIST_REF.search(text)
    return match.group(1) if match else None


class SyncError(Exception):
    """A request that cannot be done right now; shown as is."""


def _row(cursor: sqlite3.Cursor, row: tuple) -> dict[str, Any]:
    return {col[0]: value for col, value in zip(cursor.description, row)}


def _marks(values) -> str:
    return ", ".join("?" for _ in values)


def _decode(row: dict | None) -> dict | None:
    if row is None:
        return None
    if "sp_artists" in row:
        row["sp_artists"] = json.loads(row["sp_artists"] or "[]")
    if "candidates" in row:
        row["candidates"] = json.loads(row["candidates"] or "[]")
    for key in ("sp_explicit", "am_explicit"):
        if row.get(key) is not None:
            row[key] = bool(row[key])
    return row


def _encode(fields: dict[str, Any]) -> dict[str, Any]:
    out = dict(fields)
    for key in ("sp_artists", "candidates"):
        if out.get(key) is not None and not isinstance(out[key], str):
            out[key] = json.dumps(out[key], ensure_ascii=False)
    for key in ("sp_explicit", "am_explicit"):
        if out.get(key) is not None:
            out[key] = int(bool(out[key]))
    return out


def track_key(track: dict[str, Any]) -> str:
    """Identity of a Spotify track across playlists and syncs."""
    if track.get("sp_id"):
        return f"id:{track['sp_id']}"
    artists = track.get("sp_artists") or []
    return f"local:{track.get('sp_title')}|{'/'.join(artists)}"


def state_of(row: dict[str, Any], *, wanted: bool, reference: bool, exists: bool) -> str:
    """The UI state of a track.

    ``wanted``: in a download source. ``reference``: in a reference source,
    so it should be on disk already; if it is not, the library is missing it.
    """
    if row.get("discarded_at"):
        return DISCARDED
    if row.get("path"):
        return DOWNLOADED if exists else FILE_MISSING
    if not wanted:
        return FILE_MISSING if reference else DROPPED
    status = row["status"]
    if status in INCLUDED:
        return TO_DOWNLOAD
    if status == UNCERTAIN:
        return REVIEW
    if status in MISSING:
        return NOT_ON_AM
    if status == ERROR:
        return FAILED
    return UNMATCHED


class SyncStore:
    """Sources, tracks, memberships and the library scan, in manager.sqlite3.

    Uses its own connection; WAL mode lets it share the file with ``Store``.
    """

    def __init__(self, path: Path | None = None) -> None:
        self.path = path or data_dir() / "manager.sqlite3"
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(self.path, check_same_thread=False)
        self._db.row_factory = _row
        self._db.execute("PRAGMA foreign_keys = ON")
        self._db.execute("PRAGMA journal_mode = WAL")
        self._db.executescript(SCHEMA)
        self._migrate()
        self._lock = threading.Lock()

    def _migrate(self) -> None:
        """Columns added after a database was first created."""
        columns = {r["name"] for r in self._db.execute("PRAGMA table_info(sp_sources)")}
        if "role" not in columns:
            with self._db:
                self._db.execute(
                    "ALTER TABLE sp_sources ADD COLUMN role TEXT NOT NULL DEFAULT 'download'"
                )
        track_columns = {r["name"] for r in self._db.execute("PRAGMA table_info(sp_tracks)")}
        if "discarded_at" not in track_columns:
            with self._db:
                self._db.execute("ALTER TABLE sp_tracks ADD COLUMN discarded_at REAL")
        if "kept_role" not in track_columns:
            with self._db:
                self._db.execute("ALTER TABLE sp_tracks ADD COLUMN kept_role TEXT")
        if "file_to" not in columns:
            with self._db:
                self._db.execute("ALTER TABLE sp_sources ADD COLUMN file_to TEXT")
                self._db.execute("ALTER TABLE sp_sources ADD COLUMN file_to_name TEXT")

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

    # ---- sources ---------------------------------------------------------------

    def sources(self) -> list[dict]:
        rows = self._all("SELECT * FROM sp_sources ORDER BY position, added_at")
        for row in rows:
            row["remove_after_download"] = bool(row["remove_after_download"])
        return rows

    def source(self, playlist_id: str) -> dict | None:
        row = self._one("SELECT * FROM sp_sources WHERE playlist_id = ?", (playlist_id,))
        if row is not None:
            row["remove_after_download"] = bool(row["remove_after_download"])
        return row

    def add_source(self, meta: dict[str, Any], role: str = DOWNLOAD_ROLE) -> dict:
        position = (self._one("SELECT MAX(position) AS m FROM sp_sources") or {}).get("m")
        self._exec(
            "INSERT INTO sp_sources (playlist_id, name, owner, artwork, url, role, position,"
            " added_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT (playlist_id) DO NOTHING",
            (
                meta["id"],
                meta.get("name"),
                meta.get("owner"),
                meta.get("artwork"),
                meta.get("url"),
                role,
                (position or 0) + 1,
                time.time(),
            ),
        )
        return self.source(meta["id"])

    def update_source(self, playlist_id: str, **fields: Any) -> None:
        allowed = {
            "name", "owner", "artwork", "url", "snapshot_id", "remove_after_download",
            "synced_at", "error", "position", "role", "file_to", "file_to_name",
        }
        fields = {k: v for k, v in fields.items() if k in allowed}
        if "remove_after_download" in fields:
            fields["remove_after_download"] = int(bool(fields["remove_after_download"]))
        if fields:
            sets = ", ".join(f"{k} = :{k}" for k in fields)
            self._exec(
                f"UPDATE sp_sources SET {sets} WHERE playlist_id = :pid",
                {**fields, "pid": playlist_id},
            )

    def delete_source(self, playlist_id: str) -> None:
        """Stop syncing a source. Its tracks keep the role it gave them
        (download wins over reference), so ones not on disk stay listed."""
        with self._lock, self._db:
            source = self._db.execute(
                "SELECT role FROM sp_sources WHERE playlist_id = ?", (playlist_id,)
            ).fetchone()
            if source is not None:
                self._db.execute(
                    "UPDATE sp_tracks SET kept_role = CASE"
                    " WHEN kept_role = :download OR :role = :download THEN :download"
                    " ELSE :reference END"
                    " WHERE id IN (SELECT track_id FROM sp_members WHERE playlist_id = :pid)",
                    {"download": DOWNLOAD_ROLE, "reference": REFERENCE_ROLE,
                     "role": source["role"], "pid": playlist_id},
                )
            self._db.execute("DELETE FROM sp_sources WHERE playlist_id = ?", (playlist_id,))

    # ---- tracks ----------------------------------------------------------------

    def set_members(self, playlist_id: str, tracks: list[dict[str, Any]], origin: str) -> None:
        """Record a fresh read of one source playlist."""
        now = time.time()
        with self._lock, self._db:
            ids: list[int] = []
            for track in tracks:
                fields = _encode({k: track.get(k) for k in SOURCE_FIELDS})
                key = track_key(track)
                existing = self._db.execute(
                    "SELECT id FROM sp_tracks WHERE key = ?", (key,)
                ).fetchone()
                if existing is None:
                    cur = self._db.execute(
                        f"INSERT INTO sp_tracks (key, {', '.join(SOURCE_FIELDS)}, status,"
                        " origin_name, first_seen, updated_at) VALUES (:key,"
                        f" {', '.join(':' + f for f in SOURCE_FIELDS)}, :status, :origin,"
                        " :now, :now)",
                        {**fields, "key": key, "status": PENDING, "origin": origin, "now": now},
                    )
                    ids.append(cur.lastrowid)
                else:
                    sets = ", ".join(f"{k} = :{k}" for k in SOURCE_FIELDS)
                    self._db.execute(
                        f"UPDATE sp_tracks SET {sets}, kept_role = NULL, updated_at = :now WHERE id = :id",
                        {**fields, "now": now, "id": existing["id"]},
                    )
                    ids.append(existing["id"])
            self._db.execute("DELETE FROM sp_members WHERE playlist_id = ?", (playlist_id,))
            self._db.executemany(
                "INSERT INTO sp_members (playlist_id, position, track_id) VALUES (?, ?, ?)",
                [(playlist_id, position, track_id) for position, track_id in enumerate(ids)],
            )

    def members(self) -> list[dict]:
        return self._all(
            "SELECT m.playlist_id, m.position, m.track_id FROM sp_members m"
            " JOIN sp_sources s ON s.playlist_id = m.playlist_id"
            " ORDER BY s.position, s.added_at, m.position"
        )

    def tracks(self, *, light: bool = False) -> list[dict]:
        columns = "*"
        if light:
            columns = ", ".join(
                c for c in _TRACK_COLUMNS if c != "candidates"
            )
        return [_decode(r) for r in self._all(f"SELECT {columns} FROM sp_tracks")]

    def track(self, track_id: int) -> dict | None:
        return _decode(self._one("SELECT * FROM sp_tracks WHERE id = ?", (track_id,)))

    def tracks_by_am_id(self, am_id: str) -> list[dict]:
        return [
            _decode(r) for r in self._all("SELECT * FROM sp_tracks WHERE am_id = ?", (am_id,))
        ]

    def set_match(self, track_id: int, **fields: Any) -> dict:
        fields = _encode({k: v for k, v in fields.items() if k in MATCH_FIELDS})
        if fields:
            sets = ", ".join(f"{k} = :{k}" for k in fields)
            self._exec(
                f"UPDATE sp_tracks SET {sets}, updated_at = :now WHERE id = :id",
                {**fields, "now": time.time(), "id": track_id},
            )
        return self.track(track_id)

    def set_file(self, track_id: int, path: str, found_by: str, origin: str | None = None) -> None:
        now = time.time()
        self._exec(
            "UPDATE sp_tracks SET path = ?, found_by = ?, downloaded_at = COALESCE(downloaded_at, ?),"
            " origin_name = COALESCE(?, origin_name), updated_at = ? WHERE id = ?",
            (path, found_by, now, origin, now, track_id),
        )

    def clear_file(self, track_id: int, kept_role: str | None = None) -> None:
        """Unlink a file that turned out not to be this track. ``kept_role``
        keeps a track that is in no source listed (see ``delete_source``)."""
        self._exec(
            "UPDATE sp_tracks SET path = NULL, found_by = NULL, downloaded_at = NULL,"
            " kept_role = COALESCE(kept_role, ?), updated_at = ? WHERE id = ?",
            (kept_role, time.time(), track_id),
        )

    def confirm_uncertain(self) -> int:
        return self._exec(
            "UPDATE sp_tracks SET status = ?, updated_at = ? WHERE status = ?",
            (CONFIRMED, time.time(), UNCERTAIN),
        ).rowcount

    def mark_removed(self, playlist_id: str, name: str, track_ids: list[int]) -> None:
        if not track_ids:
            return
        now = time.time()
        with self._lock, self._db:
            self._db.execute(
                f"DELETE FROM sp_members WHERE playlist_id = ? AND track_id IN ({_marks(track_ids)})",
                (playlist_id, *track_ids),
            )
            self._db.execute(
                f"UPDATE sp_tracks SET removed_from = ?, removed_at = ?, updated_at = ?"
                f" WHERE id IN ({_marks(track_ids)})",
                (name, now, now, *track_ids),
            )

    def filed(self, playlist_id: str) -> set[int]:
        """Tracks once added to this playlist, whether or not they still are."""
        rows = self._all("SELECT track_id FROM sp_filed WHERE playlist_id = ?", (playlist_id,))
        return {r["track_id"] for r in rows}

    def filed_to(self, track_id: int) -> list[str]:
        rows = self._all("SELECT playlist_id FROM sp_filed WHERE track_id = ?", (track_id,))
        return [r["playlist_id"] for r in rows]

    def set_discarded(self, track_id: int, discarded: bool) -> dict:
        now = time.time()
        self._exec(
            "UPDATE sp_tracks SET discarded_at = ?, updated_at = ? WHERE id = ?",
            (now if discarded else None, now, track_id),
        )
        return self.track(track_id)

    def mark_filed(self, playlist_id: str, track_ids: list[int]) -> None:
        now = time.time()
        with self._lock, self._db:
            self._db.executemany(
                "INSERT OR IGNORE INTO sp_filed (track_id, playlist_id, filed_at) VALUES (?, ?, ?)",
                [(track_id, playlist_id, now) for track_id in track_ids],
            )

    # ---- library scan ----------------------------------------------------------

    def local_files(self) -> list[dict]:
        return self._all("SELECT * FROM local_files")

    def replace_local_files(self, rows: list[dict[str, Any]]) -> None:
        with self._lock, self._db:
            self._db.execute("DELETE FROM local_files")
            self._db.executemany(
                f"INSERT INTO local_files ({', '.join(LOCAL_COLUMNS)}) VALUES"
                f" ({', '.join(':' + c for c in LOCAL_COLUMNS)})",
                [{c: r.get(c) for c in LOCAL_COLUMNS} for r in rows],
            )

    def local_count(self) -> int:
        return (self._one("SELECT COUNT(*) AS n FROM local_files") or {}).get("n") or 0


_TRACK_COLUMNS = (
    "id", "key", *SOURCE_FIELDS, *MATCH_FIELDS, "path", "found_by", "downloaded_at",
    "origin_name", "removed_from", "removed_at", "discarded_at", "kept_role", "first_seen",
    "updated_at",
)


# ---- Apple Music matching -------------------------------------------------------


def candidate(resource: dict[str, Any]) -> dict[str, Any]:
    """An Apple Music catalog song, reduced to what matching and review use.

    The album fields are filled when the request included ``albums``.
    """
    attrs = resource.get("attributes") or {}
    albums = ((resource.get("relationships") or {}).get("albums") or {}).get("data") or []
    album = (albums[0].get("attributes") or {}) if albums else {}
    return {
        "id": resource.get("id"),
        "name": attrs.get("name"),
        "artist": attrs.get("artistName"),
        "album": attrs.get("albumName"),
        "album_artist": album.get("artistName"),
        "compilation": bool(album.get("isCompilation")),
        "artwork": artwork_url(attrs, 120),
        "duration_ms": attrs.get("durationInMillis"),
        "url": attrs.get("url"),
        "isrc": attrs.get("isrc"),
        "explicit": attrs.get("contentRating") == "explicit",
    }


def source_of(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "title": row["sp_title"],
        "artists": row["sp_artists"] or [],
        "album": row["sp_album"],
        "duration_ms": row["sp_duration_ms"],
        "isrc": row["sp_isrc"],
        "explicit": row["sp_explicit"],
    }


def am_fields(chosen: dict[str, Any] | None) -> dict[str, Any]:
    return {column: (chosen or {}).get(key) for key, column in AM_FIELDS.items()}


async def songs_by_isrc(api: Any, isrc: str) -> dict[str, Any]:
    """Catalog songs with one ISRC, each with its album (to spot compilations).

    gamdl's ``get_songs_by_isrc`` takes no ``include``; its public
    ``get_extended_api_data`` fetches any AMP path, so the same request is
    made here with ``include=albums`` added.
    """
    query = urlencode({"filter[isrc]": isrc, "include": "albums", "l": api.language})
    return await api.get_extended_api_data(f"/v1/catalog/{api.storefront}/songs?{query}")


async def search_songs(api: Any, term: str) -> dict[str, Any]:
    """Catalog song search, each result with its album."""
    query = urlencode(
        {"term": term, "types": "songs", "limit": SEARCH_LIMIT, "include[songs]": "albums"}
    )
    return await api.get_extended_api_data(f"/v1/catalog/{api.storefront}/search?{query}")


async def lookup(api: Any, row: dict[str, Any]) -> dict[str, Any]:
    """Find a Spotify track in the Apple Music catalog; returns match fields."""
    source = source_of(row)
    candidates: list[dict[str, Any]] = []
    if source["isrc"]:
        response = await songs_by_isrc(api, source["isrc"])
        candidates = [
            candidate(r) for r in response.get("data") or [] if r.get("type", "songs") == "songs"
        ]
    # Apple caps an ISRC lookup at a few dozen releases, and a popular song's
    # compilations can crowd out its own album; a search usually finds it.
    if not candidates or all(is_compilation(c) for c in candidates):
        for term in search_terms(source["title"], source["artists"]):
            response = await search_songs(api, term)
            group = (response.get("results") or {}).get("songs") or {}
            found = [candidate(r) for r in group.get("data") or []]
            if found:
                candidates += found
                break
    ranked = rank(source, candidates)
    best_score, best = ranked[0] if ranked else (0.0, None)
    status = classify(source, best, best_score)
    isrc = (source["isrc"] or "").upper()
    method = "isrc" if best and isrc and (best.get("isrc") or "").upper() == isrc else "search"
    return {
        "status": status,
        "method": method if best else None,
        "score": best_score if best else None,
        "candidates": [{**c, "score": s} for s, c in ranked[:MAX_CANDIDATES]],
        "error": None,
        "matched_at": time.time(),
        **am_fields(best if status != NOT_FOUND else None),
    }


# ---- service --------------------------------------------------------------------


class SyncService:
    def __init__(
        self,
        store: SyncStore,
        spotify: SpotifyAccount,
        engine: Engine,
        settings: SettingsStore,
        hub: Hub,
    ) -> None:
        self.store = store
        self.spotify = spotify
        self.engine = engine
        self.settings = settings
        self.hub = hub
        self._task: asyncio.Task | None = None
        self._rerun = False
        self._removal: asyncio.Task | None = None
        self._removal_lock = asyncio.Lock()
        self._progress: dict[str, Any] | None = None
        self._error: str | None = None
        self._library_error: str | None = None
        self._synced_at: float | None = None
        self._scanned_at: float | None = None
        self._published = 0.0
        self._scheduler: asyncio.Task | None = None
        self._next_auto: float | None = None
        self._auto_interval: int | None = None
        engine.register_provider(DOWNLOAD_PREFIX, self._download_source)
        engine.add_item_listener(self._item_done)

    def start_scheduler(self) -> None:
        if self._scheduler is None:
            self._scheduler = asyncio.create_task(self._auto_loop(), name="spotify-auto-sync")

    async def stop(self) -> None:
        tasks = [t for t in (self._task, self._removal, self._scheduler) if t is not None]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await self.spotify.aclose()

    @property
    def running(self) -> bool:
        return self._task is not None and not self._task.done()

    # ---- views -----------------------------------------------------------------

    def _snapshot(self) -> tuple[list[dict], dict[int, list[str]]]:
        """Light track rows with their state, and track id -> source ids."""
        context = self._context()
        rows = self.store.tracks(light=True)
        for row in rows:
            self._with_state(row, context)
        return rows, context[0]

    @staticmethod
    def _state(row: dict[str, Any], sources: list[str], roles: dict[str, str]) -> str:
        return state_of(
            row,
            wanted=any(roles.get(p) == DOWNLOAD_ROLE for p in sources)
            or row.get("kept_role") == DOWNLOAD_ROLE,
            reference=any(roles.get(p) == REFERENCE_ROLE for p in sources)
            or row.get("kept_role") == REFERENCE_ROLE,
            exists=bool(row["path"]) and os.path.exists(row["path"]),
        )

    def overview(self) -> dict[str, Any]:
        rows, membership = self._snapshot()
        totals = {state: 0 for state in STATES}
        per_source: dict[str, dict[str, int]] = defaultdict(lambda: {s: 0 for s in STATES})
        for row in rows:
            if row["state"] in totals:
                totals[row["state"]] += 1
            for playlist_id in row["sources"]:
                per_source[playlist_id][row["state"]] += 1
        sources = []
        for source in self.store.sources():
            counts = per_source[source["playlist_id"]]
            sources.append({**source, "counts": counts, "total": sum(counts.values())})
        settings = self.settings.get()
        synced = [s["synced_at"] for s in sources if s["synced_at"]]
        return {
            "running": self.running,
            "progress": self._progress,
            "error": self._error,
            "synced_at": self._synced_at or (max(synced) if synced else None),
            "auto": {
                "enabled": settings.auto_sync,
                "minutes": settings.auto_sync_minutes,
                "download": settings.auto_download,
                "next_at": self._next_auto if settings.auto_sync else None,
            },
            "counts": totals,
            "sources": sources,
            "library": {
                "dir": settings.library_dir,
                "files": self.store.local_count(),
                "scanned_at": self._scanned_at,
                "error": self._library_error,
            },
        }

    def tracks(self, state: str | None = None, source: str | None = None) -> list[dict]:
        rows, _ = self._snapshot()
        names = {s["playlist_id"]: s["name"] for s in self.store.sources()}
        order = {m["track_id"]: i for i, m in reversed(list(enumerate(self.store.members())))}
        out = []
        for row in rows:
            if row["state"] == DROPPED:
                continue
            if state and row["state"] != state:
                continue
            if source and source not in row["sources"]:
                continue
            row["source_names"] = [names.get(p) for p in row["sources"]]
            out.append(row)
        out.sort(key=lambda r: (r["id"] not in order, order.get(r["id"], 0), -(r["downloaded_at"] or 0)))
        return out

    def track(self, track_id: int) -> dict:
        row = self.store.track(track_id)
        if row is None:
            raise KeyError(track_id)
        return self._with_state(row)

    def _context(self) -> tuple[dict[int, list[str]], dict[str, str], dict[str, str]]:
        """Track id -> source ids (in source order), source id -> name and -> role."""
        membership: dict[int, list[str]] = defaultdict(list)
        for m in self.store.members():
            if m["playlist_id"] not in membership[m["track_id"]]:
                membership[m["track_id"]].append(m["playlist_id"])
        sources = self.store.sources()
        names = {s["playlist_id"]: s["name"] for s in sources}
        roles = {s["playlist_id"]: s["role"] for s in sources}
        return membership, names, roles

    def _with_state(
        self,
        row: dict[str, Any],
        context: tuple[dict[int, list[str]], dict[str, str], dict[str, str]] | None = None,
    ) -> dict[str, Any]:
        membership, names, roles = context or self._context()
        sources = membership.get(row["id"], [])
        row["sources"] = sources
        row["source_names"] = [names.get(p) for p in sources]
        row["state"] = self._state(row, sources, roles)
        return row

    # ---- sources ---------------------------------------------------------------

    async def add_source(self, ref: str, role: str = DOWNLOAD_ROLE) -> dict:
        """Add a playlist by ID, share link or spotify: URI."""
        if role not in ROLES:
            raise SyncError(f"unknown role: {role}")
        playlist_id = playlist_id_from(ref)
        if playlist_id is None:
            raise SyncError("無法辨識的連結：請輸入 Spotify 播放清單的分享連結（open.spotify.com/playlist/…）")
        existing = self.store.source(playlist_id)
        if existing is not None:
            return existing
        meta = await self.spotify.playlist(playlist_id)
        if not meta["readable"]:
            raise SyncError("此播放清單非本人建立或協作，Spotify 不開放讀取其曲目")
        source = self.store.add_source(meta, role)
        self._publish(force=True)
        return source

    async def add_sources(self, refs: list[str], role: str = DOWNLOAD_ROLE) -> dict[str, list]:
        added, rejected = [], []
        for ref in refs:
            if not ref.strip():
                continue
            try:
                added.append(await self.add_source(ref, role))
            except (SyncError, SpotifyError) as exc:
                if isinstance(exc, SpotifyAuthRequired):
                    raise
                rejected.append({"input": ref.strip(), "reason": str(exc)})
        return {"added": added, "rejected": rejected}

    def update_source(self, playlist_id: str, **fields: Any) -> dict:
        source = self.store.source(playlist_id)
        if source is None:
            raise KeyError(playlist_id)
        if "role" in fields and fields["role"] not in ROLES:
            raise SyncError(f"unknown role: {fields['role']}")
        if "file_to" in fields:
            target = fields["file_to"] or None
            if target is not None and not _PLAYLIST_ID.fullmatch(target):
                raise SyncError("請選擇 Spotify 播放清單")
            if target == playlist_id:
                raise SyncError("目標不可為來源播放清單本身")
            fields["file_to"] = target
            fields["file_to_name"] = (fields.get("file_to_name") or None) if target else None
        if (fields.get("remove_after_download") or fields.get("file_to")) and not self.spotify.can_modify:
            raise SyncError("修改 Spotify 播放清單須具備修改權限：請登出後重新連結 Spotify")
        self.store.update_source(playlist_id, **fields)
        if fields.get("remove_after_download") or fields.get("file_to"):
            self._schedule_removal()
        self._publish(force=True)
        return self.store.source(playlist_id)

    def reread_source(self, playlist_id: str) -> None:
        """Read one source's tracks from Spotify again, in full, then sync."""
        if self.store.source(playlist_id) is None:
            raise KeyError(playlist_id)
        if self.running:
            raise SyncError("同步進行中，請於完成後再重新讀取")
        # Never read, as far as the next sync knows: read whatever its role,
        # and in full, since no snapshot can match.
        self.store.update_source(playlist_id, synced_at=None, snapshot_id=None)
        self.start()

    def delete_source(self, playlist_id: str) -> None:
        if self.store.source(playlist_id) is None:
            raise KeyError(playlist_id)
        self.store.delete_source(playlist_id)
        self.hub.publish("sync_reload", {})
        self._publish(force=True)

    # ---- running a sync --------------------------------------------------------

    def start(self, *, read_spotify: bool = True, scan_library: bool = True) -> None:
        if self.running:
            if not read_spotify and not scan_library:
                self._rerun = True
            return
        if read_spotify:
            # A sync of any kind resets the automatic schedule.
            self._next_auto = None
        self._task = asyncio.create_task(
            self._sync(read_spotify=read_spotify, scan_library=scan_library), name="spotify-sync"
        )

    async def wait(self) -> None:
        """For tests: until the current sync (and any rerun) has finished."""
        while self._task is not None and not self._task.done():
            await asyncio.wait({self._task})

    async def _sync(self, *, read_spotify: bool, scan_library: bool) -> None:
        self._error = None
        try:
            if read_spotify:
                await self._read_sources()
            if scan_library:
                await self._scan_library()
            self._resolve_files()
            await self._match()
            self._resolve_files()
            await self._move_downloaded()
            if read_spotify:
                self._synced_at = time.time()
                self._auto_download()
        except asyncio.CancelledError:
            raise
        except (SpotifyError, SyncError) as exc:
            self._error = str(exc)
        except Exception as exc:
            log.warning("sync failed", exc_info=True)
            self._error = short_error(exc)
        finally:
            self._progress = None
            self.hub.publish("sync_reload", {})
            self._publish(force=True)
        if self._rerun:
            self._rerun = False
            self._task = asyncio.create_task(
                self._sync(read_spotify=False, scan_library=False), name="spotify-sync"
            )

    def _set_progress(self, stage: str, done: int, total: int) -> None:
        self._progress = {"stage": stage, "done": done, "total": total}
        self._publish()

    async def _read_sources(self) -> None:
        """Read the source playlists, all at once (SpotifyAccount caps the
        requests in flight).

        A reference source is a record of the past, read once and kept: it is
        read again only after ``reread_source``. A download source is where
        new wishes appear, so every sync asks Spotify about it; Spotify changes
        a playlist's ``snapshot_id`` on every edit, so one whose snapshot
        matches the last successful read has the same tracks and only its
        details are fetched again."""
        sources = [
            s
            for s in self.store.sources()
            if s["role"] != REFERENCE_ROLE or s["synced_at"] is None
        ]
        if not sources:
            return
        if not self.spotify.connected:
            raise SpotifyAuthRequired("尚未連結 Spotify")
        done = 0
        self._set_progress("reading", done, len(sources))

        async def read(source: dict[str, Any]) -> None:
            nonlocal done
            playlist_id = source["playlist_id"]
            try:
                meta = await self.spotify.playlist(playlist_id)
                unchanged = (
                    source["synced_at"] is not None
                    and meta["snapshot_id"] is not None
                    and meta["snapshot_id"] == source["snapshot_id"]
                )
                tracks = None if unchanged else await self.spotify.playlist_tracks(playlist_id)
            except SpotifyAuthRequired:
                raise
            except SpotifyError as exc:
                self.store.update_source(playlist_id, error=str(exc))
            else:
                if tracks is not None:
                    self.store.set_members(playlist_id, tracks, meta["name"])
                self.store.update_source(
                    playlist_id,
                    name=meta["name"],
                    owner=meta["owner"],
                    artwork=meta["artwork"],
                    url=meta["url"],
                    snapshot_id=meta["snapshot_id"],
                    synced_at=time.time(),
                    error=None,
                )
            finally:
                done += 1
                self._set_progress("reading", done, len(sources))

        results = await asyncio.gather(*(read(s) for s in sources), return_exceptions=True)
        for result in results:
            if isinstance(result, BaseException):
                raise result
        self.hub.publish("sync_reload", {})

    async def _scan_library(self) -> None:
        root = self.settings.get().library_dir
        self._library_error = None
        if not root:
            return
        path = Path(root).expanduser()
        if not path.is_dir():
            self._library_error = f"找不到盤點資料夾：{path}"
            return
        self._set_progress("scanning", 0, 0)
        previous = {row["path"]: row for row in self.store.local_files()}
        rows = await asyncio.to_thread(scan, path, previous)
        self.store.replace_local_files(rows)
        self._scanned_at = time.time()

    def _resolve_files(self) -> None:
        """Link tracks to files: a manager download first, then the scan.

        A file the scan linked by name alone is checked again each time, so
        a stricter rule (an edit is another recording) also corrects old
        links. One that no longer counts is unlinked; a track then in no
        source keeps the role it had, so it shows as missing rather than
        vanishing: the role of the source it was moved out of, else
        reference (it was believed to be in the library)."""
        index = LocalIndex(self.store.local_files())
        rows = self.store.tracks(light=True)
        downloads = self.engine.store.on_disk([r["am_id"] for r in rows if r["am_id"]])
        members = {m["track_id"] for m in self.store.members()}
        roles = {s["name"]: s["role"] for s in self.store.sources()}
        for row in rows:
            query = {
                "am_id": row["am_id"],
                "isrcs": [row["sp_isrc"], row["am_isrc"]],
                "title": row["sp_title"],
                "artists": row["sp_artists"],
            }
            linked = bool(row["path"]) and os.path.exists(row["path"])
            if linked and (row["found_by"] != "scan" or index.accepts(row["path"], **query) is not False):
                continue
            found, how = None, None
            download = downloads.get(row["am_id"]) if row["am_id"] else None
            if download and os.path.exists(download):
                found, how = download, "download"
            else:
                found, how = index.find(**query), "scan"
            if found and found != row["path"]:
                self.store.set_file(row["id"], found, how)
            elif not found and linked:
                kept = None
                if row["id"] not in members:
                    moved_from = roles.get(row["removed_from"], DOWNLOAD_ROLE) if row["removed_from"] else None
                    kept = moved_from or REFERENCE_ROLE
                self.store.clear_file(row["id"], kept)

    async def _match(self) -> None:
        """Match the wanted tracks that are not on disk."""
        retry_before = time.time() - NOT_FOUND_RETRY

        def wanted() -> list[dict]:
            rows, _ = self._snapshot()
            out = []
            for row in rows:
                if row["state"] in (DOWNLOADED, DROPPED, DISCARDED):
                    continue
                due = row["status"] in (PENDING, ERROR) or (
                    row["status"] == NOT_FOUND and (row["matched_at"] or 0) < retry_before
                )
                if due:
                    out.append(row)
            return out

        rows = wanted()
        if not rows:
            return
        try:
            session = await self.engine.session()
        except Exception as exc:
            raise SyncError(f"Apple Music 尚未連線：{short_error(exc)}") from exc
        semaphore = asyncio.Semaphore(MATCH_CONCURRENCY)
        context = self._context()
        done = 0
        total = len(rows)

        async def one(row: dict[str, Any]) -> None:
            nonlocal done
            async with semaphore:
                try:
                    result = await lookup(session.api, row)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # noqa: BLE001 - recorded on the row
                    log.warning("matching %r failed", row["sp_title"], exc_info=True)
                    result = {"status": ERROR, "error": short_error(exc)}
            updated = self.store.set_match(row["id"], **result)
            self.hub.publish("sync_track", self._light(self._with_state(updated, context)))
            done += 1
            self._set_progress("matching", done, total)

        self._set_progress("matching", 0, total)
        await asyncio.gather(*(one(row) for row in rows))

    # ---- review ----------------------------------------------------------------

    async def act(self, track_id: int, action: str, am_id: str | None = None) -> dict:
        row = self.store.track(track_id)
        if row is None:
            raise KeyError(track_id)
        if action == "accept":
            if row["am_id"]:
                row = self.store.set_match(track_id, status=CONFIRMED)
            elif row["candidates"]:
                return await self.act(track_id, "pick", row["candidates"][0]["id"])
            else:
                raise SyncError("此曲目沒有可確認的配對")
        elif action == "reject":
            row = self.store.set_match(
                track_id, status=REJECTED, method=None, score=None, **am_fields(None)
            )
        elif action == "pick":
            if not am_id:
                raise SyncError("請選擇 Apple Music 曲目")
            chosen = next((c for c in row["candidates"] if c.get("id") == am_id), None)
            if chosen is None:
                session = await self.engine.session()
                response = await session.api.get_song(am_id, extend="", include="")
                data = response.get("data") or []
                if not data:
                    raise SyncError("Apple Music 查無此曲目")
                chosen = candidate(data[0])
            row = self.store.set_match(
                track_id,
                status=MANUAL,
                method="manual",
                score=score(source_of(row), chosen),
                error=None,
                matched_at=time.time(),
                **am_fields(chosen),
            )
        elif action == "discard":
            row = self.store.set_discarded(track_id, True)
            await self._unfile(row)
        elif action == "restore":
            row = self.store.set_discarded(track_id, False)
        elif action == "rematch":
            row = self.store.set_match(
                track_id, status=PENDING, method=None, score=None, error=None, **am_fields(None)
            )
            self.start(read_spotify=False, scan_library=False)
        else:
            raise SyncError(f"unknown action: {action}")
        full = self._with_state(row)
        self.hub.publish("sync_track", self._light(dict(full)))
        self._publish(force=True)
        return full

    def confirm_uncertain(self) -> int:
        count = self.store.confirm_uncertain()
        self.hub.publish("sync_reload", {})
        self._publish(force=True)
        return count

    @staticmethod
    def _light(row: dict[str, Any]) -> dict[str, Any]:
        row.pop("candidates", None)
        return row

    # ---- downloading -----------------------------------------------------------

    def download_rows(self, kind: str) -> list[dict]:
        """What a download job of this kind fetches, decided when it runs.

        Only confident or confirmed matches: an uncertain one is reviewed first.
        """
        if kind.startswith(TRACK_KIND):
            try:
                row = self.track(int(kind[len(TRACK_KIND) :]))
            except (KeyError, ValueError):
                return []
            ok = row["am_id"] and row["status"] in INCLUDED and row["state"] != DOWNLOADED
            return [row] if ok else []
        if kind not in DOWNLOAD_KINDS:
            raise SyncError(f"unknown download kind: {kind}")
        return [r for r in self.tracks(kind) if r["am_id"] and r["status"] in INCLUDED]

    def download_track(self, track_id: int) -> dict:
        row = self.track(track_id)
        if not self.download_rows(f"{TRACK_KIND}{track_id}"):
            raise SyncError("此曲目沒有已確定的 Apple Music 配對，或已下載")
        return self.engine.enqueue(
            f"{DOWNLOAD_PREFIX}{TRACK_KIND}{track_id}",
            {
                "kind": "spotify",
                "title": row["sp_title"],
                "subtitle": ", ".join(row["sp_artists"] or []),
                "artwork": row["sp_artwork"],
            },
        )

    def _auto_download(self) -> None:
        if not self.settings.get().auto_download:
            return
        try:
            self.download(TO_DOWNLOAD)
        except SyncError:
            pass  # nothing to download

    def download(self, kind: str) -> dict:
        rows = self.download_rows(kind)
        if not rows:
            raise SyncError("沒有待下載的曲目" if kind == TO_DOWNLOAD else "沒有可重新下載的曲目")
        return self.engine.enqueue(
            f"{DOWNLOAD_PREFIX}{kind}",
            {"kind": "spotify", "title": DOWNLOAD_KINDS[kind], "subtitle": f"{len(rows)} 首"},
        )

    async def _download_source(self, job: dict, resolver: Any):
        """Engine provider: the songs to download, each with its folder name."""
        kind = job["input"][len(DOWNLOAD_PREFIX) :]
        rows = self.download_rows(kind)
        sources = {s["playlist_id"]: s for s in self.store.sources()}
        for row in rows:
            origin = sources.get(row["sources"][0]) if row["sources"] else None
            tags = PlaylistTags(
                title=(origin or {}).get("name") or row["origin_name"] or "Spotify",
                artist=(origin or {}).get("owner"),
                playlist_id=(origin or {}).get("playlist_id"),
            )
            async for media in resolver.from_song(row["am_id"]):
                yield media, {"playlist_tags": tags}

    def _item_done(self, item: dict) -> None:
        """Engine listener: a finished download marks its tracks downloaded."""
        if item.get("status") not in st.ON_DISK or not item.get("path"):
            return
        rows = self.store.tracks_by_am_id(item["media_id"])
        if not rows:
            return
        context = self._context()
        for row in rows:
            self.store.set_file(row["id"], item["path"], "download")
            updated = self._with_state(self.store.track(row["id"]), context)
            self.hub.publish("sync_track", self._light(updated))
        self._publish()
        self._schedule_removal()

    # ---- moving downloaded tracks on Spotify -------------------------------------

    def _schedule_removal(self) -> None:
        if self._removal is not None and not self._removal.done():
            return

        async def later() -> None:
            await asyncio.sleep(REMOVAL_DELAY)
            try:
                await self._move_downloaded()
            except Exception:  # noqa: BLE001 - errors are recorded on sources
                log.warning("moving downloaded tracks failed", exc_info=True)
            self._publish(force=True)

        self._removal = asyncio.create_task(later(), name="spotify-removal")

    async def _move_downloaded(self) -> None:
        """For each source (download or reference): add its downloaded tracks to the source's
        ``file_to`` playlist, then remove them from the source if it says so.

        A track is added to a playlist once, ever (``sp_filed``), so taking it
        out of that playlist later sticks; one already there is not added
        again. Removal waits for the add: a failed add leaves the source as it
        was, so no track leaves Spotify without being recorded.
        """
        sources = [
            s
            for s in self.store.sources()
            if s["remove_after_download"] or s["file_to"]
        ]
        if not sources or not self.spotify.connected:
            return
        async with self._removal_lock:
            rows, membership = self._snapshot()
            downloaded = {r["id"]: r for r in rows if r["state"] == DOWNLOADED}
            for source in sources:
                playlist_id = source["playlist_id"]
                targets = [
                    downloaded[track_id]
                    for track_id, playlists in membership.items()
                    if playlist_id in playlists and track_id in downloaded
                ]
                targets = [r for r in targets if (r["sp_uri"] or "").startswith("spotify:track:")]
                if not targets:
                    continue
                if source["file_to"]:
                    try:
                        await self._file(source["file_to"], targets)
                    except SpotifyError as exc:
                        name = source["file_to_name"] or "指定的播放清單"
                        self.store.update_source(playlist_id, error=f"加入「{name}」失敗：{exc}")
                        continue
                if source["remove_after_download"]:
                    try:
                        await self.spotify.remove_items(playlist_id, [r["sp_uri"] for r in targets])
                    except SpotifyError as exc:
                        self.store.update_source(playlist_id, error=f"自動移除失敗：{exc}")
                        continue
                    self.store.mark_removed(playlist_id, source["name"], [r["id"] for r in targets])
                self.store.update_source(playlist_id, error=None)
            self.hub.publish("sync_reload", {})

    async def _unfile(self, row: dict[str, Any]) -> None:
        """Take a discarded track out of the playlists it was filed to, so a
        log of downloads does not list what was deleted. It stays recorded as
        filed: restoring it does not add it back."""
        uri = row.get("sp_uri") or ""
        targets = self.store.filed_to(row["id"])
        if not targets or not uri.startswith("spotify:track:") or not self.spotify.connected:
            return
        names = {s["file_to"]: s["file_to_name"] for s in self.store.sources() if s["file_to"]}
        for playlist_id in targets:
            try:
                await self.spotify.remove_items(playlist_id, [uri])
            except SpotifyError as exc:
                name = names.get(playlist_id) or "紀錄播放清單"
                self._publish_track(row)
                raise SyncError(f"已捨棄，但未能自「{name}」移除：{exc}") from exc

    def _publish_track(self, row: dict[str, Any]) -> None:
        full = self._with_state(dict(row))
        self.hub.publish("sync_track", self._light(dict(full)))
        self._publish(force=True)

    async def _file(self, playlist_id: str, rows: list[dict[str, Any]]) -> None:
        """Add the tracks not yet filed to ``playlist_id``, skipping ones it holds."""
        filed = self.store.filed(playlist_id)
        new = [r for r in rows if r["id"] not in filed]
        if not new:
            return
        present = {t["sp_uri"] for t in await self.spotify.playlist_tracks(playlist_id)}
        await self.spotify.add_items(playlist_id, [r["sp_uri"] for r in new if r["sp_uri"] not in present])
        self.store.mark_filed(playlist_id, [r["id"] for r in new])

    # ---- automatic sync ----------------------------------------------------------

    async def _auto_loop(self) -> None:
        while True:
            await asyncio.sleep(AUTO_TICK)
            try:
                self.auto_tick()
            except Exception:  # noqa: BLE001 - the scheduler must keep running
                log.warning("automatic sync check failed", exc_info=True)

    def auto_tick(self, now: float | None = None) -> bool:
        """Start a sync if automatic sync is on and one is due; True if started."""
        settings = self.settings.get()
        if not settings.auto_sync:
            self._next_auto = None
            return False
        if self.running:
            return False  # the schedule is set again from this sync's end
        now = time.time() if now is None else now
        interval = settings.auto_sync_minutes * 60
        if interval != self._auto_interval:
            self._auto_interval, self._next_auto = interval, None
        if self._next_auto is None:
            last = self.overview()["synced_at"]
            self._next_auto = (last + interval) if last else now
            self._publish(force=True)
        if now < self._next_auto:
            return False
        if not self.spotify.connected or not self.store.sources():
            self._next_auto = now + interval
            return False
        self.start()
        self._next_auto = now + interval
        self._publish(force=True)
        return True

    # ---- events ----------------------------------------------------------------

    def _publish(self, *, force: bool = False) -> None:
        now = time.monotonic()
        if not force and now - self._published < PUBLISH_INTERVAL:
            return
        self._published = now
        self.hub.publish("sync", self.overview())
