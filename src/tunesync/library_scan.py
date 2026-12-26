"""What music is already on disk, for "was this downloaded?" checks.

The library folder (set in Settings) is walked recursively and only
read, never changed. Tags come from gamdl's own native readers: a file gamdl
downloaded carries its Apple Music catalog ID (``title_id``) and usually the
ISRC, which identify the recording exactly. Formats those readers do not
cover fall back to the file name, read as "Artist - Title".

Scanning is incremental: a file whose size and mtime have not changed keeps
the tags read last time, so only the first scan of a big folder is slow.
"""

from __future__ import annotations

import logging
import os
from collections import defaultdict
from pathlib import Path
from typing import Any

from .matching import MATCHED, artist_similarity, core_title, credits_clash, file_version_words, fold

log = logging.getLogger(__name__)

AUDIO_EXTENSIONS = frozenset(
    {".m4a", ".mp4", ".mp3", ".aac", ".flac", ".wav", ".aif", ".aiff", ".ogg", ".opus"}
)
MP4_EXTENSIONS = frozenset({".m4a", ".mp4"})


def _native_tags(path: Path) -> dict[str, Any]:
    try:
        from gamdl import _native
    except ImportError:  # pragma: no cover - gamdl always ships it
        return {}
    suffix = path.suffix.lower()
    try:
        if suffix == ".mp3":
            return dict(_native.read_mp3_organize_tags(str(path)))
        if suffix in MP4_EXTENSIONS:
            return dict(_native.read_mp4_organize_tags(str(path)))
    except Exception:  # noqa: BLE001 - unreadable tags fall back to the name
        log.debug("could not read tags of %s", path, exc_info=True)
    return {}


def read_file(path: Path) -> dict[str, Any]:
    tags = _native_tags(path)
    title = str(tags.get("title") or "").strip()
    artist = str(tags.get("artist") or "").strip()
    if not title:
        stem = path.stem
        if " - " in stem:
            artist_part, title = stem.split(" - ", 1)
            artist = artist or artist_part.strip()
        else:
            title = stem
    title_id = tags.get("title_id")
    return {
        "title": title.strip() or None,
        "artist": artist or None,
        "album": (str(tags.get("album") or "").strip() or None),
        "isrc": (str(tags.get("isrc") or "").strip().upper() or None),
        "title_id": str(title_id) if title_id else None,
    }


def scan(root: Path, previous: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
    """Every audio file under ``root``. Blocking: run it in a thread."""
    rows: list[dict[str, Any]] = []
    for directory, dirs, files in os.walk(root):
        dirs[:] = [d for d in dirs if not d.startswith(".")]
        for name in files:
            if name.startswith("."):
                continue
            path = Path(directory, name)
            if path.suffix.lower() not in AUDIO_EXTENSIONS:
                continue
            try:
                stat = path.stat()
            except OSError:
                continue
            key = str(path)
            old = previous.get(key)
            if old is not None and old["size"] == stat.st_size and old["mtime"] == stat.st_mtime:
                rows.append(old)
                continue
            rows.append({"path": key, "size": stat.st_size, "mtime": stat.st_mtime, **read_file(path)})
    return rows


def same_recording(title: str | None, artists: list[str], row: dict[str, Any]) -> bool:
    """Whether a file, known only by its title and artist, is this track:
    the same title and version words (an edit or extended cut is another
    recording), a credited artist, and no other guests than the track's."""
    if fold(core_title(row.get("title"))) != fold(core_title(title)):
        return False
    if file_version_words(row.get("title")) != file_version_words(title):
        return False
    if artist_similarity(artists, row.get("artist")) < MATCHED:
        return False
    return not credits_clash(title, artists, row.get("title"), row.get("artist"))


class LocalIndex:
    """Find a track among scanned files: catalog ID, then ISRC, then name."""

    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self.by_path: dict[str, dict[str, Any]] = {row["path"]: row for row in rows}
        self.by_title_id: dict[str, str] = {}
        self.by_isrc: dict[str, str] = {}
        self.by_title: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for row in rows:
            if row.get("title_id"):
                self.by_title_id.setdefault(row["title_id"], row["path"])
            if row.get("isrc"):
                self.by_isrc.setdefault(row["isrc"].upper(), row["path"])
            title = fold(core_title(row.get("title")))
            if title:
                self.by_title[title].append(row)

    def __len__(self) -> int:
        return sum(len(rows) for rows in self.by_title.values())

    def find(
        self,
        *,
        am_id: str | None,
        isrcs: list[str | None],
        title: str | None,
        artists: list[str],
    ) -> str | None:
        if am_id and am_id in self.by_title_id:
            return self.by_title_id[am_id]
        for isrc in isrcs:
            if isrc and isrc.upper() in self.by_isrc:
                return self.by_isrc[isrc.upper()]
        for row in self.by_title.get(fold(core_title(title)), []):
            if same_recording(title, artists, row):
                return row["path"]
        return None

    def accepts(
        self,
        path: str,
        *,
        am_id: str | None,
        isrcs: list[str | None],
        title: str | None,
        artists: list[str],
    ) -> bool | None:
        """Whether a file linked earlier still counts as this track under
        today's rules; None when the file is not in the scan (left alone)."""
        row = self.by_path.get(path)
        if row is None:
            return None
        if am_id and row.get("title_id") == am_id:
            return True
        if row.get("isrc") and row["isrc"].upper() in {(i or "").upper() for i in isrcs}:
            return True
        return same_recording(title, artists, row)
