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
