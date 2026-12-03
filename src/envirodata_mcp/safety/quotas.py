"""Local save quota for ``download_layer(mode="save")`` (design §2.5 "Local quotas", §10.1).

At most 10 save-mode downloads per rolling hour.

- **Shared across local processes** (stricter than the design's "per process"): every MCP
  client window starts its own server process, and a per-process quota would multiply the
  limit. The start times of recent saves are kept in ``save_quota.json`` inside
  ``ENVIRODATA_CACHE_DIR``, read and rewritten under an exclusive ``fcntl.flock``, like
  ``client/throttle.py``. If locking is unavailable or the directory cannot be written, the
  quota falls back to a per-process list and logs a warning.
- **A failing lock file never resets the count.** The process keeps a copy of the stamps from
  its last good read of the shared file. If one attempt cannot use the file (a transient
  ``OSError``), that attempt is counted against this copy, and the next attempt tries the
  shared file again, merging in the saves counted while it was unavailable.
- **What counts: every attempt that sends the download request**, successful or not. Each
  attempt makes the site generate the whole statewide export (eval §4.6), so failures such as
  ``too_large`` or a cancelled download still cost the site the same work. Calls refused before
  any request (validation, blocked layers, the quota itself) do not count.
- The file holds only timestamps: no layer ids, paths or user data.
"""

from __future__ import annotations

import json
import logging
import math
import os
import time
from collections import Counter
from collections.abc import Callable
from pathlib import Path

try:  # POSIX only
    import fcntl
except ImportError:  # pragma: no cover - non-POSIX
    fcntl = None  # type: ignore[assignment]

from ..client.errors import EnviroDataError

log = logging.getLogger("envirodata_mcp.quota")

QUOTA_NAME = "save_quota.json"
SAVE_LIMIT = 10
WINDOW_S = 3600.0
_CLOCK_SLACK_S = 60.0
_MAX_FILE = 64 * 1024
QUOTA_HINT = 'wait and try again later, or use mode="link" to get the download link instead'


class SaveQuota:
    def __init__(
        self,
        cache_dir: Path | None,
        *,
        limit: int = SAVE_LIMIT,
        window_s: float = WINDOW_S,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.limit = limit
        self.window_s = window_s
        self._clock = clock
        # Per-process stamps; in shared mode, the last good copy of the shared file plus any saves
        # counted while the file could not be used.
        self._local: list[float] = []
        self.shared = False
        self._path: Path | None = None
        if cache_dir is not None and fcntl is not None:
            try:
                cache_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
                path = cache_dir / QUOTA_NAME
                fd = os.open(path, os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
                os.close(fd)
                self._path = path
                self.shared = True
            except OSError:
                log.warning("save quota: cache directory not writable; using a per-process quota")
        else:
            log.warning("save quota: file locking unavailable; using a per-process quota")

    def _prune(self, stamps: list[float], now: float) -> list[float]:
        # Stamps from the future (the clock went backwards, or a corrupt file) are dropped.
        return sorted(t for t in stamps if now - self.window_s < t <= now + _CLOCK_SLACK_S)

    def _take(self, stamps: list[float], now: float) -> list[float]:
        stamps = self._prune(stamps, now)
        if len(stamps) >= self.limit:
            retry_after = max(1, math.ceil(stamps[0] + self.window_s - now))
            raise EnviroDataError(
                "local_quota_exceeded",
                f"at most {self.limit} save-mode downloads per hour on this computer",
                hint=QUOTA_HINT,
                details={"limit": self.limit, "window_s": int(self.window_s), "retry_after_s": retry_after},
            )
        stamps.append(now)
        return stamps

    def _take_shared(self, now: float) -> list[float]:
        """Record one save in the shared file; return the stamps written."""
        assert self._path is not None and fcntl is not None
        fd = os.open(self._path, os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            self.shared = True
            try:
                os.lseek(fd, 0, os.SEEK_SET)
                # Plus the saves this process counted while the file was unavailable (and its last copy).
                stamps = self._prune(_merge(_parse(os.read(fd, _MAX_FILE)), self._local), now)
                self._local = list(stamps)  # kept even if this save is refused
                stamps = self._take(stamps, now)
                out = json.dumps({"saves": stamps}).encode("utf-8")
                os.lseek(fd, 0, os.SEEK_SET)
                os.ftruncate(fd, 0)
                os.write(fd, out)
            finally:
                fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)
        return stamps

    def _peek_shared(self) -> list[float]:
        """The shared stamps read without the lock (best effort, for the fallback only)."""
        assert self._path is not None
        try:
            fd = os.open(self._path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
            try:
                return _parse(os.read(fd, _MAX_FILE))
            finally:
                os.close(fd)
        except OSError:
            return []

    def take(self) -> None:
        """Record one save attempt now, or raise ``local_quota_exceeded`` (nothing recorded)."""
        now = self._clock()
        if self._path is not None:
            try:
                self._local = self._take_shared(now)
                return
            except OSError:
                # Not latched: the next attempt retries the shared file. This one counts against
                # the last known shared stamps, so the process never starts again from zero.
                log.warning("save quota: lock file failed; counting this save per process")
                self.shared = False
                self._local = _merge(self._local, self._peek_shared())
        self._local = self._take(self._local, now)


def _merge(a: list[float], b: list[float]) -> list[float]:
    """Multiset union (two saves can share a timestamp): each value as often as in either list."""
    return sorted((Counter(a) | Counter(b)).elements())


def _parse(raw: bytes) -> list[float]:
    """Stamps from the quota file's bytes ([] if empty or corrupt: start again)."""
    try:
        data = json.loads(raw.decode("utf-8")) if raw.strip() else {}
        return [float(t) for t in data.get("saves", []) if isinstance(t, int | float)]
    except (ValueError, AttributeError, TypeError):
        return []


# ---------------------------------------------------------------------------------------------
# Report jobs (design §2.5 "Local quotas", §7.1, §10.1): at most 1 running and 5 started per
# rolling hour, per process (as the design says; report jobs are tied to the process anyway,
# because get_report_job only follows jobs this process created).
# ---------------------------------------------------------------------------------------------
REPORT_RUNNING_LIMIT = 1
REPORT_HOURLY_LIMIT = 5
# A job is treated as running locally until it is finished, or at most until the 15-minute polling
# ceiling from its creation has passed (design §10.3), so a job whose outcome is unknown cannot
# block report generation for the rest of the process.
REPORT_JOB_CEILING_S = 900.0
REPORT_RUNNING_HINT = "wait for the running report job to finish (follow it with get_report_job), then try again"
REPORT_HOURLY_HINT = "wait and try again later; at most 5 report jobs can be started per hour"


class ReportJobQuota:
    """Per-process quota for server report jobs.

    - :meth:`check` raises ``local_quota_exceeded`` without recording anything (previews).
    - :meth:`start` records one job start, just before the generate request is sent, and returns a
      slot id. Every attempt that sends the request counts toward the hourly limit, whatever its
      outcome (the site may have started the job).
    - :meth:`finish` frees the running slot (the job is done or failed, or the request was refused
      before the site acted). Running slots also expire after ``REPORT_JOB_CEILING_S``.
    """

    def __init__(
        self,
        *,
        running_limit: int = REPORT_RUNNING_LIMIT,
        hourly_limit: int = REPORT_HOURLY_LIMIT,
        window_s: float = WINDOW_S,
        ceiling_s: float = REPORT_JOB_CEILING_S,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.running_limit = running_limit
        self.hourly_limit = hourly_limit
        self.window_s = window_s
        self.ceiling_s = ceiling_s
        self._clock = clock
        self._starts: list[float] = []
        self._running: dict[int, float] = {}
        self._next_slot = 1

    def _prune(self, now: float) -> None:
        self._starts = [t for t in self._starts if now - self.window_s < t <= now]
        self._running = {k: t for k, t in self._running.items() if now - t < self.ceiling_s}

    @property
    def running(self) -> int:
        self._prune(self._clock())
        return len(self._running)

    def check(self) -> None:
        """Raise ``local_quota_exceeded`` if a new job could not start now (nothing is recorded)."""
        now = self._clock()
        self._prune(now)
        if len(self._running) >= self.running_limit:
            oldest = min(self._running.values())
            raise EnviroDataError(
                "local_quota_exceeded",
                f"at most {self.running_limit} report job can run at a time from this server process",
                hint=REPORT_RUNNING_HINT,
                details={"limit": self.running_limit, "kind": "running",
                         "retry_after_s": max(1, math.ceil(oldest + self.ceiling_s - now))},
            )
        if len(self._starts) >= self.hourly_limit:
            first = self._starts[0] if self._starts else now
            raise EnviroDataError(
                "local_quota_exceeded",
                f"at most {self.hourly_limit} report jobs can be started per hour from this server process",
                hint=REPORT_HOURLY_HINT,
                details={"limit": self.hourly_limit, "kind": "hourly", "window_s": int(self.window_s),
                         "retry_after_s": max(1, math.ceil(first + self.window_s - now))},
            )

    def start(self) -> int:
        """Record a job start now (or raise ``local_quota_exceeded``); returns the running slot."""
        self.check()
        now = self._clock()
        self._starts.append(now)
        slot = self._next_slot
        self._next_slot += 1
        self._running[slot] = now
        return slot

    def finish(self, slot: int | None) -> None:
        """Free a running slot (unknown or already freed slots are ignored)."""
        if slot is not None:
            self._running.pop(slot, None)
