import threading
import unittest
from decimal import Decimal

from gateway.budget import BudgetGate
from gateway.config import Price, Tenant
from gateway.pricing import cost_pico, format_usd, usage_tokens
from gateway.ratelimit import SlidingWindowLimiter
from gateway.store import Store, iso, utc_now


class CostMathTest(unittest.TestCase):
    def test_cost_uses_input_and_output_prices_exactly(self):
        alpha_small = Price(Decimal("0.15"), Decimal("0.60"))
        # 12 * 0.15/1M + 25 * 0.60/1M = 0.0000168 USD
        self.assertEqual(cost_pico(alpha_small, 12, 25), 16_800_000)
        self.assertEqual(format_usd(cost_pico(alpha_small, 12, 25)), "0.0000168")

    def test_summing_many_costs_has_no_float_drift(self):
        beta_small = Price(Decimal("0.10"), Decimal("0.40"))
        total = sum(cost_pico(beta_small, 7, 13) for _ in range(100_000))
        self.assertEqual(format_usd(total), "0.59")

    def test_zero_and_format(self):
        self.assertEqual(format_usd(0), "0")
        self.assertEqual(format_usd(10 ** 12), "1")

    def test_usage_validation_rejects_missing_or_bogus_counts(self):
        self.assertEqual(usage_tokens({"prompt_tokens": 3, "completion_tokens": 4}), (3, 4))
        for bad in (None, {}, {"prompt_tokens": -1, "completion_tokens": 2}, {"prompt_tokens": "3", "completion_tokens": 1}):
            self.assertIsNone(usage_tokens(bad))


class RateLimiterTest(unittest.TestCase):
    def test_sliding_window_admits_limit_then_recovers(self):
        now = [1000.0]
        limiter = SlidingWindowLimiter(60, clock=lambda: now[0])
        self.assertTrue(all(limiter.try_acquire("k", 3)[0] for _ in range(3)))
        admitted, retry_after = limiter.try_acquire("k", 3)
        self.assertFalse(admitted)
        self.assertAlmostEqual(retry_after, 60.0)
        self.assertTrue(limiter.try_acquire("other", 3)[0], "limits are per key")
        now[0] += 60.01
        self.assertTrue(limiter.try_acquire("k", 3)[0])

    def test_no_over_admission_under_concurrency(self):
        limiter = SlidingWindowLimiter(60)
        barrier = threading.Barrier(50)
        results = []
        lock = threading.Lock()

        def worker():
            barrier.wait()
            ok = limiter.try_acquire("burst", 10)[0]
            with lock:
                results.append(ok)

        threads = [threading.Thread(target=worker) for _ in range(50)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(sum(results), 10)


class BudgetGateTest(unittest.TestCase):
    def setUp(self):
        self.store = Store(":memory:")
        self.tenant = Tenant("k", "team", Decimal("0.00001"), 60, None, ("fast",), False, 1.0)

    def _commit(self, cost):
        self.store.record_request({"request_id": f"r{cost}{id(object())}", "virtual_key": "k", "status": "ok",
                                   "http_status": 200, "cache": "miss", "billable": True, "cost_pico": cost,
                                   "prompt_tokens": 1, "completion_tokens": 1, "latency_ms": 1,
                                   "created_at": iso(utc_now())})

    def test_first_request_admitted_then_rejected_once_spent(self):
        d = BudgetGate(self.store).admit(self.tenant, estimate_pico=1)
        self.assertTrue(d.admitted)
        gate = BudgetGate(self.store)
        self._commit(10_200_000)  # $0.0000102 > $0.00001 budget
        self.assertFalse(gate.admit(self.tenant, estimate_pico=1).admitted)

    def test_concurrent_admission_is_bounded_by_reservations(self):
        gate = BudgetGate(self.store)
        barrier = threading.Barrier(20)
        admitted = []

        def worker():
            barrier.wait()
            admitted.append(gate.admit(self.tenant, estimate_pico=150_000_000).admitted)

        threads = [threading.Thread(target=worker) for _ in range(20)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(sum(admitted), 1, "the in-flight reservation blocks concurrent requests")

    def test_release_frees_reservation(self):
        gate = BudgetGate(self.store)
        d = gate.admit(self.tenant, estimate_pico=150_000_000)
        self.assertFalse(gate.admit(self.tenant, 1).admitted)
        gate.release(d.reservation)
        gate.release(d.reservation)  # idempotent
        self.assertTrue(gate.admit(self.tenant, 1).admitted)


if __name__ == "__main__":
    unittest.main()
