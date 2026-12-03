"""EnviroDataClient: the only component that talks to the site (design §3.1).

- One ``httpx.AsyncClient`` on the fixed origin, HTTP/1.1, at most 2 connections, gzip.
- ``follow_redirects=False`` on every request; 3xx goes to the error normalizer.
- Every request is checked against the allowlist (and deny-list) before any I/O.
- Cross-process throttle, per-call request budget, retries for safe requests only.
- Logging: method + path template + status + latency + per-call request count only.
- Ordinary responses are read as a stream up to a per-template decoded-size cap
  (``BODY_CAPS``); past it the request fails with ``too_large``.
- Downloads are streamed (``stream_get``): 30 s per chunk read, 10 min in total (design §3.1,
  §10.2). Only the request up to the response headers is retried; once the body is being
  read nothing is retried, so no partial file is ever resumed or rewritten.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from contextlib import asynccontextmanager
from typing import Any
from urllib.parse import parse_qs, quote, urlencode, urlsplit

import anyio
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
# Download timeouts (design §3.1 "Timeouts", §10.2). Read at call time so tests can lower them.
DOWNLOAD_CHUNK_TIMEOUT_S = 30.0
DOWNLOAD_TOTAL_TIMEOUT_S = 600.0
DOWNLOAD_CHUNK_BYTES = 64 * 1024
# Error bodies of streamed requests are read up to this size only (the 403 page is 124 bytes).
ERROR_BODY_CAP = 64 * 1024
# Decoded-body caps for ordinary requests (design §10.1). The body is read as a stream and the
# request fails once the cap is passed, so a huge or gzip-bombed answer never sits in memory
# whole before the parsers' own guards (vertex counts, PNG size checks) can run.
DEFAULT_BODY_CAP = 64 * 1024 * 1024
BODY_CAPS = {
    "/ogc/geometry/{table}": 64 * 1024 * 1024,
    "/ogc/wms/{table}": 32 * 1024 * 1024,  # a 2048x2048 RGBA PNG is at most ~16 MB, plus margin
}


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


class StreamedResponse:
    """A 2xx response whose body has not been read yet (``EnviroDataClient.stream_get``).

    ``read_chunk`` enforces the per-chunk and total download timeouts and turns transport
    failures into ``EnviroDataError``; nothing is retried once the body is being read.
    """

    def __init__(self, resp: httpx.Response, template: str, *, deadline: float, chunk_timeout_s: float,
                 total_timeout_s: float) -> None:
        self._resp = resp
        self._iter: AsyncIterator[bytes] | None = None
        self.template = template
        self.status = resp.status_code
        self.headers = resp.headers
        self._deadline = deadline
        self._chunk_timeout_s = chunk_timeout_s
        self._total_timeout_s = total_timeout_s

    @property
    def content_type(self) -> str:
        """The media type, lower-cased and without parameters ("" when missing)."""
        ct = self.headers.get("content-type") or ""
        return ct.split(";")[0].strip().lower()

    @property
    def content_length(self) -> int | None:
        raw = (self.headers.get("content-length") or "").strip()
        if not raw.isdigit() or len(raw) > 15:
            return None
        return int(raw)

    @property
    def content_disposition(self) -> str | None:
        return self.headers.get("content-disposition")

    @property
    def content_encoding(self) -> str | None:
        enc = (self.headers.get("content-encoding") or "").strip().lower()
        return enc if enc and enc != "identity" else None

    async def read_chunk(self) -> bytes | None:
        """Return the next chunk of the (decoded) body, or ``None`` at the end."""
        if self._iter is None:
            self._iter = self._resp.aiter_bytes(DOWNLOAD_CHUNK_BYTES)
        remaining = self._deadline - time.monotonic()
        if remaining <= 0:
            raise self._total_timeout()
        try:
            with anyio.fail_after(min(self._chunk_timeout_s, remaining)):
                return await self._iter.__anext__()
        except StopAsyncIteration:
            return None
        except (TimeoutError, httpx.TimeoutException):
            if time.monotonic() >= self._deadline:
                raise self._total_timeout() from None
            raise EnviroDataError(
                "timeout", "the site stopped sending the file", endpoint_template=self.template, retryable=True
            ) from None
        except httpx.HTTPError:
            # "from None": the original exception's repr can carry the request URL.
            raise EnviroDataError(
                "unavailable", "the connection to the site broke during the download",
                endpoint_template=self.template, retryable=True,
            ) from None

    def _total_timeout(self) -> EnviroDataError:
        minutes = self._total_timeout_s / 60
        return EnviroDataError(
            "timeout", f"the download did not finish within {minutes:g} minutes",
            endpoint_template=self.template, hint="try a smaller format (for example gpkg) or use mode=\"link\"",
        )


class BodyTooLarge(Exception):
    """The decoded body passed the template's cap (raised while reading)."""


async def _read_body(resp: httpx.Response, cap: int) -> bytes:
    """Read the whole decoded body, or raise ``BodyTooLarge`` once it passes ``cap`` bytes."""
    raw = (resp.headers.get("content-length") or "").strip()
    if raw.isdigit() and len(raw) <= 15 and int(raw) > cap and not resp.headers.get("content-encoding"):
        raise BodyTooLarge
    buf = bytearray()
    async for chunk in resp.aiter_bytes():
        buf += chunk
        if len(buf) > cap:
            raise BodyTooLarge
    return bytes(buf)


async def _read_capped(resp: httpx.Response, cap: int) -> bytes:
    buf = bytearray()
    try:
        async for chunk in resp.aiter_bytes():
            buf += chunk
            if len(buf) >= cap:
                break
    except httpx.HTTPError:
        pass  # a partial error body is enough for the normalizer
    return bytes(buf[:cap])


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
        cap = BODY_CAPS.get(template, DEFAULT_BODY_CAP)

        async def attempt() -> Any:
            count_request()
            await self.throttle.acquire()
            t0 = time.monotonic()
            req = self._http.build_request(method.upper(), url, json=json_body)
            try:
                resp = await self._http.send(req, stream=True)
                try:
                    body = await _read_body(resp, cap)
                finally:
                    with anyio.CancelScope(shield=True):  # the connection is released on cancellation too
                        await resp.aclose()
            except BodyTooLarge:
                self._log(method, template, "body-too-large", t0)
                raise EnviroDataError(
                    "too_large", f"the site's response is larger than {cap // (1024 * 1024)} MB",
                    endpoint_template=template,
                    hint="request fewer rows or a smaller area (for whole layers use download_layer)",
                ) from None
            except httpx.DecodingError:
                self._log(method, template, "decoding-error", t0)
                raise EnviroDataError(
                    "upstream_error", "the site's response could not be decoded", endpoint_template=template
                ) from None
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
            # The body is already decoded: keep only the headers the normalizer reads.
            keep = {k: v for k, v in resp.headers.items() if k.lower() in ("content-type", "location")}
            small = httpx.Response(resp.status_code, headers=keep, content=body, request=req)
            return normalize(small, expect=expect, endpoint_template=template, download_route=download_route)

        return await with_retries(attempt, safe=safe, sleep=self._sleep)

    @asynccontextmanager
    async def stream_get(
        self,
        path: str,
        params: Mapping[str, Any] | None = None,
        *,
        chunk_timeout_s: float | None = None,
        total_timeout_s: float | None = None,
    ) -> AsyncIterator[StreamedResponse]:
        """Stream a GET (downloads; design §3.1 row 11, §10.2). Never HEAD.

        The same allowlist, throttle, budget, ``follow_redirects=False`` and error normalizer as
        :meth:`request`. Connection failures, timeouts and 502/503/504 before the response
        headers are retried like other GETs; a non-2xx response raises the normalized error
        (403 on a download route is ``download_blocked``). The yielded response is closed when
        the context exits, including on cancellation.
        """
        chunk_s = DOWNLOAD_CHUNK_TIMEOUT_S if chunk_timeout_s is None else chunk_timeout_s
        total_s = DOWNLOAD_TOTAL_TIMEOUT_S if total_timeout_s is None else total_timeout_s
        match = self.check("GET", path, params)
        template = match.template
        qs = encode_query(params)
        url = path + ("?" + qs if qs else "")
        download_route = template.startswith("/data/download/")
        timeout = httpx.Timeout(connect=CONNECT_TIMEOUT_S, read=chunk_s, write=30.0, pool=60.0)
        deadline = time.monotonic() + total_s

        async def attempt() -> httpx.Response:
            count_request()
            await self.throttle.acquire()
            t0 = time.monotonic()
            # identity: Content-Length then counts the bytes written to disk.
            req = self._http.build_request("GET", url, headers={"Accept-Encoding": "identity"}, timeout=timeout)
            try:
                resp = await self._http.send(req, stream=True)
            except httpx.TimeoutException:
                self._log("GET", template, "timeout", t0)
                raise EnviroDataError(
                    "timeout", "the site did not answer in time", endpoint_template=template, retryable=True
                ) from None
            except httpx.TransportError:
                self._log("GET", template, "connection-error", t0)
                raise EnviroDataError(
                    "unavailable", "could not connect to the site", endpoint_template=template, retryable=True
                ) from None
            self._log("GET", template, resp.status_code, t0)
            self._http.cookies.clear()
            if 200 <= resp.status_code < 300 and resp.status_code != 204:
                return resp
            try:
                body = await _read_capped(resp, ERROR_BODY_CAP)
            finally:
                with anyio.CancelScope(shield=True):
                    await resp.aclose()
            keep = {k: v for k, v in resp.headers.items() if k.lower() in ("content-type", "location")}
            small = httpx.Response(resp.status_code, headers=keep, content=body, request=req)
            normalize(small, expect="binary", endpoint_template=template, download_route=download_route)
            # Only a 204 gets here (normalize raised for everything else).
            raise EnviroDataError("empty_response", "the site returned an empty response",
                                  http_status=resp.status_code, endpoint_template=template)

        resp = await with_retries(attempt, safe=True, sleep=self._sleep)
        try:
            yield StreamedResponse(resp, template, deadline=deadline, chunk_timeout_s=chunk_s,
                                   total_timeout_s=total_s)
        finally:
            # Shielded: on cancellation the connection is still released.
            with anyio.CancelScope(shield=True):
                await resp.aclose()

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
