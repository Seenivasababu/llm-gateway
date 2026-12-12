# Prism: LLM Gateway and Semantic Cache

Prism is an OpenAI-compatible LLM gateway. It sits in front of multiple model providers and handles these jobs in one place:
- virtual keys, per-key allowlists, rate limits, and monthly budgets
- alias routing with retries and failover
- difficulty-based `auto` routing
- streaming pass-through
- a per-tenant semantic cache
- exact cost metering, request logs, and a usage API
- an ops console

**Stack:** Python 3.9+ **standard library only**: no `pip install`, no external services. Storage is SQLite (WAL), and HTTP uses `http.server` with one thread per connection. The two included mock providers are the upstreams.

Verification status: smoke test 18/18 PASS, load test zero over-admission with exact usage reconciliation, routing eval 20/20 (100%), and all failure drills pass. The full output is in [docs/VERIFICATION_REPORT.md](docs/VERIFICATION_REPORT.md).

---

## Quick start

Open three terminals in this folder. On Windows, use `py -3` instead of `python3`.

```bash
python3 scripts/mock_provider.py --port 9001 --name alpha
python3 scripts/mock_provider.py --port 9002 --name beta
python3 -m gateway                      # http://localhost:8080   (use --db demo.db for a fresh demo)
```

Try it:

```bash
curl -s -i http://localhost:8080/v1/chat/completions \
  -H "Authorization: Bearer prism-sk-search-1a2b3c" -H "Content-Type: application/json" \
  -d '{"model": "fast", "messages": [{"role": "user", "content": "What is a message queue?"}]}'
```

Open the ops console at **http://localhost:8080/console**. The admin token is prefilled as `prism-admin-demo-token`.

Verification commands:

```bash
python3 -m unittest discover -s tests -t . -v            # 36 automated tests (unit + live-mock integration)
python3 scripts/routing_eval.py --table                  # one-command routing eval (add nothing for JSON)
python3 scripts/smoke_test.py --url http://localhost:8080 --key prism-sk-search-1a2b3c --model fast
python3 scripts/load_test.py  --url http://localhost:8080 --key prism-sk-free-7g8h9i --model fast \
        --requests 30 --concurrency 10 --rpm-limit 10
python3 scripts/run_verification.py                      # everything above + failure drill -> docs/VERIFICATION_REPORT.md
```

> `run_verification.py` drives live failure injection on the mocks and restores them afterwards. Run it against a **fresh DB**, for example `python3 -m gateway --db prism-verify.db`, so the one-shot budget demo is reproducible.
>
> **Corporate proxies:** use `http://localhost:...` URLs. On machines with a system HTTP proxy, Python's `urllib` may route `127.0.0.1` through the proxy, which can add seconds or return a proxy 504. `localhost` is normally bypassed. You can also set `NO_PROXY=*`.

### Configuration (environment variables)

| Variable | Default | Meaning |
|---|---|---|
| `PRISM_HOST` / `PRISM_PORT` | `127.0.0.1` / `8080` | Bind address. With 127.0.0.1, Prism also listens on `[::1]` so `localhost` is fast on Windows. |
| `PRISM_DB_PATH` (`--db`) | `./prism.db` | SQLite file for keys, logs, usage, and cache. |
| `PRISM_ADMIN_TOKEN` | `prism-admin-demo-token` | Token for `/admin/*` (`X-Admin-Token` header or `?token=`). |
| `PRISM_UPSTREAM_TIMEOUT_S` | `2.0` | Connect plus time to response headers, per upstream attempt. |
| `PRISM_STREAM_IDLE_TIMEOUT_S` | `10` | Maximum gap between upstream stream chunks. |
| `PRISM_CACHE_TTL_S` / `PRISM_CACHE_MAX_ENTRIES` | `86400` / `500` | Cache entry TTL and per-key cap; the oldest entries are evicted first. |
| `PRISM_CONFIG_PATH`, `PRISM_PRICING_PATH`, `PRISM_SEED_PATH` | `data/...` | Provided data files. |
| `PRISM_PROVIDER_<NAME>_API_KEY` | from config | Overrides a provider secret, for example `PRISM_PROVIDER_ALPHA_API_KEY`. |

Keys are seeded from `data/seed_keys.json` on every start with an upsert: config changes apply, while `status` and `created_at` are preserved. Providers, aliases, fallback chains, and the retry policy come from `data/gateway_config.sample.json`. Prices come from `data/model_pricing.json`. To add a real provider, add an entry to `providers`, prices to the price table, and models to an alias chain. Any OpenAI-compatible API works through the same adapter.

### Seeded demo keys

| Team | Virtual key | Allowlist | RPM | Budget | Cache |
|---|---|---|---|---|---|
| search | `prism-sk-search-1a2b3c` | fast | 60 | $50 | on, 0.92 |
| research | `prism-sk-research-4d5e6f` | fast, smart, auto | 300 | $500 | off |
| free-tier | `prism-sk-free-7g8h9i` | fast | 10 | $5 | on, 0.85 |
| budget-demo | `prism-sk-budget-demo-0j1k2l` | fast | 60 | $0.00001 | off |

---

## API

### Data plane: `POST /v1/chat/completions`

This endpoint is OpenAI-compatible, both non-streaming and `"stream": true` (SSE ending in `data: [DONE]`). Authenticate with `Authorization: Bearer <virtual-key>`. `model` is an alias (`fast`, `smart`, `auto`) or a priced model name, which must be on the key's allowlist.

Response headers, on **every** response including errors:

| Header | Value |
|---|---|
| `x-prism-provider` | `alpha/alpha-small`; `cache:<model>` on a cache hit; `none` on a rejection |
| `x-prism-cache` | `hit` or `miss` |
| `x-prism-fallback` | `true` only if a fallback model served it |
| `x-prism-cost-usd` | exact cost, `0` for hits and rejections. **Omitted on streaming misses** because headers precede usage; the final cost is recorded in the log and usage API. |
| `x-prism-request-id` | matches `request_id` in the request log |
| `x-prism-route` | `auto` requests only: the chosen tier (`fast`/`smart`) |
| `x-prism-cache-similarity` | cache hits only: cosine similarity of the match |

Errors use the OpenAI error shape `{"error": {"message", "type", "code", "request_id"}}`. Checks run in this order:

| # | Check | Status | `type` | Log `status` |
|---|---|---|---|---|
| 1 | Missing, unknown, or disabled virtual key | 401 | `authentication_error` | `rejected_auth` |
| 2 | Malformed body (bad JSON, no or empty `messages`, bad role) | 400 | `invalid_request_error` | `rejected_invalid` |
| 3 | Unknown model or alias | 404 | `not_found_error` | `rejected_unknown_model` |
| 4 | Model not on the key's allowlist | 403 | `model_not_allowed` | `rejected_allowlist` |
| 5 | Requests-per-minute exceeded (+ `Retry-After`) | 429 | `rate_limit_exceeded` | `rejected_rate_limit` |
| 6 | Monthly budget exhausted | 402 | `budget_exceeded` | `rejected_budget` |
| 7 | Every provider in the chain failed | 502 | `upstream_error` | `upstream_error` |
| - | Provider died mid-stream (sent as an SSE event, then `[DONE]`) | (200 stream) | `upstream_stream_error` | `stream_error` |

Requests rejected at steps 1-4 do not consume a rate-limit slot; a request that passes step 5 does (even if the budget then rejects it).

### Admin plane (`X-Admin-Token: <token>`)

| Route | Purpose |
|---|---|
| `GET /admin/usage?key=&from=&to=` | Spend and tokens for a key, or all keys if `key` is omitted, over `[from, to)`. `from`/`to` accept `YYYY-MM-DD` (`to` includes that whole day) or ISO-8601 timestamps. The default window is month-to-date. The response also includes month-to-date budget status. |
| `GET /admin/logs?key=&limit=` | Newest-first request log entries; `limit` defaults to 50 and is capped at 500. |
| `GET /admin/cache/stats` | Hits, misses, bypasses, entries, and hit rate, overall and per key. |
| `GET /admin/providers/health` | Rolling 60s error rate, p95 latency, last error, and healthy/degraded per provider. |
| `GET /admin/keys` | Tenants, allowlists, current RPM usage, and month spend vs budget. |
| `POST /admin/routing/classify` `{"prompt": "..."}` | Dry-runs the `auto` router: tier, score, matched signals. |
| `GET /health` (no auth) | Liveness plus provider health. |
| `GET /console` (no auth for the page; its API calls need the token) | Ops console. |

`requests` in the usage API counts **served** requests (upstream successes, cache hits, and streams). `rejected_or_failed` counts the rest. This makes the usage API reconcile with the load test's count of accepted requests and with the sum of `x-prism-cost-usd` headers.

---

## Architecture

```
client â”€â”€HTTPâ”€â”€â–º server.py (ThreadingHTTPServer; admin routes; console)
                   â”‚
                   â–¼
               service.Gateway.handle_chat â”€â”€ auth â†’ validate â†’ resolve (router.py for `auto`)
                   â”‚                            â†’ allowlist â†’ ratelimit.py â†’ budget.py
                   â”‚                            â†’ semantic.py cache â†’ _call_chain (retry/failover)
                   â”‚                            â†’ pricing.py â†’ store.py (log + usage, one txn)
                   â–¼
               providers.ProviderAdapter â”€â”€ OpenAICompatibleAdapter (http.client, timeouts) â”€â”€â–º alpha / beta
```

| Module | Responsibility |
|---|---|
| `gateway/config.py` | Loads settings, provider registry, aliases, retry policy, prices, and tenants. Validates that every alias model is priced and has a provider. |
| `gateway/service.py` | Request pipeline, failover loop, streaming relay, and admin queries. |
| `gateway/providers.py` | Provider adapter: the only code that talks to upstreams. Classifies errors (`timeout`, `connection`, `rate_limited`, `unavailable`, `server_error`, `client_error`, `malformed`). Tests inject a fake adapter. |
| `gateway/router.py` | `auto` difficulty classifier. |
| `gateway/semantic.py` | Embedder and per-tenant semantic cache. |
| `gateway/ratelimit.py`, `gateway/budget.py` | Race-safe admission control. |
| `gateway/pricing.py` | Exact integer pico-USD cost math. |
| `gateway/store.py` | SQLite schema and atomic writes. |
| `gateway/health.py` | Rolling per-provider health. |
| `gateway/static/console.html` | Ops console. It auto-refreshes every 3s. |

### Routing, retries, and failover

- Aliases resolve to `primary + ordered fallbacks` (`fast`: alpha-small â†’ beta-small; `smart`: alpha-large â†’ beta-large). Callers never name providers. A priced model name also works if the key allowlists it, with no fallback.
- Each model in the chain gets up to `retry.max_attempts` (3) attempts:
  - **Retried with exponential backoff** (200ms, 400ms, ...) on the same provider for transient failures: HTTP 500/502/504 and malformed bodies.
  - **Immediate failover** to the next model when the provider is `down` (503 or connection refused), `rate_limited` (429), `timeout` (no response within 2s, so a slow provider costs at most one timeout), or returns another 4xx.
- `x-prism-fallback: true` and the log's `fallback`, `retries`, and per-attempt `attempts` list (provider, model, outcome, HTTP status, ms) record what happened. If the whole chain fails, the result is a clean 502 that summarizes each attempt. Provider credentials never appear in responses, logs, or errors.
- The primary is always tried first, so traffic returns to `alpha` **immediately** after it recovers. Provider health (`/admin/providers/health`) is tracked over a rolling window and shown in the console, but routing does not use it yet (see limitations).
- **Streaming:** retries and failover happen *before* the first byte is sent, so a stream can fail over cleanly. After the stream starts, upstream chunks are forwarded line by line as they arrive, with no buffering (the client sees the mock's ~20ms token pacing). The relay captures `usage` from the final chunk; the adapter sends `stream_options.include_usage` for real OpenAI APIs. **On a mid-stream failure** (idle timeout, reset, or EOF without `[DONE]`), Prism sends an `upstream_stream_error` SSE event and then `data: [DONE]`. It never restarts the request on another provider or splices outputs. The log records `stream_error`.

### Smart routing: the `auto` alias

`auto` classifies the **last user message** and maps `simple â†’ fast`, `complex â†’ smart`, using `route_by_difficulty` in the config. The classifier in `router.py` uses engineered task-type signals, and **prompt length is not a feature**. Difficulty comes from *what is asked*, not from how much context is pasted:

- **Complex (+)**: proof or derivation (+3), estimation, "show your reasoning", design, trade-offs, recommendation or justification, causal "why", diagnosis ("most likely causes", "how would you confirm"), complexity bounds (`O(...)`), planning or rollback, multi-part enumerations, plus up to +3 for technical-depth terms (quorum, partition, schema, migration, p99, ...).
- **Simple (âˆ’)**: fact lookup, definition ("what does X mean"), convert or translate, extract or rewrite, lookup in pasted context ("who is", "what is the timestamp"), trivial arithmetic, and explicitly short outputs.
- `score >= 2` routes to `smart`. Prompts longer than 4k characters are truncated to head (3000) + tail (1000) before scoring, because the instruction is almost always at one end of a pasted blob.

Every decision is logged in `route_reason`, for example `auto -> smart: complex (score=3, threshold=2): proof/derivation(+3)`.

**Eval** (`python3 scripts/routing_eval.py`): **20/20 = 100%** on `data/routing_eval.jsonl`, including every short-but-hard and long-but-trivial trap. For comparison, the *best possible* length-only threshold, chosen with hindsight, scores 15/20 = 75%. The labels are used only for scoring. Because the signal set was developed while looking at the 20 cases, overfitting is a real risk. To check for it, `tests/test_routing_and_cache.py` also tests **held-out prompts that are not in the eval set**, and all of them route correctly. Expected failure modes are prompts whose difficulty is not visible in the wording, such as "What does this regex do: `...`" or domain jargon outside the vocabulary. A small LLM judge, or embedding nearest-neighbor search over labeled examples, would be the next step.

### Semantic cache and cache scoping

- **Embedding:** a documented local substitute for a neural model (allowed by the brief), implemented as `LexicalConceptEmbedder`. It produces a weighted bag-of-concepts vector compared by cosine similarity:
  1. Phrase and synonym canonicalization: "money back"/"refunded" â†’ `refund`; "two-factor authentication"/2FA/MFA â†’ `2fa`; "bought" â†’ `purchase`; "sign in" â†’ `login`; ...
  2. Stopwords and question framing ("how do I", "what are the") are dropped.
  3. Light plural stemming.
  4. Generic words (policy, steps, process, purchase, ...) are down-weighted to 0.3.

  The `Embedder` protocol lets a real embedding model replace it without touching cache logic.
- **Threshold:** per key from seed data (search 0.92, free-tier 0.85). Observed results:

  | Pair | Similarity | Result at 0.92 |
  |---|---|---|
  | `req_cache_a1` â†’ `a2` (password-reset paraphrase) | 0.985 | **hit** |
  | `req_cache_b1` â†’ `b2` (refund paraphrase) | 0.971 | **hit** |
  | `req_cache_a1` vs `a3` (2FA reset near-miss) | 0.667 | **miss** |
  | unrelated "Compare TCP and UDP" | ~0.24 | **miss** |

- **Scoping (no cross-tenant leaks):** an entry is keyed by **(virtual key, resolved alias/model, context hash)**. The context hash is a SHA-256 of every message *except* the last one, so the system prompt and earlier turns must match exactly. Only the final user turn is matched semantically. As a result, a multi-turn conversation (`req_multiturn`) only hits when the conversation history is identical. `auto` requests share the cache scope of the tier they were routed to.
- **What is never cached:** error responses, non-`stop` or empty completions, aborted or failed streams, requests from keys with the cache disabled, and **time-sensitive prompts** (current, now, today, latest, "status of", ...; see `req_no_cache`). These are logged as `cache: bypass` and returned as `x-prism-cache: miss`.
- **Hits:** cost $0, `usage` all zeros (no tokens were consumed), and they count as requests in the usage API. Streaming requests also check the cache. A hit is replayed as proper SSE chunks followed by `[DONE]`.
- **Storage and eviction:** entries are stored in SQLite and survive restarts. They are lazily loaded into an in-memory per-key index. TTL is 24h, with a per-key cap of 500 that evicts the oldest entries first. `hit_count` is tracked per entry.

### Metering, budgets, and rate limits

- **Cost** is calculated as `prompt_tokens Ã— input_price + completion_tokens Ã— output_price`, using **only the provider-reported `usage`** and the price of the model that actually served the request (including fallbacks). It is computed in `Decimal` and stored as **integer pico-USD**, so sums are exact; the load test reconciles to the last digit. If a provider omits `usage`, the request is billed at 0 and flagged `error_type=usage_missing`. Client-declared token counts are never trusted.
- **Atomic accounting:** the log row and the monthly `usage_monthly` increment are written in **one SQLite transaction** behind a lock, so concurrent requests never lose updates. This is tested with 40 concurrent requests.
- **Rate limit:** a per-key sliding-window log (60s) where check and record happen under one lock, so there is no read-then-write race. It is tested with 50 threads released by a barrier against a limit of 10: exactly 10 are admitted. Rate-limit state is in memory (single instance), as allowed by the brief.
- **Budget:** calendar-month windows (UTC) with reset-on-read: a new month means a new usage row. The admission check reads one indexed row, not the logs. Admission is atomic: under a lock, Prism admits only if `committed spend + in-flight reservations < budget`, then reserves an estimate (prompt words Ã— input price + `max_tokens` or 256 Ã— output price). The reservation is released after the real cost is committed.
  - **Overshoot policy:** a request is admitted while *any* headroom remains, so the month can overshoot by roughly the last admitted request's cost. A concurrent request can also overshoot when its estimate underestimates its real cost, for example a long stream.
  - **Example:** `budget-demo` ($0.00001): request 1 is served ($0.0000102), and request 2 returns `402 budget_exceeded`. Concurrent requests are blocked by the in-flight reservation.
  - **Cache hits and budgets:** the budget is checked before the cache, so an exhausted key cannot get even free cache hits. This keeps the behavior predictable.

### Request log

Each data-plane request produces one row, including rejections:
- `request_id`, `virtual_key`, `key_hint` (masked; unknown keys are stored only in masked form), `team`
- `requested_model`, `resolved_provider`, `resolved_model`, `status`, `http_status`, `error_type`
- `prompt_tokens`, `completion_tokens`, `cost`
- `cache` (`hit`/`miss`/`bypass`), `fallback`, `route_reason`, `retries`, `attempts[]`
- `stream`, `latency_ms`, `upstream_ms`, `created_at`

Prompt and response bodies are **not** logged, a deliberate privacy choice. The cache stores response payloads and prompt vectors (not raw prompt text), scoped per tenant and expired by TTL.

**Added latency** is measured as `latency_ms âˆ’ upstream_ms` on zero-retry requests: about **1ms average, 3ms p95**, as reported in the verification report.

---

## Testing

`python3 -m unittest discover -s tests -t . -v` runs 36 tests:

- `tests/test_metering.py`: exact cost math with no float drift over 100k sums, usage validation, the sliding-window limiter including a 50-thread race, and budget admission and reservations under concurrency.
- `tests/test_routing_and_cache.py`: router accuracy on the eval set, **held-out** prompts, and reasons. Cache tests cover paraphrase hits and near-miss misses, tenant, model, and context scoping, persistence across restart, TTL expiry, and time-sensitive bypass.
- `tests/test_gateway.py`: the pipeline with a fake provider adapter. It covers the header contract, every distinct rejection, rate limits, the budget demo, logging of rejections, `auto` routing, failover, backoff retries, timeout failover, clean 502s without secret leaks, not caching errors, cache-hit cost and tokens, streaming usage capture, mid-stream failure (error event, no splice), streaming failover, and exact concurrent accounting.
- `tests/test_integration.py`: the real HTTP gateway in front of **two real mock-provider processes**. It covers live failover, a slow provider bounded by the timeout, recovery to the primary, and progressive (unbuffered) streaming.

## Known limitations

- Rate limiting is per process (in-memory). Running multiple gateway instances would need a shared store such as Redis (Stretch). Budget reservations are also per process; committed spend lives in the shared DB.
- Provider health is reported, not acted on: the gateway always tries the primary first instead of routing around slow-but-alive providers (Good To Have). Each attempt to a slow primary costs up to the 2s timeout before failover.
- The cache embedder is lexical with a hand-built synonym list. It handles the provided paraphrases but would miss paraphrases with no shared or canonicalized concepts. A neural embedding model would be the upgrade.
- The `auto` router is heuristic. See the overfitting note above.
- If a stream dies before the provider sends `usage`, that request is billed $0 (`usage_missing`) rather than estimated.
- SQLite with a single writer lock is fine for a single instance at demo and load-test scale. Higher write throughput would need PostgreSQL.
- Not implemented (Good To Have/Stretch): tokens-per-minute limits, response-quality escalation, guardrails, and key-management APIs. Keys come from seed data; `status` supports disabling a key in the DB.

---

## Original pack contents

- `PRISM_PROBLEM_STATEMENT.md`, `docs/IMPLEMENTATION_GUIDE.md`, `docs/API_CONTRACT.md`, `docs/DATA_MODEL.md`, and `docs/EVALUATION_GUIDE.md`: the brief.
- `data/`: price table, seed keys, gateway config, sample requests, and routing eval set. These are the canonical seed data and are unchanged.
- `scripts/mock_provider.py`, `scripts/smoke_test.py`, `scripts/load_test.py`, and `scripts/validate_pack.py`: provided utilities, unchanged.
- Added: `gateway/`, `tests/`, `scripts/routing_eval.py`, `scripts/run_verification.py`, and `docs/VERIFICATION_REPORT.md`.

Mock failure injection, live and with no restart needed:

```bash
curl -s -X POST http://localhost:9001/admin/config -d '{"mode": "down"}'                  # failover to beta
curl -s -X POST http://localhost:9001/admin/config -d '{"mode": "ok", "latency_ms": 3000}' # timeout -> beta
curl -s -X POST http://localhost:9001/admin/config -d '{"latency_ms": 0, "fail_rate": 0.3}' # retries absorb
curl -s -X POST http://localhost:9001/admin/config -d '{"mode": "ok", "fail_rate": 0}'     # restore
```

