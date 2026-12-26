# tunesync

A local web UI for [gamdl](https://github.com/glomatico/gamdl), the Apple Music downloader: search, a download queue with live progress, a library of downloaded tracks, and Spotify playlist sync. The interface is in Traditional Chinese.

It only runs locally: the server binds to `127.0.0.1`, rejects requests for other host names (DNS rebinding), and requires a custom header on every write request.

## Run

Requires [uv](https://docs.astral.sh/uv/).

```bash
uv sync
uv run tunesync                  # http://127.0.0.1:8765, opens a browser
uv run tunesync --port 9000 --no-browser --debug
```

First run: in Settings → Apple Music account, import a `cookies.txt` (Netscape format) exported while signed in to music.apple.com, then test the connection.

## Features

- Search songs, albums, playlists and music videos. Paste one or more links, or `isrc:…`, to queue them directly.
- Download queue with per-track progress. Retrying skips files already on disk. Unfinished jobs are re-queued when the server restarts.
- Library of downloaded files, which marks files that have been moved away.
- Spotify sync: Spotify playlists act as a wishlist. Tracks are matched to Apple Music (by ISRC, then by search) and downloaded, and can optionally be removed from the Spotify playlist afterwards. A read-only scan of your music folder detects what you already have. Auto-sync on a timer is optional.

### Spotify setup

Create an app in the [Spotify Developer Dashboard](https://developer.spotify.com/dashboard) (the owner needs Premium) with the redirect URI `http://127.0.0.1:8765/api/spotify/callback`. Paste its Client ID on the Spotify sync page and connect. It uses PKCE, so no client secret is needed. The Spotify API can only read playlists you own or collaborate on.

## Data

Everything lives in `~/.tunesync/` (override with `TUNESYNC_HOME`): settings, cookies and Spotify tokens (mode 600), plus SQLite databases. It does not share `~/.gamdl/config.yml`, so the gamdl CLI and tunesync never overwrite each other's settings.

## Development

```bash
uv run pytest
```

Tests never contact Apple. tunesync calls gamdl's Python API directly and relies on a few private parts of it (`PathFormatter._path`, `gamdl._native.read_*_organize_tags`), so run the tests after upgrading gamdl.

## Known limitations

- One job (one link) runs at a time. Tracks within a job download in parallel.
- Artist links require choosing which release types to download (Settings → Advanced).
- Wrapper authentication needs the Wrapper to be signed in to an Apple ID already.
- The native file and folder pickers are macOS only.
