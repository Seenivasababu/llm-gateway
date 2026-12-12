"""Monthly budget admission with in-flight reservations.

Admission is atomic: under one lock we read the committed month spend (one
indexed row, not a log scan) plus the cost *reserved* by requests still in
flight, admit only while that total is below the budget, and reserve an
estimate for the new request. The reservation is released after the real
cost has been committed, so a request is never invisible to the gate.

Overshoot bound: a request is admitted whenever any headroom remains, so the
month can overshoot the budget by at most the actual cost of the requests
admitted while headroom remained (in practice: the last request, plus any
concurrent request whose estimate under-shot its real cost, e.g. long streams).
"""
from __future__ import annotations

import threading
from dataclasses import dataclass
from typing import Dict

from .pricing import usd_to_pico
from .config import Tenant
from .store import Store, month_of, utc_now


@dataclass
class Reservation:
    key: str
    amount_pico: int
    released: bool = False


@dataclass
class BudgetDecision:
    admitted: bool
    spent_pico: int
    reserved_pico: int
    budget_pico: int
    reservation: Reservation = None


class BudgetGate:
    def __init__(self, store: Store):
        self._store = store
        self._lock = threading.Lock()
        self._reserved: Dict[str, int] = {}

    def admit(self, tenant: Tenant, estimate_pico: int) -> BudgetDecision:
        budget = usd_to_pico(tenant.monthly_budget_usd)
        with self._lock:
            spent = self._store.month_spend_pico(tenant.virtual_key, month_of(utc_now()))
            reserved = self._reserved.get(tenant.virtual_key, 0)
            if spent + reserved >= budget:
                return BudgetDecision(False, spent, reserved, budget)
            self._reserved[tenant.virtual_key] = reserved + estimate_pico
            return BudgetDecision(True, spent, reserved, budget,
                                  Reservation(tenant.virtual_key, estimate_pico))

    def release(self, reservation: Reservation) -> None:
        if reservation is None or reservation.released:
            return
        with self._lock:
            reservation.released = True
            left = self._reserved.get(reservation.key, 0) - reservation.amount_pico
            if left > 0:
                self._reserved[reservation.key] = left
            else:
                self._reserved.pop(reservation.key, None)
