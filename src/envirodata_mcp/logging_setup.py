"""Logging rules (design §2.2): stderr only; httpx/httpcore forced to WARNING."""

from __future__ import annotations

import logging
import sys

QUIET_LOGGERS = ("httpx", "httpcore", "hpack", "httpx2")


def force_quiet_http_loggers() -> None:
    """httpx logs the full request line at INFO (AOI coordinates, filter values): never allow it."""
    for name in QUIET_LOGGERS:
        lg = logging.getLogger(name)
        lg.setLevel(logging.WARNING)


def configure_logging(level: str = "INFO") -> None:
    root = logging.getLogger()
    handler = logging.StreamHandler(sys.stderr)  # stdout carries the stdio protocol
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    root.handlers[:] = [handler]
    root.setLevel(logging.WARNING)
    logging.getLogger("envirodata_mcp").setLevel(level)
    force_quiet_http_loggers()
