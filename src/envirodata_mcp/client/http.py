"""EnviroDataClient: the only component that talks to the site (design §3.1).

- One ``httpx.AsyncClient`` on the fixed origin, HTTP/1.1, at most 2 connections, gzip.
- ``follow_redirects=False`` on every request; 3xx goes to the error normalizer.
- Every request is checked against the allowlist (and deny-list) before any I/O.
- Cross-process throttle, per-call request budget, retries for safe requests only.
- Logging: method + path template + status + latency + per-call request count only.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable, Mapping
from typing import Any
from urllib.parse import parse_qs, quote, urlencode, urlsplit

import httpx

from .. import PRODUCTION_ORIGIN, __version__
from ..config import Settings
from ..logging_setup import force_quiet_http_loggers
from .allowlist import Match, check_request
from .budget import count_request, current_budget
from .errors import EnviroDataError, Expect, normalize
from .retry import is_safe, with_retries
from .throttle import NullThrottle, Throttle

log = logging.getLogger("envirodata_mcp.http")

USER_AGENT = f"envirodata-mcp/{__version__} (per-user MCP proxy)"
CONNECT_TIMEOUT_S = 10.0
LOGIN_READ_TIMEOUT_S = 45.0
SITE_HOST = urlsplit(PRODUCTION_ORIGIN).hostname


def encode_query(params: Mapping[str, Any] | None) -> str:
    """Canonical query encoding used for sending *and* for request-line budgeting."""
    if not params:
        return ""
    items = [(k, v) for k, v in params.items() if v is not None]
    return urlencode(items, quote_via=quote, safe="")


def request_line_length(method: str, path: str, params: Mapping[str, Any] | None) -> int:
    qs = encode_query(params)
    target = path + ("?" + qs if qs else "")
    return len(f"{method.upper()} {target} HTTP/1.1".encode())


def login_url(settings: Settings) -> str:
    """Build the login URL. Credentials are only ever sent to the production origin."""
    if settings.testing or settings.origin != PRODUCTION_ORIGIN:
        raise EnviroDataError("forbidden_by_policy", "login is only permitted against the production origin")
    return PRODUCTION_ORIGIN + "/auth/login"


def safe_site_url(url: str, origin: str, *, enabled_tiers: frozenset[str] = frozenset({"public"})) -> str:
    """Accept only URLs on the site origin whose path passes the allowlist (and deny-list);
    rewrite http:// to https://. Anything else raises ``unsafe_url`` (or the allowlist's
    ``forbidden_by_policy``). For URLs taken from server output (design §2.4)."""
    try:
        parts = urlsplit(url)
        o = urlsplit(origin)
        port, o_port = parts.port, o.port
        host, o_host = parts.hostname, o.hostname
    except ValueError as exc:
        raise EnviroDataError("unsafe_url", "malformed URL") from exc
    if parts.username or parts.password:
        raise EnviroDataError("unsafe_url", "URL carries credentials")
    host_ok = host == o_host and (port or 443) == (o_port or 443)
    if parts.scheme == "http" and host == SITE_HOST and o_host == SITE_HOST and port is None:
        host_ok = True
    if not host_ok or parts.scheme not in ("http", "https"):
        raise EnviroDataError("unsafe_url", "URL is not on the EnviroData-NM origin")
    path = parts.path or "/"
    query = {k: v[0] for k, v in parse_qs(parts.query, keep_blank_values=True).items()}
    try:
        check_request("GET", path, query, enabled_tiers=enabled_tiers)
    except EnviroDataError as err:
        if err.code == "forbidden_by_policy":
            raise
        raise EnviroDataError("unsafe_url", "URL path is not permitted") from None
    rebuilt = origin + path
    if parts.query:
        rebuilt += "?" + parts.query
    return rebuilt


class EnviroDataClient:
    def __init__(
        self,
        settings: Settings,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        throttle: Throttle | NullThrottle | None = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        enabled_tiers: frozenset[str] = frozenset({"public"}),
        known_table: Callable[[str], bool] | None = None,
    ) -> None:
        force_quiet_http_loggers()
        self.settings = settings
        self.origin = settings.origin
        self._sleep = sleep
        self.enabled_tiers = enabled_tiers
        self.known_table = known_table
        self.throttle = throttle if throttle is not None else Throttle(settings.rate_limit_rps, settings.cache_dir)
        self._http = httpx.AsyncClient(
            base_url=self.origin,
            follow_redirects=False,
            http2=False,
            limits=httpx.Limits(max_connections=2, max_keepalive_connections=2),
            timeout=httpx.Timeout(connect=CONNECT_TIMEOUT_S, read=settings.timeout_s, write=30.0, pool=60.0),
            headers={"User-Agent": USER_AGENT, "Accept-Encoding": "gzip"},
            transport=transport,
        )

    async def aclose(self) -> None:
        await self._http.aclose()

    def check(self, method: str, path: str, params: Mapping[str, Any] | None = None) -> Match:
        query = {k: str(v) for k, v in (params or {}).items() if v is not None}
        return check_request(
            method, path, query, enabled_tiers=self.enabled_tiers, known_table=self.known_table
        )

    def url_for(self, path: str, params: Mapping[str, Any] | None = None) -> str:
        """Build an absolute, allowlisted GET URL (used for links such as downloads)."""
        self.check("GET", path, params)
        qs = encode_query(params)
        return self.origin + path + ("?" + qs if qs else "")

    async def request(
        self,
        method: str,
        path: str,
        *,
        params: Mapping[str, Any] | None = None,
        json_body: Any = None,
        expect: Expect = "json",
    ) -> Any:
        match = self.check(method, path, params)
        template = match.template
        safe = is_safe(method, template)
        qs = encode_query(params)
        url = path + ("?" + qs if qs else "")
        download_route = template.startswith("/data/download/")

        async def attempt() -> Any:
            count_request()
            await self.throttle.acquire()
            t0 = time.monotonic()
            try:
                resp = await self._http.request(
                    method.upper(), url, json=json_body
                )
            except httpx.TimeoutException:
                self._log(method, template, "timeout", t0)
                if not safe:
                    raise EnviroDataError(
                        "outcome_unknown", "the site did not answer in time", endpoint_template=template
                    ) from None
                # "from None": the original exception's repr can carry the request URL.
                raise EnviroDataError(
                    "timeout", "the site did not answer in time", endpoint_template=template, retryable=True
                ) from None
            except httpx.TransportError:
                self._log(method, template, "connection-error", t0)
                raise EnviroDataError(
                    "unavailable", "could not connect to the site", endpoint_template=template, retryable=True
                ) from None
            self._log(method, template, resp.status_code, t0)
            # Public tools stay anonymous: cookies the site sets (e.g. on redirects) are not kept.
            self._http.cookies.clear()
            return normalize(resp, expect=expect, endpoint_template=template, download_route=download_route)

        return await with_retries(attempt, safe=safe, sleep=self._sleep)

    async def get_json(self, path: str, params: Mapping[str, Any] | None = None) -> Any:
        return await self.request("GET", path, params=params, expect="json")

    async def get_text(self, path: str, params: Mapping[str, Any] | None = None) -> str:
        return await self.request("GET", path, params=params, expect="html")

    async def post_json(self, path: str, body: Any) -> Any:
        return await self.request("POST", path, json_body=body, expect="json")

    def _log(self, method: str, template: str, status: Any, t0: float) -> None:
        b = current_budget()
        n = b.used + b.catalog_requests if b else 0
        log.info("%s %s %s %.2fs req=%d", method.upper(), template, status, time.monotonic() - t0, n)
