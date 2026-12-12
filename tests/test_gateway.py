import json
import threading
import unittest

from gateway.providers import UpstreamError

from tests.helpers import KEYS, FakeAdapter, FakeStream, FakeWriter, chat, completion, make_gateway, sse_lines


def error_type(w: FakeWriter) -> str:
    return w.body["error"]["type"]


class AdmissionTest(unittest.TestCase):
    def setUp(self):
        self.gw = make_gateway()

    def test_header_contract_on_success(self):
        w = chat(self.gw, KEYS["search"], "fast")
        self.assertEqual(w.status, 200)
        self.assertEqual(w.headers["x-prism-provider"], "alpha/alpha-small")
        self.assertEqual(w.headers["x-prism-cache"], "miss")
        self.assertEqual(w.headers["x-prism-fallback"], "false")
        # 5 * 0.15/1M + 7 * 0.60/1M
        self.assertEqual(w.headers["x-prism-cost-usd"], "0.00000495")

    def test_distinct_rejections(self):
        w = FakeWriter()
        self.gw.handle_chat("Bearer nope", b'{"model":"fast","messages":[{"role":"user","content":"x"}]}', w)
        self.assertEqual((w.status, error_type(w)), (401, "authentication_error"))
        w = chat(self.gw, KEYS["search"], "no-such-model")
        self.assertEqual((w.status, error_type(w)), (404, "not_found_error"))
        w = chat(self.gw, KEYS["search"], "smart")
        self.assertEqual((w.status, error_type(w)), (403, "model_not_allowed"))
        w = FakeWriter()
        self.gw.handle_chat(f"Bearer {KEYS['search']}", b'{"model":"fast","messages":[]}', w)
        self.assertEqual((w.status, error_type(w)), (400, "invalid_request_error"))
        self.assertIn("x-prism-cache", w.headers, "header contract present on errors too")

    def test_rate_limit_rejection(self):
        statuses = [chat(self.gw, KEYS["free"], "fast", f"q{i}").status for i in range(12)]
        self.assertEqual(statuses.count(200), 10)
        w = chat(self.gw, KEYS["free"], "fast", "again")
        self.assertEqual((w.status, error_type(w)), (429, "rate_limit_exceeded"))
        self.assertIn("Retry-After", w.headers)

    def test_budget_demo_key_first_served_then_budget_exceeded(self):
        adapter = FakeAdapter({"alpha-small": [completion("alpha-small", prompt_tokens=8, completion_tokens=15)]})
        gw = make_gateway(adapter)
        self.assertEqual(chat(gw, KEYS["budget"], "fast", "one").status, 200)
        w = chat(gw, KEYS["budget"], "fast", "two")
        self.assertEqual((w.status, error_type(w)), (402, "budget_exceeded"))

    def test_every_request_is_logged_including_rejections(self):
        chat(self.gw, KEYS["search"], "smart")
        chat(self.gw, KEYS["search"], "fast")
        statuses = [l["status"] for l in self.gw.logs(None, 10)["logs"]]
        self.assertEqual(sorted(statuses), ["ok", "rejected_allowlist"])

    def test_auto_routes_by_difficulty_and_logs_reason(self):
        w = chat(self.gw, KEYS["research"], "auto", "Prove that the square root of 2 is irrational.")
        self.assertEqual(w.headers["x-prism-route"], "smart")
        self.assertEqual(w.headers["x-prism-provider"], "alpha/alpha-large")
        w = chat(self.gw, KEYS["research"], "auto", "What is the capital of France?")
        self.assertEqual(w.headers["x-prism-route"], "fast")
        reasons = [l["route_reason"] for l in self.gw.logs(KEYS["research"], 2)["logs"]]
        self.assertTrue(reasons[0].startswith("auto -> fast"))
        self.assertTrue(reasons[1].startswith("auto -> smart"))


class FailoverTest(unittest.TestCase):
    def test_down_provider_fails_over_immediately(self):
        adapter = FakeAdapter({"alpha-small": [UpstreamError("unavailable", "down", 503)]})
        gw = make_gateway(adapter)
        w = chat(gw, KEYS["research"], "fast")
        self.assertEqual(w.headers["x-prism-provider"], "beta/beta-small")
        self.assertEqual(w.headers["x-prism-fallback"], "true")
        self.assertEqual(adapter.calls, ["alpha-small", "beta-small"])
        log = gw.logs(None, 1)["logs"][0]
        self.assertTrue(log["fallback"])
        self.assertEqual(log["cost_usd"], "0.0000033")  # priced at beta-small, the model that served it

    def test_transient_errors_are_retried_with_backoff_on_same_provider(self):
        adapter = FakeAdapter({"alpha-small": [UpstreamError("server_error", "500", 500),
                                               UpstreamError("server_error", "500", 500),
                                               completion("alpha-small")]})
        gw = make_gateway(adapter)
        sleeps = []
        gw.sleep = sleeps.append
        w = chat(gw, KEYS["research"], "fast")
        self.assertEqual(w.headers["x-prism-provider"], "alpha/alpha-small")
        self.assertEqual(sleeps, [0.2, 0.4], "exponential backoff from the config retry policy")
        self.assertEqual(gw.logs(None, 1)["logs"][0]["retries"], 2)

    def test_timeout_fails_over_and_all_failed_is_clean_502(self):
        adapter = FakeAdapter({"alpha-small": [UpstreamError("timeout", "slow")],
                               "beta-small": [UpstreamError("rate_limited", "429", 429)]})
        gw = make_gateway(adapter)
        w = chat(gw, KEYS["research"], "fast")
        self.assertEqual((w.status, error_type(w)), (502, "upstream_error"))
        self.assertNotIn("mock-key", json.dumps(w.body), "provider credentials never leak")
        log = gw.logs(None, 1)["logs"][0]
        self.assertEqual(log["status"], "upstream_error")
        self.assertEqual([a["outcome"] for a in log["attempts"]], ["timeout", "rate_limited"])


class CacheIntegrationTest(unittest.TestCase):
    def test_hit_is_free_and_errors_are_not_cached(self):
        adapter = FakeAdapter({"alpha-small": [UpstreamError("server_error", "bad", 500)],
                               "beta-small": [UpstreamError("server_error", "bad", 500)]})
        gw = make_gateway(adapter)
        q = "How do I reset my password on the dashboard?"
        self.assertEqual(chat(gw, KEYS["search"], "fast", q).status, 502)
        adapter.behaviours = {}
        self.assertEqual(chat(gw, KEYS["search"], "fast", q).headers["x-prism-cache"], "miss")
        w = chat(gw, KEYS["search"], "fast", "What are the steps to reset my dashboard password?")
        self.assertEqual(w.headers["x-prism-cache"], "hit")
        self.assertEqual(w.headers["x-prism-cost-usd"], "0")
        self.assertEqual(w.body["usage"]["total_tokens"], 0)
        self.assertEqual(chat(gw, KEYS["free"], "fast", q).headers["x-prism-cache"], "miss", "no cross-tenant hit")

    def test_cache_disabled_key_never_hits(self):
        gw = make_gateway()
        chat(gw, KEYS["research"], "fast", "What is a message queue?")
        self.assertEqual(chat(gw, KEYS["research"], "fast", "What is a message queue?").headers["x-prism-cache"],
                         "miss")


class StreamingTest(unittest.TestCase):
    def test_stream_passes_through_and_records_usage(self):
        gw = make_gateway()
        w = chat(gw, KEYS["search"], "fast", "stream please", stream=True)
        self.assertNotIn("x-prism-cost-usd", w.headers)
        self.assertTrue(w.stream_text.rstrip().endswith("data: [DONE]"))
        log = gw.logs(None, 1)["logs"][0]
        self.assertEqual((log["status"], log["prompt_tokens"], log["completion_tokens"]), ("ok", 3, 3))
        self.assertNotEqual(log["cost_usd"], "0")
        replay = chat(gw, KEYS["search"], "fast", "stream please", stream=True)
        self.assertEqual(replay.headers["x-prism-cache"], "hit")
        self.assertIn("Hello streaming world", "".join(
            json.loads(l[6:])["choices"][0]["delta"].get("content", "")
            for l in replay.stream_text.splitlines() if l.startswith("data: {")))

    def test_mid_stream_failure_ends_with_error_event_and_no_splice(self):
        broken = FakeStream(sse_lines("alpha-small", ["a ", "b ", "c "]), fail_after=3)
        adapter = FakeAdapter({"alpha-small": [broken]})
        gw = make_gateway(adapter)
        w = chat(gw, KEYS["research"], "fast", "x", stream=True)
        self.assertIn("upstream_stream_error", w.stream_text)
        self.assertTrue(w.stream_text.rstrip().endswith("data: [DONE]"))
        self.assertEqual(adapter.calls, ["alpha-small"], "never restarts on another provider mid-stream")
        self.assertTrue(broken.closed)
        self.assertEqual(gw.logs(None, 1)["logs"][0]["status"], "stream_error")

    def test_upstream_down_before_first_byte_fails_over(self):
        adapter = FakeAdapter({"alpha-small": [UpstreamError("unavailable", "down", 503)]})
        gw = make_gateway(adapter)
        w = chat(gw, KEYS["research"], "fast", "x", stream=True)
        self.assertEqual((w.headers["x-prism-provider"], w.headers["x-prism-fallback"]), ("beta/beta-small", "true"))


class ConcurrentAccountingTest(unittest.TestCase):
    def test_usage_totals_exact_under_concurrency(self):
        gw = make_gateway()
        barrier = threading.Barrier(40)

        def worker(i):
            barrier.wait()
            chat(gw, KEYS["research"], "fast", f"concurrent {i}")

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(40)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        usage = gw.usage(KEYS["research"], None, None)
        self.assertEqual((usage["requests"], usage["prompt_tokens"], usage["completion_tokens"]), (40, 200, 280))
        self.assertEqual(usage["cost_usd_exact"], "0.000198")  # 40 * 0.00000495
        self.assertEqual(usage["budget"]["spent_usd"], "0.000198", "monthly aggregate matches the log sum")


if __name__ == "__main__":
    unittest.main()
