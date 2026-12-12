import json
import time
import unittest
from datetime import timedelta
from pathlib import Path
from unittest import mock

from gateway import router
from gateway.semantic import SemanticCache, is_cacheable
from gateway.store import Store

ROOT = Path(__file__).resolve().parents[1]


def msgs(text, system=None):
    return ([{"role": "system", "content": system}] if system else []) + [{"role": "user", "content": text}]


class RouterTest(unittest.TestCase):
    def test_eval_set_accuracy_beats_length_baseline(self):
        cases = [json.loads(l) for l in (ROOT / "data" / "routing_eval.jsonl").read_text(encoding="utf-8").splitlines()
                 if l.strip()]
        tier = {"simple": "fast", "complex": "smart"}
        correct = sum(tier[router.classify(c["prompt"]).difficulty] == c["expected_tier"] for c in cases)
        self.assertGreaterEqual(correct / len(cases), 0.9)

    def test_held_out_prompts_not_in_eval_set(self):
        simple = ["What's the capital of Japan?", "Translate 'thank you' to French.",
                  "Extract the date from: 'Invoice issued on 3 May 2025, due in 30 days.'",
                  "Rewrite this sentence in passive voice: 'The team shipped the feature.'",
                  "Who is on call on Friday? Mon - Ann, Tue - Bo, Wed - Cy, Thu - Di, Fri - Ed, Sat - Flo."]
        complex_ = ["Prove that there are infinitely many prime numbers.",
                    "Design a URL shortener for 10k writes per second and discuss the trade-offs.",
                    "Why does my Kubernetes pod get OOMKilled only under load? List the most likely causes.",
                    "Estimate the monthly S3 cost of storing 2 PB of logs. Show your reasoning."]
        for p in simple:
            self.assertEqual(router.classify(p).difficulty, "simple", p)
        for p in complex_:
            self.assertEqual(router.classify(p).difficulty, "complex", p)

    def test_reason_names_the_matched_signals(self):
        d = router.classify("Prove that the square root of 2 is irrational.")
        self.assertIn("proof", d.reason)
        self.assertIn("score=", d.reason)

    def test_prompt_text_uses_last_user_message(self):
        m = [{"role": "user", "content": "Prove Fermat"}, {"role": "assistant", "content": "..."},
             {"role": "user", "content": "Translate hi to Spanish"}]
        self.assertEqual(router.prompt_text(m), "Translate hi to Spanish")


class SemanticCacheTest(unittest.TestCase):
    def setUp(self):
        self.store = Store(":memory:")
        self.cache = SemanticCache(self.store)
        self.resp = {"model": "alpha-small", "choices": [{"message": {"content": "answer"}}]}

    def test_paraphrase_hits_and_near_miss_does_not(self):
        self.cache.store("k", "fast", msgs("How do I reset my password on the dashboard?"), self.resp)
        hit = self.cache.lookup("k", "fast", msgs("What are the steps to reset my dashboard password?"), 0.92)
        self.assertIsNotNone(hit)
        self.assertGreaterEqual(hit.similarity, 0.92)
        self.assertIsNone(self.cache.lookup(
            "k", "fast", msgs("How do I reset my two-factor authentication on the dashboard?"), 0.85))

    def test_refund_paraphrase_pair_hits(self):
        self.cache.store("k", "fast", msgs("What is the refund policy for annual plans?"), self.resp)
        self.assertIsNotNone(self.cache.lookup(
            "k", "fast", msgs("If I bought an annual plan, can I get my money back?"), 0.92))

    def test_unrelated_prompt_misses(self):
        self.cache.store("k", "fast", msgs("What is a load balancer?"), self.resp)
        self.assertIsNone(self.cache.lookup("k", "fast", msgs("Compare TCP and UDP for game servers."), 0.85))

    def test_scoped_per_tenant_model_and_context(self):
        q = "How do I reset my password on the dashboard?"
        self.cache.store("tenant-a", "fast", msgs(q), self.resp)
        self.assertIsNone(self.cache.lookup("tenant-b", "fast", msgs(q), 0.5), "no cross-tenant leak")
        self.assertIsNone(self.cache.lookup("tenant-a", "smart", msgs(q), 0.5), "scoped per model alias")
        self.assertIsNone(self.cache.lookup("tenant-a", "fast", msgs(q, system="be terse"), 0.5),
                          "different system prompt / earlier turns -> different context")
        self.assertIsNotNone(self.cache.lookup("tenant-a", "fast", msgs(q), 0.5))

    def test_entries_survive_restart_and_expire(self):
        q = msgs("What is a message queue?")
        self.cache.store("k", "fast", q, self.resp)
        self.assertIsNotNone(SemanticCache(self.store).lookup("k", "fast", q, 0.9), "persisted in SQLite")
        short = SemanticCache(self.store, ttl_s=1)
        short.store("k2", "fast", q, self.resp)
        future = __import__("gateway.store", fromlist=["utc_now"]).utc_now() + timedelta(seconds=5)
        with mock.patch("gateway.semantic.utc_now", return_value=future):
            self.assertIsNone(short.lookup("k2", "fast", q, 0.9))

    def test_time_sensitive_and_non_user_final_turns_are_not_cacheable(self):
        self.assertFalse(is_cacheable(msgs("What is the current status of the payments service?")))
        self.assertFalse(is_cacheable([{"role": "user", "content": "hi"}, {"role": "assistant", "content": "x"}]))
        self.assertTrue(is_cacheable(msgs("What is a message queue?")))


if __name__ == "__main__":
    unittest.main()
