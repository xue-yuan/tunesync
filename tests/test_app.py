import pytest
from fastapi.testclient import TestClient

from tunesync.app import create_app

WRITE = {"X-Tunesync": "1"}


@pytest.fixture
def client():
    app = create_app(allowed_hosts={"127.0.0.1", "localhost", "testserver"})
    with TestClient(app) as c:
        yield c


def test_index_and_static(client):
    assert "tunesync" in client.get("/").text
    assert client.get("/static/js/main.js").status_code == 200


def test_writes_need_the_custom_header(client):
    r = client.post("/api/jobs", json={"inputs": ["isrc:USUM71703085"]})
    assert r.status_code == 403


def test_foreign_host_is_refused():
    app = create_app(allowed_hosts={"127.0.0.1"})
    with TestClient(app) as c:
        assert c.get("/api/settings", headers={"Host": "evil.example"}).status_code == 403
        assert c.get("/api/settings", headers={"Host": "127.0.0.1:8765"}).status_code == 200


def test_enqueue_validates_each_line(client):
    r = client.post(
        "/api/jobs",
        headers=WRITE,
        json={"inputs": ["isrc:USUM71703085\nnot a link\n# comment\n"]},
    )
    assert r.status_code == 200
    body = r.json()
    assert [j["input"] for j in body["jobs"]] == ["isrc:USUM71703085"]
    assert body["rejected"][0]["input"] == "not a link"

    assert client.post("/api/jobs", headers=WRITE, json={"inputs": ["  "]}).status_code == 400


def test_settings_round_trip_hides_token(client):
    r = client.put(
        "/api/settings",
        headers=WRITE,
        json={"auth_mode": "media-user-token", "media_user_token": "tok", "storefront": "TW"},
    )
    assert r.status_code == 200
    settings = r.json()["settings"]
    assert settings["storefront"] == "tw"
    assert settings["has_media_user_token"] is True
    assert "media_user_token" not in client.get("/api/settings").json()["settings"]

    bad = client.put("/api/settings", headers=WRITE, json={"song_codec_priority": ["mp3"]})
    assert bad.status_code == 422


def test_cookie_upload_requires_token_cookie(client, isolated_home):
    r = client.post("/api/settings/cookies", headers=WRITE, json={"content": "# Netscape\n"})
    assert r.status_code == 400
    content = "# Netscape HTTP Cookie File\n.music.apple.com\tTRUE\t/\tTRUE\t0\tmedia-user-token\tabc\n"
    r = client.post("/api/settings/cookies", headers=WRITE, json={"content": content})
    assert r.status_code == 200
    path = isolated_home / "cookies.txt"
    assert r.json()["settings"]["cookies_path"] == str(path)
    assert path.read_text() == content
    assert oct(path.stat().st_mode & 0o777) == "0o600"


def test_connect_without_credentials_reports_error(client):
    r = client.post("/api/session/connect", headers=WRITE)
    assert r.json() == {"connected": False, "error": "尚未設定 cookies.txt"}


def test_delete_active_job_is_refused(client):
    job = client.post("/api/jobs", headers=WRITE, json={"inputs": ["isrc:USUM71703085"]}).json()["jobs"][0]
    # Still queued or already running/failed (no credentials): only active is refused.
    status = client.get(f"/api/jobs/{job['id']}").json()["status"]
    r = client.delete(f"/api/jobs/{job['id']}", headers=WRITE)
    assert r.status_code == (409 if status in ("queued", "running") else 200)


def test_spotify_setup_and_forged_callback(client):
    status = client.get("/api/spotify").json()
    assert status["connected"] is False
    assert status["redirect_uri"].endswith("/api/spotify/callback")
    assert client.put("/api/spotify", headers=WRITE, json={"client_id": "nope"}).status_code == 400
    ok = client.put("/api/spotify", headers=WRITE, json={"client_id": "0123456789abcdef0123456789abcdef"})
    assert ok.json()["client_id"] == "0123456789abcdef0123456789abcdef"
    url = client.post("/api/spotify/login", headers=WRITE).json()["url"]
    assert url.startswith("https://accounts.spotify.com/authorize?")
    # A callback with a state this server never issued is refused.
    r = client.get("/api/spotify/callback?code=x&state=forged", follow_redirects=False)
    assert r.status_code == 303 and "spotify_error" in r.headers["location"]
    r = client.get("/api/spotify/callback?error=access_denied", follow_redirects=False)
    assert "spotify_error" in r.headers["location"]


def test_sync_endpoints_without_spotify(client):
    overview = client.get("/api/sync").json()
    assert overview["sources"] == [] and overview["running"] is False
    assert client.get("/api/sync/tracks?state=to_download").json() == []
    assert client.get("/api/spotify/playlists").status_code == 401
    r = client.post("/api/sync/download", headers=WRITE, json={"kind": "to_download"})
    assert r.status_code == 409
    assert client.post("/api/sync/tracks/999", headers=WRITE, json={"action": "accept"}).status_code == 404
    assert client.post("/api/sync/tracks/999/download", headers=WRITE).status_code == 404
    assert client.post("/api/sync/sources/nope/reread", headers=WRITE).status_code == 404
    assert overview["auto"] == {"enabled": False, "minutes": 60, "download": False, "next_at": None}
    # Links that are not playlists are reported per line; needs Spotify only for real IDs.
    r = client.post("/api/sync/sources", headers=WRITE, json={"links": ["hello https://open.spotify.com/album/x"]})
    assert r.status_code == 200
    assert [x["input"] for x in r.json()["rejected"]] == ["hello", "https://open.spotify.com/album/x"]
    assert client.post("/api/sync/sources", headers=WRITE, json={"links": [" "]}).status_code == 400
    # Scanning needs a library folder.
    assert client.post("/api/sync/scan", headers=WRITE).status_code == 400


def test_library_follows_a_file_moved_into_the_library_folder(client, isolated_home, tmp_path):
    from tunesync import store as st
    from tunesync.sync import SyncStore

    db = isolated_home / "manager.sqlite3"
    store, sync_store = st.Store(db), SyncStore(db)
    job = store.add_job("isrc:USUM71703085")
    item = store.upsert_item(job["id"], 0, "111", title="One")
    store.set_item(item["id"], st.DOWNLOADED, path=str(tmp_path / "gone.m4a"))
    moved = tmp_path / "DJ" / "One.m4a"
    moved.parent.mkdir()
    moved.write_bytes(b"x")
    sync_store._exec(
        "INSERT INTO sp_tracks (key, sp_title, status, am_id, path, first_seen, updated_at)"
        " VALUES ('id:a', 'One', 'matched', '111', ?, 0, 0)",
        (str(moved),),
    )
    rows = client.get("/api/library").json()
    assert [(r["exists"], r["moved"], r["path"]) for r in rows] == [(True, True, str(moved))]
    store.close()
    sync_store.close()
