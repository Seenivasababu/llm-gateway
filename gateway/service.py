"""The gateway core: request pipeline for POST /v1/chat/completions plus admin queries.

Admission order (documented in README):
  1. authenticate virtual key        -> 401 authentication_error
  2. validate the request body       -> 400 invalid_request_error
  3. resolve model / alias / auto    -> 404 not_found_error
  4. model allowlist                 -> 403 model_not_allowed
  5. requests-per-minute limit       -> 429 rate_limit_exceeded
  6. monthly budget                  -> 402 budget_exceeded
  7. semantic cache lookup           -> hit: served at $0
  8. upstream with retries + failover-> 502 upstream_error if every provider fails
Every request, including rejections, gets one request-log row.
"""
from __future__ import annotations

import json
import re
import sys
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, List, Optional, Protocol, Tuple

from . import router
from .budget import BudgetGate
from .config import GatewayConfig, Settings, Tenant
from .health import ProviderHealth
from .pricing import cost_pico, format_usd, pico_to_usd, usage_tokens, usd_to_pico
from .providers import OpenAICompatibleAdapter, ProviderAdapter, UpstreamError
from .ratelimit import SlidingWindowLimiter
from .semantic import SemanticCache, is_cacheable
from .store import Store, iso, month_of, utc_now

DEFAULT_COMPLETION_ESTIMATE = 256
VALID_ROLES = {"system", "user", "assistant", "tool", "developer", "function"}


class ClientDisconnected(Exception):
    pass


class ResponseWriter(Protocol):
    def send_json(self, status: int, body: dict, headers: Dict[str, str]) -> None: ...
    def start_stream(self, headers: Dict[str, str]) -> None: ...
    def write(self, data: bytes) -> None: ...  # raises ClientDisconnected


class GatewayError(Exception):
    def __init__(self, status: int, err_type: str, message: str, log_status: str,
                 headers: Optional[Dict[str, str]] = None):
        super().__init__(message)
        self.status, self.err_type, self.message, self.log_status = status, err_type, message, log_status
        self.headers = headers or {}

    def body(self, request_id: str) -> dict:
        return {"error": {"message": self.message, "type": self.err_type, "code": self.err_type,
                          "request_id": request_id}}


@dataclass
class RoutePlan:
    scope: str                 # alias/model used for cache scoping and the route header
    chain: Tuple[str, ...]     # ordered provider models: primary first, then fallbacks
    reason: Optional[str] = None


@dataclass
class CallResult:
    value: Any
    model: str
    provider: str
    fallback: bool
    attempts: List[dict] = field(default_factory=list)
    upstream_ms: int = 0


def mask_key(key: Optional[str]) -> Optional[str]:
    if not key:
        return None
    return key[:10] + "…" + key[-3:] if len(key) > 16 else key[:3] + "…"


def _word_count(messages) -> int:
    return sum(len(router.content_text(m.get("content")).split()) for m in messages if isinstance(m, dict))


class Gateway:
    def __init__(self, settings: Settings, config: GatewayConfig, store: Store,
                 adapter: Optional[ProviderAdapter] = None):
        self.settings = settings
        self.config = config
        self.store = store
        self.adapter = adapter or OpenAICompatibleAdapter(settings.upstream_timeout_s,
                                                          settings.stream_idle_timeout_s)
        self.tenants: Dict[str, Tenant] = store.load_tenants()
        self.limiter = SlidingWindowLimiter(60.0)
        self.budget = BudgetGate(store)
        self.cache = SemanticCache(store, ttl_s=settings.cache_ttl_s,
                                   max_entries_per_key=settings.cache_max_entries_per_key)
        self.health = ProviderHealth(list(config.providers), config.degradation)
        self.sleep: Callable[[float], None] = time.sleep

    # ------------------------------------------------------------------ data plane
    def handle_chat(self, auth_header: Optional[str], raw_body: bytes, writer: ResponseWriter) -> None:
        start = time.monotonic()
        log: Dict[str, Any] = {
            "request_id": "req_" + uuid.uuid4().hex[:20], "created_at": iso(utc_now()),
            "virtual_key": None, "key_hint": None, "team": None, "requested_model": None,
            "resolved_provider": None, "resolved_model": None, "status": "ok", "http_status": 200,
            "error_type": None, "prompt_tokens": 0, "completion_tokens": 0, "cost_pico": 0,
            "cache": "bypass", "fallback": False, "route_reason": None, "retries": 0, "attempts": [],
            "stream": False, "billable": False, "upstream_ms": None,
        }
        reservation = None
        try:
            tenant = self._authenticate(auth_header, log)
            body = self._parse_body(raw_body)
            log["requested_model"] = body["model"]
            log["stream"] = bool(body.get("stream"))
            plan = self._resolve(body["model"], body["messages"])
            log["route_reason"] = plan.reason

            if body["model"] not in tenant.model_allowlist:
                raise GatewayError(403, "model_not_allowed",
                                   f"Model '{body['model']}' is not on this key's allowlist "
                                   f"({', '.join(tenant.model_allowlist)})", "rejected_allowlist")
            admitted, retry_after = self.limiter.try_acquire(tenant.virtual_key, tenant.requests_per_minute)
            if not admitted:
                raise GatewayError(429, "rate_limit_exceeded",
                                   f"Rate limit of {tenant.requests_per_minute} requests/minute exceeded; "
                                   f"retry in {retry_after:.1f}s", "rejected_rate_limit",
                                   {"Retry-After": str(max(1, int(retry_after + 0.999)))})
            decision = self.budget.admit(tenant, self._estimate_pico(plan, body))
            if not decision.admitted:
                raise GatewayError(402, "budget_exceeded",
                                   f"Monthly budget of ${tenant.monthly_budget_usd} exhausted for this key "
                                   f"(spent ${format_usd(decision.spent_pico)} this month)", "rejected_budget")
            reservation = decision.reservation

            if log["stream"]:
                self._serve_stream(tenant, body, plan, log, start, writer)
            else:
                self._serve_json(tenant, body, plan, log, start, writer)
        except GatewayError as e:
            log.update(status=e.log_status, http_status=e.status, error_type=e.err_type)
            self._finish(log, start)
            headers = self._headers(log, cost_pico=0)
            headers.update(e.headers)
            writer.send_json(e.status, e.body(log["request_id"]), headers)
        finally:
            self.budget.release(reservation)

    def _authenticate(self, auth_header: Optional[str], log: Dict[str, Any]) -> Tenant:
        key = None
        if auth_header and auth_header.startswith("Bearer "):
            key = auth_header[len("Bearer "):].strip()
        log["key_hint"] = mask_key(key)
        tenant = self.tenants.get(key) if key else None
        if tenant is None:
            raise GatewayError(401, "authentication_error",
                               "Missing or invalid virtual key (use 'Authorization: Bearer <virtual-key>')",
                               "rejected_auth")
        log["virtual_key"], log["team"] = tenant.virtual_key, tenant.team
        if tenant.status != "active":
            raise GatewayError(401, "authentication_error", "This virtual key is disabled", "rejected_auth")
        return tenant

    @staticmethod
    def _parse_body(raw: bytes) -> dict:
        def bad(msg):
            return GatewayError(400, "invalid_request_error", msg, "rejected_invalid")
        try:
            body = json.loads(raw or b"")
        except ValueError:
            raise bad("Request body is not valid JSON")
        if not isinstance(body, dict):
            raise bad("Request body must be a JSON object")
        if not isinstance(body.get("model"), str) or not body["model"].strip():
            raise bad("'model' is required and must be a string")
        messages = body.get("messages")
        if not isinstance(messages, list) or not messages:
            raise bad("'messages' must be a non-empty list")
        for i, m in enumerate(messages):
            if not isinstance(m, dict) or m.get("role") not in VALID_ROLES or "content" not in m:
                raise bad(f"messages[{i}] must be an object with a valid 'role' and 'content'")
        if "stream" in body and not isinstance(body["stream"], bool):
            raise bad("'stream' must be a boolean")
        return body

    def _resolve(self, model: str, messages) -> RoutePlan:
        cfg = self.config
        if model in cfg.auto_aliases:
            decision = router.classify(router.prompt_text(messages))
            target = cfg.auto_aliases[model].tiers[decision.difficulty]
            return RoutePlan(target, cfg.aliases[target].chain, f"auto -> {target}: {decision.reason}")
        if model in cfg.aliases:
            return RoutePlan(model, cfg.aliases[model].chain)
        if cfg.is_known_model(model):
            try:
                cfg.provider_for(model)
                return RoutePlan(model, (model,))
            except KeyError:
                pass
        raise GatewayError(404, "not_found_error",
                           f"Unknown model or alias '{model}'. Available aliases: "
                           f"{', '.join(sorted(list(cfg.aliases) + list(cfg.auto_aliases)))}", "rejected_unknown_model")

    def _estimate_pico(self, plan: RoutePlan, body: dict) -> int:
        price = self.config.pricing[plan.chain[0]]
        max_tokens = body.get("max_tokens") or body.get("max_completion_tokens") or DEFAULT_COMPLETION_ESTIMATE
        if not isinstance(max_tokens, int) or max_tokens <= 0:
            max_tokens = DEFAULT_COMPLETION_ESTIMATE
        return cost_pico(price, _word_count(body["messages"]), max_tokens)

    # ------------------------------------------------------------------ upstream
    def _call_chain(self, chain: Tuple[str, ...], call: Callable) -> CallResult:
        attempts: List[dict] = []
        retry = self.config.retry
        for idx, model in enumerate(chain):
            provider = self.config.provider_for(model)
            for attempt in range(retry.max_attempts):
                t0 = time.monotonic()
                try:
                    value = call(provider, model)
                except UpstreamError as e:
                    ms = round((time.monotonic() - t0) * 1000)
                    self.health.record(provider.name, False, ms, e.kind)
                    attempts.append({"provider": provider.name, "model": model, "outcome": e.kind,
                                     "http_status": e.status, "ms": ms})
                    if e.retryable and attempt + 1 < retry.max_attempts:
                        self.sleep(retry.backoff_s(attempt))
                        continue
                    break  # fail over to the next model in the chain
                ms = round((time.monotonic() - t0) * 1000)
                self.health.record(provider.name, True, ms)
                attempts.append({"provider": provider.name, "model": model, "outcome": "ok", "ms": ms})
                return CallResult(value, model, provider.name, idx > 0, attempts, ms)
        summary = "; ".join(f"{a['provider']}/{a['model']}: {a['outcome']}"
                            + (f" (HTTP {a['http_status']})" if a.get("http_status") else "") for a in attempts)
        err = GatewayError(502, "upstream_error", f"All providers failed: {summary}", "upstream_error")
        err.attempts = attempts
        raise err

    def _record_call(self, log: Dict[str, Any], call: CallResult) -> None:
        log.update(resolved_provider=call.provider, resolved_model=call.model, fallback=call.fallback,
                   attempts=call.attempts, retries=len(call.attempts) - 1, upstream_ms=call.upstream_ms)

    def _call_or_log(self, log, chain, fn) -> CallResult:
        try:
            return self._call_chain(chain, fn)
        except GatewayError as e:
            attempts = getattr(e, "attempts", [])
            log.update(attempts=attempts, retries=max(0, len(attempts) - 1))
            raise

    # ------------------------------------------------------------------ non-streaming
    def _serve_json(self, tenant: Tenant, body: dict, plan: RoutePlan, log, start, writer) -> None:
        messages = body["messages"]
        cacheable = tenant.cache_enabled and is_cacheable(messages)
        if cacheable:
            hit = self.cache.lookup(tenant.virtual_key, plan.scope, messages, tenant.cache_threshold)
            if hit:
                response = dict(hit.response)
                response.update(id="chatcmpl-" + uuid.uuid4().hex[:24], created=int(time.time()),
                                usage={"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0})
                log.update(status="cache_hit", cache="hit", billable=True,
                           route_reason=self._with_cache_note(log["route_reason"], hit.similarity))
                self._finish(log, start)
                headers = self._headers(log, cost_pico=0, provider=f"cache:{response.get('model', 'unknown')}",
                                        plan=plan)
                headers["x-prism-cache-similarity"] = str(hit.similarity)
                writer.send_json(200, response, headers)
                return
            log["cache"] = "miss"

        call = self._call_or_log(log, plan.chain, lambda p, m: self.adapter.complete(p, m, body))
        self._record_call(log, call)
        response = call.value
        tokens = usage_tokens(response.get("usage"))
        if tokens is None:
            tokens = (0, 0)
            log["error_type"] = "usage_missing"
        cost = cost_pico(self.config.pricing[call.model], *tokens)
        log.update(prompt_tokens=tokens[0], completion_tokens=tokens[1], cost_pico=cost, billable=True)
        self._finish(log, start)
        if cacheable and self._is_good_response(response):
            self.cache.store(tenant.virtual_key, plan.scope, messages, response)
        writer.send_json(200, response, self._headers(log, cost_pico=cost, plan=plan))

    @staticmethod
    def _is_good_response(response: dict) -> bool:
        try:
            choice = response["choices"][0]
            return bool(choice["message"]["content"]) and choice.get("finish_reason") in ("stop", None)
        except (KeyError, IndexError, TypeError):
            return False

    @staticmethod
    def _with_cache_note(reason: Optional[str], similarity: float) -> str:
        note = f"semantic cache hit (similarity={similarity})"
        return f"{reason}; {note}" if reason else note

    # ------------------------------------------------------------------ streaming
    def _serve_stream(self, tenant: Tenant, body: dict, plan: RoutePlan, log, start, writer) -> None:
        messages = body["messages"]
        cacheable = tenant.cache_enabled and is_cacheable(messages)
        if cacheable:
            hit = self.cache.lookup(tenant.virtual_key, plan.scope, messages, tenant.cache_threshold)
            if hit:
                log.update(status="cache_hit", cache="hit", billable=True,
                           route_reason=self._with_cache_note(log["route_reason"], hit.similarity))
                headers = self._headers(log, cost_pico=0, provider=f"cache:{hit.response.get('model', 'unknown')}",
                                        plan=plan)
                try:
                    writer.start_stream(headers)
                    for chunk in self._replay_chunks(hit.response):
                        writer.write(chunk)
                except ClientDisconnected:
                    log["status"] = "client_disconnected"
                self._finish(log, start)
                return
            log["cache"] = "miss"

        call = self._call_or_log(log, plan.chain, lambda p, m: self.adapter.open_stream(p, m, body))
        self._record_call(log, call)
        upstream = call.value
        log["billable"] = True
        usage, parts, finish_reason, saw_done, failure = None, [], None, False, None
        try:
            writer.start_stream(self._headers(log, cost_pico=None, plan=plan))
            for line in upstream.lines():
                writer.write(line)  # pass-through: forwarded the moment it arrives
                stripped = line.strip()
                if not stripped.startswith(b"data:"):
                    continue
                data = stripped[5:].strip()
                if data == b"[DONE]":
                    saw_done = True
                    break
                try:
                    obj = json.loads(data)
                except ValueError:
                    continue
                if isinstance(obj.get("usage"), dict):
                    usage = obj["usage"]
                for choice in obj.get("choices") or []:
                    delta = choice.get("delta") or {}
                    if isinstance(delta.get("content"), str):
                        parts.append(delta["content"])
                    finish_reason = choice.get("finish_reason") or finish_reason
            if not saw_done:
                failure = UpstreamError("malformed", "upstream stream ended without [DONE]")
        except UpstreamError as e:
            failure = e
        except ClientDisconnected:
            log["status"] = "client_disconnected"
        finally:
            upstream.close()

        if failure is not None:
            # Documented behaviour: never splice another provider's output into a half-sent stream.
            # Terminate the client stream with an error event, then [DONE].
            self.health.record(call.provider, False, 0, failure.kind)
            log.update(status="stream_error", error_type=f"upstream_stream_{failure.kind}")
            err = {"error": {"message": f"Upstream stream failed: {failure.message}",
                             "type": "upstream_stream_error", "code": "upstream_stream_error",
                             "request_id": log["request_id"]}}
            try:
                writer.write(f"data: {json.dumps(err)}\n\n".encode())
                writer.write(b"data: [DONE]\n\n")
            except ClientDisconnected:
                pass

        tokens = usage_tokens(usage)
        if tokens is None:
            tokens = (0, 0)
            log["error_type"] = log["error_type"] or "usage_missing"
        cost = cost_pico(self.config.pricing[call.model], *tokens)
        log.update(prompt_tokens=tokens[0], completion_tokens=tokens[1], cost_pico=cost)
        self._finish(log, start)
        if cacheable and log["status"] == "ok" and parts:
            self.cache.store(tenant.virtual_key, plan.scope, messages, {
                "id": "chatcmpl-cached", "object": "chat.completion", "created": int(time.time()),
                "model": call.model,
                "choices": [{"index": 0, "message": {"role": "assistant", "content": "".join(parts)},
                             "finish_reason": finish_reason or "stop"}],
                "usage": usage,
            })

    @staticmethod
    def _replay_chunks(response: dict):
        """Replays a cached completion as OpenAI SSE chunks."""
        cid, created = "chatcmpl-" + uuid.uuid4().hex[:24], int(time.time())
        model = response.get("model", "cache")
        content = response["choices"][0]["message"]["content"]

        def chunk(delta, finish=None, usage=None):
            obj = {"id": cid, "object": "chat.completion.chunk", "created": created, "model": model,
                   "choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}
            if usage is not None:
                obj["usage"] = usage
            return f"data: {json.dumps(obj)}\n\n".encode()

        yield chunk({"role": "assistant", "content": ""})
        for piece in re.findall(r"\S+\s*", content):
            yield chunk({"content": piece})
        yield chunk({}, "stop", {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0})
        yield b"data: [DONE]\n\n"

    # ------------------------------------------------------------------ helpers
    def _headers(self, log, cost_pico: Optional[int], provider: Optional[str] = None,
                 plan: Optional[RoutePlan] = None) -> Dict[str, str]:
        if provider is None:
            provider = (f"{log['resolved_provider']}/{log['resolved_model']}"
                        if log.get("resolved_provider") else "none")
        headers = {
            "x-prism-provider": provider,
            "x-prism-cache": "hit" if log.get("cache") == "hit" else "miss",
            "x-prism-fallback": "true" if log.get("fallback") else "false",
            "x-prism-request-id": log["request_id"],
        }
        if cost_pico is not None:
            headers["x-prism-cost-usd"] = format_usd(cost_pico)
        if plan is not None and log.get("requested_model") in self.config.auto_aliases:
            headers["x-prism-route"] = plan.scope
        return headers

    def _finish(self, log: Dict[str, Any], start: float) -> None:
        log["latency_ms"] = round((time.monotonic() - start) * 1000)
        try:
            self.store.record_request(log)
        except Exception as e:  # never fail the caller because logging failed
            print(f"[prism] failed to record request {log.get('request_id')}: {e}", file=sys.stderr)

    # ------------------------------------------------------------------ admin plane
    @staticmethod
    def _parse_bound(value: Optional[str], default: datetime, end: bool) -> datetime:
        if not value:
            return default
        try:
            if len(value) == 10:  # YYYY-MM-DD; an end date is inclusive of that whole day
                d = datetime.strptime(value, "%Y-%m-%d").replace(tzinfo=timezone.utc)
                return d + timedelta(days=1) if end else d
            d = datetime.fromisoformat(value.replace("Z", "+00:00"))
            return d if d.tzinfo else d.replace(tzinfo=timezone.utc)
        except ValueError:
            raise GatewayError(400, "invalid_request_error",
                               f"Bad date '{value}': use YYYY-MM-DD or ISO-8601", "admin")

    def usage(self, key: Optional[str], from_: Optional[str], to: Optional[str]) -> dict:
        now = utc_now()
        start = self._parse_bound(from_, now.replace(day=1, hour=0, minute=0, second=0, microsecond=0), False)
        end = self._parse_bound(to, now + timedelta(seconds=1), True)
        if key and key not in self.tenants:
            raise GatewayError(404, "not_found_error", "Unknown virtual key", "admin")
        rows = {r["virtual_key"]: r for r in self.store.usage_summary(key, iso(start), iso(end))}
        keys = [key] if key else sorted(self.tenants)
        month = month_of(now)
        out = []
        for k in keys:
            t = self.tenants[k]
            r = rows.get(k, {})
            cost = r.get("cost_pico", 0) or 0
            spent = self.store.month_spend_pico(k, month)
            budget = usd_to_pico(t.monthly_budget_usd)
            prompt, completion = r.get("prompt_tokens", 0) or 0, r.get("completion_tokens", 0) or 0
            out.append({
                "key": k, "team": t.team, "from": iso(start), "to": iso(end),
                "requests": r.get("requests", 0) or 0,
                "rejected_or_failed": r.get("rejected_or_failed", 0) or 0,
                "prompt_tokens": prompt, "completion_tokens": completion, "total_tokens": prompt + completion,
                "cost_usd": float(pico_to_usd(cost)), "cost_usd_exact": format_usd(cost),
                "cache_hits": r.get("cache_hits", 0) or 0,
                "budget": {"month": month, "monthly_budget_usd": str(t.monthly_budget_usd),
                           "spent_usd": format_usd(spent),
                           "remaining_usd": format_usd(max(0, budget - spent)),
                           "exhausted": spent >= budget},
            })
        return out[0] if key else {"from": iso(start), "to": iso(end), "keys": out}

    def logs(self, key: Optional[str], limit: int) -> dict:
        rows = self.store.recent_logs(key, max(1, min(limit, 500)))
        for r in rows:
            r["cost_usd"] = format_usd(r.pop("cost_pico"))
        return {"count": len(rows), "logs": rows}

    def cache_stats(self) -> dict:
        per_key = []
        hits = misses = 0
        for r in self.store.cache_stats():
            h, m = r["hits"] or 0, r["misses"] or 0
            hits, misses = hits + h, misses + m
            t = self.tenants.get(r["virtual_key"])
            per_key.append({"key": r["virtual_key"], "team": r["team"], "hits": h, "misses": m,
                            "bypassed": r["bypassed"] or 0, "entries": r["entries"],
                            "hit_rate": round(h / (h + m), 4) if h + m else 0.0,
                            "enabled": bool(t and t.cache_enabled),
                            "threshold": t.cache_threshold if t and t.cache_enabled else None})
        return {"hits": hits, "misses": misses,
                "hit_rate": round(hits / (hits + misses), 4) if hits + misses else 0.0, "keys": per_key}

    def keys_overview(self) -> dict:
        month = month_of(utc_now())
        keys = []
        for k, t in sorted(self.tenants.items()):
            spent = self.store.month_spend_pico(k, month)
            keys.append({"key": k, "key_hint": mask_key(k), "team": t.team, "status": t.status,
                         "model_allowlist": list(t.model_allowlist),
                         "requests_per_minute": t.requests_per_minute,
                         "requests_last_minute": self.limiter.current(k),
                         "monthly_budget_usd": str(t.monthly_budget_usd), "spent_this_month_usd": format_usd(spent),
                         "semantic_cache": {"enabled": t.cache_enabled,
                                            "similarity_threshold": t.cache_threshold if t.cache_enabled else None}})
        return {"month": month, "keys": keys}

    def classify(self, prompt: str) -> dict:
        decision = router.classify(prompt)
        auto = next(iter(self.config.auto_aliases.values()), None)
        tier = auto.tiers[decision.difficulty] if auto else decision.difficulty
        return {"difficulty": decision.difficulty, "tier": tier, "score": decision.score,
                "threshold": router.COMPLEX_THRESHOLD, "signals": decision.signals, "reason": decision.reason}
