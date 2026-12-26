"""Spotify login, token refresh and playlist reading, against a fake HTTP server."""

import json
import time
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from tunesync.spotify import (
    SpotifyAccount,
    SpotifyAuthRequired,
    SpotifyError,
    playlist_summary,
    redirect_uri,
    source_track,
)

pytestmark = pytest.mark.anyio

CLIENT_ID = "0123456789abcdef0123456789abcdef"


class FakeSpotify:
    def __init__(self):
        self.requests: list[httpx.Request] = []
        self.token_forms: list[dict] = []
        self.access = "access-1"
        self.reject_next = 0
        self.pages: dict[str, dict] = {}

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if request.url.host == "accounts.spotify.com":
            form = {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
            self.token_forms.append(form)
            if form.get("code") == "bad":
                return httpx.Response(400, json={"error": "invalid_grant", "error_description": "Invalid authorization code"})
            self.access = f"access-{len(self.token_forms)}"
            return httpx.Response(
                200,
                json={
                    "access_token": self.access,
                    "expires_in": 3600,
                    "refresh_token": "refresh-1",
                    "scope": "playlist-read-private playlist-modify-private",
                },
            )
        if request.headers.get("authorization") != f"Bearer {self.access}" or self.reject_next:
            self.reject_next = max(0, self.reject_next - 1)
            return httpx.Response(401, json={"error": {"status": 401}})
        path = request.url.path
        if path == "/v1/me":
            return httpx.Response(200, json={"id": "me", "display_name": "Me", "product": "premium"})
        if request.method in ("DELETE", "POST"):
            return httpx.Response(200, json={"snapshot_id": "s2"})
        key = f"{path}?{request.url.query.decode()}" if request.url.query else path
        if key in self.pages:
            return httpx.Response(200, json=self.pages[key])
        return httpx.Response(404, json={"error": {"status": 404}})


@pytest.fixture
def fake():
    return FakeSpotify()


@pytest.fixture
def account(tmp_path, fake):
    client = httpx.AsyncClient(transport=httpx.MockTransport(fake.handler))
    acc = SpotifyAccount(tmp_path / "spotify.json", client=client)
    acc.set_client_id(CLIENT_ID.upper())
    return acc


async def login(account):
    url = account.login_url(redirect_uri(8765))
    query = parse_qs(urlsplit(url).query)
    await account.finish_login("good", query["state"][0])
    return query


async def test_client_id_is_validated(account):
    with pytest.raises(SpotifyError):
        account.set_client_id("not-an-id")
    assert account.client_id == CLIENT_ID


async def test_pkce_login_stores_tokens_owner_only(account, fake, tmp_path):
    query = await login(account)
    assert query["code_challenge_method"] == ["S256"]
    assert query["redirect_uri"] == ["http://127.0.0.1:8765/api/spotify/callback"]
    assert "playlist-modify-private" in query["scope"][0]
    form = fake.token_forms[0]
    assert form["grant_type"] == "authorization_code" and form["code_verifier"]
    assert "client_secret" not in form
    status = account.status(8765)
    assert status["connected"] and status["can_modify"]
    assert status["user"] == {"id": "me", "name": "Me", "product": "premium"}
    path = tmp_path / "spotify.json"
    assert oct(path.stat().st_mode & 0o777) == "0o600"
    assert "access_token" not in json.dumps(status)


async def test_unknown_state_and_bad_code_are_refused(account):
    with pytest.raises(SpotifyError):
        await account.finish_login("good", "forged-state")
    url = account.login_url(redirect_uri(8765))
    state = parse_qs(urlsplit(url).query)["state"][0]
    with pytest.raises(SpotifyError, match="Invalid authorization code"):
        await account.finish_login("bad", state)
    # A state works once.
    with pytest.raises(SpotifyError):
        await account.finish_login("good", state)


async def test_expired_token_is_refreshed(account, fake):
    await login(account)
    account._data["expires_at"] = time.time() - 1
    await account.get("/me")
    assert fake.token_forms[-1]["grant_type"] == "refresh_token"


async def test_401_triggers_one_refresh_then_gives_up(account, fake):
    await login(account)
    fake.reject_next = 1
    assert (await account.get("/me"))["id"] == "me"
    fake.reject_next = 5
    with pytest.raises(SpotifyAuthRequired):
        await account.get("/me")


async def test_pages_are_followed_but_only_on_the_api_host(account, fake):
    await login(account)
    fake.pages["/v1/playlists/p1/items?limit=50&additional_types=track"] = {
        "items": [{"item": {"type": "track", "id": "t1", "name": "One", "artists": [{"name": "A"}]}}],
        "next": "https://api.spotify.com/v1/playlists/p1/items?offset=50",
    }
    fake.pages["/v1/playlists/p1/items?offset=50"] = {
        "items": [
            {"track": {"type": "track", "id": "t2", "name": "Two", "artists": [{"name": "B"}], "external_ids": {"isrc": "usabc1234567"}}},
            {"item": {"type": "episode", "id": "e1", "name": "Podcast"}},
        ],
        "next": None,
    }
    tracks = await account.playlist_tracks("p1")
    assert [t["sp_id"] for t in tracks] == ["t1", "t2"]
    assert tracks[1]["sp_isrc"] == "USABC1234567"
    with pytest.raises(SpotifyError):
        await account.get("https://evil.example/v1/me")


async def test_pages_after_the_first_are_fetched_by_offset(account, fake):
    await login(account)
    base = "/v1/playlists/p1/items?limit=50&additional_types=track"

    def page(start, count):
        items = [
            {"item": {"type": "track", "id": f"t{n}", "name": f"Song {n}", "artists": [{"name": "A"}]}}
            for n in range(start, start + count)
        ]
        return {"items": items, "total": 120, "limit": 50, "next": "https://api.spotify.com/v1/unused"}

    fake.pages[base] = page(0, 50)
    fake.pages[f"{base}&offset=50"] = page(50, 50)
    fake.pages[f"{base}&offset=100"] = page(100, 20)
    tracks = await account.playlist_tracks("p1")
    assert [t["sp_id"] for t in tracks] == [f"t{n}" for n in range(120)]
    assert not any(r.url.path.endswith("/unused") for r in fake.requests)


async def test_playlist_details_leave_out_the_tracks(account, fake):
    await login(account)
    fake.pages["/v1/playlists/p1"] = {"id": "p1"}  # unfiltered: must not be asked for
    with pytest.raises(SpotifyError):
        await account.playlist("p1")
    query = dict(parse_qs(fake.requests[-1].url.query.decode()))
    assert "snapshot_id" in query["fields"][0] and "items(total)" in query["fields"][0]


async def test_remove_items_needs_modify_scope_and_chunks(account, fake):
    await login(account)
    uris = [f"spotify:track:{i}" for i in range(150)]
    await account.remove_items("p1", uris + uris[:3])
    deletes = [r for r in fake.requests if r.method == "DELETE"]
    assert [len(json.loads(r.content)["items"]) for r in deletes] == [100, 50]
    account._data["scope"] = "playlist-read-private"
    with pytest.raises(SpotifyAuthRequired):
        await account.remove_items("p1", uris[:1])


async def test_add_items_appends_once_each_in_chunks(account, fake):
    await login(account)
    uris = [f"spotify:track:{i}" for i in range(150)]
    await account.add_items("p2", uris + uris[:3])
    posts = [r for r in fake.requests if r.method == "POST" and r.url.host == "api.spotify.com"]
    assert {r.url.path for r in posts} == {"/v1/playlists/p2/items"}
    assert [json.loads(r.content)["uris"] for r in posts] == [uris[:100], uris[100:]]
    account._data["scope"] = "playlist-read-private"
    with pytest.raises(SpotifyAuthRequired):
        await account.add_items("p2", uris[:1])


def test_logout_keeps_client_id(account):
    account._data.update(refresh_token="r", access_token="a")
    account.logout()
    assert account.client_id == CLIENT_ID and not account.connected


def test_playlist_summary_readability_and_renamed_items():
    mine = {"id": "p", "name": "To Download", "owner": {"id": "me"}, "items": {"total": 12}}
    theirs = {"id": "q", "name": "Hits", "owner": {"id": "spotify"}, "tracks": {"total": 50}}
    shared = {"id": "r", "name": "Shared", "owner": {"id": "friend"}, "collaborative": True}
    assert playlist_summary(mine, "me")["readable"] and playlist_summary(mine, "me")["total"] == 12
    assert not playlist_summary(theirs, "me")["readable"]
    assert playlist_summary(theirs, "me")["total"] == 50
    assert playlist_summary(shared, "me")["readable"]
    assert playlist_summary({"description": "Rock &amp; Roll"}, "me")["description"] == "Rock & Roll"


def test_source_track_keeps_local_files_and_skips_episodes():
    local = {"is_local": True, "item": {"type": "track", "id": None, "uri": "spotify:local:A:B:C:180", "name": "Local Song", "artists": [{"name": "Someone"}]}}
    assert source_track(local)["sp_title"] == "Local Song"
    assert source_track({"item": {"type": "episode", "name": "Ep"}}) is None
    assert source_track({"item": None}) is None
