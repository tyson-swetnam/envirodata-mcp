"""``whoami`` (design §6, §9.2): account status, tiers and flag sources. Always registered.

It never returns the username or the email: only ``user_id`` and ``roles`` from the cached login
response. ``check=true`` probes the session live (``GET /explore/api/user-projects``), logging in
lazily first if needed. Every text field is static, code-owned text.
"""

from __future__ import annotations

from pydantic import BaseModel, Field

from ..client.errors import EnviroDataError
from ..models import MetaResult
from ..safety.provenance import CallContext
from .common import AppState

ADVICE = (
    "Keep EnviroData-NM write tools set to 'ask every time' in your MCP client; never auto-allow them."
)

NOTE_NOT_CONFIGURED = (
    "No EnviroData-NM account is configured, so only the public tools are available. The user can set "
    "ENVIRODATA_USERNAME and ENVIRODATA_PASSWORD (or ENVIRODATA_ENV_FILE) in the MCP client configuration."
)
NOTE_TESTING = "Testing mode is on: credentials are never loaded and the account tools are off."
NOTE_DISABLED = (
    "The account tools are disabled for this server process after repeated failed logins (3 credential "
    "failures, or 5 attempts in a row without a success). The user should check the credentials and that "
    "EnviroData-NM is reachable, then restart the MCP server."
)
NOTE_NOT_LOGGED_IN = (
    "An account is configured. The server logs in on the first account tool call (or call whoami with "
    "check=true)."
)
NOTE_LOGGED_IN = "Logged in to EnviroData-NM."
NOTE_WRITES_NOT_SHIPPED = (
    "ENVIRODATA_ENABLE_WRITES is set, but the write tools are not available in this version of the server."
)


class WhoamiTiers(BaseModel):
    account: bool = Field(description="the authenticated read-only tools are registered and usable")
    writes: bool = Field(description="tier-A write tools (not available in this version)")
    project_writes: bool = Field(description="tier-B project writes (not shipped in v1)")


class WhoamiResult(MetaResult):
    configured: bool = Field(description="an account (username and password) is configured")
    logged_in: bool
    user_id: int | None = None
    roles: list[str] = Field(default_factory=list)
    tiers: WhoamiTiers
    flag_sources: dict[str, str] = Field(
        description="where each flag came from: 'process env' or 'default'; 'credentials' says where the "
                    "account came from (never the values)")
    hidden_tables_enabled: bool
    testing_mode: bool
    session_age_s: float | None = Field(None, description="seconds since the current login")
    account_disabled: bool = Field(False, description="true after repeated failed logins (until the server restarts)")
    checked: bool = Field(False, description="check=true: a live probe was attempted")
    check_error: str | None = Field(None, description="error code of a failed live check")
    notes: list[str] = Field(default_factory=list)
    advice: str = ADVICE


def _credentials_source(raw: str | None) -> str:
    if not raw:
        return "none"
    return "env file" if raw.startswith("env file") else raw


async def whoami_impl(state: AppState, call: CallContext, *, check: bool = False) -> WhoamiResult:
    settings = state.settings
    session = state.session
    configured = session is not None
    notes: list[str] = []
    checked = False
    check_error: str | None = None

    if session is not None and check and not session.disabled:
        checked = True
        try:
            await session.check()
        except EnviroDataError as err:
            check_error = err.code
        call.mark_retrieved()

    if settings.testing:
        notes.append(NOTE_TESTING)
    elif session is None:
        notes.append(NOTE_NOT_CONFIGURED)
    elif session.disabled:
        notes.append(NOTE_DISABLED)
    elif session.logged_in:
        notes.append(NOTE_LOGGED_IN)
    else:
        notes.append(NOTE_NOT_LOGGED_IN)
    if settings.enable_writes:
        notes.append(NOTE_WRITES_NOT_SHIPPED)

    sources = dict(settings.flag_sources)
    sources["credentials"] = _credentials_source(settings.credentials_source)
    logged_in = bool(session is not None and session.logged_in)
    user_id = session.user_id if logged_in and session is not None else None
    return WhoamiResult(
        configured=configured,
        logged_in=logged_in,
        user_id=user_id if isinstance(user_id, int) else None,
        roles=list(session.roles) if logged_in and session is not None else [],
        tiers=WhoamiTiers(
            account=bool(session is not None and not session.disabled),
            # M2: no write tool is registered, whatever ENVIRODATA_ENABLE_WRITES says.
            writes=False,
            project_writes=False,
        ),
        flag_sources=sources,
        hidden_tables_enabled=settings.enable_hidden_tables,
        testing_mode=settings.testing,
        session_age_s=session.session_age_s() if session is not None else None,
        account_disabled=bool(session is not None and session.disabled),
        checked=checked,
        check_error=check_error,
        notes=notes,
        meta=call.meta(data=False),
    )
