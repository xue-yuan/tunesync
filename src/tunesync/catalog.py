"""Turn Apple Music catalog resources into the small dicts the UI renders."""

from __future__ import annotations

import logging
import re
from typing import Any

from gamdl.api import AppleMusicApi
from gamdl.media import AppleMusicUrlInfo, UnsupportedMediaError

log = logging.getLogger(__name__)

SEARCH_TYPES = ("songs", "albums", "playlists", "music-videos")

# Catalog resource type -> the singular kind shown in the UI and stored on jobs.
KINDS = {
    "songs": "song",
    "library-songs": "song",
    "albums": "album",
    "library-albums": "album",
    "playlists": "playlist",
    "library-playlists": "playlist",
    "music-videos": "music-video",
    "library-music-videos": "music-video",
    "uploaded-videos": "uploaded-video",
    "artists": "artist",
}

_ISRC = re.compile(r"isrc:\s*([A-Za-z]{2}[A-Za-z0-9]{3}\d{7})", re.IGNORECASE)


def artwork_url(attrs: dict[str, Any], size: int = 300) -> str | None:
    """Fill Apple's ``{w}x{h}`` artwork template with a square size."""
    url = (attrs.get("artwork") or {}).get("url")
    if not isinstance(url, str):
        return None
    return (
        url.replace("{w}", str(size))
        .replace("{h}", str(size))
        .replace("{c}", "bb")
        .replace("{f}", "jpg")
    )


def summarize(resource: dict[str, Any]) -> dict[str, Any]:
    """A search result or catalog resource, reduced to what a row shows."""
    attrs = resource.get("attributes") or {}
    return {
        "id": resource.get("id"),
        "kind": KINDS.get(resource.get("type", ""), resource.get("type")),
        "name": attrs.get("name"),
        "artist": attrs.get("artistName") or attrs.get("curatorName"),
        "album": attrs.get("albumName"),
        "artwork": artwork_url(attrs),
        "url": attrs.get("url"),
        "duration_ms": attrs.get("durationInMillis"),
        "release_date": attrs.get("releaseDate"),
        "track_count": attrs.get("trackCount"),
        "explicit": attrs.get("contentRating") == "explicit",
        "genres": attrs.get("genreNames") or [],
        "audio_traits": attrs.get("audioTraits") or [],
    }


def item_meta(media: Any, metadata: dict[str, Any] | None) -> dict[str, Any]:
    """Display fields for a discovered track or video."""
    attrs = (metadata or {}).get("attributes") or {}
    return {
        "media_type": KINDS.get((metadata or {}).get("type", ""), None)
        or type(media).__name__.lower(),
        "title": attrs.get("name"),
        "artist": attrs.get("artistName"),
        "album": attrs.get("albumName"),
        "artwork": artwork_url(attrs, 120),
        "duration_ms": attrs.get("durationInMillis"),
    }


def validate_input(raw: str) -> str:
    """Normalise one queue input, or raise ValueError with a reason.

    Accepts Apple Music links (catalog, library, Classical) and ``isrc:``.
    Parsing is offline: whether the item exists is only known once the job
    runs.
    """
    value = raw.strip()
    if not value:
        raise ValueError("empty input")
    match = _ISRC.fullmatch(value)
    if match:
        return f"isrc:{match.group(1).upper()}"
    if not value.lower().startswith(("http://", "https://")):
        raise ValueError("not an Apple Music link or isrc: code")
    try:
        AppleMusicUrlInfo.parse(value)
    except UnsupportedMediaError as exc:
        raise ValueError(str(exc)) from exc
    return value


def input_kind(value: str) -> str | None:
    if value.startswith("isrc:"):
        return "isrc"
    try:
        info = AppleMusicUrlInfo.parse(value)
    except UnsupportedMediaError:
        return None
    if info.sub_id:
        return "song"
    return KINDS.get(info.type or "", None) or KINDS.get(
        info.library_type or "", info.type or info.library_type
    )


async def describe_input(api: AppleMusicApi, value: str) -> dict[str, Any]:
    """Title, artist and artwork for a job header; best effort, never raises."""
    if value.startswith("isrc:"):
        return {"kind": "isrc"}
    try:
        info = AppleMusicUrlInfo.parse(value)
        if info.id is None:
            return {"kind": input_kind(value)}
        if info.sub_id:
            response = await api.get_song(info.sub_id)
        else:
            fetch = {
                "song": api.get_song,
                "album": api.get_album,
                "playlist": api.get_playlist,
                "music-video": api.get_music_video,
                "artist": api.get_artist,
            }.get(info.type or "")
            if fetch is None:
                return {"kind": input_kind(value)}
            response = await fetch(info.id)
        data = (response or {}).get("data") or []
        if not data:
            return {"kind": input_kind(value)}
        row = summarize(data[0])
        return {
            "kind": row["kind"],
            "title": row["name"],
            "subtitle": row["artist"],
            "artwork": row["artwork"],
        }
    except Exception:  # noqa: BLE001 - a header is cosmetic
        log.debug("could not describe %s", value, exc_info=True)
        return {"kind": input_kind(value)}
