"""stdio entry point: load config (process env only), log to stderr, report tiers, serve."""

from __future__ import annotations

import sys

from .config import ConfigError, load_settings, startup_report
from .logging_setup import configure_logging, force_quiet_http_loggers


def main() -> int:
    try:
        settings = load_settings()
    except ConfigError as exc:
        print(f"envirodata-mcp: configuration error: {exc}", file=sys.stderr)
        return 2
    configure_logging(settings.log_level)
    print(startup_report(settings), file=sys.stderr, flush=True)

    from .server import build_server

    server = build_server(settings)
    # MCPServer may configure logging itself; re-apply our rules afterwards.
    force_quiet_http_loggers()
    server.run("stdio")
    return 0


if __name__ == "__main__":
    sys.exit(main())
