"""Cross-process request throttle (design §3.1).

The next free request slot is kept as a single timestamp in ``throttle.lock`` inside
``ENVIRODATA_CACHE_DIR``; it is read and advanced under an exclusive ``fcntl.flock``, so
every local server process (one per client session/window) shares one ~1 req/s budget.
If ``flock`` is not available, or the directory cannot be written, the throttle falls back
to a per-process slot and logs a warning.
"""

from __future__ import annotations

import asyncio
import logging
import os
import time
from collections.abc import Awaitable, Callable
from pathlib import Path

try:  # POSIX only
    import fcntl
except ImportError:  # pragma: no cover - non-POSIX
    fcntl = None  # type: ignore[assignment]

log = logging.getLogger("envirodata_mcp.throttle")

LOCK_NAME = "throttle.lock"
# The file holds "<next_free> <writer_clock>". A backwards clock jump is detected from the
# writer's clock. Independently, a slot further ahead than _MAX_QUEUE reservations at the
# slowest permitted rate (ENVIRODATA_RATE_LIMIT_RPS >= 0.05, i.e. 20 s apart) is treated as
# corrupt. The bound uses the slowest rate because processes may run at different rates, and
# normal queueing at a low rate must never trigger a reset (which would burst).
_MAX_AHEAD_S = 120.0
_MAX_QUEUE = 64
_SLOWEST_INTERVAL_S = 20.0
_CLOCK_SLACK_S = 5.0


class Throttle:
    def __init__(
        self,
        rps: float,
        cache_dir: Path | None,
        *,
        clock: Callable[[], float] = time.time,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        if rps <= 0:
            raise ValueError("rps must be positive")
        self.interval = 1.0 / min(rps, 1.0)
        self.max_ahead = max(_MAX_AHEAD_S, _MAX_QUEUE * max(self.interval, _SLOWEST_INTERVAL_S))
        self._clock = clock
        self._sleep = sleep
        self._lock = asyncio.Lock()
        self._local_next = 0.0
        self.shared = False
        self._path: Path | None = None
        if cache_dir is not None and fcntl is not None:
            try:
                cache_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
                path = cache_dir / LOCK_NAME
                fd = os.open(path, os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
                os.close(fd)
                self._path = path
                self.shared = True
            except OSError:
                log.warning("throttle: cache directory not writable; using a per-process throttle")
        else:
            log.warning("throttle: file locking unavailable; using a per-process throttle")

    def _reserve_shared(self, now: float) -> float:
        assert self._path is not None and fcntl is not None
        fd = os.open(self._path, os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            try:
                os.lseek(fd, 0, os.SEEK_SET)
                raw = os.read(fd, 128).decode("ascii", "replace").split()
                try:
                    next_free = float(raw[0]) if raw else 0.0
                    written_at = float(raw[1]) if len(raw) > 1 else None
                except ValueError:
                    next_free, written_at = 0.0, None
                if next_free != next_free or next_free > now + self.max_ahead:
                    next_free = 0.0  # corrupt
                elif written_at is not None and written_at > now + _CLOCK_SLACK_S:
                    next_free = 0.0  # the clock went backwards since the last writer
                slot = max(now, next_free)
                data = f"{slot + self.interval:.6f} {now:.6f}".encode("ascii")
                os.lseek(fd, 0, os.SEEK_SET)
                os.ftruncate(fd, 0)
                os.write(fd, data)
            finally:
                fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)
        return slot

    def _reserve_local(self, now: float) -> float:
        slot = max(now, self._local_next)
        self._local_next = slot + self.interval
        return slot

    def reserve(self) -> float:
        """Reserve the next slot; return the number of seconds to wait for it."""
        now = self._clock()
        if self.shared:
            try:
                slot = self._reserve_shared(now)
            except OSError:
                log.warning("throttle: lock file failed; falling back to a per-process throttle")
                self.shared = False
                slot = self._reserve_local(now)
        else:
            slot = self._reserve_local(now)
        return max(0.0, slot - now)

    async def acquire(self) -> None:
        async with self._lock:
            wait = self.reserve()
        if wait > 0:
            await self._sleep(wait)


class NullThrottle:
    """For tests that do not exercise the throttle."""

    shared = False
    interval = 0.0

    def reserve(self) -> float:
        return 0.0

    async def acquire(self) -> None:
        return None
