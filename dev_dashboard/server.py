"""ダッシュボードをループバックで提供する。"""

import json
import re
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs

from .issues import build_map
from .rules import MODES, build_status, omit_response_urls, redact, status_valid_until

STATIC = Path(__file__).resolve().parent.parent / "static"
FILES = {
    "/": ("map.html", "text/html; charset=utf-8"),
    "/static/map.js": ("map.js", "text/javascript; charset=utf-8"),
    "/static/map.css": ("map.css", "text/css; charset=utf-8"),
    "/detail": ("index.html", "text/html; charset=utf-8"),
    "/static/index.html": ("index.html", "text/html; charset=utf-8"),
    "/static/app.css": ("app.css", "text/css; charset=utf-8"),
    "/static/app.js": ("app.js", "text/javascript; charset=utf-8"),
}
TABS = ("next", "today", "projects", "stalls", "safety", "deps", "freshness", "bots")
HEADERS = {
    "Content-Security-Policy": "default-src 'self'; frame-ancestors 'none'",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "no-store",
}


def encode_status(status):
    return json.dumps(omit_response_urls(status), ensure_ascii=False,
                      allow_nan=False).encode("utf-8") + b"\n"


def request_mode(params):
    modes = params.get("mode", ["summary"])
    if len(modes) != 1 or modes[0] not in MODES:
        raise ValueError
    return modes[0]


class StatusResponse:
    def __init__(self, collector):
        self.collector = collector
        self.lock = threading.Lock()
        self.generation = None
        self.built_at = self.valid_until = 0
        self.responses = {}

    def encode(self, mode, refreshed):
        with self.lock:
            generation, now, snapshot = self.collector.versioned_snapshot()
            if generation != self.generation or not self.built_at <= now < self.valid_until:
                self.generation = generation
                self.built_at = now
                self.valid_until = status_valid_until(now, snapshot)
                self.responses.clear()
            if mode not in self.responses:
                status = build_status(self.collector, mode, captured=(now, snapshot))
                self.responses[mode] = (status, encode_status(status))
            status, encoded = self.responses[mode]
        return encoded if refreshed is None else encode_status(dict(status, refresh_result=refreshed))


class Handler(BaseHTTPRequestHandler):
    timeout = 10

    def parse_request(self):
        if not super().parse_request():
            return False
        if self.request_version == "HTTP/0.9":
            self.request_version = "HTTP/1.0"
            self.send_error(400)
            return False
        port = self.server.server_port
        if self.headers.get_all("Host") not in ([f"localhost:{port}"], [f"127.0.0.1:{port}"]):
            self.send_error(403)
            return False
        if self.command != "GET":
            self.send_error(405)
            return False
        return True

    def log_request(self, code="-", size="-"):
        method = self.command or "-"
        path = self.request_target().partition("?")[0]
        if not re.fullmatch(r"[A-Z]{1,16}", method):
            method = "-"
        if path not in FILES and path not in ("/api/status", "/api/map"):
            # 未知の要求パスにも認証情報や制御文字が入る可能性がある。
            if re.fullmatch(r"/[A-Za-z0-9._-]+", path):
                path = "/" + redact(path[1:])
            else:
                path = "/[伏せ字]" if path.startswith("/") else "-"
        print(f"{method} {path} {code}", file=sys.stderr)

    def request_target(self):
        parts = self.requestline.split()
        return parts[1] if len(parts) >= 2 else ""

    def send_payload(self, status, body, content_type):
        self.send_response(status)
        for key, value in HEADERS.items():
            self.send_header(key, value)
        if status == 405:
            self.send_header("Allow", "GET")
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def send_error(self, code, message=None, explain=None):
        self.send_payload(code, b"", "text/plain; charset=utf-8")

    def do_GET(self):
        path, _, query = self.request_target().partition("?")
        if path not in FILES and path not in ("/api/status", "/api/map"):
            self.send_error(404)
            return
        try:
            params = parse_qs(query, keep_blank_values=True, strict_parsing=True, max_num_fields=2)
            mode = request_mode(params)
        except ValueError:
            self.send_error(400)
            return
        if path in FILES:
            filename, content_type = FILES["/detail" if path == "/" and query else path]
            tabs = params.get("tab", ["next"])
            if ((params and filename != "index.html") or params.keys() - {"mode", "tab"}
                    or len(tabs) != 1 or tabs[0] not in TABS):
                self.send_error(400)
                return
            try:
                body = (STATIC / filename).read_bytes()
            except OSError:
                self.send_error(404)
                return
            self.send_payload(200, body, content_type)
            return
        if path == "/api/map":
            if query not in ("", "refresh=1"):
                self.send_error(400)
                return
            collector = self.server.collector
            refreshed = collector.collect(manual=True, only="G") if query else None
            data = build_map(collector)
            if query:
                data["refresh_result"] = refreshed
            self.send_payload(200, encode_status(data), "application/json; charset=utf-8")
            return
        refresh = params.get("refresh", [])
        if (params.keys() - {"mode", "refresh"}
                or refresh not in ([], ["1"])):
            self.send_error(400)
            return
        collector = self.server.collector
        refreshed = collector.collect(manual=True) if refresh else None
        self.send_payload(200, self.server.status_response.encode(mode, refreshed),
                          "application/json; charset=utf-8")


class Server(ThreadingHTTPServer):
    def __init__(self, port, collector):
        self.collector = collector
        self.status_response = StatusResponse(collector)
        super().__init__(("127.0.0.1", port), Handler)

    def handle_error(self, request, client_address):
        # 入力を含み得る traceback を標準エラーに出さない。
        pass
