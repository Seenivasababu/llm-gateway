"""Provider adapter: the only code that talks to upstream LLM APIs.

`ProviderAdapter` is the seam used by the gateway core; `OpenAICompatibleAdapter`
speaks the OpenAI wire format (the mock providers, OpenAI, Groq, Ollama's /v1 ...).
Tests can inject a fake adapter. Every call has a timeout:
  * connect + time-to-response-headers: `timeout_s`
  * streaming: max idle gap between upstream chunks: `stream_idle_timeout_s`
"""
from __future__ import annotations

import http.client
import json
import socket
from typing import Iterator, Optional, Protocol
from urllib.parse import urlsplit

from .config import Provider


class UpstreamError(Exception):
    """kind: timeout | connection | rate_limited | unavailable | server_error | client_error | malformed"""

    RETRYABLE = {"server_error", "malformed"}  # retry the same provider with backoff

    def __init__(self, kind: str, message: str, status: Optional[int] = None):
        super().__init__(message)
        self.kind = kind
        self.status = status
        self.message = message

    @property
    def retryable(self) -> bool:
        return self.kind in self.RETRYABLE


class UpstreamStream(Protocol):
    def lines(self) -> Iterator[bytes]: ...
    def close(self) -> None: ...


class ProviderAdapter(Protocol):
    def complete(self, provider: Provider, model: str, body: dict) -> dict: ...
    def open_stream(self, provider: Provider, model: str, body: dict) -> UpstreamStream: ...


def _classify_status(status: int, raw: bytes) -> UpstreamError:
    try:
        detail = json.loads(raw).get("error", {}).get("message", "")
    except (ValueError, AttributeError):
        detail = ""
    msg = f"upstream returned HTTP {status}" + (f": {detail[:200]}" if detail else "")
    if status == 429:
        return UpstreamError("rate_limited", msg, status)
    if status == 503:
        return UpstreamError("unavailable", msg, status)
    if status >= 500:
        return UpstreamError("server_error", msg, status)
    return UpstreamError("client_error", msg, status)


class _HttpStream:
    def __init__(self, conn: http.client.HTTPConnection, resp: http.client.HTTPResponse, idle_timeout_s: float):
        self._conn, self._resp = conn, resp
        if conn.sock is not None:
            conn.sock.settimeout(idle_timeout_s)

    def lines(self) -> Iterator[bytes]:
        try:
            while True:
                line = self._resp.readline()
                if not line:
                    return
                yield line
        except (socket.timeout, TimeoutError) as e:
            raise UpstreamError("timeout", "upstream stream stalled (idle timeout)") from e
        except (OSError, http.client.HTTPException) as e:
            raise UpstreamError("connection", f"upstream stream broke: {type(e).__name__}") from e

    def close(self) -> None:
        try:
            self._conn.close()
        except OSError:
            pass


class OpenAICompatibleAdapter:
    def __init__(self, timeout_s: float = 2.0, stream_idle_timeout_s: float = 10.0):
        self.timeout_s = timeout_s
        self.stream_idle_timeout_s = stream_idle_timeout_s

    def _send(self, provider: Provider, body: dict):
        url = urlsplit(provider.base_url)
        conn_cls = http.client.HTTPSConnection if url.scheme == "https" else http.client.HTTPConnection
        host = url.hostname
        if host == "localhost" and url.scheme == "http":
            # Windows resolves localhost to ::1 first and burns ~2s on the refused IPv6 connect
            # when the upstream (e.g. the mock providers) only listens on IPv4.
            host = "127.0.0.1"
        conn = conn_cls(host, url.port, timeout=self.timeout_s)
        payload = json.dumps(body).encode()
        try:
            conn.request("POST", url.path.rstrip("/") + "/chat/completions", body=payload, headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {provider.api_key}",
            })
            return conn, conn.getresponse()
        except (socket.timeout, TimeoutError) as e:
            conn.close()
            raise UpstreamError("timeout", f"no response from {provider.name} within {self.timeout_s}s") from e
        except (OSError, http.client.HTTPException) as e:
            conn.close()
            raise UpstreamError("connection", f"cannot reach {provider.name}: {type(e).__name__}") from e

    def complete(self, provider: Provider, model: str, body: dict) -> dict:
        upstream_body = {k: v for k, v in body.items() if k not in ("stream", "stream_options")}
        upstream_body["model"] = model
        conn, resp = self._send(provider, upstream_body)
        try:
            raw = resp.read()
        except (socket.timeout, TimeoutError) as e:
            raise UpstreamError("timeout", f"{provider.name} response body timed out") from e
        except (OSError, http.client.HTTPException) as e:
            raise UpstreamError("connection", f"{provider.name} connection broke: {type(e).__name__}") from e
        finally:
            conn.close()
        if resp.status != 200:
            raise _classify_status(resp.status, raw)
        try:
            data = json.loads(raw)
        except ValueError as e:
            raise UpstreamError("malformed", f"{provider.name} returned non-JSON body") from e
        if not isinstance(data, dict) or not isinstance(data.get("choices"), list) or not data["choices"]:
            raise UpstreamError("malformed", f"{provider.name} returned a body without choices")
        return data

    def open_stream(self, provider: Provider, model: str, body: dict) -> UpstreamStream:
        upstream_body = dict(body)
        upstream_body["model"] = model
        upstream_body["stream"] = True
        upstream_body["stream_options"] = {"include_usage": True}  # real OpenAI APIs need this for usage
        conn, resp = self._send(provider, upstream_body)
        if resp.status != 200:
            try:
                raw = resp.read()
            except OSError:
                raw = b""
            conn.close()
            raise _classify_status(resp.status, raw)
        return _HttpStream(conn, resp, self.stream_idle_timeout_s)
