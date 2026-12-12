"""Per-tenant semantic response cache.

Embedding: a documented local substitute for a neural embedding model (allowed
by the brief) - a weighted bag-of-concepts vector compared by cosine similarity:

  1. lowercase, then canonicalise multi-word phrases and synonyms into concepts
     ("money back" -> refund, "two-factor authentication" -> 2fa, "bought" -> purchase)
  2. drop stopwords and question-framing words ("how do I", "what are the steps to")
  3. light stemming (plural "s")
  4. down-weight generic nouns/verbs that carry little intent (policy, steps, purchase)

This matches on *meaning-bearing* terms, so paraphrases hit while a near-miss
with a different key concept (password reset vs 2FA reset) does not. The
Embedder interface lets a real embedding model replace it without touching
the cache logic.

Scoping: entries are keyed by (virtual key, resolved model alias, context hash).
The context hash covers every message except the final user turn (system prompt
and earlier turns must match exactly); the final user turn is matched semantically.
"""
from __future__ import annotations

import hashlib
import json
import math
import re
import threading
from dataclasses import dataclass
from datetime import timedelta
from typing import Dict, List, Optional, Protocol, Tuple

from .router import content_text
from .store import Store, iso, utc_now

Vector = Dict[str, float]

_PHRASES = [
    (r"\b(two[- ]factor|2[- ]factor|multi[- ]factor)( authentication| auth)?\b|\b2fa\b|\bmfa\b|\botp\b", " 2fa "),
    (r"\b(money back|reimburse(ment|d)?|refunded|refunds)\b", " refund "),
    (r"\b(log ?in|sign ?in|signin)\b", " login "),
    (r"\b(log ?out|sign ?out)\b", " logout "),
    (r"\b(pass ?word|passcode|pwd)s?\b", " password "),
    (r"\b(bought|buy|buying|purchased|purchasing)\b", " purchase "),
    (r"\b(yearly|annually|per year)\b", " annual "),
    (r"\b(subscription|tier)s?\b", " plan "),
    (r"\be-mail\b", " email "),
    (r"\b(cancell?ation|cancell?ed|cancell?ing)\b", " cancel "),
    (r"\b(restore|recover)\b", " reset "),
]
_PHRASES = [(re.compile(p, re.IGNORECASE), r) for p, r in _PHRASES]

_STOPWORDS = set("""
a an the and or but if then so of on in at to for from by with about into over as is are was were be been being
am do does did doing have has had having i me my mine we us our you your yours he she it its they them their
this that these those there here what which who whom whose when where why how can could would should will
shall may might must just please tell know want need get got let lets go also any some all one
""".split())
_GENERIC = {"policy": 0.3, "step": 0.3, "process": 0.3, "procedure": 0.3, "way": 0.3,
            "purchase": 0.3, "option": 0.3, "info": 0.3, "information": 0.3, "detail": 0.3, "help": 0.3}

_TOKEN = re.compile(r"[a-z0-9]+(?:[-'][a-z0-9]+)*")

# Time-sensitive prompts are never served from or written to the cache.
TIME_SENSITIVE = re.compile(
    r"\b(current(ly)?|right now|today|tonight|tomorrow|yesterday|latest|this (week|month|morning|afternoon)|"
    r"at the moment|real[- ]time|live status|status of|now)\b", re.IGNORECASE)


def _stem(token: str) -> str:
    if len(token) > 3 and token.endswith("ies"):
        return token[:-3] + "y"
    if len(token) > 3 and token.endswith("s") and not token.endswith(("ss", "us", "is")):
        return token[:-1]
    return token


class Embedder(Protocol):
    def embed(self, text: str) -> Vector: ...


class LexicalConceptEmbedder:
    def embed(self, text: str) -> Vector:
        text = text.lower()
        for pattern, replacement in _PHRASES:
            text = pattern.sub(replacement, text)
        vec: Vector = {}
        for tok in _TOKEN.findall(text):
            if tok in _STOPWORDS:
                continue
            tok = _stem(tok)
            if tok in _STOPWORDS:
                continue
            vec[tok] = max(vec.get(tok, 0.0), _GENERIC.get(tok, 1.0))
        return vec


def cosine(a: Vector, b: Vector) -> float:
    if not a or not b:
        return 0.0
    dot = sum(w * b[t] for t, w in a.items() if t in b)
    na = math.sqrt(sum(w * w for w in a.values()))
    nb = math.sqrt(sum(w * w for w in b.values()))
    return dot / (na * nb) if na and nb else 0.0


def split_prompt(messages) -> Tuple[str, str]:
    """Returns (context_hash, final_user_text)."""
    context = [{"role": m.get("role"), "content": content_text(m.get("content"))} for m in messages[:-1]]
    digest = hashlib.sha256(json.dumps(context, sort_keys=True).encode()).hexdigest()
    return digest, content_text(messages[-1].get("content"))


def is_cacheable(messages) -> bool:
    if not messages or not isinstance(messages[-1], dict) or messages[-1].get("role") != "user":
        return False
    return not TIME_SENSITIVE.search(content_text(messages[-1].get("content")))


@dataclass
class CacheHit:
    entry_id: int
    similarity: float
    response: dict


@dataclass
class _Entry:
    id: int
    model: str
    context_hash: str
    vector: Vector
    response: dict
    expires_at: str


class SemanticCache:
    def __init__(self, store: Store, embedder: Optional[Embedder] = None,
                 ttl_s: int = 86400, max_entries_per_key: int = 500):
        self._store = store
        self._embedder = embedder or LexicalConceptEmbedder()
        self._ttl_s = ttl_s
        self._max = max_entries_per_key
        self._lock = threading.Lock()
        self._index: Dict[str, List[_Entry]] = {}  # virtual_key -> entries (lazy-loaded from SQLite)

    def _entries(self, virtual_key: str) -> List[_Entry]:
        if virtual_key not in self._index:
            rows = self._store.load_cache_entries(virtual_key, iso(utc_now()))
            self._index[virtual_key] = [
                _Entry(r["id"], r["model"], r["context_hash"], json.loads(r["vector"]),
                       json.loads(r["response"]), r["expires_at"]) for r in rows]
        return self._index[virtual_key]

    def lookup(self, virtual_key: str, model: str, messages, threshold: float) -> Optional[CacheHit]:
        context_hash, text = split_prompt(messages)
        query = self._embedder.embed(text)
        now = iso(utc_now())
        best: Optional[Tuple[float, _Entry]] = None
        with self._lock:
            entries = self._entries(virtual_key)
            entries[:] = [e for e in entries if e.expires_at > now]
            for e in entries:
                if e.model != model or e.context_hash != context_hash:
                    continue
                sim = cosine(query, e.vector)
                if sim >= threshold and (best is None or sim > best[0]):
                    best = (sim, e)
        if best is None:
            return None
        self._store.bump_cache_hit(best[1].id)
        return CacheHit(best[1].id, round(best[0], 4), best[1].response)

    def store(self, virtual_key: str, model: str, messages, response: dict) -> None:
        context_hash, text = split_prompt(messages)
        vector = self._embedder.embed(text)
        if not vector:
            return
        now = utc_now()
        expires = iso(now + timedelta(seconds=self._ttl_s))
        with self._lock:
            entry_id = self._store.insert_cache_entry(virtual_key, model, context_hash, vector, response,
                                                      iso(now), expires, self._max)
            entries = self._entries(virtual_key)
            if not any(e.id == entry_id for e in entries):
                entries.append(_Entry(entry_id, model, context_hash, vector, response, expires))
            if len(entries) > self._max:
                del entries[: len(entries) - self._max]
