"""Spotify: PKCE login and read-only access to the user's own playlists.

Since February 2026 a Development Mode app (the only kind one person can
make) needs its owner to have Premium, and Spotify returns the tracks only of
playlists the user owns or collaborates on. Others' playlists come back as
metadata alone, so the UI marks them unreadable instead of trying.

Writing is limited to one thing: removing downloaded tracks from a source
playlist, and only for sources where the user turned that on.

PKCE means no client secret: the Client ID is public by design. The access
and refresh tokens are not, so they live in ``spotify.json`` (mode 600) and
are never sent to the browser.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import html
import json
import os
import re
import secrets
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

import httpx

from .paths import data_dir

AUTH_URL = "https://accounts.spotify.com/authorize"
TOKEN_URL = "https://accounts.spotify.com/api/token"
API_URL = "https://api.spotify.com/v1"
SCOPES = (
    "playlist-read-private playlist-read-collaborative"
    " playlist-modify-private playlist-modify-public"
)
REMOVE_CHUNK = 100  # Spotify's limit per add or remove request
CALLBACK_PATH = "/api/spotify/callback"

_CLIENT_ID = re.compile(r"[0-9a-f]{32}")
LOGIN_TTL = 600  # seconds a started login may take
REFRESH_MARGIN = 60
MAX_RATE_LIMIT_WAIT = 30
REQUEST_CONCURRENCY = 4  # Web API requests in flight at once, across all callers
PAGE_SIZE = 50  # the most /playlists/{id}/items returns per request
# A playlist's own details, without the first page of tracks Spotify embeds
# by default (about 400 KB for a long playlist). February 2026 renamed
# "tracks" to "items"; ask for both totals.
PLAYLIST_FIELDS = (
    "id,name,description,owner(id,display_name),collaborative,public,images,"
    "external_urls,snapshot_id,items(total),tracks(total)"
)


class SpotifyError(Exception):
    """A problem worth showing to the user as is."""


class SpotifyAuthRequired(SpotifyError):
    """Not connected, or the stored login no longer works."""


def redirect_uri(port: int | None) -> str:
    """Spotify accepts plain http only for loopback IPs, not for "localhost"."""
    return f"http://127.0.0.1{f':{port}' if port else ''}{CALLBACK_PATH}"


class SpotifyAccount:
    def __init__(self, path: Path | None = None, client: httpx.AsyncClient | None = None):
        self.path = path or data_dir() / "spotify.json"
        self._data: dict[str, Any] = self._load()
        self._pending: dict[str, tuple[str, str, float]] = {}
        self._refresh_lock = asyncio.Lock()
        self._slots = asyncio.Semaphore(REQUEST_CONCURRENCY)
        self._client = client
        self._owns_client = client is None

    # ---- storage -------------------------------------------------------------

    def _load(self) -> dict[str, Any]:
        if not self.path.exists():
            return {}
        try:
            data = json.loads(self.path.read_text("utf-8"))
        except (OSError, ValueError):
            return {}
        return data if isinstance(data, dict) else {}

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(self._data, fh, ensure_ascii=False, indent=2)
        os.replace(tmp, self.path)

    @property
    def client_id(self) -> str:
        return self._data.get("client_id") or ""

    @property
    def connected(self) -> bool:
        return bool(self.client_id and self._data.get("refresh_token"))

    @property
    def can_modify(self) -> bool:
        """Whether the stored login includes the playlist-modify scopes."""
        granted = set((self._data.get("scope") or "").split())
        return "playlist-modify-private" in granted

    def status(self, port: int | None = None) -> dict[str, Any]:
        return {
            "client_id": self.client_id,
            "connected": self.connected,
            "can_modify": self.connected and self.can_modify,
            "user": self._data.get("user") if self.connected else None,
            "redirect_uri": redirect_uri(port),
        }

    def set_client_id(self, client_id: str) -> None:
        client_id = client_id.strip().lower()
        if not _CLIENT_ID.fullmatch(client_id):
            raise SpotifyError("Client ID 應為 32 個英數字元（位於 Spotify app 的 Settings 頁面）")
        if client_id != self.client_id:
            # Tokens belong to the app that issued them.
            self._data = {"client_id": client_id}
            self._save()

    def logout(self) -> None:
        self._data = {"client_id": self.client_id} if self.client_id else {}
        self._save()

    # ---- login (authorization code + PKCE) ------------------------------------

    def login_url(self, redirect: str) -> str:
        if not self.client_id:
            raise SpotifyError("請先輸入 Spotify app 的 Client ID")
        now = time.time()
        self._pending = {k: v for k, v in self._pending.items() if now - v[2] < LOGIN_TTL}
        verifier = secrets.token_urlsafe(64)
        challenge = (
            base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
            .rstrip(b"=")
            .decode()
        )
        state = secrets.token_urlsafe(24)
        self._pending[state] = (verifier, redirect, now)
        query = urlencode(
            {
                "client_id": self.client_id,
                "response_type": "code",
                "redirect_uri": redirect,
                "code_challenge_method": "S256",
                "code_challenge": challenge,
                "state": state,
                "scope": SCOPES,
            }
        )
        return f"{AUTH_URL}?{query}"

    async def finish_login(self, code: str, state: str) -> None:
        pending = self._pending.pop(state, None)
        if pending is None or time.time() - pending[2] >= LOGIN_TTL:
            raise SpotifyError("登入連結已失效，請重新執行「連結 Spotify」")
        verifier, redirect, _ = pending
        tokens = await self._token_request(
            {
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": redirect,
                "client_id": self.client_id,
                "code_verifier": verifier,
            }
        )
        self._store_tokens(tokens)
        me = await self.get("/me")
        self._data["user"] = {
            "id": me.get("id"),
            "name": me.get("display_name") or me.get("id"),
            "product": me.get("product"),
        }
        self._save()

    def _store_tokens(self, tokens: dict[str, Any]) -> None:
        self._data["access_token"] = tokens["access_token"]
        self._data["expires_at"] = time.time() + int(tokens.get("expires_in") or 3600)
        # Spotify may or may not rotate the refresh token.
        if tokens.get("refresh_token"):
            self._data["refresh_token"] = tokens["refresh_token"]
        if tokens.get("scope"):
            self._data["scope"] = tokens["scope"]
        self._save()

    async def _token_request(self, form: dict[str, str]) -> dict[str, Any]:
        try:
            response = await self._http().post(TOKEN_URL, data=form)
        except httpx.HTTPError as exc:
            raise SpotifyError("無法連線 Spotify") from exc
        if response.status_code != 200:
            try:
                body = response.json()
            except ValueError:
                body = {}
            reason = body.get("error_description") or body.get("error") or f"HTTP {response.status_code}"
            if form["grant_type"] == "refresh_token":
                raise SpotifyAuthRequired(f"Spotify 登入已失效，請重新連結（{reason}）")
            raise SpotifyError(f"Spotify 登入失敗：{reason}")
        return response.json()

    async def _access_token(self, *, force_refresh: bool = False) -> str:
        if not self.connected:
            raise SpotifyAuthRequired("尚未連結 Spotify")
        async with self._refresh_lock:
            expired = time.time() >= float(self._data.get("expires_at") or 0) - REFRESH_MARGIN
            if force_refresh or expired or not self._data.get("access_token"):
                tokens = await self._token_request(
                    {
                        "grant_type": "refresh_token",
                        "refresh_token": self._data["refresh_token"],
                        "client_id": self.client_id,
                    }
                )
                self._store_tokens(tokens)
            return self._data["access_token"]

    # ---- Web API -------------------------------------------------------------

    def _http(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(timeout=20)
        return self._client

    async def aclose(self) -> None:
        if self._owns_client and self._client is not None:
            await self._client.aclose()
            self._client = None

    async def get(self, path: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        """GET an API path or a ``next`` link Spotify returned."""
        return await self._request("GET", path, params=params)

    async def _request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        body: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        # A request waiting out a 429 keeps its slot, so the others slow down too.
        async with self._slots:
            return await self._send(method, path, params=params, body=body)

    async def _send(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        body: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        url = path if path.startswith("https://") else f"{API_URL}{path}"
        if not url.startswith(API_URL + "/"):
            # Never send the token anywhere but the Web API.
            raise SpotifyError("Spotify 回傳無效的分頁連結")
        refreshed = force = False
        waits = 0
        while True:
            token = await self._access_token(force_refresh=force)
            force = False
            try:
                response = await self._http().request(
                    method,
                    url,
                    params=params,
                    json=body,
                    headers={"Authorization": f"Bearer {token}"},
                )
            except httpx.HTTPError as exc:
                raise SpotifyError("無法連線 Spotify") from exc
            status = response.status_code
            if status == 401 and not refreshed:
                refreshed = force = True
                continue
            if status == 429 and waits < 3:
                waits += 1
                try:
                    wait = float(response.headers.get("Retry-After") or 1)
                except ValueError:
                    wait = 1.0
                await asyncio.sleep(min(max(wait, 0.5), MAX_RATE_LIMIT_WAIT))
                continue
            if status == 401:
                raise SpotifyAuthRequired("Spotify 登入已失效，請重新連結")
            if status == 403:
                raise SpotifyError(
                    "Spotify 拒絕存取：僅能存取本人建立或協作的播放清單，"
                    "且 Spotify app 擁有者須為 Premium 會員"
                )
            if status == 404:
                raise SpotifyError("Spotify 查無此播放清單")
            if status == 429:
                raise SpotifyError("Spotify 請求過於頻繁，請稍後再試")
            if status >= 400:
                raise SpotifyError(f"Spotify API 錯誤（HTTP {status}）")
            try:
                data = response.json() if response.content else {}
            except ValueError:
                data = {}
            return data if isinstance(data, dict) else {}

    async def _pages(self, path: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        return await self._follow(await self.get(path, params))

    async def _follow(self, page: dict[str, Any]) -> list[dict[str, Any]]:
        """This page's items and those of every ``next`` page after it."""
        items: list[dict[str, Any]] = []
        seen: set[str] = set()
        while True:
            items.extend(page.get("items") or [])
            next_url = page.get("next")
            if not next_url or next_url in seen:
                return items
            seen.add(next_url)
            page = await self.get(next_url)

    async def playlists(self) -> list[dict[str, Any]]:
        me = (self._data.get("user") or {}).get("id")
        rows = await self._pages("/me/playlists", {"limit": 50})
        return [playlist_summary(p, me) for p in rows if p]

    async def playlist(self, playlist_id: str) -> dict[str, Any]:
        me = (self._data.get("user") or {}).get("id")
        playlist = await self.get(f"/playlists/{playlist_id}", {"fields": PLAYLIST_FIELDS})
        return playlist_summary(playlist, me)

    async def playlist_tracks(self, playlist_id: str) -> list[dict[str, Any]]:
        """Every entry of a playlist. The first page gives the total, so the
        rest are fetched together by offset rather than one ``next`` at a time."""
        path = f"/playlists/{playlist_id}/items"
        params = {"limit": PAGE_SIZE, "additional_types": "track"}
        first = await self.get(path, params)
        total, step = first.get("total"), first.get("limit") or PAGE_SIZE
        if isinstance(total, int) and isinstance(step, int) and step > 0:
            entries = list(first.get("items") or [])
            rest = await asyncio.gather(
                *(self.get(path, {**params, "offset": offset}) for offset in range(step, total, step))
            )
            for page in rest:
                entries.extend(page.get("items") or [])
        else:
            entries = await self._follow(first)
        tracks = []
        for entry in entries:
            track = source_track(entry)
            if track is not None:
                tracks.append(track)
        return tracks

    async def remove_items(self, playlist_id: str, uris: list[str]) -> None:
        """Remove every occurrence of these tracks from one of the user's playlists."""
        if not self.can_modify:
            raise SpotifyAuthRequired("自動移除須具備 Spotify 修改權限，請重新連結 Spotify")
        unique = list(dict.fromkeys(u for u in uris if u))
        for start in range(0, len(unique), REMOVE_CHUNK):
            chunk = unique[start : start + REMOVE_CHUNK]
            await self._request(
                "DELETE",
                f"/playlists/{playlist_id}/items",
                body={"items": [{"uri": uri} for uri in chunk]},
            )


    async def add_items(self, playlist_id: str, uris: list[str]) -> None:
        """Append tracks to one of the user's playlists, in order, once each."""
        if not self.can_modify:
            raise SpotifyAuthRequired("加入播放清單須具備 Spotify 修改權限，請重新連結 Spotify")
        unique = list(dict.fromkeys(u for u in uris if u))
        for start in range(0, len(unique), REMOVE_CHUNK):
            await self._request(
                "POST",
                f"/playlists/{playlist_id}/items",
                body={"uris": unique[start : start + REMOVE_CHUNK]},
            )


def _image(images: list[dict[str, Any]] | None, near: int = 300) -> str | None:
    images = [i for i in images or [] if isinstance(i, dict) and i.get("url")]
    if not images:
        return None
    sized = [i for i in images if i.get("width")]
    if not sized:
        return images[0]["url"]
    return min(sized, key=lambda i: abs(int(i["width"]) - near))["url"]


def playlist_summary(playlist: dict[str, Any], me: str | None) -> dict[str, Any]:
    owner = playlist.get("owner") or {}
    # February 2026 renamed the playlist's "tracks" object to "items".
    contents = playlist.get("items") if isinstance(playlist.get("items"), dict) else playlist.get("tracks")
    contents = contents if isinstance(contents, dict) else {}
    collaborative = bool(playlist.get("collaborative"))
    return {
        "id": playlist.get("id"),
        "name": playlist.get("name") or "",
        "description": html.unescape(playlist.get("description") or ""),
        "owner": owner.get("display_name") or owner.get("id"),
        "owner_id": owner.get("id"),
        "collaborative": collaborative,
        "public": playlist.get("public"),
        "artwork": _image(playlist.get("images")),
        "total": contents.get("total"),
        "url": (playlist.get("external_urls") or {}).get("spotify"),
        "snapshot_id": playlist.get("snapshot_id"),
        "readable": bool(me) and (owner.get("id") == me or collaborative),
    }


def source_track(entry: dict[str, Any]) -> dict[str, Any] | None:
    """One playlist entry as a transfer row's Spotify half; None to skip it.

    Podcast episodes are skipped. Local files are kept: they have no ID or
    ISRC, but a title and artist can still be searched for.
    """
    if not isinstance(entry, dict):
        return None
    track = entry.get("item") or entry.get("track")
    if not isinstance(track, dict) or track.get("type", "track") != "track":
        return None
    title = (track.get("name") or "").strip()
    if not title:
        return None
    album = track.get("album") or {}
    return {
        "sp_id": track.get("id"),
        "sp_uri": track.get("uri"),
        "sp_title": title,
        "sp_artists": [a["name"] for a in track.get("artists") or [] if a.get("name")],
        "sp_album": album.get("name"),
        "sp_artwork": _image(album.get("images"), 120),
        "sp_duration_ms": track.get("duration_ms"),
        "sp_isrc": ((track.get("external_ids") or {}).get("isrc") or "").upper() or None,
        "sp_explicit": bool(track.get("explicit")),
        "sp_url": (track.get("external_urls") or {}).get("spotify"),
    }
