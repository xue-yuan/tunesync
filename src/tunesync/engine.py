"""Download engine: one authenticated gamdl session and a FIFO job queue.

A *job* is one input (URL or ``isrc:``). Jobs run one at a time; inside a job,
gamdl's resolver discovers the tracks lazily and up to
``concurrent_downloads`` of them download at once. This mirrors ``gamdl rip``
(see gamdl/cli/commands/runner.py) minus the terminal prompts: anything that
would need an interactive choice is decided by settings instead.

Re-running a job is the retry mechanism. Rows are matched by position, items
already on disk are not touched, and gamdl's own media index skips existing
files cheaply, so only what is missing gets downloaded.

Inputs that are not Apple Music links can be served by a *provider*
(``register_provider``): an async generator that yields ``(media, extra)``,
where ``extra`` holds additional ``Downloader.download`` arguments. The
Spotify sync uses this to download a list of matched songs as one job, each
with its source playlist's name as ``playlist_tags``.
"""

from __future__ import annotations

import asyncio
import logging
from contextlib import AsyncExitStack, aclosing
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from gamdl.api import AppleMusicApi, ItunesApi, WrapperApi
from gamdl.drm import Drm
from gamdl.download import (
    DownloadFinalizationError,
    Downloader,
    MediaDatabase,
    TagResolver,
)
from gamdl.download.events import DownloadEvent
from gamdl.media import (
    DEFAULT_AUTO_SELECT,
    MediaNotFoundError,
    MediaNotStreamableError,
    MediaResolver,
    MusicVideo,
    MusicVideoCodec,
    Song,
    SongCodec,
)
from gamdl.media.constants import ARTIST_AUTO_SELECT_NAMES

from . import store as st
from .catalog import SEARCH_TYPES, describe_input, input_kind, item_meta, summarize
from .hub import Hub
from .naming import ManagerPathFormatter
from .paths import data_dir
from .settings import AUTH_FIELDS, Settings, SettingsStore

log = logging.getLogger(__name__)

PROGRESS_INTERVAL = 0.25

Provider = Callable[[dict, MediaResolver], AsyncIterator[tuple[Any, dict[str, Any]]]]


class SetupError(Exception):
    """A configuration problem the user has to fix in Settings."""


def short_error(error: BaseException) -> str:
    """One line for the UI, without tokens or signed URLs.

    gamdl's CLI already knows which of its errors are safe to show verbatim;
    reuse that when the internal module is still where we expect it.
    """
    if isinstance(error, SetupError):
        return str(error)
    try:
        from gamdl.cli.errors import short_error as gamdl_short_error

        return gamdl_short_error(error)[0]
    except Exception:  # noqa: BLE001 - internal API; fall back to the class name
        return type(error).__name__


@dataclass
class Session:
    api: AppleMusicApi
    wrapper: WrapperApi | None
    drm: Drm
    key: tuple
    stack: AsyncExitStack
    itunes: ItunesApi | None = None
    itunes_lock: asyncio.Lock = field(default_factory=asyncio.Lock)

    async def get_itunes(self, language: str) -> ItunesApi | None:
        """iTunes lookups feed album dates and music-video tags; optional."""
        async with self.itunes_lock:
            if self.itunes is None:
                try:
                    self.itunes = await self.stack.enter_async_context(
                        await ItunesApi.create(
                            storefront=self.api.storefront, language=language
                        )
                    )
                except Exception:  # noqa: BLE001 - downloads work without it
                    log.warning("iTunes API unavailable", exc_info=True)
            return self.itunes

    def describe(self) -> dict[str, Any]:
        return {
            "connected": True,
            "storefront": self.api.storefront,
            "active_subscription": self.api.active_subscription,
            "restrictions": bool(self.api.account_restrictions),
            "wrapper": self.wrapper is not None,
        }


def auth_key(settings: Settings) -> tuple:
    return tuple(getattr(settings, name) for name in sorted(AUTH_FIELDS))


async def open_session(settings: Settings) -> Session:
    stack = AsyncExitStack()
    try:
        kwargs = {
            "storefront": settings.storefront or None,
            "language": settings.language,
        }
        wrapper = None
        if settings.auth_mode == "cookies":
            if not settings.cookies_path:
                raise SetupError("尚未設定 cookies.txt")
            path = Path(settings.cookies_path).expanduser()
            if not path.is_file():
                raise SetupError(f"找不到 cookies 檔案：{path}")
            api = await stack.enter_async_context(
                await AppleMusicApi.from_cookies(str(path), **kwargs)
            )
        elif settings.auth_mode == "media-user-token":
            if not settings.media_user_token:
                raise SetupError("尚未設定 Media User Token")
            api = await stack.enter_async_context(
                await AppleMusicApi.create(
                    media_user_token=settings.media_user_token, **kwargs
                )
            )
        else:

            async def needs_login(*_args: Any) -> Any:
                raise SetupError(
                    "Wrapper 尚未登入 Apple Music，請先於 Wrapper 完成登入"
                )

            wrapper = await stack.enter_async_context(
                await WrapperApi.create(
                    base_url=settings.wrapper_url,
                    get_credentials=needs_login,
                    get_2fa_code=needs_login,
                )
            )
            api = await stack.enter_async_context(
                await AppleMusicApi.from_wrapper(wrapper, **kwargs)
            )

        device = settings.device_path or None
        if settings.drm_backend == "playready":
            if device is None:
                raise SetupError("PlayReady 須指定 .prd 裝置檔")
            drm = Drm.from_playready(api, device_path=device)
        else:
            drm = Drm.from_widevine(api, device_path=device)
        return Session(api, wrapper, drm, auth_key(settings), stack)
    except BaseException:
        await stack.aclose()
        raise


def download_kwargs(settings: Settings, media: Any, on_event) -> dict[str, Any]:
    """Map settings onto ``Downloader.download`` the way ``gamdl rip`` does."""
    kwargs: dict[str, Any] = {
        "overwrite": settings.overwrite,
        "tag": settings.tag,
        "exclude_tags": tuple(settings.exclude_tags),
        "save_cover": settings.save_cover,
        "cover_format": settings.cover_format,
        "embedded_cover_size": settings.embedded_cover_size,
        "file_cover_size": settings.file_cover_size,
        "save_lyrics": settings.save_lyrics and isinstance(media, Song),
        "lyrics_file_format": settings.lyrics_file_format,
        "embedded_lyrics_format": settings.embedded_lyrics_format,
        "date_tag_template": settings.date_tag_template,
        "save_playlist": settings.save_playlist
        and media.source is not None
        and media.source.playlist is not None,
        "event_callback": on_event,
    }
    if isinstance(media, Song):
        kwargs["codec_priority"] = [SongCodec(c) for c in settings.song_codec_priority]
    elif isinstance(media, MusicVideo):
        kwargs["video_extension"] = f".{settings.music_video_container}"
        kwargs["codec_priority"] = [
            MusicVideoCodec(c) for c in settings.music_video_codec_priority
        ]
        kwargs["max_height"] = settings.max_height
    return kwargs


class Engine:
    def __init__(self, store: st.Store, settings: SettingsStore, hub: Hub) -> None:
        self.store = store
        self.settings = settings
        self.hub = hub
        self._queue: asyncio.Queue[int] = asyncio.Queue()
        self._session: Session | None = None
        self._session_lock = asyncio.Lock()
        self._session_error: str | None = None
        self._retired: list[Session] = []
        self._current: tuple[int, asyncio.Task] | None = None
        self._live: dict[int, dict[str, Any]] = {}
        self._dirty: set[int] = set()
        self._tasks: list[asyncio.Task] = []
        self._stopping = False
        self._background: set[asyncio.Task] = set()
        self._providers: dict[str, Provider] = {}
        self._item_listeners: list[Callable[[dict], None]] = []

    def register_provider(self, prefix: str, provider: Provider) -> None:
        """Serve job inputs starting with ``prefix`` from ``provider``."""
        self._providers[prefix] = provider

    def add_item_listener(self, listener: Callable[[dict], None]) -> None:
        """Called with each item row once its download has finished."""
        self._item_listeners.append(listener)

    def _provider(self, value: str) -> Provider | None:
        return next(
            (p for prefix, p in self._providers.items() if value.startswith(prefix)), None
        )

    # ---- lifecycle ---------------------------------------------------------

    async def start(self) -> None:
        for job_id in self.store.recover():
            self._queue.put_nowait(job_id)
        self._tasks = [
            asyncio.create_task(self._worker(), name="gamdl-worker"),
            asyncio.create_task(self._ticker(), name="gamdl-progress"),
        ]

    async def stop(self) -> None:
        """Shut down without marking anything cancelled: unfinished jobs are
        re-queued by ``Store.recover`` on the next start."""
        self._stopping = True
        if self._current is not None:
            self._current[1].cancel()
            await asyncio.wait({self._current[1]})
        for task in self._tasks:
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        for session in [*self._retired, self._session]:
            if session is not None:
                await session.stack.aclose()
        self._retired.clear()
        self._session = None

    # ---- session -----------------------------------------------------------

    async def session(self) -> Session:
        async with self._session_lock:
            settings = self.settings.get()
            key = auth_key(settings)
            if self._session is not None and self._session.key == key:
                return self._session
            if self._session is not None:
                self._retire(self._session)
                self._session = None
            try:
                self._session = await open_session(settings)
            except Exception as exc:
                self._session_error = short_error(exc)
                self._publish_session()
                raise
            self._session_error = None
            self._publish_session()
            return self._session

    def _retire(self, session: Session) -> None:
        """Close a superseded session once no job can still be using it."""
        if self._current is None:
            task = asyncio.create_task(session.stack.aclose())
            self._background.add(task)
            task.add_done_callback(self._background.discard)
        else:
            self._retired.append(session)

    async def _close_retired(self) -> None:
        while self._retired:
            await self._retired.pop().stack.aclose()

    def settings_changed(self, changed: set[str]) -> None:
        if changed & AUTH_FIELDS:
            self._session_error = None
            if self._session is not None:
                self._retire(self._session)
                self._session = None
            self._publish_session()

    def session_status(self) -> dict[str, Any]:
        if self._session is not None:
            return self._session.describe()
        return {"connected": False, "error": self._session_error}

    def _publish_session(self) -> None:
        self.hub.publish("session", self.session_status())

    # ---- queue -------------------------------------------------------------

    def enqueue(self, value: str, hints: dict[str, Any] | None = None) -> dict:
        for job in self.store.jobs(active=True):
            if job["input"] == value:
                return job
        hints = dict(hints or {})
        hints.setdefault("kind", input_kind(value))
        job = self.store.add_job(value, **hints)
        self._queue.put_nowait(job["id"])
        self._publish_job(job["id"])
        return job

    def cancel(self, job_id: int) -> bool:
        job = self.store.job(job_id)
        if job is None or job["status"] not in st.JOB_ACTIVE:
            return False
        if self._current is not None and self._current[0] == job_id:
            self._current[1].cancel()
        else:
            self.store.finish_job(job_id, st.CANCELLED)
            self._publish_job(job_id)
        return True

    def retry(self, job_id: int) -> bool:
        job = self.store.job(job_id)
        if job is None or job["status"] in st.JOB_ACTIVE:
            return False
        self.store.requeue_job(job_id)
        self._queue.put_nowait(job_id)
        self._publish_job(job_id)
        return True

    def live(self) -> dict[int, dict[str, Any]]:
        return dict(self._live)

    async def _worker(self) -> None:
        while True:
            job_id = await self._queue.get()
            job = self.store.job(job_id)
            if job is None or job["status"] != st.QUEUED:
                continue
            task = asyncio.create_task(self._run_job(job), name=f"job-{job_id}")
            self._current = (job_id, task)
            try:
                # wait() rather than await: cancelling the job must not
                # propagate into the worker loop.
                await asyncio.wait({task})
            finally:
                self._current = None
            await self._close_retired()

    async def _ticker(self) -> None:
        while True:
            await asyncio.sleep(PROGRESS_INTERVAL)
            if not self._dirty:
                continue
            batch = {i: self._live[i] for i in self._dirty if i in self._live}
            self._dirty.clear()
            if batch:
                self.hub.publish("progress", batch)

    # ---- running a job -----------------------------------------------------

    async def _run_job(self, job: dict) -> None:
        job_id = job["id"]
        settings = self.settings.get()
        self.store.start_job(job_id)
        self._publish_job(job_id)
        pending: set[asyncio.Task] = set()
        try:
            session = await self.session()
            provider = self._provider(job["input"])
            if not job.get("title") and provider is None:
                header = await describe_input(session.api, job["input"])
                self.store.describe_job(job_id, **header)
                self._publish_job(job_id)
            downloader = await self._downloader(session, settings)
            resolver = MediaResolver(
                session.api,
                auto_select=[
                    *DEFAULT_AUTO_SELECT,
                    *(ARTIST_AUTO_SELECT_NAMES[n] for n in settings.artist_auto_select),
                ],
            )
            count = 0
            stream = (
                provider(job, resolver)
                if provider is not None
                else _without_extra(resolver.from_url(job["input"]))
            )
            async with aclosing(stream) as source:
                async for media, extra in source:
                    try:
                        metadata = await media.get_metadata()
                    except Exception:  # noqa: BLE001 - title is cosmetic
                        metadata = None
                    item = self.store.upsert_item(
                        job_id, count, media.id, **item_meta(media, metadata)
                    )
                    count += 1
                    self._publish_item(item)
                    if self._already_done(item, settings):
                        continue
                    pending.add(
                        asyncio.create_task(
                            self._download(item, media, downloader, settings, extra)
                        )
                    )
                    if len(pending) >= settings.concurrent_downloads:
                        _, pending = await asyncio.wait(
                            pending, return_when=asyncio.FIRST_COMPLETED
                        )
            self.store.trim_items(job_id, count)
            if pending:
                await asyncio.wait(pending)
                pending.clear()
            if count == 0:
                self.store.finish_job(job_id, st.FAILED, "此連結沒有可下載的項目")
            else:
                failed = sum(
                    1 for i in self.store.items(job_id) if i["status"] == st.ITEM_FAILED
                )
                self.store.finish_job(
                    job_id,
                    st.FAILED if failed else st.DONE,
                    f"{failed} 個項目失敗" if failed else None,
                )
        except asyncio.CancelledError:
            await _cancel_all(pending)
            if not self._stopping:
                self.store.finish_job(job_id, st.CANCELLED)
                self._publish_items(job_id)
            raise
        except Exception as exc:
            log.warning("job %s failed", job_id, exc_info=True)
            await _cancel_all(pending)
            self.store.finish_job(job_id, st.FAILED, short_error(exc))
            self._publish_items(job_id)
        finally:
            self._publish_job(job_id)

    def _already_done(self, item: dict, settings: Settings) -> bool:
        return (
            not settings.overwrite
            and item["status"] in (st.DOWNLOADED, st.OVERWRITTEN)
            and bool(item["path"])
            and Path(item["path"]).exists()
        )

    async def _downloader(self, session: Session, settings: Settings) -> Downloader:
        output = Path(settings.output_dir).expanduser()
        formatter = ManagerPathFormatter(
            output,
            album_folder_template=settings.album_folder_template,
            compilation_folder_template=settings.compilation_folder_template,
            no_album_folder_template=settings.no_album_folder_template,
            playlist_folder_template=settings.playlist_folder_template,
            single_disc_file_template=settings.single_disc_file_template,
            multi_disc_file_template=settings.multi_disc_file_template,
            no_album_file_template=settings.no_album_file_template,
            playlist_file_template=settings.playlist_file_template,
            truncate=settings.truncate,
        )
        itunes = await session.get_itunes(settings.language)
        return Downloader(
            drm=session.drm,
            wrapper_api=session.wrapper,
            itunes_api=itunes,
            tag_resolver=TagResolver(
                wrapper_api=session.wrapper, itunes_api=itunes, use_album_date=True
            )
            if settings.use_album_date and itunes is not None
            else None,
            temp_path=settings.temp_path or None,
            path_formatter=formatter,
            database=MediaDatabase(data_dir() / "media.sqlite3", root=formatter.output_dir)
            if settings.use_database
            else None,
            concurrency=settings.segment_concurrency,
        )

    async def _download(
        self,
        item: dict,
        media: Any,
        downloader: Downloader,
        settings: Settings,
        extra: dict[str, Any] | None = None,
    ) -> None:
        item_id = item["id"]
        self._live[item_id] = {
            "job_id": item["job_id"],
            "stage": "waiting",
            "percent": None,
            "speed": None,
        }
        self._publish_item(self.store.set_item(item_id, st.ITEM_RUNNING))

        def on_event(event: DownloadEvent) -> None:
            live = self._live.get(item_id)
            if live is None:
                return
            live["stage"] = event.stage.value
            if event.progress is not None:
                live["percent"] = round(event.progress.percentage, 1)
                live["speed"] = round(event.progress.speed)
                live["track"] = event.track
            self._dirty.add(item_id)

        try:
            result = await downloader.download(
                media, **download_kwargs(settings, media, on_event), **(extra or {})
            )
            row = self.store.set_item(
                item_id,
                result.status.value,
                path=str(result.path),
                codec=_codec(result.codec),
                bytes=result.bytes_written,
            )
        except (MediaNotStreamableError, MediaNotFoundError) as exc:
            row = self.store.set_item(item_id, st.UNAVAILABLE, error=short_error(exc))
        except DownloadFinalizationError as exc:
            # The media file is in place; a sidecar (cover, lyrics, playlist,
            # index) was not. Report it but keep the file.
            partial = exc.partial_result
            if partial is not None:
                row = self.store.set_item(
                    item_id,
                    partial.status.value,
                    path=str(partial.path),
                    codec=_codec(partial.codec),
                    bytes=partial.bytes_written,
                    error=short_error(exc),
                )
            else:
                row = self.store.set_item(item_id, st.ITEM_FAILED, error=short_error(exc))
        except asyncio.CancelledError:
            if not self._stopping:
                self._publish_item(self.store.set_item(item_id, st.ITEM_CANCELLED))
            raise
        except Exception as exc:
            log.warning("item %s (%s) failed", item_id, media.id, exc_info=True)
            row = self.store.set_item(item_id, st.ITEM_FAILED, error=short_error(exc))
        finally:
            self._live.pop(item_id, None)
            self._dirty.discard(item_id)
        self._publish_item(row)
        self._publish_job(item["job_id"])
        for listener in self._item_listeners:
            try:
                listener(row)
            except Exception:  # noqa: BLE001 - a listener must not fail the item
                log.warning("item listener failed", exc_info=True)

    # ---- search ------------------------------------------------------------

    async def search(
        self, term: str, types: tuple[str, ...] = SEARCH_TYPES, *, offset: int = 0
    ) -> dict[str, Any]:
        session = await self.session()
        response = await session.api.get_search_results(
            term, types=",".join(types), limit=25, offset=offset
        )
        groups = response.get("results") or {}
        results: dict[str, Any] = {}
        song_ids: list[str] = []
        for kind in types:
            group = groups.get(kind) or {}
            rows = [summarize(r) for r in group.get("data") or []]
            results[kind] = {"items": rows, "more": bool(group.get("next"))}
            song_ids += [r["id"] for r in rows if r["kind"] in ("song", "music-video")]
        downloaded = self.store.on_disk(song_ids)
        for group in results.values():
            for row in group["items"]:
                row["downloaded"] = row["id"] in downloaded
        return results

    # ---- events ------------------------------------------------------------

    def _publish_job(self, job_id: int) -> None:
        job = self.store.job(job_id)
        if job is not None:
            self.hub.publish("job", job)

    def _publish_item(self, item: dict | None) -> None:
        if item is not None:
            self.hub.publish("item", item)

    def _publish_items(self, job_id: int) -> None:
        for item in self.store.items(job_id):
            self.hub.publish("item", item)


async def _without_extra(media_stream: AsyncIterator[Any]) -> AsyncIterator[tuple[Any, dict]]:
    async with aclosing(media_stream) as stream:
        async for media in stream:
            yield media, {}


def _codec(codec: Any) -> str | None:
    return getattr(codec, "value", None) or (str(codec) if codec else None)


async def _cancel_all(tasks: set[asyncio.Task]) -> None:
    for task in tasks:
        task.cancel()
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)
