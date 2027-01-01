"""A small web server for the interface, reachable only from this computer.

Other websites open in the same browser must not be able to use it: requests must name this
address in Host (which defeats DNS rebinding), and changes need a custom header, which a browser
does not let another site send. Pages may load nothing from elsewhere.
"""

from __future__ import annotations

import json
import logging
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib.resources import files
from typing import Any
from urllib.parse import parse_qs, urlsplit

from .core.config import ConfigError
from .service import Service, UserError

log = logging.getLogger(__name__)

HEADER = "X-Demand-Radar"
MAX_BODY = 64 * 1024
STATIC = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/app.js": ("app.js", "text/javascript; charset=utf-8"),
    "/style.css": ("style.css", "text/css; charset=utf-8"),
}
CSP = ("default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; img-src 'self' data:;"
       " base-uri 'none'; form-action 'none'; frame-ancestors 'none'")


class Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = False      # on Windows, reuse would let two copies share one port

    def __init__(self, service: Service, port: int):
        super().__init__(("127.0.0.1", port), Handler)
        self.service = service

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.server_address[1]}/"


class Handler(BaseHTTPRequestHandler):
    server: Server
    server_version = "DemandRadar"
    sys_version = ""

    def log_message(self, format: str, *args: Any) -> None:
        log.debug(format, *args)

    def _send(self, status: int, body: bytes, kind: str, extra: dict[str, str] | None = None) -> None:
        self.send_response(status)
        for name, value in {"Content-Type": kind, "Content-Length": str(len(body)), "Cache-Control": "no-store",
                            "X-Content-Type-Options": "nosniff", "Referrer-Policy": "no-referrer",
                            "Content-Security-Policy": CSP, **(extra or {})}.items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(body)

    def _json(self, data: Any, status: int = 200) -> None:
        self._send(status, json.dumps(data).encode("utf-8"), "application/json")

    def _allowed(self) -> bool:
        port = self.server.server_address[1]
        hosts = {f"127.0.0.1:{port}", f"localhost:{port}"}
        origin = self.headers.get("Origin")
        return self.headers.get("Host") in hosts and (origin is None or origin in {f"http://{h}" for h in hosts})

    def _handle(self, action: Any) -> None:
        if not self._allowed():
            self._json({"error": "Not allowed."}, 403)
            return
        try:
            action()
        except (UserError, ConfigError, FileNotFoundError) as exc:
            self._json({"error": str(exc)}, 400)
        except (ConnectionError, TimeoutError):
            pass                     # the browser went away
        except Exception:
            log.exception("request failed: %s", self.path)
            self._json({"error": "Unexpected problem. Details are in the Demand Radar window."}, 500)

    def do_GET(self) -> None:
        self._handle(self._get)

    def do_POST(self) -> None:
        self._handle(self._post)

    def _get(self) -> None:
        url, service = urlsplit(self.path), self.server.service
        if url.path in STATIC:
            name, kind = STATIC[url.path]
            self._send(200, (files("demandradar") / "web" / name).read_bytes(), kind)
        elif url.path == "/api/state":
            self._json(service.state())
        elif url.path == "/api/results":
            self._json(service.results())
        elif url.path == "/api/idea":
            value = parse_qs(url.query).get("id", [""])[0]
            if not value.isascii() or not value.isdigit() or len(value) > 15:
                raise UserError("That idea does not exist.")
            self._json(service.idea(int(value)))
        elif url.path == "/api/report":
            self._send(200, service.report().encode("utf-8"), "text/markdown; charset=utf-8",
                       {"Content-Disposition": 'attachment; filename="demand-radar-report.md"'})
        else:
            self._json({"error": "Not found."}, 404)

    def _body(self) -> dict[str, Any]:
        length = self.headers.get("Content-Length", "")
        if not length.isdigit():
            raise UserError("Bad request.")
        # Read a little past the limit, so that the browser gets the answer and not a reset.
        body = self.rfile.read(min(int(length), 4 * MAX_BODY))
        if int(length) > MAX_BODY:
            raise UserError("Bad request.")
        try:
            data = json.loads(body)
        except ValueError as exc:
            raise UserError("Bad request.") from exc
        if not isinstance(data, dict):
            raise UserError("Bad request.")
        return data

    def _post(self) -> None:
        data = self._body()
        if self.headers.get(HEADER) != "1":
            self._json({"error": "Not allowed."}, 403)
            return
        service = self.server.service
        if self.path == "/api/start":
            if data.get("limits"):
                if not isinstance(data["limits"], dict):
                    raise UserError("Bad request.")
                service.save_limits(data["limits"])
            service.start(str(data.get("mode")), collect=data.get("collect") is not False,
                          refresh=data.get("refresh") is True, idea_id=data.get("idea"))
            self._json(service.state())
        elif self.path == "/api/stop":
            service.stop()
            self._json(service.state())
        elif self.path == "/api/report.pdf":     # starts a program, so other sites must not reach it
            self._send(200, service.report_pdf(), "application/pdf",
                       {"Content-Disposition": 'attachment; filename="demand-radar-report.pdf"'})
        elif self.path == "/api/brief.pdf":
            self._send(200, service.brief_pdf(data.get("idea")), "application/pdf",
                       {"Content-Disposition": 'attachment; filename="demand-radar-brief.pdf"'})
        elif self.path == "/api/merge":
            self._json(service.merge(data.get("keep"), data.get("drop")))
        elif self.path == "/api/unmerge":
            self._json(service.unmerge(data.get("keep")))
        elif self.path == "/api/key":
            service.set_key(str(data.get("key") or ""))
            self._json(service.state())
        elif self.path == "/api/weights":
            weights = data.get("weights")
            if weights is not None and not isinstance(weights, dict):
                raise UserError("Bad request.")
            service.save_weights(weights)
            self._json(service.results())
        else:
            self._json({"error": "Not found."}, 404)
