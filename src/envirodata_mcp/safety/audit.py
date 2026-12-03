"""Optional append-only audit log of write calls (design §2.5 "Optional audit log"; M3).

``ENVIRODATA_AUDIT_LOG=<path>`` turns it on. One JSON object per line, with exactly these fields:

- ``ts``: the UTC time of the entry (ISO-8601, seconds);
- ``tool``: the write tool's name;
- ``endpoint_template``: the allowlist template of the state-changing request (never a filled-in
  path or a query string);
- ``ids``: the resulting ids (for example a saved map's ``id`` and ``uuid``, a ``job_id``, a
  ``project_id``), only integers and short ``[A-Za-z0-9_-]`` tokens;
- ``outcome``: ``ok``, or the error code (``outcome_unknown``, ``forbidden``, ...).

It never contains payload geometry, data rows, names, titles, descriptions, previews, usernames,
emails, cookies or credentials: the fields above are validated, and anything else is dropped.

The file is opened for every entry with ``O_WRONLY|O_APPEND|O_CREAT|O_NOFOLLOW`` and mode 0600 (it
is created by this process; an existing file keeps its mode, and a warning is logged once if it is
readable by group or others). Failing to write the log never breaks the tool: a warning (with the
exception type only, never the path or the entry) is logged instead.
"""

from __future__ import annotations

import json
import logging
import os
import re
import stat
import time
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from ..client.allowlist import ENTRIES
from ..client.errors import ERROR_CODES

log = logging.getLogger("envirodata_mcp.audit")

AUDIT_FIELDS = ("ts", "tool", "endpoint_template", "ids", "outcome")
_TOOL_RE = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
_ID_KEY_RE = re.compile(r"^[a-z][a-z0-9_]{0,39}$")
_ID_TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_TEMPLATES = frozenset(e.template for e in ENTRIES if e.tier == "writes")
MAX_IDS = 10


def _clean_ids(ids: Mapping[str, Any] | None) -> dict[str, int | str]:
    out: dict[str, int | str] = {}
    for key, value in (ids or {}).items():
        if len(out) >= MAX_IDS or not isinstance(key, str) or not _ID_KEY_RE.match(key):
            continue
        if isinstance(value, bool):
            continue
        int_ok = isinstance(value, int) and 0 <= value < 10**12
        if int_ok or (isinstance(value, str) and _ID_TOKEN_RE.match(value)):
            out[key] = value
    return out


class AuditLog:
    def __init__(self, path: Path | None, *, clock: Callable[[], float] = time.time) -> None:
        self.path = path
        self._clock = clock
        self._warned_mode = False

    @property
    def enabled(self) -> bool:
        return self.path is not None

    def entry(self, *, tool: str, endpoint_template: str, ids: Mapping[str, Any] | None,
              outcome: str) -> dict[str, Any]:
        """The validated entry (exposed for tests)."""
        return {
            "ts": datetime.fromtimestamp(self._clock(), tz=UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "tool": tool if _TOOL_RE.match(tool or "") else "unknown",
            "endpoint_template": endpoint_template if endpoint_template in _TEMPLATES else "unknown",
            "ids": _clean_ids(ids),
            "outcome": outcome if outcome == "ok" or outcome in ERROR_CODES else "error",
        }

    def record(self, *, tool: str, endpoint_template: str, ids: Mapping[str, Any] | None = None,
               outcome: str) -> None:
        """Append one entry; never raises."""
        if self.path is None:
            return
        try:
            line = json.dumps(self.entry(tool=tool, endpoint_template=endpoint_template, ids=ids, outcome=outcome),
                              sort_keys=True, separators=(",", ":")) + "\n"
            self._append(line.encode("utf-8"))
        except Exception as exc:  # noqa: BLE001 - the audit log must never break a tool call
            log.warning("audit log entry could not be written (%s)", type(exc).__name__)

    def _append(self, data: bytes) -> None:
        assert self.path is not None
        parent = self.path.parent
        if not parent.exists():
            parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        flags = os.O_WRONLY | os.O_APPEND | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
        fd = os.open(self.path, flags, 0o600)
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode):
                raise OSError("the audit log path is not a regular file")
            if st.st_mode & 0o077 and not self._warned_mode:
                self._warned_mode = True
                log.warning("the audit log file is readable by other users; chmod 600 it")
            view = memoryview(data)
            while view:
                n = os.write(fd, view)
                view = view[n:]
        finally:
            os.close(fd)
