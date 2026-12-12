"""Shared test fixtures: temp settings, a fake provider adapter and a fake response writer."""
from __future__ import annotations

import dataclasses
import json
import os
import tempfile
from typing import Callable, Dict, List, Optional

from gateway.config import GatewayConfig, Settings, load_tenants
from gateway.providers import UpstreamError
from gateway.service import ClientDisconnected, Gateway
from gateway.store import Store

KEYS = {
    "search": "prism-sk-search-1a2b3c",
    "research": "prism-sk-research-4d5e6f",
    "free": "prism-sk-free-7g8h9i",
    "budget": "prism-sk-budget-demo-0j1k2l",
}


def temp_settings(**overrides) -> Settings:
    fd, path = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    os.unlink(path)
    return dataclasses.replace(Settings(), db_path=path, **overrides)


def completion(model: str, content: str = "hello there", prompt_tokens: int = 5, completion_tokens: int = 7) -> dict:
    return {"id": "chatcmpl-x", "object": "chat.completion", "created": 0, "model": model,
            "choices": [{"index": 0, "message": {"role": "assistant", "content": content}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": prompt_tokens, "completion_tokens": completion_tokens,
                      "total_tokens": prompt_tokens + completion_tokens}}


class FakeStream:
    def __init__(self, lines: List[bytes], fail_after: Optional[int] = None):
        self._lines, self._fail_after, self.closed = lines, fail_after, False

    def lines(self):
        for i, line in enumerate(self._lines):
            if self._fail_after is not None and i >= self._fail_after:
                raise UpstreamError("connection", "upstream stream broke: ConnectionResetError")
            yield line

    def close(self):
        self.closed = True


def sse_lines(model: str, words: List[str], usage: Optional[dict] = None, done: bool = True) -> List[bytes]:
    out = []
    for w in words:
        chunk = {"object": "chat.completion.chunk", "model": model,
                 "choices": [{"index": 0, "delta": {"content": w}, "finish_reason": None}]}
        out += [f"data: {json.dumps(chunk)}\n".encode(), b"\n"]
    final = {"object": "chat.completion.chunk", "model": model,
             "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]}
    if usage:
        final["usage"] = usage
    out += [f"data: {json.dumps(final)}\n".encode(), b"\n"]
    if done:
        out += [b"data: [DONE]\n", b"\n"]
    return out


class FakeAdapter:
    """Scripted provider: behaviours[model] is a list of results/exceptions consumed per call
    (the last one repeats)."""

    def __init__(self, behaviours: Optional[Dict[str, list]] = None):
        self.behaviours = behaviours or {}
        self.calls: List[str] = []

    def _next(self, model: str):
        self.calls.append(model)
        seq = self.behaviours.get(model)
        if not seq:
            return None
        item = seq.pop(0) if len(seq) > 1 else seq[0]
        if isinstance(item, Exception):
            raise item
        return item

    def complete(self, provider, model, body):
        result = self._next(model)
        return result if result is not None else completion(model)

    def open_stream(self, provider, model, body):
        result = self._next(model)
        return result if result is not None else FakeStream(
            sse_lines(model, ["Hello ", "streaming ", "world"], {"prompt_tokens": 3, "completion_tokens": 3,
                                                               "total_tokens": 6}))


class FakeWriter:
    def __init__(self, disconnect_after: Optional[int] = None):
        self.status: Optional[int] = None
        self.headers: Dict[str, str] = {}
        self.body: Optional[dict] = None
        self.chunks: List[bytes] = []
        self._disconnect_after = disconnect_after

    def send_json(self, status, body, headers):
        self.status, self.body, self.headers = status, body, headers

    def start_stream(self, headers):
        self.status, self.headers = 200, headers

    def write(self, data):
        if self._disconnect_after is not None and len(self.chunks) >= self._disconnect_after:
            raise ClientDisconnected()
        self.chunks.append(data)

    @property
    def stream_text(self) -> str:
        return b"".join(self.chunks).decode()


def make_gateway(adapter=None, **settings_overrides) -> Gateway:
    settings = temp_settings(**settings_overrides)
    store = Store(settings.db_path)
    store.seed_tenants(load_tenants(settings.seed_path))
    gw = Gateway(settings, GatewayConfig.load(settings), store, adapter or FakeAdapter())
    gw.sleep = lambda s: None  # no real backoff sleeps in unit tests
    return gw


def chat(gw: Gateway, key: str, model: str, prompt: str = "hi", stream: bool = False,
         writer: Optional[FakeWriter] = None, **extra) -> FakeWriter:
    writer = writer or FakeWriter()
    body = {"model": model, "messages": [{"role": "user", "content": prompt}], **extra}
    if stream:
        body["stream"] = True
    gw.handle_chat(f"Bearer {key}", json.dumps(body).encode(), writer)
    return writer
