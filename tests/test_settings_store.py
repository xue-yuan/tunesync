import json
import stat

import pytest
from pydantic import ValidationError

from tunesync import store as st
from tunesync.catalog import validate_input
from tunesync.settings import Settings, SettingsStore


def test_defaults_match_gamdl_cli():
    s = Settings()
    assert s.song_codec_priority == ["aac"]
    assert s.single_disc_file_template == "{track:02d} {title}"
    assert s.concurrent_downloads == 2


def test_token_is_never_public_and_survives_partial_update(isolated_home):
    store = SettingsStore()
    store.update({"auth_mode": "media-user-token", "media_user_token": "secret"})
    public = store.get().public()
    assert "media_user_token" not in public
    assert public["has_media_user_token"] is True

    # The form saves other fields without ever holding the token.
    store.update({"language": "zh-TW", "media_user_token": None})
    assert store.get().media_user_token == "secret"

    # An explicit empty string clears it.
    store.update({"media_user_token": ""})
    assert store.get().media_user_token == ""


def test_settings_file_is_owner_only(isolated_home):
    store = SettingsStore()
    store.update({"media_user_token": "secret"})
    mode = stat.S_IMODE(store.path.stat().st_mode)
    assert mode == 0o600
    assert json.loads(store.path.read_text())["media_user_token"] == "secret"
    assert SettingsStore().get().media_user_token == "secret"


def test_update_reports_changed_keys(isolated_home):
    store = SettingsStore()
    _, changed = store.update({"overwrite": True, "language": "en-US"})
    assert changed == {"overwrite"}


@pytest.mark.parametrize(
    "changes",
    [
        {"song_codec_priority": ["mp3"]},
        {"song_codec_priority": []},
        {"exclude_tags": ["nope"]},
        {"storefront": "taiwan"},
        {"concurrent_downloads": 0},
        {"embedded_cover_size": "huge"},
        {"artist_auto_select": ["everything"]},
    ],
)
def test_invalid_settings_rejected_and_not_saved(isolated_home, changes):
    store = SettingsStore()
    with pytest.raises(ValidationError):
        store.update(changes)
    assert not store.path.exists()


def test_validate_input():
    url = "https://music.apple.com/us/album/never-gonna-give-you-up/1624945511?i=1624945512"
    assert validate_input(f"  {url} ") == url
    assert validate_input("isrc:usum71703085") == "isrc:USUM71703085"
    for bad in ["hello", "https://example.com/album/1", "isrc:123"]:
        with pytest.raises(ValueError):
            validate_input(bad)


def test_job_and_item_lifecycle(isolated_home):
    store = st.Store()
    job = store.add_job("https://music.apple.com/x", title="Album")
    assert job["status"] == st.QUEUED and job["total"] == 0

    a = store.upsert_item(job["id"], 0, "111", title="One")
    b = store.upsert_item(job["id"], 1, "222", title="Two")
    store.start_job(job["id"])
    store.set_item(a["id"], st.ITEM_RUNNING)
    store.set_item(a["id"], st.DOWNLOADED, path="/m/one.m4a", codec="aac", bytes=10)
    store.set_item(b["id"], st.ITEM_FAILED, error="boom")

    row = store.job(job["id"])
    assert (row["total"], row["downloaded"], row["failed"], row["remaining"]) == (2, 1, 1, 0)

    # Re-running reuses rows by position, keeping the finished state.
    again = store.upsert_item(job["id"], 0, "111", title="One (new title)")
    assert again["id"] == a["id"] and again["status"] == st.DOWNLOADED
    assert again["title"] == "One (new title)"

    # A different id at the same position replaces the row.
    moved = store.upsert_item(job["id"], 1, "333", title="Three")
    assert moved["id"] != b["id"] and moved["status"] == st.PENDING

    assert [r["media_id"] for r in store.library()] == ["111"]
    assert store.on_disk(["111", "333"]) == {"111": "/m/one.m4a"}


def test_recover_requeues_interrupted_work(isolated_home):
    store = st.Store()
    running = store.add_job("https://music.apple.com/a")
    queued = store.add_job("https://music.apple.com/b")
    done = store.add_job("https://music.apple.com/c")
    store.start_job(running["id"])
    item = store.upsert_item(running["id"], 0, "1")
    store.set_item(item["id"], st.ITEM_RUNNING)
    store.finish_job(done["id"], st.DONE)

    assert store.recover() == [running["id"], queued["id"]]
    assert store.item(item["id"])["status"] == st.PENDING
    assert store.job(done["id"])["status"] == st.DONE


def test_cancel_closes_open_items(isolated_home):
    store = st.Store()
    job = store.add_job("https://music.apple.com/a")
    done = store.upsert_item(job["id"], 0, "1")
    open_ = store.upsert_item(job["id"], 1, "2")
    store.set_item(done["id"], st.DOWNLOADED, path="/x")
    store.finish_job(job["id"], st.CANCELLED)
    assert store.item(done["id"])["status"] == st.DOWNLOADED
    assert store.item(open_["id"])["status"] == st.ITEM_CANCELLED


def test_clearing_the_queue_keeps_the_library(isolated_home):
    store = st.Store()
    job = store.add_job("https://music.apple.com/a")
    kept = store.upsert_item(job["id"], 0, "1", title="One")
    failed = store.upsert_item(job["id"], 1, "2", title="Two")
    store.set_item(kept["id"], st.DOWNLOADED, path="/m/one.m4a")
    store.set_item(failed["id"], st.ITEM_FAILED, error="boom")
    store.finish_job(job["id"], st.DONE)

    assert store.clear_finished() == 1
    assert store.job(job["id"]) is None
    assert store.item(failed["id"]) is None
    assert store.item(kept["id"])["job_id"] is None
    assert [r["title"] for r in store.library()] == ["One"]
    assert store.on_disk(["1"]) == {"1": "/m/one.m4a"}


def test_old_databases_stop_cascading_job_deletes_to_items(isolated_home):
    import sqlite3

    path = isolated_home / ".tunesync" / "manager.sqlite3"
    path.parent.mkdir(parents=True, exist_ok=True)
    old_schema = st.SCHEMA.replace(
        "job_id      INTEGER REFERENCES jobs(id) ON DELETE SET NULL",
        "job_id      INTEGER NOT NULL REFERENCES jobs(id) ON DELETE CASCADE",
    )
    assert old_schema != st.SCHEMA
    db = sqlite3.connect(path)
    db.executescript(old_schema)
    db.execute("INSERT INTO jobs (input, status, created_at) VALUES ('x', 'done', 0)")
    db.execute(
        "INSERT INTO items (job_id, position, media_id, title, status, path, created_at,"
        " finished_at) VALUES (1, 0, '1', 'One', 'downloaded', '/m/one.m4a', 0, 1)"
    )
    db.commit()
    db.close()

    store = st.Store(path)
    assert [r["title"] for r in store.library()] == ["One"]
    store.delete_job(1)
    assert [r["title"] for r in store.library()] == ["One"]
    indexes = {r["name"] for r in store._all("PRAGMA index_list(items)")}
    assert {"items_media", "items_status"} <= indexes
    store.close()
    st.Store(path).close()  # already migrated: a no-op
