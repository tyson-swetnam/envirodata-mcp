"""Opt-in live check of the M2 exit criteria (design §11.4 "Authenticated GET set", §12 M2).

Run with::

    ENVIRODATA_LIVE=1 ENVIRODATA_LIVE_AUTH=1 ENVIRODATA_ENV_FILE=/absolute/path/to/envirodata.env \\
        uv run pytest -m live tests/live/test_live_account.py

Skipped unless both flags are set **and** an account is configured through the normal
configuration path (``load_settings()``: the process environment, or the dotenv file named by an
absolute, private ``ENVIRODATA_ENV_FILE``), with testing mode off.

What it does, read-only toward the site (about 12 requests at 1 req/s, plus one 61 s pause):

1. **Login**: ``whoami(check=true)`` logs in lazily and probes the session (2 requests); it must
   report ``logged_in: true`` and an integer ``user_id``.
2. **Account tools**: ``list_projects``, ``list_report_templates`` (usable and own),
   ``list_saved_maps``, ``get_project`` and ``download_project_file`` on a project id that should
   not exist (both ``not_found``; nothing is downloaded or saved). One request each.
3. **Re-login**: after 61 s (logins are spaced at least 60 s apart), the session's cookie jar is
   force-cleared while the manager still believes it is logged in. ``list_projects`` then gets
   the observed 302 to the login page (auth B15), logs in again and retries: 3 requests.
4. **Logout**: leaving the MCP client runs the server's lifespan shutdown, which sends
   ``POST /auth/logout`` and clears the jar. Checked through the session manager's state and the
   request log line; the old cookie is **not** replayed against the site (auth §3: replay after
   logout is not to be tested without approval).
5. **PII scan**: every tool result (text and structured content), stdout, stderr and the
   captured log records must not contain the configured username, an email address (other than
   ``@example.invalid`` and the code-owned contact address), any session cookie value seen during
   the run, ``session=``, ``Set-Cookie`` or ``Cookie:``. Failures use fixed messages and never
   print what was searched for. Response bodies are never saved.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re

import pytest
from mcp import Client

from envirodata_mcp.config import load_settings
from envirodata_mcp.logging_setup import configure_logging
from envirodata_mcp.safety.disclaimer import CONTACT
from envirodata_mcp.server import build_server

pytestmark = [
    pytest.mark.live,
    pytest.mark.skipif(
        os.environ.get("ENVIRODATA_LIVE") != "1" or os.environ.get("ENVIRODATA_LIVE_AUTH") != "1",
        reason="set ENVIRODATA_LIVE=1 and ENVIRODATA_LIVE_AUTH=1 (and configure an account) to run",
    ),
]

MISSING_PROJECT_ID = 999_999  # observed 404 {"error":"Project not found"} (auth §9 #4)
LOGIN_SPACING_S = 61  # the session manager allows one login attempt per 60 s
EMAIL_RE = re.compile(r"[A-Za-z0-9._%+'-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}")
ALLOWED_EMAIL_DOMAINS = ("@example.invalid",)
ALLOWED_EMAILS = (CONTACT,)  # code-owned contact address in the terms texts
COOKIE_MARKERS = ("session=", "set-cookie", "cookie:")


def _require(cond: bool, message: str) -> None:
    """Fail with a fixed message: a plain ``assert`` would print the values it compared."""
    if not cond:
        pytest.fail(message, pytrace=False)


def _scan(text: str, *, username: str, cookies: set[str], what: str) -> None:
    if username and re.search(rf"(?<![A-Za-z0-9]){re.escape(username)}(?![A-Za-z0-9])", text, re.I):
        pytest.fail(f"the configured username appears in the {what}", pytrace=False)
    for m in EMAIL_RE.finditer(text):
        found = m.group(0).lower()
        if found in ALLOWED_EMAILS or found.endswith(ALLOWED_EMAIL_DOMAINS):
            continue
        pytest.fail(f"an email address appears in the {what}", pytrace=False)
    low = text.lower()
    if any(marker in low for marker in COOKIE_MARKERS):
        pytest.fail(f"a cookie header marker appears in the {what}", pytrace=False)
    if any(value and value in text for value in cookies):
        pytest.fail(f"a session cookie value appears in the {what}", pytrace=False)


async def test_live_m2_login_relogin_tools_logout_and_pii_scan(capfd, caplog):
    settings = load_settings()
    if not settings.has_credentials or settings.testing:
        pytest.skip("no account configured (process env or ENVIRODATA_ENV_FILE), or testing mode is on")
    username = settings.username.get_secret_value() if settings.username else ""
    configure_logging("DEBUG")
    root = logging.getLogger()
    root.addHandler(caplog.handler)
    caplog.handler.setLevel(logging.DEBUG)
    results: list[str] = []
    cookies: set[str] = set()
    try:
        server = build_server(settings)  # with its lifespan, so shutdown logs out
        session = server.app_state.session
        _require(session is not None, "the session manager was not created")

        def remember_cookies() -> None:
            cookies.update(c.value for c in session.client.http.cookies.jar if c.value and len(c.value) >= 8)

        async with Client(server) as c:
            async def run(name: str, args: dict, *, error: str | None = None) -> dict:
                res = await c.call_tool(name, args)
                out = res.structured_content or {}
                results.append(json.dumps(out))
                results.extend(getattr(part, "text", "") for part in res.content)
                if error is None:
                    _require(not res.is_error, f"{name} failed")
                else:
                    code = (out.get("error") or {}).get("code")
                    _require(bool(res.is_error) and code == error, f"{name} did not return {error}")
                return out

            # 1. Login (lazy) and a live probe.
            who = await run("whoami", {"check": True})
            _require(who.get("configured") is True and who.get("logged_in") is True, "whoami: not logged in")
            _require(who.get("check_error") is None, "whoami: the live check failed")
            uid = who.get("user_id")
            _require(isinstance(uid, int) and not isinstance(uid, bool), "whoami: user_id is not an integer")
            _require(isinstance(who.get("roles"), list), "whoami: roles is not a list")
            _require(session.logged_in, "the session manager is not logged in")
            remember_cookies()
            _require(bool(cookies), "no session cookie was set by the login")

            # 2. The account read tools.
            projects = await run("list_projects", {})
            _require(isinstance(projects.get("projects"), list), "list_projects: no list")
            usable = await run("list_report_templates", {"scope": "usable"})
            _require(all(isinstance(t.get("id"), int) for t in usable.get("templates", [])),
                     "list_report_templates(usable): bad ids")
            own = await run("list_report_templates", {"scope": "own"})
            _require(isinstance(own.get("templates"), list), "list_report_templates(own): no list")
            maps = await run("list_saved_maps", {})
            _require(all(m.get("share_url", "").startswith("https://envirodata-nm.unm.edu/explore/?map=")
                         for m in maps.get("maps", [])), "list_saved_maps: bad share link")
            await run("get_project", {"project_id": MISSING_PROJECT_ID}, error="not_found")
            await run("download_project_file", {"project_id": MISSING_PROJECT_ID, "file_id": 1}, error="not_found")

            # 3. Re-login: wait out the login spacing, drop the cookie, and read again.
            logins_before = caplog.text.count("POST /auth/login 200")
            await asyncio.sleep(LOGIN_SPACING_S)
            session.client.clear_cookies()
            _require(session.logged_in, "the manager should still believe it is logged in")
            again = await run("list_projects", {"include_status": False})
            _require(isinstance(again.get("projects"), list), "list_projects after re-login: no list")
            _require(caplog.text.count("POST /auth/login 200") == logins_before + 1, "no re-login happened")
            _require(session.logged_in, "the session manager is not logged in after the re-login")
            remember_cookies()

        # 4. Logout ran in the lifespan shutdown.
        _require(not session.logged_in, "still logged in after shutdown")
        _require(len(session.client.http.cookies) == 0, "the cookie jar was not cleared")
        _require(session.user_id is None and session.roles == [], "identity kept after logout")
        _require("POST /auth/logout 200" in caplog.text, "no successful logout request was logged")
    finally:
        root.removeHandler(caplog.handler)

    # 5. PII scan of everything the run produced.
    captured = capfd.readouterr()
    for text, what in (("\n".join(results), "tool results"), (captured.err, "stderr"),
                       (caplog.text, "log records"), (captured.out, "stdout")):
        _scan(text, username=username, cookies=cookies, what=what)
    # Request hygiene: only the expected endpoints, logged as templates.
    logged = set(re.findall(r"\b(GET|POST|PATCH|DELETE|PUT) (/\S*)", caplog.text))
    allowed = {("POST", "/auth/login"), ("POST", "/auth/logout"), ("GET", "/explore/api/user-projects"),
               ("GET", "/projects/status"), ("GET", "/explore/api/reports"), ("GET", "/projects/api/reports"),
               ("GET", "/projects/api/saved-maps"), ("GET", "/projects/{id}/detail")}
    _require(logged <= allowed, "a request outside the M2 read-only set was logged")
