# Prism Verification Report

Generated 2026-12-12 18:25 UTC by `python scripts/run_verification.py` against `http://localhost:8080` with the two mock providers (`alpha` :9001, `beta` :9002).

**All checks passed.**

Known limitations are listed in the README ("Known limitations").

## 1. Pack validation (`scripts/validate_pack.py`)

Exit code 0

```
Pack OK:
  4 priced models, 2 providers, 3 aliases
  4 seed tenants, 14 sample requests, 20 routing eval cases
```

## 2. Smoke test (`scripts/smoke_test.py`, search key, `fast`)

Exit code 0

```
[1] Non-streaming completion + header contract
  PASS  returns 200  (got 200)
  PASS  body has choices and usage
  PASS  header x-prism-provider present  (alpha/alpha-small)
  PASS  header x-prism-cache present  (miss)
  PASS  header x-prism-cost-usd present  (0.0000135)
  PASS  first request is a cache miss  (miss)

[2] Streaming
  PASS  returns 200  (got 200)
  PASS  content-type is text/event-stream  (text/event-stream)
  PASS  received multiple SSE chunks  (20 data lines)
  PASS  stream ends with [DONE]

[3] Auth
  PASS  invalid key rejected with 401/403  (got 401)

[4] Unknown model
  PASS  unknown model rejected with 4xx  (got 404)
  PASS  error body explains the problem  ({'error': {'message': "Unknown model or alias 'no-such-model-xyz'. Available ali)

[5] Semantic cache: exact repeat
  PASS  identical repeat is a cache hit  (hit)

[6] Semantic cache: paraphrases (each pair soft; at least one pair must hit)
  PASS  pair A paraphrase is a cache hit  (hit)
  PASS  pair B paraphrase is a cache hit  (hit)
  PASS  matching is semantic, not exact-only (at least one pair hit)

[7] Semantic cache: unrelated prompt
  PASS  unrelated prompt is a cache miss  (miss)

==================================================
  18 passed, 0 warnings, 0 failed
```

## 3. Load test (`scripts/load_test.py`, free-tier key, 10 rpm) + usage-API reconciliation

```
Bursting 30 requests at concurrency 10 ...

Burst finished in 0.6s
  accepted (200):      10
  rate limited (429):  20
  latency avg/p95 ms:  360 / 599

Client-side accounting totals - compare with your usage API for this key:
  accepted requests:   10
  prompt tokens:       120
  completion tokens:   263
  sum of cost headers: 0.000176 USD (10 of 10 had a numeric header)

Over-admission check OK: 10 accepted <= limit 10.
```

Usage API `GET /admin/usage?key=prism-sk-free-7g8h9i&from=2026-12-12T18:24:03.135049Z`:

```json
{
  "key": "prism-sk-free-7g8h9i",
  "team": "free-tier",
  "from": "2026-12-12T18:24:03.135049Z",
  "to": "2026-12-12T18:24:05.444759Z",
  "requests": 10,
  "rejected_or_failed": 20,
  "prompt_tokens": 120,
  "completion_tokens": 263,
  "total_tokens": 383,
  "cost_usd": 0.0001758,
  "cost_usd_exact": "0.0001758",
  "cache_hits": 0,
  "budget": {
    "month": "2026-12",
    "monthly_budget_usd": "5",
    "spent_usd": "0.0001758",
    "remaining_usd": "4.9998242",
    "exhausted": false
  }
}
```

| Check | Result | Detail |
|---|---|---|
| load test exit code 0 (no over-admission) | PASS | exit 0 |
| requests reconcile | PASS | client 10 vs usage API 10 |
| prompt tokens reconcile | PASS | client 120 vs usage API 120 |
| completion tokens reconcile | PASS | client 263 vs usage API 263 |
| cost reconciles (load test prints 6 dp) | PASS | client 0.000176 vs usage API 0.0001758 (exact) |

## 4. Routing eval (`python scripts/routing_eval.py`)

Method: engineered task-type signals (router.py); length is not a feature.

**Accuracy: 20/20 = 100%** (misses: none). Best possible length-only baseline (threshold picked with hindsight): 15/20 = 75% at >= 9 words.

| id | expected | actual | ok | reason |
|---|---|---|---|---|
| route_001 | fast | fast | yes | simple (score=-2, threshold=2): fact lookup(-2) |
| route_002 | fast | fast | yes | simple (score=-2, threshold=2): conversion/translation(-2) |
| route_003 | fast | fast | yes | simple (score=-1, threshold=2): short output(-1) |
| route_004 | fast | fast | yes | simple (score=-2, threshold=2): definition(-2) |
| route_005 | fast | fast | yes | simple (score=-2, threshold=2): conversion/translation(-2) |
| route_006 | fast | fast | yes | simple (score=-2, threshold=2): lookup in provided context(-2) |
| route_007 | fast | fast | yes | simple (score=-2, threshold=2): lookup in provided context(-2) |
| route_008 | fast | fast | yes | simple (score=-2, threshold=2): text transform(-2) |
| route_009 | fast | fast | yes | simple (score=-2, threshold=2): simple arithmetic(-2) |
| route_010 | fast | fast | yes | simple (score=-2, threshold=2): text transform(-2) |
| route_011 | smart | smart | yes | complex (score=3, threshold=2): proof/derivation(+3) |
| route_012 | smart | smart | yes | complex (score=4, threshold=2): estimation(+2), asks for reasoning(+2) |
| route_013 | smart | smart | yes | complex (score=6, threshold=2): causal 'why' question(+2), mechanism analysis(+1), multi-part answer(+1), technical depth [distributed, p99](+2) |
| route_014 | smart | smart | yes | complex (score=7, threshold=2): design task(+2), trade-off analysis(+2), technical depth [multi-tenant, proration, schema](+3) |
| route_015 | smart | smart | yes | complex (score=5, threshold=2): comparison(+1), recommendation/justification(+2), technical depth [event sourcing, ledger](+2) |
| route_016 | smart | smart | yes | complex (score=4, threshold=2): explanatory depth(+1), complexity bound(+2), technical depth [algorithm](+1) |
| route_017 | smart | smart | yes | complex (score=5, threshold=2): explanatory depth(+1), mechanism analysis(+1), technical depth [consistency, guarantees, partition, quorum](+3) |
| route_018 | smart | smart | yes | complex (score=5, threshold=2): planning(+1), rollback reasoning(+1), multi-requirement(+1), technical depth [migration, zero-downtime](+2) |
| route_019 | smart | smart | yes | complex (score=5, threshold=2): diagnosis(+2), verification plan(+1), ranking judgement(+1), technical depth [p95](+1) |
| route_020 | smart | smart | yes | complex (score=3, threshold=2): proof/derivation(+3) |

Live `auto` requests (research key):

| Check | Result | Detail |
|---|---|---|
| live: route_011 (short proof) -> smart | PASS | x-prism-route=smart, provider=alpha/alpha-large |
| live: route_006 (long roster lookup) -> fast | PASS | x-prism-route=fast, provider=alpha/alpha-small |

Logged route reasons:

- `auto -> fast: simple (score=-2, threshold=2): lookup in provided context(-2)`
- `auto -> smart: complex (score=3, threshold=2): proof/derivation(+3)`

## 5. Streaming pass-through

| Check | Result | Detail |
|---|---|---|
| SSE content-type + headers up front | PASS | provider=alpha/alpha-small, cache=miss, fallback=false |
| tokens arrive progressively (not buffered) | PASS | 21 data lines; first at 29 ms, last at 400 ms |
| terminates with data: [DONE] | PASS |  |
| streamed usage + cost recorded in request log | PASS | tokens=6+18, cost=$0.0000117 |

## 6. Failure drill (live failure injection on the mocks)

| Check | Result | Detail |
|---|---|---|
| alpha DOWN -> served by beta with x-prism-fallback: true | PASS | provider=beta/beta-small, fallback=true, 52 ms |
| alpha DOWN, streaming -> beta stream, ends with [DONE] | PASS | provider=beta/beta-large |
| alpha SLOW (3 s) -> timeout fires, beta answers, no hang | PASS | provider=beta/beta-small, client latency 2064 ms (upstream timeout 2 s) |
| alpha FLAKY (30% 500s) -> retries absorb it | PASS | 20/20 succeeded, 6 retries logged, 0 needed fallback |
| both providers DOWN -> clean 502 upstream_error | PASS | HTTP 502 in 58 ms: All providers failed: alpha/alpha-small: unavailable (HTTP 503); beta/beta-small: unavailable (HTTP 503) |
| alpha RESTORED -> traffic returns to primary immediately | PASS | provider=alpha/alpha-small |

Provider health snapshot after the drill (`GET /admin/providers/health`):

```json
[
  {
    "provider": "alpha",
    "window_seconds": 60,
    "calls": 49,
    "errors": 10,
    "error_rate": 0.204,
    "p95_latency_ms": 24,
    "last_error": "unavailable",
    "healthy": true
  },
  {
    "provider": "beta",
    "window_seconds": 60,
    "calls": 4,
    "errors": 1,
    "error_rate": 0.25,
    "p95_latency_ms": 17,
    "last_error": "unavailable",
    "healthy": true
  }
]
```

## 7. Semantic cache (search key, threshold 0.92)

| Check | Result | Detail |
|---|---|---|
| req_cache_a1 -> miss | PASS | cache=miss, similarity=-, cost=$0.000015 |
| req_cache_a2 -> hit | PASS | cache=hit, similarity=0.9853, cost=$0 |
| req_cache_a3 -> miss | PASS | cache=miss, similarity=-, cost=$0.00001815 |
| req_cache_b1 -> miss | PASS | cache=miss, similarity=-, cost=$0.00001545 |
| req_cache_b2 -> hit | PASS | cache=hit, similarity=0.9709, cost=$0 |
| tenant isolation: same prompt with free-tier key is a miss | PASS | cache=miss |
| req_no_cache (time-sensitive) is never cached | PASS | second ask: cache=miss |

## 8. Keys, rate limits, budgets, allowlists

| Check | Result | Detail |
|---|---|---|
| free-tier burst past 10 rpm -> clean 429 rate_limit_exceeded | PASS | statuses=[200, 200, 200, 200, 200, 200, 200, 200, 200, 429, 429, 429]; Retry-After=60 |
| budget-demo: first request served | PASS | HTTP 200, cost=$0.0000102 (budget $0.00001) |
| budget-demo: second request -> budget_exceeded | PASS | HTTP 402: Monthly budget of $0.00001 exhausted for this key (spent $0.0000102 this month) |
| allowlist: search key -> smart is model_not_allowed | PASS | HTTP 403 |
| invalid key -> authentication_error | PASS | HTTP 401 |
| empty messages -> 400 invalid_request_error | PASS | HTTP 400 |
| rejections are logged | PASS | rejected_allowlist, rejected_auth, rejected_budget, rejected_invalid, rejected_rate_limit |

## 9. Gateway added latency

Measured server-side over 49 successful non-streaming, zero-retry requests: `latency_ms` (request received -> response written) minus `upstream_ms` (the upstream call).

| metric | avg | p50 | p95 |
|---|---|---|---|
| gateway added latency (ms) | 0.9 | 0 | 3 |
| total server-side latency (ms) | 13.1 | 16 | 22 |

## 10. Cache stats (`GET /admin/cache/stats`)

```json
{
  "hits": 5,
  "misses": 29,
  "hit_rate": 0.1471,
  "keys": [
    {
      "key": "prism-sk-budget-demo-0j1k2l",
      "team": "budget-demo",
      "hits": 0,
      "misses": 0,
      "bypassed": 1,
      "entries": 0,
      "hit_rate": 0.0,
      "enabled": false,
      "threshold": null
    },
    {
      "key": "prism-sk-free-7g8h9i",
      "team": "free-tier",
      "hits": 0,
      "misses": 20,
      "bypassed": 0,
      "entries": 20,
      "hit_rate": 0.0,
      "enabled": true,
      "threshold": 0.85
    },
    {
      "key": "prism-sk-research-4d5e6f",
      "team": "research",
      "hits": 0,
      "misses": 0,
      "bypassed": 26,
      "entries": 0,
      "hit_rate": 0.0,
      "enabled": false,
      "threshold": null
    },
    {
      "key": "prism-sk-search-1a2b3c",
      "team": "search",
      "hits": 5,
      "misses": 9,
      "bypassed": 2,
      "entries": 9,
      "hit_rate": 0.3571,
      "enabled": true,
      "threshold": 0.92
    }
  ]
}
```
