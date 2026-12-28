"""Start the interface and open it in the browser: python -m demandradar"""

from __future__ import annotations

import argparse
import logging
import sys
import urllib.request
import webbrowser
from pathlib import Path

from .server import Server
from .service import Service

PORT = 8420


def find_root() -> Path:
    """The project folder: the current one, or the one this code lives in."""
    here = Path.cwd()
    return here if (here / "lenses").is_dir() else Path(__file__).resolve().parents[2]


def _already_running(port: int) -> bool:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/state", timeout=5) as reply:
            return reply.headers.get("Server", "").startswith("DemandRadar")
    except OSError:
        return False


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="demandradar", description="Open the Demand Radar interface.")
    ap.add_argument("--port", type=int, default=PORT)
    ap.add_argument("--no-browser", action="store_true", help="do not open the browser")
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(message)s")

    service = Service(find_root())
    try:
        server = Server(service, args.port)
    except OSError:
        if not _already_running(args.port):
            print(f"Port {args.port} is used by another program.", file=sys.stderr)
            return 1
        print("Demand Radar is already running; opening it.")
        if not args.no_browser:
            webbrowser.open(f"http://127.0.0.1:{args.port}/")
        return 0
    print(f"Demand Radar is open at {server.url}\nKeep this window open while you use it. Close it to quit.")
    if not args.no_browser:
        webbrowser.open(server.url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nClosing...")
        service.stop()
        if service.job and service.job.thread:
            service.job.thread.join(timeout=10)   # unfinished work can be continued next time
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
