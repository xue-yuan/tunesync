"""Manager settings: one JSON file whose fields map onto gamdl's Python API.

Field names and defaults follow gamdl's own YAML config (``gamdl config
init``) so the two read the same. The manager keeps its own file rather than
editing ``~/.gamdl/config.yml``, so the CLI and this UI cannot clobber each
other's settings.
"""

from __future__ import annotations

import json
import os
import threading
from pathlib import Path
from typing import Literal

from gamdl.media import CoverFormat, LyricsFormat, MusicVideoCodec, SongCodec
from gamdl.media.constants import ARTIST_AUTO_SELECT_NAMES
from pydantic import BaseModel, ConfigDict, Field, field_validator

from .naming import template_error
from .paths import data_dir

# Changing any of these invalidates the authenticated session.
AUTH_FIELDS = frozenset(
    {
        "auth_mode",
        "cookies_path",
        "media_user_token",
        "wrapper_url",
        "storefront",
        "language",
        "drm_backend",
        "device_path",
    }
)

# Never sent to the browser; the UI only learns whether one is set.
SECRET_FIELDS = frozenset({"media_user_token"})

TAG_NAMES = (
    "title artist album album_artist title_id artist_id album_id track_number "
    "track_total disc_number disc_total release_date genre genre_id isrc xid "
    "title_sort artist_sort album_sort composer composer_id composer_sort "
    "copyright comment compilation gapless explicit storefront media_type "
    "rating lyrics cover"
).split()

CoverSize = int | Literal["max"]


def _default_output_dir() -> str:
    return str(Path.home() / "Music" / "gamdl")


class Settings(BaseModel):
    model_config = ConfigDict(extra="ignore", validate_assignment=True)

    # Authentication
    auth_mode: Literal["cookies", "media-user-token", "wrapper"] = "cookies"
    cookies_path: str = ""
    media_user_token: str = ""
    wrapper_url: str = "http://127.0.0.1:8080"
    storefront: str = ""
    language: str = "en-US"
    drm_backend: Literal["widevine", "playready"] = "widevine"
    device_path: str = ""

    # Output location and naming
    output_dir: str = Field(default_factory=_default_output_dir)
    temp_path: str = ""
    # Spotify sync. The library folder is scanned (read-only) to tell what is
    # already on disk. Automatic sync is for an always-on machine; off by default.
    library_dir: str = ""
    auto_sync: bool = False
    auto_sync_minutes: int = Field(default=60, ge=15, le=1440)
    auto_download: bool = False
    album_folder_template: str = "{album_artist}/{album}"
    compilation_folder_template: str = "Compilations/{album}"
    no_album_folder_template: str = "{artist}/Unknown Album"
    single_disc_file_template: str = "{track:02d} {title}"
    multi_disc_file_template: str = "{disc}-{track:02d} {title}"
    no_album_file_template: str = "{title}"
    playlist_folder_template: str = "Playlists/{playlist_artist}"
    playlist_file_template: str = "{playlist_title}"
    truncate: int | None = Field(default=None, ge=1)

    # Download
    song_codec_priority: list[str] = Field(default_factory=lambda: ["aac"])
    music_video_codec_priority: list[str] = Field(
        default_factory=lambda: ["h264", "h265"]
    )
    max_height: int = Field(default=1080, ge=144)
    music_video_container: Literal["m4v", "mp4"] = "m4v"
    concurrent_downloads: int = Field(default=2, ge=1, le=8)
    segment_concurrency: int = Field(default=8, ge=1, le=32)
    overwrite: bool = False
    use_album_date: bool = False
    artist_auto_select: list[str] = Field(default_factory=list)
    use_database: bool = True

    # Metadata, artwork and lyrics
    tag: bool = True
    exclude_tags: list[str] = Field(default_factory=list)
    date_tag_template: str = "%Y-%m-%dT%H:%M:%SZ"
    save_cover: bool = False
    cover_format: Literal["jpg", "png"] = "jpg"
    embedded_cover_size: CoverSize = 1200
    file_cover_size: CoverSize = 1200
    save_lyrics: bool = True
    lyrics_file_format: str = "lrc"
    embedded_lyrics_format: str = "text"
    save_playlist: bool = False

    @field_validator("song_codec_priority")
    @classmethod
    def _song_codecs(cls, value: list[str]) -> list[str]:
        valid = {c.value for c in SongCodec}
        bad = [v for v in value if v not in valid]
        if bad:
            raise ValueError(f"unknown song codec: {', '.join(bad)}")
        if not value:
            raise ValueError("at least one song codec is required")
        return list(dict.fromkeys(value))

    @field_validator("music_video_codec_priority")
    @classmethod
    def _video_codecs(cls, value: list[str]) -> list[str]:
        valid = {c.value for c in MusicVideoCodec}
        bad = [v for v in value if v not in valid]
        if bad:
            raise ValueError(f"unknown music video codec: {', '.join(bad)}")
        if not value:
            raise ValueError("at least one music video codec is required")
        return list(dict.fromkeys(value))

    @field_validator("lyrics_file_format", "embedded_lyrics_format")
    @classmethod
    def _lyrics_format(cls, value: str) -> str:
        if value not in {f.value for f in LyricsFormat}:
            raise ValueError(f"unknown lyrics format: {value}")
        return value

    @field_validator("cover_format")
    @classmethod
    def _cover_format(cls, value: str) -> str:
        CoverFormat(value)
        return value

    @field_validator("embedded_cover_size", "file_cover_size")
    @classmethod
    def _cover_size(cls, value: CoverSize) -> CoverSize:
        if value != "max" and not 1 <= value <= 10000:
            raise ValueError("cover size must be 1-10000 or 'max'")
        return value

    @field_validator("exclude_tags")
    @classmethod
    def _tags(cls, value: list[str]) -> list[str]:
        bad = [v for v in value if v not in TAG_NAMES]
        if bad:
            raise ValueError(f"unknown tag: {', '.join(bad)}")
        return value

    @field_validator("artist_auto_select")
    @classmethod
    def _artist_select(cls, value: list[str]) -> list[str]:
        bad = [v for v in value if v not in ARTIST_AUTO_SELECT_NAMES]
        if bad:
            raise ValueError(f"unknown artist category: {', '.join(bad)}")
        return value

    @field_validator(
        "album_folder_template",
        "compilation_folder_template",
        "no_album_folder_template",
        "playlist_folder_template",
    )
    @classmethod
    def _folder_template(cls, value: str) -> str:
        value = value.strip()
        error = template_error(value, folder=True)
        if error:
            raise ValueError(f"folder template {error}")
        return value

    @field_validator(
        "single_disc_file_template",
        "multi_disc_file_template",
        "no_album_file_template",
        "playlist_file_template",
    )
    @classmethod
    def _file_template(cls, value: str) -> str:
        value = value.strip()
        error = template_error(value, folder=False)
        if error:
            raise ValueError(f"file name template {error}")
        return value

    @field_validator("storefront")
    @classmethod
    def _storefront(cls, value: str) -> str:
        value = value.strip().lower()
        if value and (len(value) != 2 or not value.isalpha()):
            raise ValueError("storefront must be a two-letter country code")
        return value

    @field_validator(
        "output_dir", "temp_path", "library_dir", "cookies_path", "device_path", "wrapper_url"
    )
    @classmethod
    def _strip(cls, value: str) -> str:
        return value.strip().strip("\"'")

    def public(self) -> dict:
        """Settings as the browser may see them: secrets replaced by flags."""
        data = self.model_dump(exclude=set(SECRET_FIELDS))
        data["has_media_user_token"] = bool(self.media_user_token)
        return data


def options() -> dict:
    """Choices the settings form offers, taken from gamdl itself."""
    return {
        "song_codecs": [c.value for c in SongCodec],
        "music_video_codecs": [c.value for c in MusicVideoCodec],
        "lyrics_formats": [f.value for f in LyricsFormat],
        "tag_names": TAG_NAMES,
        "artist_categories": list(ARTIST_AUTO_SELECT_NAMES),
    }


class SettingsStore:
    """Load, validate and atomically persist settings.

    The file holds a token when Media User Token auth is used, so it is
    written owner-readable only.
    """

    def __init__(self, path: Path | None = None) -> None:
        self.path = path or data_dir() / "settings.json"
        self._lock = threading.Lock()
        self._settings = self._load()

    def _load(self) -> Settings:
        if not self.path.exists():
            return Settings()
        return Settings.model_validate(json.loads(self.path.read_text("utf-8")))

    def get(self) -> Settings:
        return self._settings

    def update(self, changes: dict) -> tuple[Settings, set[str]]:
        """Apply a partial update; returns the new settings and changed keys.

        A secret sent as ``None`` (or left out) keeps its stored value, so the
        form can be saved without the browser ever holding the token.
        """
        with self._lock:
            current = self._settings.model_dump()
            for key in SECRET_FIELDS:
                if changes.get(key) is None:
                    changes.pop(key, None)
            merged = {**current, **changes}
            new = Settings.model_validate(merged)
            changed = {
                k for k, v in new.model_dump().items() if current.get(k) != v
            }
            self._write(new)
            self._settings = new
            return new, changed

    def _write(self, settings: Settings) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(settings.model_dump(), fh, ensure_ascii=False, indent=2)
        os.replace(tmp, self.path)
