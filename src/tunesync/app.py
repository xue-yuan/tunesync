"""HTTP API, live event stream and static UI."""

from __future__ import annotations

import asyncio
import logging
import os
import platform
import subprocess
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any
from urllib.parse import quote

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ValidationError

from . import store as st
from .catalog import SEARCH_TYPES, validate_input
from .engine import Engine, short_error
from .hub import Hub, format_sse
from .paths import data_dir
from .settings import SettingsStore, options
from .spotify import SpotifyAccount, SpotifyAuthRequired, SpotifyError, redirect_uri
from .sync import SyncError, SyncService, SyncStore

log = logging.getLogger(__name__)
STATIC = Path(__file__).parent / "static"
HEARTBEAT = 15.0

# Sent by the UI on every write. A custom header cannot be added to a
# cross-site form post or image load, and a cross-origin fetch that sets one
# needs a CORS preflight this server never approves, so other websites open
# in the same browser cannot drive the local API.
CSRF_HEADER = "x-tunesync"


class EnqueueBody(BaseModel):
    inputs: list[str]
    hints: dict[str, Any] | None = None


class CookiesBody(BaseModel):
    content: str


class PickBody(BaseModel):
    kind: str = "folder"


class SpotifyConfigBody(BaseModel):
    client_id: str


class SourceBody(BaseModel):
    """Playlist IDs, share links or spotify: URIs, one per line."""

    links: list[str]
    role: str = "download"


class SourcePatch(BaseModel):
    remove_after_download: bool | None = None
    role: str | None = None
    file_to: str | None = None  # "" clears it
    file_to_name: str | None = None


class TrackActionBody(BaseModel):
    action: str
    am_id: str | None = None


class DownloadBody(BaseModel):
    kind: str = "to_download"


def create_app(
    *,
    store: st.Store | None = None,
    settings: SettingsStore | None = None,
    spotify: SpotifyAccount | None = None,
    allowed_hosts: set[str] | None = None,
) -> FastAPI:
    hub = Hub()
    store = store or st.Store()
    settings = settings or SettingsStore()
    spotify = spotify or SpotifyAccount()
    engine = Engine(store, settings, hub)
    sync_store = SyncStore(store.path)
    sync = SyncService(sync_store, spotify, engine, settings, hub)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        await engine.start()
        sync.start_scheduler()
        try:
            yield
        finally:
            hub.close()
            await sync.stop()
            await engine.stop()
            sync_store.close()
            store.close()

    app = FastAPI(title="tunesync", lifespan=lifespan, docs_url=None, redoc_url=None)
    app.state.engine = engine
    app.state.hub = hub
    app.state.store = store
    app.state.settings = settings
    app.state.sync = sync
    app.state.spotify = spotify

    @app.exception_handler(SpotifyError)
    async def spotify_error(_request: Request, exc: SpotifyError):
        status = 401 if isinstance(exc, SpotifyAuthRequired) else 502
        return JSONResponse({"detail": str(exc)}, status_code=status)

    @app.exception_handler(SyncError)
    async def sync_error(_request: Request, exc: SyncError):
        return JSONResponse({"detail": str(exc)}, status_code=409)

    @app.middleware("http")
    async def guard(request: Request, call_next):
        hostname = _hostname(request.headers.get("host") or "")
        if allowed_hosts is not None and hostname not in allowed_hosts:
            # DNS rebinding: a page on evil.example resolving to 127.0.0.1.
            return JSONResponse({"detail": "forbidden host"}, status_code=403)
        if request.method not in ("GET", "HEAD", "OPTIONS"):
            if request.headers.get(CSRF_HEADER) != "1":
                return JSONResponse({"detail": "missing request header"}, status_code=403)
        response = await call_next(request)
        if request.url.path.startswith("/static/"):
            # Revalidate every time: after an upgrade the browser must not
            # mix cached ES modules with new ones.
            response.headers["Cache-Control"] = "no-cache"
        return response

    # ---- live events -------------------------------------------------------

    @app.get("/api/events")
    async def events(request: Request):
        queue = hub.subscribe()
        snapshot = {
            "jobs": store.jobs(limit=100),
            "live": engine.live(),
            "session": engine.session_status(),
        }

        async def stream():
            try:
                yield format_sse("snapshot", snapshot)
                while True:
                    try:
                        message = await asyncio.wait_for(queue.get(), HEARTBEAT)
                    except TimeoutError:
                        yield ": ping\n\n"
                        continue
                    if message is None:
                        return
                    yield message
            finally:
                hub.unsubscribe(queue)

        return StreamingResponse(
            stream(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    # ---- jobs --------------------------------------------------------------

    @app.post("/api/jobs")
    async def enqueue(body: EnqueueBody):
        lines = [line for raw in body.inputs for line in raw.splitlines()]
        lines = [line.strip() for line in lines if line.strip() and not line.strip().startswith("#")]
        if not lines:
            raise HTTPException(400, "請輸入至少一個 Apple Music 連結")
        accepted, rejected = [], []
        for line in lines:
            try:
                value = validate_input(line)
            except ValueError as exc:
                rejected.append({"input": line, "reason": str(exc)})
                continue
            hints = body.hints if len(lines) == 1 else None
            accepted.append(engine.enqueue(value, hints))
        return {"jobs": accepted, "rejected": rejected}

    @app.get("/api/jobs")
    async def list_jobs(active: bool | None = None, limit: int = 200):
        return store.jobs(active=active, limit=min(limit, 1000))

    @app.get("/api/jobs/{job_id}")
    async def get_job(job_id: int):
        job = store.job(job_id)
        if job is None:
            raise HTTPException(404, "job not found")
        return {**job, "items": store.items(job_id)}

    @app.post("/api/jobs/{job_id}/cancel")
    async def cancel_job(job_id: int):
        if not engine.cancel(job_id):
            raise HTTPException(409, "此工作已結束")
        return {"ok": True}

    @app.post("/api/jobs/{job_id}/retry")
    async def retry_job(job_id: int):
        if not engine.retry(job_id):
            raise HTTPException(409, "此工作仍在進行中")
        return {"ok": True}

    @app.delete("/api/jobs/{job_id}")
    async def delete_job(job_id: int):
        job = store.job(job_id)
        if job is None:
            raise HTTPException(404, "job not found")
        if job["status"] in st.JOB_ACTIVE:
            raise HTTPException(409, "請先取消此工作")
        store.delete_job(job_id)
        hub.publish("job_deleted", {"id": job_id})
        return {"ok": True}

    @app.post("/api/jobs/clear")
    async def clear_jobs():
        removed = store.clear_finished()
        hub.publish("jobs_cleared", {"removed": removed})
        return {"removed": removed}

    # ---- library -----------------------------------------------------------

    def locate(item: dict[str, Any]) -> str | None:
        """Where a downloaded item's file is now: where it was saved, else
        where the library scan found the same song (files are often moved
        into the library folder by hand)."""
        if item["path"] and Path(item["path"]).exists():
            return item["path"]
        for row in sync_store.tracks_by_am_id(item["media_id"]):
            if row["path"] and Path(row["path"]).exists():
                return row["path"]
        return None

    @app.get("/api/library")
    async def library(q: str = "", limit: int = 200, offset: int = 0):
        rows = store.library(q.strip(), limit=min(limit, 1000), offset=max(offset, 0))
        for row in rows:
            found = locate(row)
            row["moved"] = bool(found) and found != row["path"]
            row["exists"] = bool(found)
            row["path"] = found or row["path"]
        return rows

    @app.post("/api/items/{item_id}/reveal")
    async def reveal(item_id: int):
        item = store.item(item_id)
        if item is None or not item["path"]:
            raise HTTPException(404, "item not found")
        found = locate(item)
        if found is None:
            raise HTTPException(410, "檔案已不在原位置")
        _reveal(Path(found))
        return {"ok": True}

    # ---- search ------------------------------------------------------------

    @app.get("/api/search")
    async def search(term: str, types: str = ",".join(SEARCH_TYPES), offset: int = 0):
        term = term.strip()
        if not term:
            raise HTTPException(400, "請輸入關鍵字")
        kinds = tuple(t for t in types.split(",") if t in SEARCH_TYPES) or SEARCH_TYPES
        try:
            return await engine.search(term, kinds, offset=max(offset, 0))
        except Exception as exc:  # noqa: BLE001 - surfaced to the UI
            log.warning("search failed", exc_info=True)
            raise HTTPException(502, short_error(exc)) from exc

    # ---- session & settings ------------------------------------------------

    @app.get("/api/session")
    async def session_status():
        return engine.session_status()

    @app.post("/api/session/connect")
    async def connect():
        try:
            session = await engine.session()
        except Exception as exc:  # noqa: BLE001 - surfaced to the UI
            log.warning("connect failed", exc_info=True)
            return {"connected": False, "error": short_error(exc)}
        return session.describe()

    @app.get("/api/settings")
    async def get_settings():
        return {"settings": settings.get().public(), "options": options()}

    @app.put("/api/settings")
    async def put_settings(body: dict[str, Any]):
        try:
            new, changed = settings.update(body)
        except ValidationError as exc:
            errors = [
                f"{'.'.join(str(p) for p in e['loc'])}: {e['msg']}" for e in exc.errors()
            ]
            raise HTTPException(422, "；".join(errors)) from exc
        engine.settings_changed(changed)
        return {"settings": new.public(), "changed": sorted(changed)}

    @app.post("/api/settings/cookies")
    async def upload_cookies(body: CookiesBody):
        """Store an exported cookies.txt next to the settings, owner-only."""
        if "media-user-token" not in body.content:
            raise HTTPException(
                400, "檔案中沒有 media-user-token，請於登入 Apple Music 的狀態下匯出"
            )
        path = data_dir() / "cookies.txt"
        path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(body.content)
        new, changed = settings.update({"cookies_path": str(path), "auth_mode": "cookies"})
        # Same path as before still means new credentials.
        engine.settings_changed(changed | {"cookies_path"})
        return {"settings": new.public()}

    PICKERS = {
        "folder": 'POSIX path of (choose folder with prompt "選擇資料夾")',
        "cookies": 'POSIX path of (choose file with prompt "選擇 cookies.txt")',
        "device": 'POSIX path of (choose file with prompt "選擇 DRM 裝置檔")',
    }

    @app.post("/api/pick")
    async def pick(body: PickBody):
        """Native macOS chooser; a browser cannot hand real paths to a page."""
        if platform.system() != "Darwin":
            raise HTTPException(501, "僅 macOS 支援選擇視窗，請直接輸入路徑")
        script = PICKERS.get(body.kind)
        if script is None:
            raise HTTPException(400, "unknown picker")
        proc = await asyncio.create_subprocess_exec(
            "osascript",
            "-e",
            script,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        out, _ = await proc.communicate()
        if proc.returncode != 0:  # cancelled
            return {"path": None}
        path = out.decode().strip()
        return {"path": path.rstrip("/") if len(path) > 1 else path}

    # ---- Spotify -------------------------------------------------------------

    @app.get("/api/spotify")
    async def spotify_status(request: Request):
        return spotify.status(request.url.port)

    @app.put("/api/spotify")
    async def spotify_config(body: SpotifyConfigBody, request: Request):
        try:
            spotify.set_client_id(body.client_id)
        except SpotifyError as exc:
            raise HTTPException(400, str(exc)) from exc
        status = spotify.status(request.url.port)
        hub.publish("spotify", status)
        return status

    @app.post("/api/spotify/login")
    async def spotify_login(request: Request):
        try:
            return {"url": spotify.login_url(redirect_uri(request.url.port))}
        except SpotifyError as exc:
            raise HTTPException(400, str(exc)) from exc

    @app.get("/api/spotify/callback")
    async def spotify_callback(request: Request, code: str = "", state: str = "", error: str = ""):
        """Where Spotify sends the browser back after login (a plain GET).

        The ``state`` must be one this server issued, so a forged callback
        cannot log the manager into someone else's account.
        """
        if error:
            reason = "已取消 Spotify 登入" if error == "access_denied" else f"Spotify 登入失敗：{error}"
            return RedirectResponse(f"/#sync?spotify_error={quote(reason)}", status_code=303)
        try:
            await spotify.finish_login(code, state)
        except SpotifyError as exc:
            return RedirectResponse(f"/#sync?spotify_error={quote(str(exc))}", status_code=303)
        hub.publish("spotify", spotify.status(request.url.port))
        return RedirectResponse("/#sync?spotify=connected", status_code=303)

    @app.post("/api/spotify/logout")
    async def spotify_logout(request: Request):
        spotify.logout()
        status = spotify.status(request.url.port)
        hub.publish("spotify", status)
        return status

    @app.get("/api/spotify/playlists")
    async def spotify_playlists():
        sources = {s["playlist_id"] for s in sync_store.sources()}
        playlists = await spotify.playlists()
        for playlist in playlists:
            playlist["is_source"] = playlist["id"] in sources
        return playlists

    # ---- Spotify sync ----------------------------------------------------------

    @app.get("/api/sync")
    async def sync_overview():
        return sync.overview()

    @app.post("/api/sync/run")
    async def sync_run():
        sync.start()
        return sync.overview()

    @app.post("/api/sync/scan")
    async def sync_scan():
        if not settings.get().library_dir:
            raise HTTPException(400, "請先於設定指定盤點資料夾")
        sync.start(read_spotify=False, scan_library=True)
        return sync.overview()

    @app.post("/api/sync/sources")
    async def add_sources(body: SourceBody):
        refs = [line for raw in body.links for line in raw.split()]
        if not refs:
            raise HTTPException(400, "請輸入至少一個 Spotify 播放清單連結")
        return await sync.add_sources(refs, body.role)

    @app.patch("/api/sync/sources/{playlist_id}")
    async def update_source(playlist_id: str, body: SourcePatch):
        try:
            return sync.update_source(playlist_id, **body.model_dump(exclude_none=True))
        except KeyError as exc:
            raise HTTPException(404, "source not found") from exc

    @app.post("/api/sync/sources/{playlist_id}/reread")
    async def reread_source(playlist_id: str):
        try:
            sync.reread_source(playlist_id)
        except KeyError as exc:
            raise HTTPException(404, "source not found") from exc
        return sync.overview()

    @app.delete("/api/sync/sources/{playlist_id}")
    async def delete_source(playlist_id: str):
        try:
            sync.delete_source(playlist_id)
        except KeyError as exc:
            raise HTTPException(404, "source not found") from exc
        return {"ok": True}

    @app.get("/api/sync/tracks")
    async def sync_tracks(state: str = "", source: str = ""):
        return sync.tracks(state or None, source or None)

    @app.get("/api/sync/tracks/{track_id}")
    async def sync_track(track_id: int):
        try:
            return sync.track(track_id)
        except KeyError as exc:
            raise HTTPException(404, "track not found") from exc

    @app.post("/api/sync/tracks/{track_id}")
    async def sync_track_action(track_id: int, body: TrackActionBody):
        try:
            return await sync.act(track_id, body.action, body.am_id)
        except KeyError as exc:
            raise HTTPException(404, "track not found") from exc
        except (SyncError, SpotifyError):
            raise
        except Exception as exc:  # noqa: BLE001 - Apple Music lookups, surfaced to the UI
            log.warning("track action failed", exc_info=True)
            raise HTTPException(502, short_error(exc)) from exc

    @app.post("/api/sync/tracks/{track_id}/download")
    async def sync_track_download(track_id: int):
        try:
            return sync.download_track(track_id)
        except KeyError as exc:
            raise HTTPException(404, "track not found") from exc

    @app.post("/api/sync/tracks/{track_id}/reveal")
    async def sync_reveal(track_id: int):
        try:
            row = sync.track(track_id)
        except KeyError as exc:
            raise HTTPException(404, "track not found") from exc
        path = Path(row["path"]) if row["path"] else None
        if path is None or not path.exists():
            raise HTTPException(410, "檔案已不在原位置")
        _reveal(path)
        return {"ok": True}

    @app.post("/api/sync/confirm-uncertain")
    async def confirm_uncertain():
        return {"confirmed": sync.confirm_uncertain()}

    @app.post("/api/sync/download")
    async def sync_download(body: DownloadBody):
        return sync.download(body.kind)

    # ---- UI ----------------------------------------------------------------

    @app.get("/")
    async def index():
        return FileResponse(STATIC / "index.html", headers={"Cache-Control": "no-cache"})

    app.mount("/static", StaticFiles(directory=STATIC), name="static")
    return app


def _hostname(host: str) -> str:
    host = host.strip().lower()
    if host.startswith("["):
        return host[1 : host.find("]")] if "]" in host else host
    return host.rsplit(":", 1)[0]


def _reveal(path: Path) -> None:
    system = platform.system()
    if system == "Darwin":
        subprocess.Popen(["open", "-R", str(path)])
    elif system == "Windows":
        subprocess.Popen(["explorer", "/select,", str(path)])
    else:
        subprocess.Popen(["xdg-open", str(path.parent)])
