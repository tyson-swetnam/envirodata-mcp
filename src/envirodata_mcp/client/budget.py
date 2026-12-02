"""Per-tool-call request budget (design §3.1): estimate before I/O plus a hard counter.

The active budget for a tool call lives in a context variable, so the HTTP client counts
every request attempt (retries included) against the call that caused it. Catalog upkeep
runs with ``catalog_scope()`` and is counted separately, outside the budget.
"""

from __future__ import annotations

import contextlib
from collections.abc import Iterator
from contextvars import ContextVar
from dataclasses import dataclass

from .errors import BudgetExhausted, EnviroDataError

BUDGET_HINT = "reduce the number of layers or merge the AOI parts"


@dataclass
class RequestBudget:
    limit: int
    used: int = 0
    catalog_requests: int = 0

    def check_estimate(self, estimate: int, *, what: str = "this call") -> None:
        """Fail with ``too_large`` before any I/O when the estimate exceeds the remaining budget."""
        if estimate > self.limit - self.used:
            raise EnviroDataError(
                "too_large",
                f"{what} would need about {estimate} requests; the per-call budget is {self.limit}",
                hint=BUDGET_HINT,
                details={"estimated_requests": estimate, "budget": self.limit},
            )

    def remaining(self) -> int:
        return max(0, self.limit - self.used)

    def consume(self) -> None:
        if self.used >= self.limit:
            raise BudgetExhausted(self.limit)
        self.used += 1


_current: ContextVar[RequestBudget | None] = ContextVar("envirodata_budget", default=None)
_catalog: ContextVar[bool] = ContextVar("envirodata_catalog_scope", default=False)


def current_budget() -> RequestBudget | None:
    return _current.get()


@contextlib.contextmanager
def budget_scope(budget: RequestBudget) -> Iterator[RequestBudget]:
    token = _current.set(budget)
    try:
        yield budget
    finally:
        _current.reset(token)


@contextlib.contextmanager
def catalog_scope() -> Iterator[None]:
    token = _catalog.set(True)
    try:
        yield
    finally:
        _catalog.reset(token)


def count_request() -> None:
    """Called by the client once per request attempt."""
    b = _current.get()
    if b is None:
        return
    if _catalog.get():
        b.catalog_requests += 1
        return
    b.consume()
