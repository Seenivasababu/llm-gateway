"""HTTP layer: stdlib ThreadingHTTPServer (one thread per connection, so a long upstream
call never blocks unrelated requests)."""
from __future__ import annotations

import hmac
import json
import socket
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Dict, Optional, Tuple
from urllib.parse import parse_qs, urlsplit

from .config import GatewayConfig, Settings, load_tenants
from .service import ClientDisconnected, Gateway, GatewayError
from .store import Store

STATIC_DIR = Path(__file__).resolve().parent / "static"
_CLIENT_GONE = (BrokenPipeError, ConnectionResetError, ConnectionAbortedError)


class _HandlerWriter:
    def __init__(self, handler: "PrismHandler"):
        self.h = handler

    def send_json(self, status: int, body: dict, headers: Dict[str, str]) -> None:
        self.h.send_json(status, body, headers)

    def start_stream(self, headers: Dict[str, str]) -> None:
        h = self.h
        try:
            h.send_response(200)
            h.send_header("Content-Type", "text/event-stream")
            h.send_header("Cache-Control", "no-cache")
            h.send_header("Connection", "close")
            h.send_header("X-Accel-Buffering", "no")
            for k, v in headers.items():
                h.send_header(k, v)
            h.end_headers()
            h.wfile.flush()
        except _CLIENT_GONE as e:
            raise ClientDisconnected() from e
        h.close_connection = True

    def write(self, data: bytes) -> None:
        try:
            self.h.wfile.write(data)
            self.h.wfile.flush()
        except (*_CLIENT_GONE, OSError) as e:
            raise ClientDisconnected() from e


class PrismHandler(BaseHTTPRequestHandler):
    server_version = "Prism/1.0"
    gateway: Gateway  # injected by make_server

    def log_message(self, fmt, *args):
        if not getattr(self.server, "quiet", False):
            sys.stderr.write(f"[prism] {self.address_string()} {fmt % args}\n")

    # ---- helpers ---------------------------------------------------------------
    def send_json(self, status: int, body, headers: Optional[Dict[str, str]] = None) -> None:
        payload = json.dumps(body, default=str).encode()
        try:
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            for k, v in (headers or {}).items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(payload)
        except _CLIENT_GONE:
            pass

    def _error(self, status: int, err_type: str, message: str) -> None:
        self.send_json(status, {"error": {"message": message, "type": err_type, "code": err_type}})

    def _read_body(self) -> Optional[bytes]:
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = -1
        if length < 0 or length > self.gateway.settings.max_body_bytes:
            self._error(413 if length > 0 else 400, "invalid_request_error", "Missing or oversized request body")
            return None
        return self.rfile.read(length) if length else b""

    def _route(self) -> Tuple[str, Dict[str, str]]:
        parts = urlsplit(self.path)
        return parts.path.rstrip("/") or "/", {k: v[-1] for k, v in parse_qs(parts.query).items()}

    def _admin_ok(self, query: Dict[str, str]) -> bool:
        token = self.headers.get("X-Admin-Token") or query.get("token") or ""
        auth = self.headers.get("Authorization", "")
        if auth.startswith("Bearer ") and not token:
            token = auth[len("Bearer "):].strip()
        if hmac.compare_digest(token.encode(), self.gateway.settings.admin_token.encode()):
            return True
        self._error(401, "authentication_error", "Admin token required (X-Admin-Token header or ?token=)")
        return False

    # ---- routes --------------------------------------------------------------------
    def do_GET(self):
        path, query = self._route()
        gw = self.gateway
        if path == "/health":
            return self.send_json(200, {"status": "ok", "providers": gw.health.snapshot()})
        if path in ("/", "/console"):
            html = (STATIC_DIR / "console.html").read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(html)))
            self.end_headers()
            self.wfile.write(html)
            return
        if not path.startswith("/admin/"):
            return self._error(404, "not_found_error", f"Unknown path {path}")
        if not self._admin_ok(query):
            return
        try:
            if path == "/admin/usage":
                return self.send_json(200, gw.usage(query.get("key"), query.get("from"), query.get("to")))
            if path == "/admin/logs":
                try:
                    limit = int(query.get("limit", "50"))
                except ValueError:
                    limit = 50
                return self.send_json(200, gw.logs(query.get("key"), limit))
            if path == "/admin/cache/stats":
                return self.send_json(200, gw.cache_stats())
            if path == "/admin/providers/health":
                return self.send_json(200, {"providers": gw.health.snapshot()})
            if path == "/admin/keys":
                return self.send_json(200, gw.keys_overview())
        except GatewayError as e:
            return self.send_json(e.status, e.body("admin"))
        self._error(404, "not_found_error", f"Unknown admin path {path}")

    def do_POST(self):
        path, query = self._route()
        if path == "/v1/chat/completions":
            raw = self._read_body()
            if raw is None:
                return
            return self.gateway.handle_chat(self.headers.get("Authorization"), raw, _HandlerWriter(self))
        if path == "/admin/routing/classify":
            if not self._admin_ok(query):
                return
            raw = self._read_body()
            if raw is None:
                return
            try:
                prompt = json.loads(raw).get("prompt", "")
            except (ValueError, AttributeError):
                return self._error(400, "invalid_request_error", "Body must be {\"prompt\": \"...\"}")
            return self.send_json(200, self.gateway.classify(str(prompt)))
        self._error(404, "not_found_error", f"Unknown path {path}")


class PrismServer(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 256
    # On Windows SO_REUSEADDR lets a second process silently bind the same port; fail loudly instead.
    allow_reuse_address = sys.platform != "win32"


class PrismServerV6(PrismServer):
    address_family = socket.AF_INET6


def build_gateway(settings: Settings, adapter=None) -> Gateway:
    config = GatewayConfig.load(settings)
    store = Store(settings.db_path)
    store.seed_tenants(load_tenants(settings.seed_path))
    return Gateway(settings, config, store, adapter)


def make_server(settings: Settings, gateway: Optional[Gateway] = None, quiet: bool = False) -> PrismServer:
    gateway = gateway or build_gateway(settings)
    handler = type("BoundPrismHandler", (PrismHandler,), {"gateway": gateway})
    server = PrismServer((settings.host, settings.port), handler)
    server.quiet = quiet
    server.gateway = gateway
    return server


def make_ipv6_loopback_twin(server: PrismServer) -> Optional[PrismServer]:
    """When bound to 127.0.0.1, also listen on [::1] so clients calling http://localhost
    (which resolves to ::1 first on Windows) do not pay a refused-connect delay."""
    if server.server_address[0] != "127.0.0.1" or not socket.has_ipv6:
        return None
    try:
        twin = PrismServerV6(("::1", server.server_address[1]), server.RequestHandlerClass)
    except OSError:
        return None
    twin.quiet = server.quiet
    twin.gateway = server.gateway
    return twin
