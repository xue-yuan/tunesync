"""``tunesync``: start the local server and open the UI."""

from __future__ import annotations

import argparse
import asyncio
import logging
import socket
import webbrowser

import uvicorn

from .app import create_app
from .paths import data_dir

HOST = "127.0.0.1"
LOOPBACK_NAMES = {"127.0.0.1", "localhost", "::1"}


def _in_use(port: int) -> bool:
    with socket.socket() as sock:
        return sock.connect_ex((HOST, port)) == 0


class _Server(uvicorn.Server):
    """Ends the browsers' event streams as soon as shutdown is requested, so
    uvicorn has no open connection to wait for."""

    def __init__(self, config: uvicorn.Config, on_exit) -> None:
        super().__init__(config)
        self._on_exit = on_exit

    def handle_exit(self, sig, frame) -> None:
        asyncio.get_running_loop().call_soon_threadsafe(self._on_exit)
        super().handle_exit(sig, frame)


async def _serve(port: int, open_browser: bool) -> None:
    app = create_app(allowed_hosts=LOOPBACK_NAMES)
    server = _Server(
        uvicorn.Config(
            app,
            host=HOST,
            port=port,
            log_level="warning",
            access_log=False,
            # Open browser tabs hold an event stream that never ends by
            # itself; without a limit, Ctrl+C would wait for them forever.
            timeout_graceful_shutdown=2,
        ),
        app.state.hub.close,
    )
    task = asyncio.create_task(server.serve())
    while not server.started and not task.done():
        await asyncio.sleep(0.05)
    if server.started:
        url = f"http://{HOST}:{port}/"
        print(f"tunesync: {url}  (data: {data_dir()})  Ctrl+C to stop")
        if open_browser:
            webbrowser.open(url)
    await task


def main() -> None:
    parser = argparse.ArgumentParser(description="Local web UI for gamdl")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--no-browser", action="store_true", help="do not open a browser")
    parser.add_argument("--debug", action="store_true", help="verbose logging")
    args = parser.parse_args()

    logging.basicConfig(
        level=logging.DEBUG if args.debug else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    if not args.debug:
        # gamdl logs every request at INFO through its own handlers.
        logging.getLogger("gamdl").setLevel(logging.WARNING)
        logging.getLogger("httpx").setLevel(logging.WARNING)

    if _in_use(args.port):
        url = f"http://{HOST}:{args.port}/"
        print(f"Port {args.port} is already in use; opening {url}")
        if not args.no_browser:
            webbrowser.open(url)
        return
    try:
        asyncio.run(_serve(args.port, not args.no_browser))
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
