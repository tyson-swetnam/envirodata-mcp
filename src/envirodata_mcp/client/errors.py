"""EnviroDataError taxonomy and the ErrorNormalizer (design §3.1, §10.4).

Every upstream response passes through :func:`normalize`, which returns the parsed payload
or raises :class:`EnviroDataError`. Messages are written in our code; server text is only
ever carried in ``server_message`` after ``sanitize_text(cap=300)``. Hints are fixed text.
"""

from __future__ import annotations

import json
import re
from typing import Any, Literal
from urllib.parse import urlsplit

import httpx

from ..safety.sanitize import CAP_MESSAGE, sanitize_text

Expect = Literal["json", "binary", "xml", "image", "html", "text"]

ERROR_CODES = frozenset(
    {
        "invalid_input", "invalid_field", "invalid_filter", "aoi_union_failed", "aoi_too_large",
        "not_found", "download_blocked", "auth_required", "auth_failed", "session_expired",
        "forbidden", "forbidden_by_policy", "confirmation_required", "confirmation_invalid",
        "confirmation_unavailable", "local_quota_exceeded", "ogc_exception", "empty_response",
        "upstream_error", "timeout", "unavailable", "outcome_unknown", "unsafe_url", "too_large",
        "unexpected_redirect", "bad_request", "method_not_allowed",
    }
)

# Fixed hints (never contain server text).
HINTS: dict[str, str] = {
    "invalid_input": "check the tool's input description and try again",
    "invalid_field": "call get_layer_info to list valid field names",
    "invalid_filter": "check the filter field, operator and value; call get_layer_info for field names",
    "aoi_union_failed": "the AOI parts could not be merged; simplify the geometry or send one polygon",
    "aoi_too_large": "use a smaller area of interest",
    "not_found": "check the layer, id or uuid; use search_layers to find layers",
    "download_blocked": (
        "this layer's download is disabled by the site; contact nhnm@unm.edu or the original data owner"
    ),
    "auth_required": (
        "this resource needs an EnviroData-NM login; the user can configure ENVIRODATA_USERNAME and "
        "ENVIRODATA_PASSWORD in the MCP client settings (call whoami to see the account status)"
    ),
    "auth_failed": "the login failed; the user should check the configured credentials (call whoami for status)",
    "session_expired": "the EnviroData-NM session could not be renewed; try again in a minute",
    "forbidden": "this resource is not available to this client",
    "forbidden_by_policy": "this request is not permitted by the server's safety policy",
    "local_quota_exceeded": "wait and try again later",
    "ogc_exception": "the map service rejected the request; try fewer layers or a smaller area",
    "empty_response": "the site returned an empty response; try again later",
    "upstream_error": "the site returned an unexpected response; try again later or simplify the request",
    "timeout": "the site is slow to respond; try again in a minute",
    "unavailable": "the site is temporarily unavailable; try again later",
    "outcome_unknown": "the outcome is unknown; check the current state before retrying",
    "unsafe_url": "only EnviroData-NM URLs are accepted",
    "too_large": "reduce the number of layers, the area or the AOI complexity",
    "unexpected_redirect": "the site redirected unexpectedly; try again later",
    "bad_request": "the site rejected the request; check the inputs",
    "method_not_allowed": "the site rejected the request method",
    "confirmation_required": "call again with confirm=true and the confirmation token",
    "confirmation_invalid": "request a new preview",
    "confirmation_unavailable": "this action needs a client that supports elicitation",
}

REQUEST_LINE_HINT = "AOI too complex for a URL; simplify it or use a bbox"


class EnviroDataError(Exception):
    """A normalized error. ``str(err)`` is our own message, never a URL or body."""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        http_status: int | None = None,
        endpoint_template: str | None = None,
        retryable: bool = False,
        server_message: str | None = None,
        hint: str | None = None,
        details: dict[str, Any] | None = None,
    ) -> None:
        assert code in ERROR_CODES, code
        super().__init__(message)
        self.code = code
        self.message = message
        self.http_status = http_status
        self.endpoint_template = endpoint_template
        self.retryable = retryable
        self.server_message = server_message
        self.hint = hint if hint is not None else HINTS.get(code, "")
        self.details = details or {}

    def to_dict(self) -> dict[str, Any]:
        d: dict[str, Any] = {
            "code": self.code,
            "message": self.message,
            "retryable": self.retryable,
            "hint": self.hint,
        }
        if self.http_status is not None:
            d["http_status"] = self.http_status
        if self.endpoint_template:
            d["endpoint"] = self.endpoint_template
        if self.server_message:
            d["server_message"] = self.server_message
        if self.details:
            d["details"] = self.details
        return d

    def __repr__(self) -> str:  # never include URLs or bodies
        return f"EnviroDataError({self.code!r}, {self.message!r})"


class BudgetExhausted(EnviroDataError):
    """The per-call hard request counter reached the budget."""

    def __init__(self, limit: int) -> None:
        super().__init__(
            "too_large",
            f"request budget of {limit} requests per call reached",
            hint="reduce the number of layers or merge the AOI parts",
        )


_WERKZEUG_P = re.compile(r"<p>(.*?)</p>", re.S | re.I)
_TITLE = re.compile(r"<title>(.*?)</title>", re.S | re.I)
_HTML_STATUS_CODES = {
    400: "bad_request",
    401: "forbidden",
    403: "forbidden",
    404: "not_found",
    405: "method_not_allowed",
    414: "too_large",
    500: "upstream_error",
}


def _content_type(resp: httpx.Response) -> str:
    ct = resp.headers.get("content-type")
    if not ct or ct.strip().lower() == "none":
        return ""
    return ct.split(";")[0].strip().lower()


def _html_message(body: str) -> str | None:
    m = _WERKZEUG_P.search(body) or _TITLE.search(body)
    if m:
        return sanitize_text(m.group(1), CAP_MESSAGE)
    return sanitize_text(body[:2000], CAP_MESSAGE) if body.strip() else None


def _looks_html(ct: str, body: str) -> bool:
    if ct in ("text/html", "application/xhtml+xml"):
        return True
    head = body.lstrip()[:100].lower()
    return head.startswith("<!doctype html") or head.startswith("<html")


def _ogc_exception(body: str) -> bool:
    head = body.lstrip()[:200]
    return head.startswith("Status: 400") or "ows:ExceptionReport" in body or "ServiceException" in body


def normalize(
    resp: httpx.Response,
    *,
    expect: Expect,
    endpoint_template: str,
    authenticated_route: bool = False,
    has_session: bool = False,
    download_route: bool = False,
) -> Any:
    """Return the parsed payload of ``resp`` or raise :class:`EnviroDataError`."""
    status = resp.status_code
    ct = _content_type(resp)
    common = {"http_status": status, "endpoint_template": endpoint_template}

    # --- redirects -----------------------------------------------------------------
    if 300 <= status < 400:
        loc = resp.headers.get("location", "")
        path = urlsplit(loc).path if loc else ""
        if path.startswith("/auth/login"):
            if has_session:
                raise EnviroDataError("session_expired", "the EnviroData-NM session has expired", **common)
            raise EnviroDataError("auth_required", "this resource requires an EnviroData-NM login", **common)
        if path == "/":
            raise EnviroDataError("forbidden", "the site refused access to this resource", **common)
        raise EnviroDataError(
            "unexpected_redirect", "the site answered with an unexpected redirect", **common
        )

    if status == 204:
        return None

    raw = resp.content or b""
    body = raw.decode("utf-8", "replace") if raw else ""

    # --- request line / URI too long (gunicorn 400 text/html, or 414) ---------------
    if status == 414 or (status == 400 and "Request Line is too large" in body):
        raise EnviroDataError(
            "too_large",
            "the request URL was too long for the site",
            hint=REQUEST_LINE_HINT,
            server_message=_html_message(body) if body else None,
            **common,
        )

    # --- download blocked (any 403 on a download route, even with an empty body) -----
    if download_route and status == 403:
        raise EnviroDataError(
            "download_blocked",
            "downloads are disabled for this layer by the site",
            server_message=_html_message(body) if _looks_html(ct, body) else None,
            **common,
        )

    # --- empty body with no content type ---------------------------------------------
    if not raw and not ct:
        if status >= 500:
            raise EnviroDataError(
                "unavailable" if status in (502, 503, 504) else "upstream_error",
                "the site returned an error with no body",
                retryable=status in (502, 503, 504),
                **common,
            )
        raise EnviroDataError("empty_response", "the site returned an empty response", **common)

    # --- gateway errors are retryable -------------------------------------------------
    if status in (502, 503, 504):
        raise EnviroDataError(
            "unavailable", "the site is temporarily unavailable", retryable=True, **common
        )

    # --- JSON error bodies --------------------------------------------------------------
    parsed_json: Any = None
    json_ok = False
    if ct == "application/json" or (expect == "json" and body.lstrip()[:1] in ("{", "[")):
        try:
            parsed_json = json.loads(body)
            json_ok = True
        except (ValueError, RecursionError):  # RecursionError: deeply nested JSON
            json_ok = False

    if status >= 400:
        if json_ok and isinstance(parsed_json, dict) and "error" in parsed_json:
            smsg = sanitize_text(parsed_json.get("error"), CAP_MESSAGE)
            if status == 404:
                raise EnviroDataError("not_found", "the requested item was not found", server_message=smsg,
                                      **common)
            if status == 400 and smsg and smsg.lower().startswith("unknown field"):
                raise EnviroDataError("invalid_field", "the site does not know this field",
                                      server_message=smsg, **common)
            if status in (401, 403):
                # On an authenticated route this may mean session loss (M2 session probe).
                raise EnviroDataError(
                    "forbidden", "the site refused access to this resource", server_message=smsg,
                    details={"possible_session_loss": True} if authenticated_route else None, **common
                )
            if status == 400:
                raise EnviroDataError("bad_request", "the site rejected the request", server_message=smsg,
                                      **common)
            raise EnviroDataError("upstream_error", "the site returned an error", server_message=smsg,
                                  **common)
        if json_ok and status in (401, 403):
            raise EnviroDataError(
                "forbidden", "the site refused access to this resource",
                details={"possible_session_loss": True} if authenticated_route else None, **common
            )
        if _looks_html(ct, body) or not json_ok:
            code = _HTML_STATUS_CODES.get(status, "upstream_error" if status >= 500 else "bad_request")
            raise EnviroDataError(
                code,
                f"the site returned HTTP {status}",
                server_message=_html_message(body),
                details={"possible_session_loss": True} if authenticated_route else None,
                **common,
            )
        raise EnviroDataError("upstream_error", f"the site returned HTTP {status}", **common)

    # --- 2xx ------------------------------------------------------------------------------
    if expect == "json":
        if not json_ok:
            if _looks_html(ct, body):
                raise EnviroDataError(
                    "upstream_error",
                    "the site returned HTML where JSON was expected",
                    details={"possible_session_loss": True} if authenticated_route else None,
                    **common,
                )
            if _ogc_exception(body):
                raise EnviroDataError("ogc_exception", "the map service returned an exception",
                                      server_message=sanitize_text(body[:1000], CAP_MESSAGE), **common)
            raise EnviroDataError("upstream_error", "the site returned a response that is not JSON", **common)
        return parsed_json

    if expect in ("image", "binary"):
        if expect == "image" and not ct.startswith("image/"):
            if _ogc_exception(body):
                raise EnviroDataError("ogc_exception", "the map service returned an exception",
                                      server_message=sanitize_text(body[:1000], CAP_MESSAGE), **common)
            raise EnviroDataError("upstream_error", "the site did not return an image", **common)
        if expect == "binary" and _looks_html(ct, body):
            raise EnviroDataError(
                "upstream_error", "the site returned HTML where a file was expected",
                details={"possible_session_loss": True} if authenticated_route else None, **common
            )
        return raw

    if expect == "xml":
        if _ogc_exception(body):
            raise EnviroDataError("ogc_exception", "the map service returned an exception",
                                  server_message=sanitize_text(body[:1000], CAP_MESSAGE), **common)
        return body

    return body
