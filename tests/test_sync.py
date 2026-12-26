"""The Spotify sync loop, with Spotify, Apple Music and the engine faked."""

import json
import os
import time
from pathlib import Path
from urllib.parse import parse_qsl

import pytest

from tunesync import store as st
from tunesync.hub import Hub
from tunesync.library_scan import LocalIndex, read_file, scan
from tunesync.settings import SettingsStore
from tunesync.sync import (
    DOWNLOAD_PREFIX,
    NOT_FOUND_RETRY,
    SyncError,
    SyncService,
    SyncStore,
    playlist_id_from,
)
from tunesync.spotify import SpotifyError

pytestmark = pytest.mark.anyio

P1 = "p1aaaaaaaaaaaaaaaaaaaa"
P2 = "p2bbbbbbbbbbbbbbbbbbbb"
P3 = "p3cccccccccccccccccccc"
THEIRS = "theirsdddddddddddddddd"


def sp(track_id, title, artist, isrc=None, duration_ms=200_000):
    return {
        "sp_id": track_id,
        "sp_uri": f"spotify:track:{track_id}",
        "sp_title": title,
        "sp_artists": [artist],
        "sp_album": "Album",
        "sp_artwork": None,
        "sp_duration_ms": duration_ms,
        "sp_isrc": isrc,
        "sp_explicit": False,
        "sp_url": None,
    }


def am(song_id, name, artist, isrc=None, duration_ms=200_000, album="Album",
       album_artist=None, compilation=False):
    resource = {
        "id": song_id,
        "type": "songs",
        "attributes": {
            "name": name,
            "artistName": artist,
            "albumName": album,
            "durationInMillis": duration_ms,
            "isrc": isrc,
            "url": f"https://music.apple.com/us/song/{song_id}",
        },
    }
    resource["relationships"] = {"albums": {"data": [{"id": f"al{song_id}", "type": "albums",
        "attributes": {"name": album, "artistName": album_artist or artist,
                       "isCompilation": compilation}}]}}
    return resource


class FakeSpotify:
    connected = True
    can_modify = True

    def __init__(self):
        self.playlists: dict[str, dict] = {}
        self.removed: list[tuple[str, list[str]]] = []
        self.added: list[tuple[str, list[str]]] = []
        self.fail_add = False
        self.reads: list[str] = []
        self.details: list[str] = []

    def add(self, playlist_id, name, tracks, owner="me"):
        self.playlists[playlist_id] = {"name": name, "owner": owner, "tracks": list(tracks)}

    async def playlist(self, playlist_id):
        self.details.append(playlist_id)
        p = self.playlists[playlist_id]
        return {
            "id": playlist_id,
            "name": p["name"],
            "owner": p["owner"],
            "artwork": None,
            "url": None,
            # Like Spotify's: changes whenever the playlist does.
            "snapshot_id": json.dumps(p["tracks"], sort_keys=True),
            "readable": p["owner"] == "me",
        }

    async def playlist_tracks(self, playlist_id):
        self.reads.append(playlist_id)
        return list(self.playlists[playlist_id]["tracks"])

    async def add_items(self, playlist_id, uris):
        if self.fail_add:
            raise SpotifyError("Spotify 拒絕存取")
        self.added.append((playlist_id, list(uris)))
        p = self.playlists[playlist_id]
        p["tracks"] += [sp(u.rsplit(":", 1)[1], u, "x") | {"sp_uri": u} for u in uris]

    async def remove_items(self, playlist_id, uris):
        self.removed.append((playlist_id, list(uris)))
        p = self.playlists[playlist_id]
        p["tracks"] = [t for t in p["tracks"] if t["sp_uri"] not in uris]

    async def aclose(self):
        pass


class FakeApi:
    storefront = "us"
    language = "en-US"

    def __init__(self):
        self.by_isrc: dict[str, list[dict]] = {}
        self.search: dict[str, list[dict]] = {}
        self.songs: dict[str, dict] = {}
        self.calls: list[str] = []

    async def get_extended_api_data(self, uri):
        path, _, query = uri.partition("?")
        params = dict(parse_qsl(query))
        if path == "/v1/catalog/us/songs":
            assert params["include"] == "albums"
            isrc = params["filter[isrc]"]
            self.calls.append(f"isrc:{isrc}")
            return {"data": self.by_isrc.get(isrc, [])}
        if path == "/v1/catalog/us/search":
            assert params["include[songs]"] == "albums"
            term = params["term"]
            self.calls.append(f"search:{term}")
            return {"results": {"songs": {"data": self.search.get(term, [])}}}
        raise AssertionError(f"unexpected request {uri}")

    async def get_song(self, song_id, *, extend, include):
        return {"data": [self.songs[song_id]] if song_id in self.songs else []}


class FakeSession:
    def __init__(self, api):
        self.api = api


class FakeMedia:
    def __init__(self, media_id):
        self.id = media_id


class FakeResolver:
    async def from_song(self, song_id):
        yield FakeMedia(song_id)


class FakeEngine:
    def __init__(self, store, api):
        self.store = store
        self.api = api
        self.provider = None
        self.listener = None
        self.enqueued: list[tuple[str, dict]] = []

    def register_provider(self, prefix, provider):
        self.provider = provider

    def add_item_listener(self, listener):
        self.listener = listener

    async def session(self):
        return FakeSession(self.api)

    def enqueue(self, value, hints=None):
        self.enqueued.append((value, hints))
        return {"id": len(self.enqueued), "input": value, **(hints or {})}


@pytest.fixture
def world(tmp_path):
    db = tmp_path / "manager.sqlite3"
    store = st.Store(db)
    sync_store = SyncStore(db)
    settings = SettingsStore(tmp_path / "settings.json")
    spotify = FakeSpotify()
    api = FakeApi()
    engine = FakeEngine(store, api)
    service = SyncService(sync_store, spotify, engine, settings, Hub())
    service.reveal_tmp = tmp_path
    yield service
    sync_store.close()
    store.close()


async def run_sync(service, **kwargs):
    service.start(**kwargs)
    await service.wait()
    assert service.overview()["error"] is None, service.overview()["error"]


def states(service):
    return {row["sp_title"]: row["state"] for row in service.tracks()}


async def test_sync_matches_and_records_what_apple_music_lacks(world):
    spotify, api = world.spotify, world.engine.api
    spotify.add(P1, "To Download", [
        sp("a", "Blinding Lights", "The Weeknd", isrc="USUG11904206"),
        sp("b", "Obscure Track", "Nobody"),
        sp("c", "Close One", "Artist"),
    ])
    spotify.add(P2, "Chill", [sp("a", "Blinding Lights", "The Weeknd", isrc="USUG11904206")])
    api.by_isrc["USUG11904206"] = [am("1", "Blinding Lights", "The Weeknd", isrc="USUG11904206")]
    api.search["Close One Artist"] = [am("3", "Close One (Live)", "Artist")]
    await world.add_source(P1)
    await world.add_source(P2)
    await run_sync(world)

    assert states(world) == {
        "Blinding Lights": "to_download",
        "Obscure Track": "not_on_am",
        "Close One": "review",
    }
    overview = world.overview()
    assert overview["counts"]["to_download"] == 1
    assert [s["total"] for s in overview["sources"]] == [3, 1]
    # One row per Spotify track, even when two playlists contain it.
    assert len(world.store.tracks()) == 3
    review = next(r for r in world.tracks("review"))
    assert world.track(review["id"])["candidates"][0]["id"] == "3"


async def test_unchanged_playlists_are_not_read_again(world):
    spotify = world.spotify
    spotify.add(P1, "To Download", [sp("a", "One", "A")])
    spotify.add(P2, "Chill", [sp("b", "Two", "B")])
    await world.add_source(P1)
    await world.add_source(P2)
    await run_sync(world)
    assert sorted(spotify.reads) == [P1, P2]

    spotify.reads.clear()
    spotify.playlists[P2]["name"] = "Chill Renamed"
    await run_sync(world)
    assert spotify.reads == []
    assert [s["name"] for s in world.overview()["sources"]] == ["To Download", "Chill Renamed"]

    spotify.playlists[P1]["tracks"].append(sp("c", "Three", "C"))
    await run_sync(world)
    assert spotify.reads == [P1]
    assert set(states(world)) == {"One", "Two", "Three"}


async def test_isrc_match_prefers_the_real_album_over_compilations(world):
    spotify, api = world.spotify, world.engine.api
    track = sp("h", "Heads Will Roll", "Yeah Yeah Yeahs", isrc="USUM70900924")
    track["sp_album"] = "It's Blitz!"
    spotify.add(P1, "To Download", [track])
    api.by_isrc["USUM70900924"] = [
        am("1", "Heads Will Roll", "Yeah Yeah Yeahs", isrc="USUM70900924",
           album="Women Power 2023", album_artist="Various Artists", compilation=True),
        am("2", "Heads Will Roll", "Yeah Yeah Yeahs", isrc="USUM70900924",
           album="pov: you're a vampire", album_artist="Various Artists"),
        am("3", "Heads Will Roll", "Yeah Yeah Yeahs", isrc="USUM70900924",
           album="It's Blitz! (Deluxe)"),
    ]
    await world.add_source(P1)
    await run_sync(world)

    row = world.tracks()[0]
    assert (row["am_id"], row["am_album"], row["status"]) == ("3", "It's Blitz! (Deluxe)", "matched")
    assert row["score"] == 1.0


async def test_search_finds_the_album_an_isrc_lookup_crowded_out(world):
    spotify, api = world.spotify, world.engine.api
    track = sp("b", "Bad Girls", "M.I.A.", isrc="USUG11200143")
    track["sp_album"] = "Matangi"
    spotify.add(P1, "To Download", [track])
    api.by_isrc["USUG11200143"] = [
        am(str(n), "Bad Girls", "M.I.A.", isrc="USUG11200143", album=f"Hits {n}",
           album_artist="Various Artists", compilation=True)
        for n in range(3)
    ]
    api.search["Bad Girls M.I.A."] = [
        am("m", "Bad Girls", "M.I.A.", isrc="USUG11200143", album="Matangi"),
    ]
    await world.add_source(P1)
    await run_sync(world)

    row = world.tracks()[0]
    assert (row["am_id"], row["method"], row["status"]) == ("m", "isrc", "matched")
    assert api.calls == ["isrc:USUG11200143", "search:Bad Girls M.I.A."]


async def test_library_scan_marks_tracks_downloaded_without_matching(world, tmp_path):
    library = tmp_path / "library"
    (library / "sub").mkdir(parents=True)
    (library / "sub" / "Nobody - Obscure Track.flac").write_bytes(b"x")
    world.settings.update({"library_dir": str(library)})
    world.spotify.add(P1, "To Download", [sp("b", "Obscure Track", "Nobody")])
    await world.add_source(P1)
    await run_sync(world)

    row = world.tracks("downloaded")[0]
    assert row["found_by"] == "scan"
    assert world.engine.api.calls == []
    assert world.overview()["library"]["files"] == 1


async def test_decisions_survive_a_resync(world):
    spotify, api = world.spotify, world.engine.api
    spotify.add(P1, "To Download", [sp("c", "Close One", "Artist")])
    api.search["Close One Artist"] = [am("3", "Close One", "Artist", duration_ms=260_000)]
    api.songs["9"] = am("9", "Close One", "Artist")
    await world.add_source(P1)
    await run_sync(world)
    row = world.tracks()[0]
    picked = await world.act(row["id"], "pick", "9")
    assert picked["status"] == "manual" and picked["state"] == "to_download"
    await run_sync(world)
    assert world.track(row["id"])["am_id"] == "9"


async def test_review_actions(world):
    spotify, api = world.spotify, world.engine.api
    spotify.add(P1, "To Download", [sp("c", "Close One", "Artist"), sp("d", "Other", "X")])
    api.search["Close One Artist"] = [am("3", "Close One (Remix)", "Artist")]
    api.search["Other X"] = [am("4", "Other", "X")]
    await world.add_source(P1)
    await run_sync(world)
    by_title = {r["sp_title"]: r for r in world.tracks()}
    assert by_title["Close One"]["state"] == "review"
    accepted = await world.act(by_title["Close One"]["id"], "accept")
    assert accepted["status"] == "confirmed" and accepted["state"] == "to_download"
    rejected = await world.act(by_title["Other"]["id"], "reject")
    assert rejected["state"] == "not_on_am" and rejected["am_id"] is None


async def test_not_found_is_retried_only_after_a_while(world):
    world.spotify.add(P1, "To Download", [sp("b", "Obscure Track", "Nobody")])
    await world.add_source(P1)
    await run_sync(world)
    first = len(world.engine.api.calls)
    await run_sync(world)
    assert len(world.engine.api.calls) == first
    row = world.store.tracks()[0]
    world.store.set_match(row["id"], matched_at=time.time() - NOT_FOUND_RETRY - 1)
    await run_sync(world)
    assert len(world.engine.api.calls) > first


async def test_download_tags_first_source_and_removal_after_download(world, tmp_path):
    spotify, api = world.spotify, world.engine.api
    spotify.add(P1, "To Download", [sp("a", "Song A", "Artist", isrc="AAAAA0000001")])
    spotify.add(P2, "Chill", [sp("a", "Song A", "Artist", isrc="AAAAA0000001")])
    api.by_isrc["AAAAA0000001"] = [am("1", "Song A", "Artist", isrc="AAAAA0000001")]
    await world.add_source(P1)
    await world.add_source(P2)
    world.update_source(P1, remove_after_download=True)
    await run_sync(world)

    job = world.download("to_download")
    assert job["input"] == f"{DOWNLOAD_PREFIX}to_download"
    yielded = [
        (media.id, extra["playlist_tags"].title)
        async for media, extra in world.engine.provider(job, FakeResolver())
    ]
    assert yielded == [("1", "To Download")]

    # The engine reports the finished download.
    path = tmp_path / "To Download" / "Artist - Song A.m4a"
    path.parent.mkdir()
    path.write_bytes(b"x")
    world.engine.listener({"status": "downloaded", "path": str(path), "media_id": "1"})
    assert world.tracks("downloaded")[0]["sp_title"] == "Song A"
    await world._move_downloaded()
    assert spotify.removed == [(P1, ["spotify:track:a"])]  # p2 keeps its tracks

    # Removed from To Download, still in Chill, still downloaded.
    await run_sync(world)
    row = world.tracks("downloaded")[0]
    assert row["source_names"] == ["Chill"] and row["removed_from"] == "To Download"


async def test_downloaded_tracks_are_filed_once_then_removed(world, tmp_path):
    spotify, api = world.spotify, world.engine.api
    LOG = "logddddddddddddddddddd"
    spotify.add(P1, "To Download", [
        sp("a", "Song A", "Artist", isrc="AAAAA0000001"),
        sp("b", "Song B", "Artist", isrc="AAAAA0000002"),
    ])
    spotify.add(LOG, "Downloaded", [sp("b", "Song B", "Artist")])  # already there
    for n, title in ((1, "Song A"), (2, "Song B")):
        api.by_isrc[f"AAAAA000000{n}"] = [am(str(n), title, "Artist", isrc=f"AAAAA000000{n}")]
    await world.add_source(P1)
    with pytest.raises(SyncError):
        world.update_source(P1, file_to=P1)
    world.update_source(P1, file_to=LOG, file_to_name="Downloaded")
    await run_sync(world)
    for n in (1, 2):
        path = tmp_path / f"{n}.m4a"
        path.write_bytes(b"x")
        world.engine.listener({"status": "downloaded", "path": str(path), "media_id": str(n)})

    # Filing fails: nothing is removed from the source.
    world.update_source(P1, remove_after_download=True)
    spotify.fail_add = True
    await world._move_downloaded()
    assert spotify.removed == [] and "Downloaded" in world.store.source(P1)["error"]

    spotify.fail_add = False
    await world._move_downloaded()
    assert spotify.added == [(LOG, ["spotify:track:a"])]  # b was already there
    assert spotify.removed == [(P1, ["spotify:track:a", "spotify:track:b"])]
    assert world.store.source(P1)["error"] is None

    # Taken out of the log playlist by hand, a track is not added back.
    spotify.playlists[LOG]["tracks"] = []
    spotify.add(P1, "To Download", [sp("a", "Song A", "Artist", isrc="AAAAA0000001")])
    world.update_source(P1, remove_after_download=False)
    await run_sync(world)
    await world._move_downloaded()
    assert spotify.added == [(LOG, ["spotify:track:a"])]

    # The playlist settings belong to the source, whatever its role.
    world.update_source(P1, role="reference")
    assert world.store.source(P1)["file_to"] == LOG


async def test_a_deleted_track_can_be_discarded_and_restored(world, tmp_path):
    spotify, api = world.spotify, world.engine.api
    LOG = "logddddddddddddddddddd"
    spotify.add(P1, "To Download", [sp("a", "Song A", "Artist", isrc="AAAAA0000001")])
    spotify.add(LOG, "Downloaded", [])
    api.by_isrc["AAAAA0000001"] = [am("1", "Song A", "Artist", isrc="AAAAA0000001")]
    await world.add_source(P1)
    world.update_source(P1, file_to=LOG, file_to_name="Downloaded")
    await run_sync(world)
    path = tmp_path / "a.m4a"
    path.write_bytes(b"x")
    world.engine.listener({"status": "downloaded", "path": str(path), "media_id": "1"})
    await world._move_downloaded()
    assert [t["sp_uri"] for t in spotify.playlists[LOG]["tracks"]] == ["spotify:track:a"]

    path.unlink()  # deleted in the DJ software
    track_id = world.tracks()[0]["id"]
    assert world.track(track_id)["state"] == "missing"
    row = await world.act(track_id, "discard")
    assert row["state"] == "discarded"
    assert spotify.playlists[LOG]["tracks"] == []
    assert world.download_rows("missing") == []
    await run_sync(world)
    assert world.track(track_id)["state"] == "discarded"
    assert world.overview()["counts"]["discarded"] == 1

    row = await world.act(track_id, "restore")
    assert row["state"] == "missing"


async def test_missing_files_and_dropped_tracks(world, tmp_path):
    spotify, api = world.spotify, world.engine.api
    spotify.add(P1, "To Download", [sp("a", "Song A", "Artist"), sp("b", "Song B", "Artist")])
    api.search["Song A Artist"] = [am("1", "Song A", "Artist")]
    api.search["Song B Artist"] = [am("2", "Song B", "Artist")]
    await world.add_source(P1)
    await run_sync(world)
    path = tmp_path / "Artist - Song A.m4a"
    path.write_bytes(b"x")
    world.engine.listener({"status": "downloaded", "path": str(path), "media_id": "1"})
    os.remove(path)
    # Song B is taken off the Spotify playlist before it was downloaded.
    spotify.playlists[P1]["tracks"] = [t for t in spotify.playlists[P1]["tracks"] if t["sp_id"] == "a"]
    await run_sync(world)

    assert states(world) == {"Song A": "missing"}
    assert world.download("missing")["input"] == f"{DOWNLOAD_PREFIX}missing"


async def test_unreadable_playlists_cannot_be_sources(world):
    world.spotify.add(THEIRS, "Today's Hits", [], owner="spotify")
    with pytest.raises(Exception, match="不開放讀取"):
        await world.add_source(THEIRS)


def test_scan_reuses_unchanged_files_and_reads_names(tmp_path):
    (tmp_path / ".hidden").mkdir()
    (tmp_path / ".hidden" / "A - B.mp3").write_bytes(b"x")
    song = tmp_path / "Artist Name - Song Title (Live).wav"
    song.write_bytes(b"x")
    (tmp_path / "cover.jpg").write_bytes(b"x")
    rows = scan(tmp_path, {})
    assert [(r["artist"], r["title"]) for r in rows] == [("Artist Name", "Song Title (Live)")]
    previous = {rows[0]["path"]: {**rows[0], "title": "cached"}}
    assert scan(tmp_path, previous)[0]["title"] == "cached"
    assert read_file(Path("/nonexistent/Just A Title.flac"))["title"] == "Just A Title"


def test_local_index_prefers_ids_and_respects_versions():
    index = LocalIndex([
        {"path": "/a.m4a", "title": "Song", "artist": "Artist", "isrc": None, "title_id": "123"},
        {"path": "/b.m4a", "title": "Other", "artist": "X", "isrc": "ISRC00000001", "title_id": None},
        {"path": "/c.m4a", "title": "Tune (Live)", "artist": "Band", "isrc": None, "title_id": None},
    ])
    assert index.find(am_id="123", isrcs=[], title="?", artists=[]) == "/a.m4a"
    assert index.find(am_id=None, isrcs=["isrc00000001"], title="?", artists=[]) == "/b.m4a"
    assert index.find(am_id=None, isrcs=[], title="Song", artists=["Artist"]) == "/a.m4a"
    assert index.find(am_id=None, isrcs=[], title="Tune", artists=["Band"]) is None
    assert index.find(am_id=None, isrcs=[], title="Song", artists=["Someone Else"]) is None


def test_local_index_takes_an_edit_or_other_guests_for_another_recording():
    index = LocalIndex([
        {"path": "/edit.mp3", "title": "Shook Ones (DJ X Edit)", "artist": "Mobb Deep", "isrc": None, "title_id": None},
        {"path": "/dido.m4a", "title": "Stan (feat. Dido)", "artist": "Eminem", "isrc": None, "title_id": "9"},
        {"path": "/radio.mp3", "title": "Tune (Radio Edit)", "artist": "Band", "isrc": None, "title_id": None},
    ])
    assert index.find(am_id=None, isrcs=[], title="Shook Ones", artists=["Mobb Deep"]) is None
    assert index.find(am_id=None, isrcs=[], title="Stan", artists=["Eminem", "Elton John"]) is None
    assert index.find(am_id=None, isrcs=[], title="Tune", artists=["Band"]) == "/radio.mp3"
    stan = {"isrcs": [], "title": "Stan", "artists": ["Eminem", "Elton John"]}
    assert index.accepts("/dido.m4a", am_id=None, **stan) is False
    assert index.accepts("/dido.m4a", am_id="9", **stan) is True  # same catalog ID: the same recording
    assert index.accepts("/not-scanned.m4a", am_id=None, **stan) is None


def test_playlist_links_are_understood():
    assert playlist_id_from("https://open.spotify.com/playlist/37i9dQZF1DXcBWIGoYBM5M?si=abc") == "37i9dQZF1DXcBWIGoYBM5M"
    assert playlist_id_from("https://open.spotify.com/intl-ja/playlist/37i9dQZF1DXcBWIGoYBM5M") == "37i9dQZF1DXcBWIGoYBM5M"
    assert playlist_id_from("spotify:playlist:37i9dQZF1DXcBWIGoYBM5M") == "37i9dQZF1DXcBWIGoYBM5M"
    assert playlist_id_from(" 37i9dQZF1DXcBWIGoYBM5M ") == "37i9dQZF1DXcBWIGoYBM5M"
    assert playlist_id_from("https://open.spotify.com/album/37i9dQZF1DXcBWIGoYBM5M") is None
    assert playlist_id_from("hello") is None


async def test_add_sources_by_link_reports_each(world):
    world.spotify.add(P1, "Downloaded 2025", [])
    result = await world.add_sources(
        [f"https://open.spotify.com/playlist/{P1}?si=x", "not a link", f"spotify:playlist:{P1}"],
        role="reference",
    )
    assert [s["playlist_id"] for s in result["added"]] == [P1, P1]
    assert result["added"][0]["role"] == "reference"
    assert result["rejected"][0]["input"] == "not a link"
    assert len(world.store.sources()) == 1


async def test_reference_sources_are_checked_not_downloaded(world, tmp_path):
    spotify, api = world.spotify, world.engine.api
    library = tmp_path / "library"
    library.mkdir()
    (library / "Artist - Have It.mp3").write_bytes(b"x")
    world.settings.update({"library_dir": str(library)})
    spotify.add(P1, "Downloaded", [sp("h", "Have It", "Artist"), sp("l", "Lost One", "Artist")])
    spotify.add(P2, "To Download", [sp("w", "Want It", "Artist")])
    api.search["Lost One Artist"] = [am("7", "Lost One", "Artist")]
    api.search["Want It Artist"] = [am("8", "Want It", "Artist")]
    await world.add_source(P1, role="reference")
    await world.add_source(P2)
    await run_sync(world)

    assert states(world) == {"Have It": "downloaded", "Lost One": "missing", "Want It": "to_download"}
    # "Download all" takes only download sources; the missing one is separate.
    assert [r["sp_title"] for r in world.download_rows("to_download")] == ["Want It"]
    assert [r["sp_title"] for r in world.download_rows("missing")] == ["Lost One"]
    # Changing Spotify needs the modify scope.
    with pytest.raises(SyncError):
        world.spotify.can_modify = False
        world.update_source(P1, remove_after_download=True)
    world.spotify.can_modify = True


async def test_a_reference_source_can_move_what_is_in_the_library(world, tmp_path):
    spotify = world.spotify
    LOG = "logddddddddddddddddddd"
    library = tmp_path / "library"
    library.mkdir()
    (library / "Artist - Have It.mp3").write_bytes(b"x")
    world.settings.update({"library_dir": str(library)})
    spotify.add(P1, "Old School", [sp("h", "Have It", "Artist"), sp("l", "Lost One", "Artist")])
    spotify.add(LOG, "Downloaded", [])
    await world.add_source(P1, role="reference")
    await run_sync(world)

    world.update_source(P1, file_to=LOG, file_to_name="Downloaded", remove_after_download=True)
    await world._move_downloaded()
    assert spotify.added == [(LOG, ["spotify:track:h"])]
    assert spotify.removed == [(P1, ["spotify:track:h"])]
    # Moved out of the source, still in the library; the missing one stays put.
    assert states(world) == {"Have It": "downloaded", "Lost One": "missing"}


async def test_stopping_a_source_keeps_what_is_not_in_the_library(world):
    spotify, api = world.spotify, world.engine.api
    spotify.add(P1, "To Download", [sp("a", "Song A", "Artist"), sp("b", "Song B", "Artist")])
    spotify.add(P2, "Downloaded", [sp("l", "Lost One", "Artist")])
    api.search["Song A Artist"] = [am("1", "Song A", "Artist")]  # Song B: not on Apple Music
    await world.add_source(P1)
    await world.add_source(P2, role="reference")
    await run_sync(world)
    before = {"Song A": "to_download", "Song B": "not_on_am", "Lost One": "missing"}
    assert states(world) == before

    world.delete_source(P1)
    world.delete_source(P2)
    await run_sync(world)
    assert states(world) == before
    assert [r["sp_title"] for r in world.download_rows("to_download")] == ["Song A"]

    # Back in a synced playlist, then taken out of it on Spotify: no longer wanted.
    spotify.add(P1, "To Download", [sp("b", "Song B", "Artist")])
    await world.add_source(P1)
    await run_sync(world)
    spotify.playlists[P1]["tracks"] = []
    await run_sync(world)
    assert states(world) == {"Song A": "to_download", "Lost One": "missing"}


async def test_reference_sources_are_read_once_until_read_again(world):
    spotify = world.spotify
    spotify.add(P1, "Downloaded", [sp("h", "Have It", "Artist")])
    spotify.add(P2, "To Download", [sp("w", "Want It", "Artist")])
    await world.add_source(P1, role="reference")
    await world.add_source(P2)
    await run_sync(world)
    assert sorted(spotify.reads) == [P1, P2]

    # Changed on Spotify, but a reference source is not asked about again.
    spotify.playlists[P1]["tracks"].append(sp("n", "New One", "Artist"))
    spotify.reads.clear()
    spotify.details.clear()
    await run_sync(world)
    assert spotify.details == [P2] and spotify.reads == []
    assert "New One" not in states(world)

    world.reread_source(P1)
    await world.wait()
    assert spotify.reads == [P1]
    assert states(world)["New One"] == "missing"
    assert world.store.source(P1)["synced_at"] is not None

    # A download source made a reference is kept as last read.
    world.update_source(P2, role="reference")
    spotify.details.clear()
    await run_sync(world)
    assert spotify.details == []
    with pytest.raises(KeyError):
        world.reread_source(P3)


async def test_single_track_download(world):
    world.spotify.add(P1, "To Download", [sp("a", "Song A", "Artist"), sp("c", "Close", "Artist")])
    world.engine.api.search["Song A Artist"] = [am("1", "Song A", "Artist")]
    world.engine.api.search["Close Artist"] = [am("3", "Close (Live)", "Artist")]
    await world.add_source(P1)
    await run_sync(world)
    rows = {r["sp_title"]: r for r in world.tracks()}
    job = world.download_track(rows["Song A"]["id"])
    assert job["input"] == f"{DOWNLOAD_PREFIX}track:{rows['Song A']['id']}"
    yielded = [m.id async for m, _ in world.engine.provider(job, FakeResolver())]
    assert yielded == ["1"]
    with pytest.raises(SyncError):  # uncertain: review it first
        world.download_track(rows["Close"]["id"])


async def test_auto_sync_schedule_and_auto_download(world):
    world.spotify.add(P1, "To Download", [sp("a", "Song A", "Artist")])
    world.engine.api.search["Song A Artist"] = [am("1", "Song A", "Artist")]
    await world.add_source(P1)
    assert world.auto_tick(now=1000.0) is False  # off by default
    world.settings.update({"auto_sync": True, "auto_sync_minutes": 30, "auto_download": True})
    assert world.auto_tick(now=1000.0) is True  # never synced: due now
    await world.wait()
    assert world.engine.enqueued[-1][0] == f"{DOWNLOAD_PREFIX}to_download"
    assert world.auto_tick(now=1000.0 + 60) is False
    assert world.auto_tick(now=1000.0 + 30 * 60) is True
    await world.wait()
    world.settings.update({"auto_sync": False})
    assert world.auto_tick(now=10**10) is False
    assert world.overview()["auto"]["next_at"] is None


def test_old_databases_get_the_role_column(tmp_path):
    import sqlite3

    db = tmp_path / "old.sqlite3"
    con = sqlite3.connect(db)
    con.execute(
        "CREATE TABLE sp_sources (playlist_id TEXT PRIMARY KEY, name TEXT, owner TEXT,"
        " artwork TEXT, url TEXT, snapshot_id TEXT, remove_after_download INTEGER NOT NULL"
        " DEFAULT 0, position INTEGER NOT NULL, synced_at REAL, error TEXT, added_at REAL NOT NULL)"
    )
    con.execute("INSERT INTO sp_sources (playlist_id, position, added_at) VALUES ('x', 1, 0)")
    con.commit()
    con.close()
    store = SyncStore(db)
    assert store.sources()[0]["role"] == "download"
    store.close()


async def test_a_file_linked_by_an_older_rule_is_checked_again(world, tmp_path):
    spotify = world.spotify
    LOG = "logddddddddddddddddddd"
    library = tmp_path / "library"
    library.mkdir()
    (library / "Artist - Have It.mp3").write_bytes(b"x")
    for title in ("Stan", "Moved", "Gone"):
        (library / f"Artist - {title} (DJ X Edit).mp3").write_bytes(b"x")
    world.settings.update({"library_dir": str(library)})
    spotify.add(P1, "Old School", [sp(t[0].lower(), t, "Artist") for t in ("Have It", "Stan", "Moved", "Gone")])
    spotify.add(LOG, "Downloaded", [])
    await world.add_source(P1, role="reference")
    await run_sync(world)
    assert states(world) == {"Have It": "downloaded", "Stan": "missing", "Moved": "missing", "Gone": "missing"}

    # Links the old rule made: Moved was moved out of a download source,
    # Gone's source was stopped before roles were kept.
    ids = {r["sp_title"]: r["id"] for r in world.store.tracks(light=True)}
    for title in ("Stan", "Moved", "Gone"):
        world.store.set_file(ids[title], str(library / f"Artist - {title} (DJ X Edit).mp3"), "scan")
    world.store._exec("DELETE FROM sp_members WHERE track_id IN (?, ?)", (ids["Moved"], ids["Gone"]))
    world.store._exec("UPDATE sp_tracks SET removed_from = 'To Download' WHERE id = ?", (ids["Moved"],))
    assert set(states(world).values()) == {"downloaded"}

    await run_sync(world)
    assert states(world) == {"Have It": "downloaded", "Stan": "missing", "Moved": "not_on_am", "Gone": "missing"}
    world.update_source(P1, file_to=LOG, file_to_name="Downloaded", remove_after_download=True)
    await world._move_downloaded()
    assert spotify.added == [(LOG, ["spotify:track:h"])]  # Stan stays in Old School
