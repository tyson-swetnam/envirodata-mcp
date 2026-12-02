"""Error normalizer, table-driven over every upstream shape in design §3.1."""

from __future__ import annotations

import httpx
import pytest

from envirodata_mcp.client.errors import REQUEST_LINE_HINT, EnviroDataError, normalize

T = "/ogc/attributes/{table}"


def werkzeug(status: int, title: str, msg: str) -> httpx.Response:
    body = (f"<!doctype html>\n<html lang=en>\n<title>{status} {title}</title>\n<h1>{title}</h1>\n"
            f"<p>{msg}</p>\n")
    return httpx.Response(status, text=body, headers={"content-type": "text/html; charset=utf-8"})


CASES = [
    # (response, kwargs, expected code)
    (httpx.Response(302, headers={"location": "/auth/login?next=%2Fx"}), {}, "auth_required"),
    (httpx.Response(302, headers={"location": "/auth/login?next=%2Fx"}), {"has_session": True}, "session_expired"),
    (httpx.Response(302, headers={"location": "https://envirodata-nm.unm.edu/"}), {}, "forbidden"),
    (httpx.Response(308, headers={"location": "http://envirodata-nm.unm.edu/explore/"}), {}, "unexpected_redirect"),
    (httpx.Response(301, headers={"location": "https://envirodata-nm.unm.edu/x"}), {}, "unexpected_redirect"),
    (httpx.Response(404, json={"error": "Layer 'x' not found"}), {}, "not_found"),
    (httpx.Response(400, json={"error": "Unknown field 'zz'"}), {}, "invalid_field"),
    (httpx.Response(400, json={"error": "Something else"}), {}, "bad_request"),
    (httpx.Response(401, json={"error": "Unauthorized"}), {}, "forbidden"),
    (httpx.Response(403, json={"error": "Forbidden"}), {}, "forbidden"),
    (werkzeug(400, "Bad Request", "Missing group_id or id parameter"), {}, "bad_request"),
    (werkzeug(403, "Forbidden", "No."), {}, "forbidden"),
    (werkzeug(404, "Not Found", "The requested URL was not found on the server."), {}, "not_found"),
    (werkzeug(405, "Method Not Allowed", "The method is not allowed."), {}, "method_not_allowed"),
    (werkzeug(500, "Internal Server Error", "The server encountered an internal error."), {}, "upstream_error"),
    (werkzeug(403, "Forbidden", "Downloads are disabled for this layer"), {"download_route": True},
     "download_blocked"),
    (httpx.Response(200, text="Status: 400 Bad request\r\n\r\n<ows:ExceptionReport/>", headers={}),
     {"expect": "xml"}, "ogc_exception"),
    (httpx.Response(200, text="<ServiceExceptionReport><ServiceException>x</ServiceException></ServiceExceptionReport>",
                    headers={"content-type": "text/xml"}), {"expect": "image"}, "ogc_exception"),
    (httpx.Response(200, content=b"", headers={"content-type": "None"}), {}, "empty_response"),
    (httpx.Response(200, content=b""), {"expect": "xml"}, "empty_response"),
    (httpx.Response(200, text="<!DOCTYPE html><html>login page</html>", headers={"content-type": "text/html"}),
     {}, "upstream_error"),
    (httpx.Response(200, text="not json at all", headers={"content-type": "text/plain"}), {}, "upstream_error"),
    (httpx.Response(200, text="{broken", headers={"content-type": "application/json"}), {}, "upstream_error"),
    (httpx.Response(400, text="<p>Request Line is too large (4131 &gt; 4094)</p>",
                    headers={"content-type": "text/html"}), {}, "too_large"),
    (httpx.Response(400, text="Request Line is too large (4131 > 4094)", headers={"content-type": "text/html"}),
     {}, "too_large"),
    (httpx.Response(414, text="<html>URI Too Long</html>", headers={"content-type": "text/html"}), {}, "too_large"),
    (httpx.Response(502, text="bad gateway", headers={"content-type": "text/html"}), {}, "unavailable"),
    (httpx.Response(503, content=b""), {}, "unavailable"),
    (httpx.Response(504, text="<html>timeout</html>", headers={"content-type": "text/html"}), {}, "unavailable"),
]


@pytest.mark.parametrize("resp,kw,code", CASES)
def test_normalizer_table(resp, kw, code):
    kw = {"expect": "json", **kw}
    with pytest.raises(EnviroDataError) as ei:
        normalize(resp, endpoint_template=T, **kw)
    err = ei.value
    assert err.code == code
    assert err.endpoint_template == T
    assert err.hint  # every error carries a fixed hint


def test_request_line_hint_and_server_message_sanitized():
    resp = httpx.Response(400, text="<p>Request Line is too large (4131 &gt; 4094)</p>",
                          headers={"content-type": "text/html"})
    with pytest.raises(EnviroDataError) as ei:
        normalize(resp, expect="json", endpoint_template=T)
    assert ei.value.hint == REQUEST_LINE_HINT
    assert ei.value.server_message == "Request Line is too large (4131 > 4094)"


def test_werkzeug_message_goes_to_server_message():
    with pytest.raises(EnviroDataError) as ei:
        normalize(werkzeug(400, "Bad Request", "Unsupported <b>format</b>‮"), expect="json",
                  endpoint_template=T)
    assert ei.value.server_message == "Unsupported format"
    assert ei.value.message == "the site returned HTTP 400"


def test_retryable_flags():
    with pytest.raises(EnviroDataError) as ei:
        normalize(httpx.Response(503, content=b""), expect="json", endpoint_template=T)
    assert ei.value.retryable
    with pytest.raises(EnviroDataError) as ei:
        normalize(werkzeug(500, "Internal Server Error", "x"), expect="json", endpoint_template=T)
    assert not ei.value.retryable


def test_success_paths():
    assert normalize(httpx.Response(200, json={"a": 1}), expect="json", endpoint_template=T) == {"a": 1}
    assert normalize(httpx.Response(204), expect="json", endpoint_template=T) is None
    png = b"\x89PNG\r\n\x1a\nxxxx"
    assert normalize(httpx.Response(200, content=png, headers={"content-type": "image/png"}), expect="image",
                     endpoint_template=T) == png


def test_authenticated_route_marks_possible_session_loss():
    with pytest.raises(EnviroDataError) as ei:
        normalize(httpx.Response(403, json={"error": "Forbidden"}), expect="json", endpoint_template=T,
                  authenticated_route=True)
    assert ei.value.details.get("possible_session_loss") is True


def test_error_repr_has_no_url():
    e = EnviroDataError("timeout", "the site did not answer in time")
    assert "http" not in repr(e) and "http" not in str(e)
