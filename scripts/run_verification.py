#!/usr/bin/env python3
"""End-to-end verification runner: produces docs/VERIFICATION_REPORT.md.

Prerequisites (three terminals):
    python scripts/mock_provider.py --port 9001 --name alpha
    python scripts/mock_provider.py --port 9002 --name beta
    python -m gateway --db prism-verify.db          # a fresh DB makes the budget demo reproducible

Then:
    python scripts/run_verification.py [--url http://localhost:8080] [--write docs/VERIFICATION_REPORT.md]

It runs the provided validate/smoke/load scripts, reconciles the load test with the
usage API, runs the routing eval, and drives the demo + failure drill (cache pairs,
tenant isolation, streaming pacing, auto routing, rate limit, budget, failover,
slow and flaky providers) against the live mocks, restoring them afterwards.
"""
import argparse
import json
import re
import statistics
import subprocess
import sys
import time
import urllib.error
import urllib.request
import uuid
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
from routing_eval import run as routing_run  # noqa: E402

KEYS = {
    "search": "prism-sk-search-1a2b3c",
    "research": "prism-sk-research-4d5e6f",
    "free": "prism-sk-free-7g8h9i",
    "budget": "prism-sk-budget-demo-0j1k2l",
}
# Bypass any system HTTP proxy: everything here is local.
OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def http(method, url, body=None, headers=None, timeout=60):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method,
                                 headers={"Content-Type": "application/json", **(headers or {})})
    t0 = time.monotonic()
    try:
        with OPENER.open(req, timeout=timeout) as r:
            raw, status, hdrs = r.read(), r.status, {k.lower(): v for k, v in r.headers.items()}
    except urllib.error.HTTPError as e:
        raw, status, hdrs = e.read(), e.code, {k.lower(): v for k, v in e.headers.items()}
    ms = round((time.monotonic() - t0) * 1000)
    try:
        parsed = json.loads(raw)
    except ValueError:
        parsed = raw.decode(errors="replace")
    return status, hdrs, parsed, ms


class Verifier:
    def __init__(self, url, admin_token, alpha, beta):
        self.url, self.admin, self.alpha, self.beta = url.rstrip("/"), admin_token, alpha, beta
        self.sections = []
        self.failures = []

    # ---- helpers ------------------------------------------------------------
    def chat(self, key, model, prompt, stream=False, system=None):
        messages = ([{"role": "system", "content": system}] if system else []) + [{"role": "user", "content": prompt}]
        body = {"model": model, "messages": messages}
        if stream:
            body["stream"] = True
        return http("POST", self.url + "/v1/chat/completions", body, {"Authorization": f"Bearer {key}"})

    def admin_get(self, path):
        return http("GET", self.url + path, headers={"X-Admin-Token": self.admin})[2]

    def mock(self, base, cfg):
        return http("POST", base + "/admin/config", cfg)[2]

    def check(self, rows, name, ok, detail=""):
        rows.append(f"| {name} | {'PASS' if ok else 'FAIL'} | {detail} |")
        if not ok:
            self.failures.append(name)

    def section(self, title, body):
        self.sections.append(f"## {title}\n\n{body}\n")
        print(f"\n== {title}\n{body}")

    @staticmethod
    def table(rows):
        return "| Check | Result | Detail |\n|---|---|---|\n" + "\n".join(rows)

    @staticmethod
    def run_script(args):
        p = subprocess.run([sys.executable, *args], cwd=ROOT, capture_output=True, text=True,
                           env={**__import__("os").environ, "NO_PROXY": "*", "no_proxy": "*"})
        return p.returncode, (p.stdout + p.stderr).strip()

    # ---- steps --------------------------------------------------------------
    def pack_and_smoke(self):
        code, out = self.run_script(["scripts/validate_pack.py"])
        self.section("1. Pack validation (`scripts/validate_pack.py`)", f"Exit code {code}\n\n```\n{out}\n```")
        code, out = self.run_script(["scripts/smoke_test.py", "--url", self.url, "--key", KEYS["search"],
                                     "--model", "fast"])
        if code != 0:
            self.failures.append("smoke test")
        self.section("2. Smoke test (`scripts/smoke_test.py`, search key, `fast`)",
                     f"Exit code {code}\n\n```\n{out}\n```")

    def load_and_reconcile(self):
        time.sleep(1)
        start = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
        code, out = self.run_script(["scripts/load_test.py", "--url", self.url, "--key", KEYS["free"],
                                     "--model", "fast", "--requests", "30", "--concurrency", "10",
                                     "--rpm-limit", "10"])
        time.sleep(0.5)
        usage = self.admin_get(f"/admin/usage?key={KEYS['free']}&from={start}")
        num = lambda pat: (lambda m: m.group(1) if m else None)(re.search(pat, out))
        client = {"requests": int(num(r"accepted requests:\s+(\d+)") or -1),
                  "prompt_tokens": int(num(r"prompt tokens:\s+(\d+)") or -1),
                  "completion_tokens": int(num(r"completion tokens:\s+(\d+)") or -1),
                  "cost": float(num(r"sum of cost headers:\s+([\d.]+)") or -1)}
        rows = []
        self.check(rows, "load test exit code 0 (no over-admission)", code == 0, f"exit {code}")
        self.check(rows, "requests reconcile", client["requests"] == usage["requests"],
                   f"client {client['requests']} vs usage API {usage['requests']}")
        self.check(rows, "prompt tokens reconcile", client["prompt_tokens"] == usage["prompt_tokens"],
                   f"client {client['prompt_tokens']} vs usage API {usage['prompt_tokens']}")
        self.check(rows, "completion tokens reconcile", client["completion_tokens"] == usage["completion_tokens"],
                   f"client {client['completion_tokens']} vs usage API {usage['completion_tokens']}")
        self.check(rows, "cost reconciles (load test prints 6 dp)", abs(client["cost"] - usage["cost_usd"]) < 5e-7,
                   f"client {client['cost']:.6f} vs usage API {usage['cost_usd_exact']} (exact)")
        self.section("3. Load test (`scripts/load_test.py`, free-tier key, 10 rpm) + usage-API reconciliation",
                     f"```\n{out}\n```\n\nUsage API `GET /admin/usage?key={KEYS['free']}&from={start}`:\n\n"
                     f"```json\n{json.dumps(usage, indent=2)}\n```\n\n{self.table(rows)}")

    def routing(self):
        report = routing_run(str(ROOT / "data" / "routing_eval.jsonl"))
        lines = ["| id | expected | actual | ok | reason |", "|---|---|---|---|---|"]
        for c in report["cases"]:
            lines.append(f"| {c['id']} | {c['expected']} | {c['actual']} | {'yes' if c['correct'] else '**NO**'} "
                         f"| {c['reason']} |")
        b = report["length_only_baseline_best_case"]
        rows = []
        status, hdrs, _, _ = self.chat(KEYS["research"], "auto", "Prove that the square root of 2 is irrational.")
        self.check(rows, "live: route_011 (short proof) -> smart", hdrs.get("x-prism-route") == "smart",
                   f"x-prism-route={hdrs.get('x-prism-route')}, provider={hdrs.get('x-prism-provider')}")
        roster = json.loads((ROOT / "data" / "routing_eval.jsonl").read_text(encoding="utf-8").splitlines()[5])["prompt"]
        status, hdrs, _, _ = self.chat(KEYS["research"], "auto", roster)
        self.check(rows, "live: route_006 (long roster lookup) -> fast", hdrs.get("x-prism-route") == "fast",
                   f"x-prism-route={hdrs.get('x-prism-route')}, provider={hdrs.get('x-prism-provider')}")
        logs = self.admin_get(f"/admin/logs?key={KEYS['research']}&limit=2")["logs"]
        self.section("4. Routing eval (`python scripts/routing_eval.py`)",
                     f"Method: {report['method']}.\n\n**Accuracy: {report['correct']}/{report['total']} = "
                     f"{report['accuracy']:.0%}** (misses: {report['misses'] or 'none'}). Best possible length-only "
                     f"baseline (threshold picked with hindsight): {b['correct']}/{report['total']} = "
                     f"{b['accuracy']:.0%} at >= {b['threshold_words']} words.\n\n" + "\n".join(lines) +
                     f"\n\nLive `auto` requests (research key):\n\n{self.table(rows)}\n\nLogged route reasons:\n\n" +
                     "\n".join(f"- `{l['route_reason']}`" for l in logs))

    def cache(self):
        run = uuid.uuid4().hex[:8]
        system = f"verification run {run}"  # fresh cache context so results are independent of earlier runs
        rows, k = [], KEYS["search"]
        prompts = {
            "a1": "How do I reset my password on the dashboard?",
            "a2": "What are the steps to reset my dashboard password?",
            "a3": "How do I reset my two-factor authentication on the dashboard?",
            "b1": "What is the refund policy for annual plans?",
            "b2": "If I bought an annual plan, can I get my money back?",
        }
        res = {}
        for pid in ("a1", "a2", "a3", "b1", "b2"):
            _, h, _, _ = self.chat(k, "fast", prompts[pid], system=system)
            res[pid] = (h.get("x-prism-cache"), h.get("x-prism-cache-similarity", "-"), h.get("x-prism-cost-usd"))
        expect = {"a1": "miss", "a2": "hit", "a3": "miss", "b1": "miss", "b2": "hit"}
        for pid, exp in expect.items():
            c, sim, cost = res[pid]
            self.check(rows, f"req_cache_{pid} -> {exp}", c == exp, f"cache={c}, similarity={sim}, cost=${cost}")
        _, h, _, _ = self.chat(KEYS["free"], "fast", prompts["a1"], system=system)
        self.check(rows, "tenant isolation: same prompt with free-tier key is a miss",
                   h.get("x-prism-cache") == "miss", f"cache={h.get('x-prism-cache')}")
        q = "What is the current status of the payments service?"
        self.chat(k, "fast", q, system=system)
        _, h, _, _ = self.chat(k, "fast", q, system=system)
        self.check(rows, "req_no_cache (time-sensitive) is never cached", h.get("x-prism-cache") == "miss",
                   f"second ask: cache={h.get('x-prism-cache')}")
        self.section("7. Semantic cache (search key, threshold 0.92)", self.table(rows))

    def streaming(self):
        body = {"model": "fast", "stream": True,
                "messages": [{"role": "user", "content": f"({uuid.uuid4().hex[:6]}) Explain how server-sent events work."}]}
        req = urllib.request.Request(self.url + "/v1/chat/completions", data=json.dumps(body).encode(),
                                     headers={"Content-Type": "application/json",
                                              "Authorization": f"Bearer {KEYS['search']}"}, method="POST")
        times, lines = [], []
        t0 = time.monotonic()
        with OPENER.open(req, timeout=30) as r:
            hdrs = {k.lower(): v for k, v in r.headers.items()}
            for line in r:
                if line.startswith(b"data: "):
                    times.append(time.monotonic() - t0)
                    lines.append(line.strip())
        rows = []
        spread = (times[-1] - times[0]) * 1000 if times else 0
        self.check(rows, "SSE content-type + headers up front",
                   "text/event-stream" in hdrs.get("content-type", "") and "x-prism-provider" in hdrs,
                   f"provider={hdrs.get('x-prism-provider')}, cache={hdrs.get('x-prism-cache')}, "
                   f"fallback={hdrs.get('x-prism-fallback')}")
        self.check(rows, "tokens arrive progressively (not buffered)", len(times) > 5 and spread > 150,
                   f"{len(times)} data lines; first at {times[0]*1000:.0f} ms, last at {times[-1]*1000:.0f} ms")
        self.check(rows, "terminates with data: [DONE]", bool(lines) and lines[-1] == b"data: [DONE]", "")
        time.sleep(0.3)
        log = self.admin_get(f"/admin/logs?key={KEYS['search']}&limit=1")["logs"][0]
        self.check(rows, "streamed usage + cost recorded in request log",
                   log["stream"] and log["completion_tokens"] > 0 and log["cost_usd"] != "0",
                   f"tokens={log['prompt_tokens']}+{log['completion_tokens']}, cost=${log['cost_usd']}")
        self.section("5. Streaming pass-through", self.table(rows))

    def limits(self):
        rows = []
        statuses = [self.chat(KEYS["free"], "fast", f"burst {uuid.uuid4().hex}")[0] for _ in range(12)]
        _, h, body, _ = self.chat(KEYS["free"], "fast", "one more")
        self.check(rows, "free-tier burst past 10 rpm -> clean 429 rate_limit_exceeded",
                   429 in statuses and body.get("error", {}).get("type") == "rate_limit_exceeded",
                   f"statuses={statuses}; Retry-After={h.get('retry-after')}")
        s1, h1, b1, _ = self.chat(KEYS["budget"], "fast", "Budget demo request one")
        s2, h2, b2, _ = self.chat(KEYS["budget"], "fast", "Budget demo request two")
        self.check(rows, "budget-demo: first request served", s1 == 200,
                   f"HTTP {s1}, cost=${h1.get('x-prism-cost-usd')} (budget $0.00001)"
                   + ("" if s1 == 200 else " - budget already spent by an earlier run; use a fresh --db"))
        self.check(rows, "budget-demo: second request -> budget_exceeded",
                   s2 == 402 and b2.get("error", {}).get("type") == "budget_exceeded",
                   f"HTTP {s2}: {b2.get('error', {}).get('message') if isinstance(b2, dict) else b2}")
        s, _, b, _ = self.chat(KEYS["search"], "smart", "Write a haiku about caching.")
        self.check(rows, "allowlist: search key -> smart is model_not_allowed",
                   s == 403 and b["error"]["type"] == "model_not_allowed", f"HTTP {s}")
        s, _, b, _ = self.chat("not-a-key", "fast", "hello")
        self.check(rows, "invalid key -> authentication_error", s == 401 and b["error"]["type"] == "authentication_error",
                   f"HTTP {s}")
        s, _, b, _ = http("POST", self.url + "/v1/chat/completions", {"model": "fast", "messages": []},
                          {"Authorization": f"Bearer {KEYS['search']}"})
        self.check(rows, "empty messages -> 400 invalid_request_error", s == 400, f"HTTP {s}")
        rejected = [l for l in self.admin_get("/admin/logs?limit=60")["logs"] if l["status"].startswith("rejected")]
        kinds = sorted({l["status"] for l in rejected})
        self.check(rows, "rejections are logged", {"rejected_rate_limit", "rejected_budget"} <= set(kinds),
                   ", ".join(kinds))
        self.section("8. Keys, rate limits, budgets, allowlists", self.table(rows))

    def failure_drill(self):
        rows, k = [], KEYS["research"]
        try:
            self.mock(self.alpha, {"mode": "down"})
            _, h, _, ms = self.chat(k, "fast", f"failover {uuid.uuid4().hex}")
            self.check(rows, "alpha DOWN -> served by beta with x-prism-fallback: true",
                       h.get("x-prism-provider", "").startswith("beta") and h.get("x-prism-fallback") == "true",
                       f"provider={h.get('x-prism-provider')}, fallback={h.get('x-prism-fallback')}, {ms} ms")
            _, h, raw, _ = self.chat(k, "smart", f"stream failover {uuid.uuid4().hex}", stream=True)
            self.check(rows, "alpha DOWN, streaming -> beta stream, ends with [DONE]",
                       h.get("x-prism-fallback") == "true" and str(raw).rstrip().endswith("data: [DONE]"),
                       f"provider={h.get('x-prism-provider')}")

            self.mock(self.alpha, {"mode": "ok", "latency_ms": 3000})
            _, h, _, ms = self.chat(k, "fast", f"slow {uuid.uuid4().hex}")
            self.check(rows, "alpha SLOW (3 s) -> timeout fires, beta answers, no hang",
                       h.get("x-prism-provider", "").startswith("beta") and ms < 3000,
                       f"provider={h.get('x-prism-provider')}, client latency {ms} ms (upstream timeout 2 s)")

            self.mock(self.alpha, {"latency_ms": 0, "fail_rate": 0.3})
            results = [self.chat(k, "fast", f"flaky {i} {uuid.uuid4().hex}") for i in range(20)]
            ok = sum(1 for r in results if r[0] == 200)
            fallbacks = sum(1 for r in results if r[1].get("x-prism-fallback") == "true")
            logs = self.admin_get(f"/admin/logs?key={k}&limit=20")["logs"]
            retries = sum(l["retries"] for l in logs)
            self.check(rows, "alpha FLAKY (30% 500s) -> retries absorb it", ok == 20,
                       f"{ok}/20 succeeded, {retries} retries logged, {fallbacks} needed fallback")

            self.mock(self.alpha, {"mode": "down"})
            self.mock(self.beta, {"mode": "down"})
            s, h, b, ms = self.chat(k, "fast", f"all down {uuid.uuid4().hex}")
            self.check(rows, "both providers DOWN -> clean 502 upstream_error",
                       s == 502 and b["error"]["type"] == "upstream_error", f"HTTP {s} in {ms} ms: {b['error']['message']}")
        finally:
            self.mock(self.alpha, {"mode": "ok", "fail_rate": 0, "latency_ms": 0})
            self.mock(self.beta, {"mode": "ok", "fail_rate": 0, "latency_ms": 0})
        _, h, _, _ = self.chat(k, "fast", f"restored {uuid.uuid4().hex}")
        self.check(rows, "alpha RESTORED -> traffic returns to primary immediately",
                   h.get("x-prism-provider", "").startswith("alpha") and h.get("x-prism-fallback") == "false",
                   f"provider={h.get('x-prism-provider')}")
        health = self.admin_get("/admin/providers/health")["providers"]
        self.section("6. Failure drill (live failure injection on the mocks)",
                     self.table(rows) + "\n\nProvider health snapshot after the drill (`GET /admin/providers/health`):"
                     f"\n\n```json\n{json.dumps(health, indent=2)}\n```")

    def latency(self):
        logs = [l for l in self.admin_get("/admin/logs?limit=500")["logs"]
                if l["status"] == "ok" and not l["stream"] and l["upstream_ms"] is not None and l["retries"] == 0]
        added = sorted(l["latency_ms"] - l["upstream_ms"] for l in logs)
        total = sorted(l["latency_ms"] for l in logs)
        if not added:
            return
        p = lambda xs, q: xs[max(0, int(len(xs) * q) - 1)]
        self.section("9. Gateway added latency",
                     f"Measured server-side over {len(added)} successful non-streaming, zero-retry requests: "
                     f"`latency_ms` (request received -> response written) minus `upstream_ms` (the upstream call).\n\n"
                     f"| metric | avg | p50 | p95 |\n|---|---|---|---|\n"
                     f"| gateway added latency (ms) | {statistics.mean(added):.1f} | {p(added, .5)} | {p(added, .95)} |\n"
                     f"| total server-side latency (ms) | {statistics.mean(total):.1f} | {p(total, .5)} | {p(total, .95)} |")

    def cache_stats(self):
        stats = self.admin_get("/admin/cache/stats")
        self.section("10. Cache stats (`GET /admin/cache/stats`)", f"```json\n{json.dumps(stats, indent=2)}\n```")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--url", default="http://localhost:8080")
    parser.add_argument("--admin-token", default="prism-admin-demo-token")
    parser.add_argument("--alpha", default="http://localhost:9001")
    parser.add_argument("--beta", default="http://localhost:9002")
    parser.add_argument("--write", default=str(ROOT / "docs" / "VERIFICATION_REPORT.md"))
    args = parser.parse_args()

    v = Verifier(args.url, args.admin_token, args.alpha, args.beta)
    v.pack_and_smoke()
    v.load_and_reconcile()
    load_done = time.monotonic()
    v.routing()
    v.streaming()
    v.failure_drill()
    # The free-tier key (10 rpm) was saturated by the load test; let its window roll over
    # before the checks that need it (cache isolation, rate-limit burst).
    wait = 61 - (time.monotonic() - load_done)
    if wait > 0:
        print(f"\n(waiting {wait:.0f}s for the free-tier rate-limit window to reset)")
        time.sleep(wait)
    v.cache()
    v.limits()
    v.latency()
    v.cache_stats()

    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    summary = ("**All checks passed.**" if not v.failures else
               f"**{len(v.failures)} check(s) failed:** {', '.join(v.failures)}")
    header = (f"# Prism Verification Report\n\nGenerated {stamp} by `python scripts/run_verification.py` against "
              f"`{args.url}` with the two mock providers (`alpha` :9001, `beta` :9002).\n\n{summary}\n\n"
              "Known limitations are listed in the README (\"Known limitations\").\n")
    Path(args.write).write_text(header + "\n" + "\n".join(v.sections), encoding="utf-8")
    print(f"\nReport written to {args.write}\n{summary}")
    sys.exit(1 if v.failures else 0)


if __name__ == "__main__":
    main()
