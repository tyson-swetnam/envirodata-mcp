"""Session manager for the authenticated tools (design §3.2; M2 reads, M3 writes).

**Identity separation.** The session manager owns a *second* :class:`EnviroDataClient` with its own
httpx client and cookie jar. Public tools keep using the anonymous client, whose jar is emptied
after every response, so the login cookie can never ride along on a public query. Both clients
share the same throttle object (and therefore the cross-process ``throttle.lock`` file), the
allowlist, the per-call request budget, the retry policy and the error normalizer.

**Allowlist tiers.** The authenticated client enables ``public``, ``session`` (login/logout) and
``account`` (rows 15-21). The ``writes`` rows (22-28) are enabled only when
``ENVIRODATA_ENABLE_WRITES=1`` and an account is configured (``Settings.tiers()["writes"]``, M3).

**Writes** (design §2.5, §3.2, §10.2). A state-changing request goes out only through
:meth:`SessionManager.send_write`, and only inside :func:`write_permit` (the confirm branch of a
write tool, after its confirmation token was consumed). It is sent **once**: no retry policy, no
probe-and-retry. The single exception is a 302 to ``/auth/login`` answering the write itself: the
site rejected it before the handler ran, so the session logs in again and the write is sent once
more. A failure after the request may have left (a read timeout, a dropped connection, a 5xx, a
redirect elsewhere, HTML or non-JSON where JSON was expected) is ``outcome_unknown``. A 401/403
runs the session-loss probe (a GET) to tell ``session_expired`` from ``forbidden``, and the write is
never repeated. :meth:`request` refuses every method other than GET.

**Lazy login.** The first authenticated request takes an ``asyncio.Lock`` and sends
``POST /auth/login`` with JSON ``{username, password}``. The request is built here, against the
fixed production URL, and checked where it is built (independent of configuration). Success
requires HTTP 200 **and** ``status == "success"``; a ``Set-Cookie`` header is never proof of login.
Only ``user.id`` and ``user.roles`` are kept; the username is kept only as a salted SHA-256 inside
the PII scrubber, and the email and the rest of the body are discarded at once. The login read
timeout is 45 s.

**Budget.** Login, re-login and the session-loss probe are ordinary request attempts: they count
against the per-call request budget of the tool call that triggered them (at most 1 login + 1
probe + 1 re-login + 1 retry per call), and appear in ``meta.requests``. The logout at shutdown
runs outside any tool call and is not counted.

**Cookies.** The authenticated client's jar never stores a cookie from a response by itself
(``client/http.py``): the session cookie is taken from the successful login response only
(``set_session_cookies``), and a refresh of it is taken only from a 2xx answer to a request that
carried it. The anonymous ``session`` cookie the site sets on its 302s to the login page can
therefore never replace a fresh login cookie, even when that 302 answers an older request and
arrives after a concurrent re-login.

**Expiry rules.**
- A 302 to ``/auth/login`` on a read: clear the jar, log in again once, retry once. A second 302
  gives ``session_expired``.
- Possible session loss (JSON 401/403, or HTML where JSON or a file was expected, on an
  authenticated route): probe ``GET /explore/api/user-projects`` without following redirects.
  A 302 means the session was lost: log in again and retry the original request once if it was
  a read. A 200 (or any other probe outcome) means the original error stands; the internal
  ``possible_session_loss`` flag is removed from it before it reaches the tool result.
- The session is only ever cleared under the login lock and only if it is still the session the
  failed request was sent with (its *generation*): a stale 302 never clears a newer session.
- Every error leaving the session manager has its ``server_message`` email-redacted (the PII
  scrubber only runs on successful JSON).

**Failed login** (local choice; the site's answer to bad credentials was never observed,
auth §8.1 Q10). Every attempt that was actually sent counts toward the 60 s spacing: at most one
login attempt per 60 s, successful or not. Two caps turn the account tools off for the life of
the process, so the account cannot be locked out:

- **3 credential failures**: a 401; a 400/403 with a JSON body; any 3xx (a JSON login API does
  not redirect; a redirect back to the login page is how a form login refuses credentials); a
  2xx that is not HTTP 200 with ``status == "success"`` and a usable ``user``. These are
  ``auth_failed`` with no detail.
- **5 attempts in a row without a success**, of any kind: also timeouts, connection errors,
  cancelled attempts, 429, 5xx and other 4xx (such as an HTML 403 from a proxy or a 404 during a
  deploy). These are not credential failures: they are reported as ``unavailable`` (429, 408,
  502-504, connection errors), ``timeout`` or ``upstream_error``, and a call refused by the
  60 s spacing after one of them is ``unavailable`` (retryable), not ``auth_failed``. Once this
  cap has turned the account tools off, every later account call gets ``unavailable`` (not
  retryable) if no credential failure was seen since the last success, else ``auth_failed``.

A success resets both counters. A request refused by the per-call budget before it was sent is
not an attempt.

**Logout.** On shutdown, a best-effort ``POST /auth/logout`` with a JSON content type and an
empty body, then the jar is cleared.

Nothing here logs the username, password, cookie, email or any body; the client's request log
line carries only method, path template, status, latency and the per-call request count.
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import re
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator, Mapping
from contextlib import AsyncExitStack, asynccontextmanager, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

import anyio
import httpx

from .. import PRODUCTION_ORIGIN
from ..config import Settings
from ..safety.pii import PiiScrubber, redact_emails
from ..safety.sanitize import CAP_MESSAGE, sanitize_text
from .errors import EnviroDataError, Expect, normalize
from .http import CONNECT_TIMEOUT_S, LOGIN_READ_TIMEOUT_S, EnviroDataClient, StreamedResponse, login_url
from .throttle import NullThrottle, Throttle

log = logging.getLogger("envirodata_mcp.session")

# Fixed in code; never derived from configuration (design §2.2).
LOGIN_URL = "https://envirodata-nm.unm.edu/auth/login"
_PROD_HOST = "envirodata-nm.unm.edu"
assert LOGIN_URL == PRODUCTION_ORIGIN + "/auth/login"

LOGIN_TEMPLATE = "/auth/login"
LOGOUT_PATH = "/auth/logout"
PROBE_PATH = "/explore/api/user-projects"
LOGIN_MIN_INTERVAL_S = 60.0
MAX_LOGIN_FAILURES = 3
# Any kind of failed attempt (timeouts, 5xx, 429, cancelled, ...): see the module docstring.
MAX_LOGIN_ATTEMPTS_WITHOUT_SUCCESS = 5
LOGOUT_TIMEOUT_S = 10.0
# M2: login/logout and the account GETs.
ACCOUNT_TIERS = frozenset({"public", "session", "account"})
# M3: plus the "writes" rows (22-28), only with ENVIRODATA_ENABLE_WRITES=1 and an account.
WRITE_TIERS = ACCOUNT_TIERS | {"writes"}
_ROLE_RE = re.compile(r"^[A-Za-z0-9_.-]{1,40}$")
MAX_ROLES = 10


def build_login_request(http: httpx.AsyncClient, settings: Settings) -> httpx.Request:
    """Build ``POST /auth/login`` for the production origin, or refuse with ``forbidden_by_policy``.

    Three independent checks: the configuration must not be in testing mode (``login_url``),
    the httpx client must be bound to the production origin, and the request actually built
    must target ``https://envirodata-nm.unm.edu/auth/login``. The password is unwrapped from
    its ``SecretStr`` only here, into the request body.
    """
    login_url(settings)
    if str(http.base_url).rstrip("/") != PRODUCTION_ORIGIN:
        raise EnviroDataError("forbidden_by_policy", "login is only permitted against the production origin")
    if settings.username is None or settings.password is None:
        raise EnviroDataError("auth_required", "no EnviroData-NM account is configured")
    timeout = httpx.Timeout(connect=CONNECT_TIMEOUT_S, read=LOGIN_READ_TIMEOUT_S, write=30.0, pool=60.0)
    req = http.build_request(
        "POST", LOGIN_URL, timeout=timeout,
        json={"username": settings.username.get_secret_value(), "password": settings.password.get_secret_value()},
    )
    u = req.url
    if u.scheme != "https" or u.host != _PROD_HOST or u.port not in (None, 443) or u.raw_path != b"/auth/login":
        raise EnviroDataError("forbidden_by_policy", "login is only permitted against the production origin")
    return req


def _is_login_redirect(err: EnviroDataError) -> bool:
    """The normalizer's 302-to-/auth/login (``session_expired`` on the authenticated client)."""
    return err.code in ("session_expired", "auth_required") and err.http_status is not None and \
        300 <= err.http_status < 400


def session_tiers(settings: Settings) -> frozenset[str]:
    """The allowlist tiers of the authenticated client: ``writes`` only when the flag is on and an
    account is configured (testing mode off), design §2.5 Gate 1."""
    return WRITE_TIERS if settings.tiers()["writes"] else ACCOUNT_TIERS


@dataclass(frozen=True)
class WriteResponse:
    """A 2xx answer to a state-changing request: the status and the PII-scrubbed JSON body
    (``None`` when the body was empty)."""

    status: int
    body: Any
    template: str


class _WritePermit:
    __slots__ = ("used",)

    def __init__(self) -> None:
        self.used = False


_WRITE_PERMIT: ContextVar[_WritePermit | None] = ContextVar("envirodata_write_permit", default=None)


@contextmanager
def write_permit() -> Iterator[None]:
    """Allow exactly one :meth:`SessionManager.send_write` in this block (and this task).

    Only the confirm branch of the write-tool runner opens it, after the confirmation token was
    consumed; a preview, or any other code path, cannot send a state-changing request.
    """
    token = _WRITE_PERMIT.set(_WritePermit())
    try:
        yield
    finally:
        _WRITE_PERMIT.reset(token)


def _is_login_location(resp: httpx.Response) -> bool:
    if not 300 <= resp.status_code < 400:
        return False
    loc = resp.headers.get("location", "")
    try:
        return urlsplit(loc).path.startswith("/auth/login")
    except ValueError:
        return False


def _write_content_type(resp: httpx.Response) -> str:
    return (resp.headers.get("content-type") or "").split(";")[0].strip().lower()


def _possible_session_loss(err: EnviroDataError) -> bool:
    return bool(err.details.get("possible_session_loss"))


def _public_error(err: EnviroDataError) -> EnviroDataError:
    """Prepare an error for the tool result: drop the internal flag and redact emails."""
    err.details.pop("possible_session_loss", None)
    if err.server_message:
        err.server_message = redact_emails(err.server_message)
    return err


def _login_failure(resp: httpx.Response) -> tuple[str, bool]:
    """``(code, is_credential_failure)`` for a login response that is not a success."""
    status = resp.status_code
    if 200 <= status < 400 or status == 401:
        return "auth_failed", True
    if status in (400, 403):
        try:
            body = json.loads(resp.content or b"")
        except (ValueError, RecursionError):  # RecursionError: deeply nested JSON
            body = None
        if isinstance(body, dict):
            return "auth_failed", True
        return "upstream_error", False  # an HTML page from a proxy or WAF, not a credential answer
    if status in (408, 429, 502, 503, 504):
        return "unavailable", False
    return "upstream_error", False


def _parse_login(resp: httpx.Response) -> tuple[Any, list[str], str | None] | None:
    """Return ``(user_id, roles, site_username)`` for a successful login, else ``None``.

    Only the three values are taken from the body; everything else (email, message) is dropped
    with the parsed body when this function returns.
    """
    if resp.status_code != 200:
        return None
    try:
        body = json.loads(resp.content or b"")
    except (ValueError, RecursionError):  # RecursionError: deeply nested JSON
        return None
    if not isinstance(body, dict) or body.get("status") != "success":
        return None
    user = body.get("user")
    if not isinstance(user, dict):
        return None
    uid = user.get("id")
    if isinstance(uid, bool) or not isinstance(uid, (int, str)):
        return None
    if isinstance(uid, str) and not uid.isdigit():
        return None
    raw_roles = user.get("roles")
    roles = [r for r in raw_roles if isinstance(r, str) and _ROLE_RE.match(r)][:MAX_ROLES] \
        if isinstance(raw_roles, list) else []
    name = user.get("username")
    return (int(uid) if isinstance(uid, str) else uid), roles, (name if isinstance(name, str) else None)


class SessionManager:
    """The authenticated session: lazy login, expiry handling, PII scrubbing, logout."""

    def __init__(
        self,
        settings: Settings,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        throttle: Throttle | NullThrottle | None = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        clock: Callable[[], float] = time.monotonic,
        known_table: Callable[[str], bool] | None = None,
        scrubber: PiiScrubber | None = None,
    ) -> None:
        if settings.testing or not settings.has_credentials:
            raise ValueError("the session manager needs credentials and testing mode off")
        self.settings = settings
        self.client = EnviroDataClient(
            settings, transport=transport, throttle=throttle, sleep=sleep, enabled_tiers=session_tiers(settings),
            known_table=known_table, authenticated=True,
        )
        self.scrubber = scrubber or PiiScrubber()
        self._clock = clock
        self._lock = asyncio.Lock()
        self._logged_in = False
        self._generation = 0
        self._login_at: float | None = None
        self._last_attempt: float | None = None
        # "success", "credential" (a counted credential failure) or "other" (sent, then a timeout,
        # a server or transport failure, or cancelled).
        self._last_outcome = "success"
        self._failures = 0
        self._attempts_without_success = 0
        self._disabled = False
        self._disabled_reason = "credentials"
        self.user_id: Any = None
        self.roles: list[str] = []

    # -- state -------------------------------------------------------------------------------
    @property
    def logged_in(self) -> bool:
        return self._logged_in

    @property
    def writes_enabled(self) -> bool:
        """The allowlist's ``writes`` rows are enabled (flag on and an account configured)."""
        return "writes" in self.client.enabled_tiers

    @property
    def disabled(self) -> bool:
        """True after 3 failed logins: account tools stay off for the life of the process."""
        return self._disabled

    @property
    def failures(self) -> int:
        return self._failures

    def session_age_s(self) -> float | None:
        if not self._logged_in or self._login_at is None:
            return None
        return round(max(0.0, self._clock() - self._login_at), 1)

    def _mark_logged_out(self) -> None:
        self._logged_in = False
        self._login_at = None
        self.client.clear_cookies()

    @property
    def attempts_without_success(self) -> int:
        return self._attempts_without_success

    def disabled_error(self) -> EnviroDataError:
        if self._disabled_reason == "attempts":
            message = (f"account tools are disabled for this server process after "
                       f"{MAX_LOGIN_ATTEMPTS_WITHOUT_SUCCESS} login attempts in a row without a success")
            if self._failures == 0:
                # No credential failure since the last success: the site or the network failed, not
                # the credentials (design §3.2), so this is not auth_failed. Not retryable: only a
                # restart turns the account tools back on.
                return EnviroDataError(
                    "unavailable", message, retryable=False,
                    hint="the login kept failing at the site or in transit, not on the credentials; the user "
                         "should check that EnviroData-NM is reachable, then restart the MCP server",
                )
            return EnviroDataError(
                "auth_failed", message,
                hint="the user should check that EnviroData-NM is reachable and that ENVIRODATA_USERNAME / "
                     "ENVIRODATA_PASSWORD are right, then restart the MCP server",
            )
        return EnviroDataError(
            "auth_failed",
            f"account tools are disabled for this server process after {MAX_LOGIN_FAILURES} failed logins",
            hint="the user should fix ENVIRODATA_USERNAME / ENVIRODATA_PASSWORD and restart the MCP server",
        )

    def _disable(self, reason: str) -> EnviroDataError:
        self._disabled = True
        self._disabled_reason = reason
        log.error("EnviroData-NM login failed repeatedly; account tools disabled for this process")
        return self.disabled_error()

    def _check_attempt_cap(self) -> None:
        if self._attempts_without_success >= MAX_LOGIN_ATTEMPTS_WITHOUT_SUCCESS:
            raise self._disable("attempts")

    def _stamp_attempt(self) -> None:
        """Called just before the login request goes out (after the budget and throttle)."""
        self._last_attempt = self._clock()
        self._last_outcome = "other"  # until the answer says otherwise (also on cancellation)
        self._attempts_without_success += 1

    async def _invalidate(self, gen: int) -> None:
        """Mark the session lost, unless a newer session was set up since ``gen``."""
        async with self._lock:
            if self._generation == gen:
                self._mark_logged_out()

    # -- login -------------------------------------------------------------------------------
    async def ensure_login(self) -> None:
        if self._disabled:
            raise self.disabled_error()
        if self._logged_in:
            return
        async with self._lock:
            if self._logged_in:
                return
            await self._login_locked()

    async def _relogin(self, seen_generation: int) -> None:
        """Log in again after a lost session, unless another task already did."""
        async with self._lock:
            if self._logged_in and self._generation != seen_generation:
                return
            self._mark_logged_out()
            await self._login_locked()

    async def _login_locked(self) -> None:
        if self._disabled:
            raise self.disabled_error()
        self._check_attempt_cap()
        now = self._clock()
        if self._last_attempt is not None and now - self._last_attempt < LOGIN_MIN_INTERVAL_S:
            wait = max(1, math.ceil(LOGIN_MIN_INTERVAL_S - (now - self._last_attempt)))
            message = "a login was attempted less than 60 s ago; logins are spaced at least 60 s apart"
            details = {"retry_after_s": wait}
            if self._last_outcome == "credential":
                raise EnviroDataError("auth_failed", message, retryable=True, hint=f"try again in about {wait} s",
                                      details=details)
            if self._last_outcome == "other":
                # The last attempt failed at the site or in transit, not on the credentials.
                raise EnviroDataError(
                    "unavailable", message, retryable=True, details=details,
                    hint=f"the last login attempt failed at the site; try again in about {wait} s",
                )
            raise EnviroDataError("session_expired", message, retryable=True, hint=f"try again in about {wait} s",
                                  details=details)
        self._mark_logged_out()
        req = build_login_request(self.client.http, self.settings)
        try:
            resp = await self.client.send_once(req, template=LOGIN_TEMPLATE, keep_cookies=True,
                                               before_send=self._stamp_attempt)
        except EnviroDataError as err:
            self._mark_logged_out()
            self._check_attempt_cap()
            if err.code == "timeout":
                raise EnviroDataError("timeout", "the login request timed out", endpoint_template=LOGIN_TEMPLATE,
                                      retryable=True) from None
            raise
        finally:
            del req  # the request object holds the password in its body
        parsed = _parse_login(resp)
        status = resp.status_code
        if parsed is None:
            code, credential = _login_failure(resp)
            del resp
            self._mark_logged_out()
            if not credential:
                self._check_attempt_cap()
                log.warning("EnviroData-NM login failed at the site (HTTP %d)", status)
                raise EnviroDataError(code, "the login request failed at the site", http_status=status,
                                      endpoint_template=LOGIN_TEMPLATE, retryable=code == "unavailable")
            self._failures += 1
            self._last_outcome = "credential"
            if self._failures >= MAX_LOGIN_FAILURES:
                raise self._disable("credentials")
            self._check_attempt_cap()
            log.warning("EnviroData-NM login failed (%d of %d allowed)", self._failures, MAX_LOGIN_FAILURES)
            raise EnviroDataError("auth_failed", "the EnviroData-NM login failed", http_status=status,
                                  endpoint_template=LOGIN_TEMPLATE)
        self.client.set_session_cookies(resp)  # the only cookie the session ever carries (see above)
        del resp
        user_id, roles, site_name = parsed
        usernames = [self.settings.username.get_secret_value()] if self.settings.username else []
        if site_name:
            usernames.append(site_name)
        self.scrubber.set_current_user(user_id, usernames)
        del usernames, site_name
        self.user_id = user_id
        self.roles = roles
        self._failures = 0
        self._attempts_without_success = 0
        self._last_outcome = "success"
        self._logged_in = True
        self._login_at = self._clock()
        self._generation += 1
        log.info("EnviroData-NM login succeeded")

    # -- probe -------------------------------------------------------------------------------
    async def _probe(self) -> bool:
        """``GET /explore/api/user-projects`` without following redirects.

        Returns True if the session is alive (200), False on a 302 to the login page. Nothing is
        cleared here: ``_relogin`` / ``_invalidate`` do that under the lock, for the caller's
        generation only. Any other failure raises its normalized error.
        """
        try:
            await self.client.request("GET", PROBE_PATH, expect="json")
        except EnviroDataError as err:
            if _is_login_redirect(err):
                return False
            raise
        return True

    async def _probe_lost(self) -> bool:
        """True only if the probe shows the session was lost; an inconclusive probe is False."""
        try:
            return not await self._probe()
        except EnviroDataError:
            return False

    async def check(self) -> bool:
        """Live check for ``whoami(check=true)``: log in lazily, probe, re-login once if lost."""
        try:
            await self.ensure_login()
            gen = self._generation
            if await self._probe():
                return True
            await self._relogin(gen)
            gen = self._generation
            if await self._probe():
                return True
            await self._invalidate(gen)
        except EnviroDataError as err:
            raise _public_error(err) from None
        raise EnviroDataError("session_expired", "the EnviroData-NM session could not be established",
                              endpoint_template=PROBE_PATH)

    # -- requests ------------------------------------------------------------------------------
    async def _expired_after_retry(self, err: EnviroDataError, gen: int) -> EnviroDataError:
        """The retry after a re-login got a 302 too: clear the session it was sent with."""
        await self._invalidate(gen)
        return EnviroDataError("session_expired", "the EnviroData-NM session expired again after a re-login",
                               http_status=err.http_status, endpoint_template=err.endpoint_template)

    async def request(
        self,
        method: str,
        path: str,
        *,
        params: Mapping[str, Any] | None = None,
        json_body: Any = None,
        expect: Expect = "json",
    ) -> Any:
        """An authenticated **read**. JSON results are PII-scrubbed before they are returned; errors
        leave with ``server_message`` email-redacted and without the internal session-loss flag.

        Any other method is refused before any I/O: state-changing requests go only through
        :meth:`send_write` (design §2.5)."""
        if method.upper() != "GET":
            raise EnviroDataError("forbidden_by_policy",
                                  "state-changing requests are sent only by a confirmed write tool")
        try:
            result = await self._request(method, path, params=params, json_body=json_body, expect=expect)
        except EnviroDataError as err:
            raise _public_error(err) from None
        return self._scrub(result, expect)

    async def _request(self, method: str, path: str, *, params: Mapping[str, Any] | None, json_body: Any,
                       expect: Expect) -> Any:
        read = method.upper() == "GET"
        await self.ensure_login()
        gen = self._generation

        async def send() -> Any:
            return await self.client.request(method, path, params=params, json_body=json_body, expect=expect)

        try:
            return await send()
        except EnviroDataError as err:
            if _is_login_redirect(err):
                # The request's own response was a 302 to login: it was rejected before the
                # handler ran, so one re-login and one retry are safe (writes: see send_write).
                await self._relogin(gen)
            elif _possible_session_loss(err):
                if not await self._probe_lost():
                    raise
                await self._relogin(gen)
                if not read:
                    raise EnviroDataError(
                        "session_expired", "the session was lost; the request was not repeated",
                        http_status=err.http_status, endpoint_template=err.endpoint_template,
                    ) from None
            else:
                raise
        retry_gen = self._generation
        try:
            return await send()
        except EnviroDataError as err2:
            if _is_login_redirect(err2):
                raise await self._expired_after_retry(err2, retry_gen) from None
            raise

    def _scrub(self, result: Any, expect: Expect) -> Any:
        if expect == "json":
            return self.scrubber.scrub(result)
        if isinstance(result, str):
            return redact_emails(result)
        return result

    async def get_json(self, path: str, params: Mapping[str, Any] | None = None) -> Any:
        """GET an account JSON endpoint; the result is PII-scrubbed (design §2.3 #3)."""
        return await self.request("GET", path, params=params, expect="json")

    @asynccontextmanager
    async def stream_get(
        self, path: str, params: Mapping[str, Any] | None = None, **kwargs: Any
    ) -> AsyncIterator[StreamedResponse]:
        """An authenticated streamed GET (project file downloads), with the expiry rules.

        A 302 to login, or a possible session loss confirmed by the probe (including an HTML
        page where a file was expected), leads to one re-login and one retry. Extra keyword
        arguments go to :meth:`EnviroDataClient.stream_get`.
        """
        async with AsyncExitStack() as outer:
            try:
                await self.ensure_login()
                resp = await self._open_stream(outer, path, params, kwargs, self._generation, retry=True)
            except EnviroDataError as err:
                raise _public_error(err) from None
            yield resp

    async def _open_stream(self, outer: AsyncExitStack, path: str, params: Mapping[str, Any] | None,
                           kwargs: dict[str, Any], gen: int, *, retry: bool) -> StreamedResponse:
        attempt = AsyncExitStack()
        try:
            resp = await attempt.enter_async_context(self.client.stream_get(path, params, **kwargs))
        except EnviroDataError as err:
            await attempt.aclose()
            if not retry:
                if _is_login_redirect(err):
                    raise await self._expired_after_retry(err, gen) from None
                raise
            lost = _is_login_redirect(err) or (_possible_session_loss(err) and await self._probe_lost())
            if not lost:
                raise
            await self._relogin(gen)
            return await self._open_stream(outer, path, params, kwargs, self._generation, retry=False)
        if resp.content_type in ("text/html", "application/xhtml+xml"):
            template = resp.template
            await attempt.aclose()
            html_err = EnviroDataError("upstream_error", "the site returned HTML where a file was expected",
                                       endpoint_template=template)
            if not retry or not await self._probe_lost():
                raise html_err
            await self._relogin(gen)
            return await self._open_stream(outer, path, params, kwargs, self._generation, retry=False)
        await outer.enter_async_context(attempt)
        return resp

    # -- writes (M3) ---------------------------------------------------------------------------
    async def send_write(self, method: str, path: str, *, json_body: Any = None) -> WriteResponse:
        """Send one state-changing request (design §2.5, §3.2, §10.2); never retried.

        Needs an open :func:`write_permit` (used up by this call) and an enabled ``writes`` row.
        Returns the 2xx status and the PII-scrubbed JSON body. Errors:

        - before anything was sent (login failed, budget, allowlist, no connection): the normal codes;
        - a 302 to the login page on the write itself: one re-login and one resend; a second one is
          ``session_expired``;
        - 401/403: the session-loss probe decides between ``session_expired`` and ``forbidden``; the
          write is not repeated;
        - other 4xx: the normalized code (``bad_request``, ``not_found``, ...); 429 is ``unavailable``;
        - anything where the site may have acted (timeouts after sending, a broken connection,
          5xx, another redirect, a 2xx that is not JSON): ``outcome_unknown``.
        """
        method = method.upper()
        if method == "GET":
            raise EnviroDataError("forbidden_by_policy", "send_write is for state-changing requests only")
        match = self.client.check(method, path)
        if match.entry.tier != "writes":
            raise EnviroDataError("forbidden_by_policy", "request is not a permitted write")
        permit = _WRITE_PERMIT.get()
        if permit is None or permit.used:
            raise EnviroDataError("forbidden_by_policy",
                                  "a state-changing request needs a confirmed write tool call")
        permit.used = True
        try:
            return await self._send_write(method, path, json_body, match.template)
        except EnviroDataError as err:
            raise _public_error(err) from None

    async def _write_attempt(self, method: str, path: str, json_body: Any, template: str) -> httpx.Response:
        req = self.client.http.build_request(method, path, json=json_body)
        try:
            return await self.client.send_once(req, template=template, write=True)
        finally:
            del req

    async def _send_write(self, method: str, path: str, json_body: Any, template: str) -> WriteResponse:
        await self.ensure_login()
        gen = self._generation
        resp = await self._write_attempt(method, path, json_body, template)
        if _is_login_location(resp):
            # Rejected by login_required before the handler ran (§3.2): log in again, send once more.
            del resp
            await self._relogin(gen)
            gen = self._generation
            resp = await self._write_attempt(method, path, json_body, template)
            if _is_login_location(resp):
                await self._invalidate(gen)
                raise EnviroDataError(
                    "session_expired", "the EnviroData-NM session expired again after a re-login; nothing was "
                    "changed", http_status=resp.status_code, endpoint_template=template,
                    hint="request a new preview in a minute and ask the user to approve it again",
                )
        return await self._classify_write(resp, template, gen)

    async def _classify_write(self, resp: httpx.Response, template: str, gen: int) -> WriteResponse:
        status = resp.status_code
        common: dict[str, Any] = {"http_status": status, "endpoint_template": template}
        if 300 <= status < 400:
            raise EnviroDataError("outcome_unknown", "the site answered the write with an unexpected redirect",
                                  **common)
        if 200 <= status < 300:
            raw = resp.content or b""
            if status == 204 or not raw.strip():
                return WriteResponse(status, None, template)
            ct = _write_content_type(resp)
            if ct in ("text/html", "application/xhtml+xml") or raw.lstrip()[:1] not in (b"{", b"["):
                raise EnviroDataError("outcome_unknown", "the site's answer to the write is not JSON", **common)
            try:
                body = json.loads(raw)
            except (ValueError, RecursionError):  # RecursionError: deeply nested JSON
                raise EnviroDataError("outcome_unknown", "the site's answer to the write could not be read",
                                      **common) from None
            return WriteResponse(status, self.scrubber.scrub(body), template)
        if status >= 500:
            raise EnviroDataError("outcome_unknown", f"the site returned HTTP {status} for the write", **common)
        if status == 429:
            raise EnviroDataError("unavailable", "the site rate-limited the write; nothing was changed",
                                  retryable=True, **common)
        if status in (401, 403):
            if await self._probe_lost():
                await self._invalidate(gen)
                raise EnviroDataError(
                    "session_expired", "the EnviroData-NM session was lost; the write was not sent again",
                    hint="request a new preview and ask the user to approve it again", **common)
            smsg = None
            try:
                parsed = json.loads(resp.content or b"")
                if isinstance(parsed, dict) and isinstance(parsed.get("error"), str):
                    smsg = sanitize_text(parsed["error"], CAP_MESSAGE)
            except (ValueError, RecursionError):  # RecursionError: deeply nested JSON
                pass
            raise EnviroDataError("forbidden", "the site refused this change", server_message=smsg, **common)
        # Other 4xx: the request was rejected (bad_request, not_found, method_not_allowed, ...).
        normalize(resp, expect="json", endpoint_template=template, authenticated_route=False, has_session=True)
        raise EnviroDataError("upstream_error", f"the site returned HTTP {status}", **common)

    # -- shutdown ------------------------------------------------------------------------------
    async def logout(self) -> None:
        """Best-effort ``POST /auth/logout`` (JSON content type, empty body); then clear the jar."""
        was_logged_in = self._logged_in
        self._logged_in = False
        try:
            if was_logged_in:
                with anyio.CancelScope(shield=True), anyio.move_on_after(LOGOUT_TIMEOUT_S):
                    req = self.client.http.build_request(
                        "POST", self.client.origin + LOGOUT_PATH, content=b"",
                        headers={"Content-Type": "application/json"},
                    )
                    await self.client.send_once(req, template=LOGOUT_PATH)
        except Exception as exc:  # noqa: BLE001 - best effort; never log the exception text
            log.info("EnviroData-NM logout failed (%s); the local session is discarded", type(exc).__name__)
        finally:
            self._mark_logged_out()
            self.scrubber.clear_current_user()
            self.user_id = None
            self.roles = []

    async def aclose(self) -> None:
        try:
            await self.logout()
        finally:
            await self.client.aclose()
