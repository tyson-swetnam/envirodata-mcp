"""Retries for safe requests only (design §3.1, §10.2).

Retried: connection errors, read timeouts, 502/503/504, for GETs and the read-only-in-effect
POSTs (/ogc/identify, /ogc/geometry/{table}). Never retried: any 4xx, a deterministic 500,
or any state-changing request. Up to 2 retries with 2 s then 5 s backoff plus jitter.
"""

from __future__ import annotations

import random
from collections.abc import Awaitable, Callable
from typing import TypeVar

from .errors import EnviroDataError

T = TypeVar("T")

BACKOFF_S = (2.0, 5.0)
SAFE_POSTS = frozenset({"/ogc/identify", "/ogc/geometry/{table}"})


def is_safe(method: str, template: str) -> bool:
    method = method.upper()
    return method == "GET" or (method == "POST" and template in SAFE_POSTS)


async def with_retries(
    attempt: Callable[[], Awaitable[T]],
    *,
    safe: bool,
    sleep: Callable[[float], Awaitable[None]],
    backoff: tuple[float, ...] = BACKOFF_S,
    jitter: Callable[[], float] = lambda: random.uniform(0.0, 0.5),
) -> T:
    tries = 0
    while True:
        try:
            return await attempt()
        except EnviroDataError as err:
            if not safe or not err.retryable or tries >= len(backoff):
                raise
            delay = backoff[tries] + jitter()
            tries += 1
            await sleep(delay)
