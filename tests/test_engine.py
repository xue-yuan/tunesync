"""The queue/discovery/download loop, with gamdl's network objects faked."""

import asyncio
from dataclasses import dataclass
from pathlib import Path

import pytest
from gamdl.download import MediaStatus
from gamdl.download.events import DownloadEvent, DownloadStage, EventState
from gamdl.media import MediaNotStreamableError
from gamdl.stream import StreamProgress

from tunesync import engine as engine_mod
from tunesync import store as st
from tunesync.engine import Engine
from tunesync.hub import Hub
from tunesync.settings import SettingsStore

pytestmark = pytest.mark.anyio

ALBUM = "https://music.apple.com/us/album/test/100"


class FakeMedia:
    def __init__(self, media_id: str):
        self.id = media_id
        self.source = None

    async def get_metadata(self):
        return {
            "type": "songs",
            "attributes": {"name": f"Song {self.id}", "artistName": "Artist", "albumName": "Album"},
        }


@dataclass
class FakeResult:
    path: Path
    status: MediaStatus
    codec: str | None = "aac"
    bytes_written: int = 1234


class World:
    """What the fake resolver discovers and how each download behaves."""

    def __init__(self, tmp: Path):
        self.tmp = tmp
        self.sources: dict[str, list[str]] = {}
        self.behaviour: dict[str, str] = {}
        self.calls: list[str] = []
        self.gate = asyncio.Event()

    def resolver(self, _api, **_kwargs):
        world = self

        class Resolver:
            async def from_url(self, url):
                for media_id in world.sources[url]:
                    yield FakeMedia(media_id)

        return Resolver()

    async def download(self, media, *, event_callback, **_kwargs):
        self.calls.append(media.id)
        kind = self.behaviour.get(media.id, "ok")
        event_callback(DownloadEvent(media.id, DownloadStage.DOWNLOADING, EventState.STARTED))
        event_callback(
            DownloadEvent(
                media.id,
                DownloadStage.DOWNLOADING,
                EventState.PROGRESS,
                "audio",
                StreamProgress(500, 500, 1, 2, 1000, 1.0),
            )
        )
        if kind == "block":
            await self.gate.wait()
        if kind == "fail":
            raise RuntimeError("boom")
        if kind == "unavailable":
            raise MediaNotStreamableError("not streamable")
        path = self.tmp / f"{media.id}.m4a"
        path.write_bytes(b"x")
        return FakeResult(path, MediaStatus.DOWNLOADED)


class FakeApi:
    storefront = "tw"
    active_subscription = True
    account_restrictions = None


@pytest.fixture
async def harness(tmp_path, monkeypatch):
    world = World(tmp_path)

    async def fake_open_session(settings):
        return engine_mod.Session(
            FakeApi(), None, object(), engine_mod.auth_key(settings), engine_mod.AsyncExitStack()
        )

    async def fake_describe(_api, _value):
        return {"kind": "album", "title": "Test Album"}

    class FakeDownloader:
        async def download(self, media, **kwargs):
            return await world.download(media, **kwargs)

    async def fake_downloader(self, session, settings):
        return FakeDownloader()

    monkeypatch.setattr(engine_mod, "open_session", fake_open_session)
    monkeypatch.setattr(engine_mod, "describe_input", fake_describe)
    monkeypatch.setattr(engine_mod, "MediaResolver", world.resolver)
    monkeypatch.setattr(Engine, "_downloader", fake_downloader)

    hub = Hub()
    events = hub.subscribe()
    store = st.Store()
    engine = Engine(store, SettingsStore(), hub)
    await engine.start()
    yield engine, store, world, events
    await engine.stop()
    store.close()


async def wait_for(predicate, timeout=5.0):
    deadline = asyncio.get_running_loop().time() + timeout
    while not predicate():
        if asyncio.get_running_loop().time() > deadline:
            raise AssertionError("condition not reached")
        await asyncio.sleep(0.01)


def finished(store, job_id):
    return lambda: store.job(job_id)["status"] not in st.JOB_ACTIVE


async def test_job_downloads_every_item_and_reports_outcomes(harness):
    engine, store, world, events = harness
    world.sources[ALBUM] = ["1", "2", "3"]
    world.behaviour = {"2": "fail", "3": "unavailable"}

    job = engine.enqueue(ALBUM)
    await wait_for(finished(store, job["id"]))

    row = store.job(job["id"])
    assert row["title"] == "Test Album"
    assert row["status"] == st.FAILED and row["error"] == "1 個項目失敗"
    statuses = {i["media_id"]: i["status"] for i in store.items(job["id"])}
    assert statuses == {"1": st.DOWNLOADED, "2": st.ITEM_FAILED, "3": st.UNAVAILABLE}
    one = next(i for i in store.items(job["id"]) if i["media_id"] == "1")
    assert one["codec"] == "aac" and one["bytes"] == 1234 and one["title"] == "Song 1"

    kinds = set()
    while not events.empty():
        message = events.get_nowait()
        kinds.add(message.split("\n", 1)[0])
    assert {"event: job", "event: item"} <= kinds


async def test_retry_only_downloads_what_is_missing(harness):
    engine, store, world, _ = harness
    world.sources[ALBUM] = ["1", "2"]
    world.behaviour = {"2": "fail"}
    job = engine.enqueue(ALBUM)
    await wait_for(finished(store, job["id"]))
    assert world.calls == ["1", "2"]

    world.behaviour = {}
    world.calls.clear()
    assert engine.retry(job["id"])
    await wait_for(finished(store, job["id"]))
    assert world.calls == ["2"]  # "1" is on disk and untouched
    assert store.job(job["id"])["status"] == st.DONE
    assert len(store.items(job["id"])) == 2


async def test_enqueue_same_input_twice_while_active_is_deduplicated(harness):
    engine, store, world, _ = harness
    world.sources[ALBUM] = ["1"]
    world.behaviour = {"1": "block"}
    first = engine.enqueue(ALBUM)
    second = engine.enqueue(ALBUM)
    assert first["id"] == second["id"]
    world.gate.set()
    await wait_for(finished(store, first["id"]))


async def test_cancel_running_job(harness):
    engine, store, world, _ = harness
    world.sources[ALBUM] = ["1", "2"]
    world.behaviour = {"1": "block", "2": "block"}
    job = engine.enqueue(ALBUM)
    await wait_for(lambda: len(engine.live()) == 2)
    assert all(v["percent"] == 50.0 for v in engine.live().values())

    assert engine.cancel(job["id"])
    await wait_for(finished(store, job["id"]))
    assert store.job(job["id"])["status"] == st.CANCELLED
    assert {i["status"] for i in store.items(job["id"])} == {st.ITEM_CANCELLED}
    assert engine.live() == {}

    # The worker survives a cancelled job and runs the next one.
    other = "https://music.apple.com/us/album/other/200"
    world.sources[other] = ["9"]
    nxt = engine.enqueue(other)
    await wait_for(finished(store, nxt["id"]))
    assert store.job(nxt["id"])["status"] == st.DONE


async def test_cancel_queued_job_never_runs(harness):
    engine, store, world, _ = harness
    world.sources[ALBUM] = ["1"]
    world.behaviour = {"1": "block"}
    other = "https://music.apple.com/us/album/other/200"
    world.sources[other] = ["2"]
    first = engine.enqueue(ALBUM)
    second = engine.enqueue(other)
    await wait_for(lambda: store.job(first["id"])["status"] == st.RUNNING)
    assert engine.cancel(second["id"])
    world.gate.set()
    await wait_for(finished(store, first["id"]))
    await asyncio.sleep(0.05)
    assert "2" not in world.calls
    assert store.job(second["id"])["status"] == st.CANCELLED


async def test_session_failure_fails_job_with_message(harness, monkeypatch):
    engine, store, world, _ = harness

    async def broken(_settings):
        raise engine_mod.SetupError("尚未設定 cookies.txt")

    monkeypatch.setattr(engine_mod, "open_session", broken)
    world.sources[ALBUM] = ["1"]
    job = engine.enqueue(ALBUM)
    await wait_for(finished(store, job["id"]))
    row = store.job(job["id"])
    assert row["status"] == st.FAILED and row["error"] == "尚未設定 cookies.txt"
    assert engine.session_status() == {"connected": False, "error": "尚未設定 cookies.txt"}


async def test_auth_change_drops_session(harness):
    engine, store, world, _ = harness
    world.sources[ALBUM] = ["1"]
    job = engine.enqueue(ALBUM)
    await wait_for(finished(store, job["id"]))
    assert engine.session_status()["connected"] is True

    _, changed = engine.settings.update({"language": "ja-JP"})
    engine.settings_changed(changed)
    assert engine.session_status()["connected"] is False
