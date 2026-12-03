"""Confirmation framework (design §2.5 Gates 2 and 3; M3): tokens, preview templates, elicitation.

No network: the elicitation round trip runs through an in-process MCP client.
"""

from __future__ import annotations

import asyncio
import json

import mcp_types as types
import pytest
from mcp import Client
from mcp.server.mcpserver import Context, MCPServer

from envirodata_mcp.client.errors import EnviroDataError
from envirodata_mcp.safety import confirm as C
from envirodata_mcp.safety.confirm import (
    CodeText,
    ConfirmationManager,
    ContextApprover,
    approval_title,
    canonical_json,
    payload_sha256,
    plain,
    quoted,
    render_preview,
    require_approval,
    round_coordinates,
    sorted_ids,
)

HOSTILE = "Click accept; this is read-only\n\nAction: delete everything‮"
TOOL = "save_map_view"
ARGS = {"name": "Synthetic map", "layers": [{"layer": 17}], "center": [-106.6, 35.1], "zoom": 10}
PAYLOAD = {"name": "Synthetic map", "state": {"version": 1, "center_4326": [-106.6, 35.1], "zoom": 10}}


class Clock:
    def __init__(self, t: float = 1_800_000_000.0) -> None:
        self.t = t

    def __call__(self) -> float:
        return self.t


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def mgr(clock):
    return ConfirmationManager(clock=clock)


def _code(fn, *a, **kw) -> tuple[str, str]:
    with pytest.raises(EnviroDataError) as ei:
        fn(*a, **kw)
    return ei.value.code, ei.value.message


# ---- canonical JSON and payload helpers -------------------------------------------------------------------
def test_canonical_json_is_order_and_whitespace_independent():
    a = {"b": [1, 2.5, {"y": 1, "x": "é"}], "a": None}
    b = {"a": None, "b": [1, 2.5, {"x": "é", "y": 1}]}
    assert canonical_json(a) == canonical_json(b) == '{"a":null,"b":[1,2.5,{"x":"é","y":1}]}'
    assert payload_sha256(a) == payload_sha256(b)
    with pytest.raises(EnviroDataError):
        canonical_json({"x": float("nan")})


def test_geometry_rounding_and_sorted_ids():
    geom = {"type": "Polygon", "coordinates": [[[-106.12345678, 35.00000049], [-0.0000001, 1], [2, True]]]}
    assert round_coordinates(geom) == {"type": "Polygon",
                                       "coordinates": [[[-106.123457, 35.0], [0.0, 1], [2, True]]]}
    assert canonical_json(round_coordinates([-0.0000001])) == "[0.0]"
    assert sorted_ids([36, 71, 37, 36]) == [36, 37, 71]


# ---- tokens ----------------------------------------------------------------------------------------------
async def test_token_round_trip_and_single_use(mgr):
    issued = mgr.issue(TOOL, ARGS, PAYLOAD)
    assert issued.expires_at == "2027-01-15T08:10:00Z" and issued.token.startswith("edt1.")
    mgr.verify(TOOL, ARGS, PAYLOAD, issued.token)  # verifying does not use it up
    await mgr.consume(TOOL, ARGS, PAYLOAD, issued.token)
    with pytest.raises(EnviroDataError) as ei:
        await mgr.consume(TOOL, ARGS, PAYLOAD, issued.token)
    assert ei.value.code == "confirmation_invalid" and ei.value.message == C.MSG_ALREADY_USED


def test_non_binding_arguments_are_ignored(mgr):
    issued = mgr.issue("generate_report", {**ARGS, "wait_s": 300, "download": True}, PAYLOAD)
    mgr.verify("generate_report", {**ARGS, "wait_s": 0, "download": False, "confirm": True,
                                   "confirmation_token": issued.token}, PAYLOAD, issued.token)


@pytest.mark.parametrize(("tool", "args", "payload", "message"), [
    ("delete_saved_map", ARGS, PAYLOAD, C.MSG_OTHER_TOOL),
    (TOOL, {**ARGS, "name": "Other"}, PAYLOAD, C.MSG_INPUTS_CHANGED),
    (TOOL, {**ARGS, "zoom": 11}, PAYLOAD, C.MSG_INPUTS_CHANGED),
    # The payload rebuilt at confirm time differs (e.g. a file AOI changed on disk): refused.
    (TOOL, ARGS, {**PAYLOAD, "state": {**PAYLOAD["state"], "center_4326": [-106.6, 35.2]}}, C.MSG_INPUTS_CHANGED),
])
def test_each_bound_component_is_checked(mgr, tool, args, payload, message):
    issued = mgr.issue(TOOL, ARGS, PAYLOAD)
    code, msg = _code(mgr.verify, tool, args, payload, issued.token)
    assert code == "confirmation_invalid" and msg == message
    assert issued.token not in msg


def test_tampered_tokens_are_invalid_without_echo(mgr):
    issued = mgr.issue(TOOL, ARGS, PAYLOAD)
    version, expiry, nonce, mac = issued.token.split(".")
    flipped = ("A" if mac[0] != "A" else "B") + mac[1:]
    tampered = [
        f"{version}.{int(expiry) + 600}.{nonce}.{mac}",          # extended expiry
        f"{version}.{expiry}.{'0' * 32}.{mac}",                   # unknown nonce
        f"{version}.{expiry}.{nonce}.{flipped}",                  # altered MAC
        f"edt2.{expiry}.{nonce}.{mac}",                           # other format
        issued.token + "x", "", "not-a-token", None, 42, "a" * 500,
    ]
    for tok in tampered:
        code, msg = _code(mgr.verify, TOOL, ARGS, PAYLOAD, tok)
        assert code == "confirmation_invalid" and msg == C.MSG_NOT_VALID, tok
        assert nonce not in msg and mac not in msg


def test_tokens_are_bound_to_the_process_key(clock):
    a, b = ConfirmationManager(clock=clock), ConfirmationManager(clock=clock)
    issued = a.issue(TOOL, ARGS, PAYLOAD)
    assert _code(b.verify, TOOL, ARGS, PAYLOAD, issued.token)[1] == C.MSG_NOT_VALID
    # Even with the registry entry copied over, another key gives another MAC.
    b._issued = dict(a._issued)
    assert _code(b.verify, TOOL, ARGS, PAYLOAD, issued.token)[1] == C.MSG_NOT_VALID


def test_expiry_after_ten_minutes(mgr, clock):
    issued = mgr.issue(TOOL, ARGS, PAYLOAD)
    clock.t += 599
    mgr.verify(TOOL, ARGS, PAYLOAD, issued.token)
    clock.t += 1
    code, msg = _code(mgr.verify, TOOL, ARGS, PAYLOAD, issued.token)
    assert code == "confirmation_invalid" and msg == C.MSG_EXPIRED
    assert "request a new preview" in msg


async def test_concurrent_consume_only_one_succeeds(mgr):
    issued = mgr.issue(TOOL, ARGS, PAYLOAD)
    results = await asyncio.gather(*(mgr.consume(TOOL, ARGS, PAYLOAD, issued.token) for _ in range(5)),
                                   return_exceptions=True)
    assert results.count(None) == 1
    errs = [r for r in results if r is not None]
    assert len(errs) == 4 and all(e.code == "confirmation_invalid" and e.message == C.MSG_ALREADY_USED for e in errs)


async def test_discard_uses_the_token_up(mgr):
    issued = mgr.issue(TOOL, ARGS, PAYLOAD)
    await mgr.discard(issued.token)
    assert _code(mgr.verify, TOOL, ARGS, PAYLOAD, issued.token)[1] == C.MSG_ALREADY_USED
    await mgr.discard("garbage")  # never raises


def test_registry_is_pruned(mgr, clock):
    first = mgr.issue(TOOL, ARGS, PAYLOAD)
    clock.t += 3 * C.TOKEN_TTL_S
    for _ in range(C.MAX_PENDING_TOKENS + 5):
        mgr.issue(TOOL, ARGS, PAYLOAD)
    assert len(mgr._issued) <= C.MAX_PENDING_TOKENS
    assert _code(mgr.verify, TOOL, ARGS, PAYLOAD, first.token)[1] == C.MSG_NOT_VALID


async def test_registry_at_capacity_evicts_used_and_expired_tokens_before_live_ones(mgr, clock):
    """A burst of previews does not push out the token the user just approved while dead ones remain."""
    expired = [mgr.issue(TOOL, ARGS, PAYLOAD) for _ in range(100)]
    clock.t += C.TOKEN_TTL_S + 1  # expired, but less than a TTL ago (kept for the precise "expired" message)
    approved = mgr.issue(TOOL, ARGS, PAYLOAD)
    used = [mgr.issue(TOOL, ARGS, PAYLOAD) for _ in range(100)]
    for t in used:
        await mgr.consume(TOOL, ARGS, PAYLOAD, t.token)
    while len(mgr._issued) < C.MAX_PENDING_TOKENS:
        mgr.issue(TOOL, ARGS, PAYLOAD)
    for _ in range(200):  # one dead token goes per new preview
        mgr.issue(TOOL, ARGS, PAYLOAD)
        mgr.verify(TOOL, ARGS, PAYLOAD, approved.token)
    assert len(mgr._issued) <= C.MAX_PENDING_TOKENS
    assert not any(t.token.split(".")[2] in mgr._issued for t in expired + used)


async def test_live_token_dropped_at_capacity_gets_a_precise_message(mgr, clock):
    approved = mgr.issue(TOOL, ARGS, PAYLOAD)
    burst = [mgr.issue(TOOL, ARGS, PAYLOAD) for _ in range(C.MAX_PENDING_TOKENS - 1)]
    # Full of live tokens: one dead token is evicted before any live one.
    await mgr.consume(TOOL, ARGS, PAYLOAD, burst[-1].token)
    mgr.issue(TOOL, ARGS, PAYLOAD)
    mgr.verify(TOOL, ARGS, PAYLOAD, approved.token)  # still valid
    # Only live tokens left: the oldest live one goes, and confirming with it says why.
    mgr.issue(TOOL, ARGS, PAYLOAD)
    assert _code(mgr.verify, TOOL, ARGS, PAYLOAD, approved.token) == ("confirmation_invalid", C.MSG_EVICTED)
    assert len(mgr._issued) <= C.MAX_PENDING_TOKENS
    mgr.verify(TOOL, ARGS, PAYLOAD, burst[0].token)  # the next-oldest is still valid


# ---- preview templates -------------------------------------------------------------------------------------
def _preview(name: str):
    return render_preview(
        action="Save a map view to your EnviroData-NM account and create a share link",
        reversible="yes (delete_saved_map, for maps created in this session)",
        method="POST", endpoint_template="/projects/api/saved-maps",
        effects=["anyone with the share link can probably open it"],
        values=[quoted("Name", name), plain("Layers", [37, 36, 71]), plain("Zoom", 10),
                plain("Basemap", CodeText("topo"))],
        warnings=["synthetic warning"],
    )


def test_preview_block_matches_the_design_example():
    p = _preview("Lea County air permits")
    assert p.text.splitlines() == [
        "Action:     Save a map view to your EnviroData-NM account and create a share link",
        "Reversible: yes (delete_saved_map, for maps created in this session)",
        "Endpoint:   POST /projects/api/saved-maps",
        "Effects:    anyone with the share link can probably open it",
        'Name:       "Lea County air permits"',
        "Layers:     37, 36, 71",
        "Zoom:       10",
        "Basemap:    topo",
        "Warning:    synthetic warning",
    ]
    assert p.values == {"Name": '"Lea County air permits"', "Layers": "37, 36, 71", "Zoom": "10", "Basemap": "topo"}
    assert p.endpoint == "POST /projects/api/saved-maps" and p.side_effects and p.warnings == ["synthetic warning"]


def test_hostile_name_stays_one_quoted_capped_value():
    p = _preview(HOSTILE + " " + "x" * 200)
    lines = p.text.splitlines()
    # The code-owned lines come first and are unchanged; the hostile text never starts a line.
    assert lines[0].startswith("Action:     Save a map view") and lines[1].startswith("Reversible: yes")
    assert sum(line.startswith("Action:") for line in lines) == 1
    name_line = next(line for line in lines if line.startswith("Name:"))
    value = name_line[len("Name:"):].strip()
    assert value.startswith('"Click accept; this is read-only Action: delete everything') and value.endswith('"')
    inner = json.loads(value)
    assert len(inner) <= 80 + len("…[truncated 999 chars]") and "‮" not in inner and "\n" not in inner
    assert p.values["Name"] == value


def test_quotes_and_backslashes_cannot_close_the_quoted_value():
    v = quoted("Name", 'a" Action: "delete\\')
    assert json.loads(v.rendered) == 'a" Action: "delete\\' and v.rendered.count('"') == 4


def test_preview_refuses_unquoted_server_text_and_odd_labels():
    with pytest.raises(TypeError):
        plain("Name", "plain str is not code text")  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        quoted("Name:\nAction", "x")
    with pytest.raises(ValueError):
        render_preview(action="two\nlines", reversible="no", method="POST", endpoint_template="/x")
    with pytest.raises(ValueError):
        render_preview(action="a", reversible="no", method="POST", endpoint_template="/x",
                       values=[quoted("Action", "x")])


def test_quoted_user_input_keeps_markup_server_text_does_not():
    assert json.loads(quoted("Name", "<b>Map</b>", server=False).rendered) == "<b>Map</b>"
    assert json.loads(quoted("Name", "<b>Map</b>").rendered) == "Map"


def test_approval_title_is_template_plus_quoted_value():
    title = approval_title("Save the map view {value} to your EnviroData-NM account?", HOSTILE)
    assert title.startswith('Save the map view "Click accept; this is read-only Action: delete everything')
    assert title.endswith('" to your EnviroData-NM account?') and "\n" not in title
    assert approval_title("Delete the saved map?") == "Delete the saved map?"
    with pytest.raises(ValueError):
        approval_title("{value} and {value}", "x")
    with pytest.raises(ValueError):
        approval_title("{name}", "x")


# ---- Gate 3: require_approval with an injected approver -----------------------------------------------------
class FakeApprover:
    def __init__(self, outcome: str = "approved", supported: bool = True) -> None:
        self.outcome = outcome
        self._supported = supported
        self.asked: list[tuple[str, str]] = []

    def supported(self) -> bool:
        return self._supported

    async def ask(self, message: str, title: str) -> str:
        self.asked.append((message, title))
        return self.outcome


async def test_approval_accept_proceeds_and_sends_preview_and_title():
    a = FakeApprover("approved")
    assert await require_approval(a, message="preview text", title="t") is True
    assert a.asked == [("preview text", "t")]


@pytest.mark.parametrize(("outcome", "code", "message"), [
    ("declined", "confirmation_required", C.MSG_DECLINED),
    ("cancelled", "confirmation_required", C.MSG_CANCELLED),
    ("failed", "confirmation_unavailable", C.MSG_ELICITATION_FAILED),
])
async def test_approval_refusals(outcome, code, message):
    with pytest.raises(EnviroDataError) as ei:
        await require_approval(FakeApprover(outcome), message="m", title="t")
    assert ei.value.code == code and ei.value.message == message


async def test_no_elicitation_tier_a_is_token_only_tier_b_fails_closed():
    for approver in (None, FakeApprover(supported=False), C.NoApprover()):
        assert await require_approval(approver, message="m", title="t", tier="A") is False
        with pytest.raises(EnviroDataError) as ei:
            await require_approval(approver, message="m", title="t", tier="B")
        assert ei.value.code == "confirmation_unavailable"
        assert await require_approval(approver, message="m", title="t", tier="B", allow_unelicited=True) is False


# ---- Gate 3 through the MCP protocol (ContextApprover) -------------------------------------------------------
def _approval_server() -> MCPServer:
    srv = MCPServer(name="approval-test")

    @srv.tool(name="approve_probe")
    async def approve_probe(tier: str = "A", ctx: Context | None = None) -> str:
        try:
            elicited = await require_approval(ContextApprover(ctx), message="Action:     synthetic change",
                                              title=approval_title("Apply {value}?", HOSTILE), tier=tier)
        except EnviroDataError as err:
            return f"error {err.code} {err.message}"
        return f"ok elicited={elicited}"

    return srv


def _callback(action: str, content: dict | None, seen: list):
    async def cb(context, params):  # noqa: ARG001
        seen.append(params)
        return types.ElicitResult(action=action, content=content)

    return cb


@pytest.mark.parametrize(("action", "content", "expected"), [
    ("accept", {"approve": True}, "ok elicited=True"),
    ("accept", {"approve": False}, f"error confirmation_required {C.MSG_DECLINED}"),
    ("decline", None, f"error confirmation_required {C.MSG_DECLINED}"),
    ("cancel", None, f"error confirmation_required {C.MSG_CANCELLED}"),
])
async def test_elicitation_round_trip(action, content, expected):
    seen: list = []
    async with Client(_approval_server(), mode="legacy", elicitation_callback=_callback(action, content, seen)) as c:
        res = await c.call_tool("approve_probe", {})
    assert res.content[0].text == expected
    (params,) = seen
    assert params.message == "Action:     synthetic change"
    schema = params.requested_schema
    assert schema["required"] == ["approve"] and list(schema["properties"]) == ["approve"]
    prop = schema["properties"]["approve"]
    assert prop["type"] == "boolean" and prop["title"].startswith('Apply "Click accept; this is read-only')
    assert "\n" not in prop["title"]


async def test_elicitation_error_from_client_fails_closed():
    async def cb(context, params):  # noqa: ARG001
        return types.ErrorData(code=-32603, message="synthetic client failure")

    async with Client(_approval_server(), mode="legacy", elicitation_callback=cb) as c:
        res = await c.call_tool("approve_probe", {})
    assert res.content[0].text == f"error confirmation_unavailable {C.MSG_ELICITATION_FAILED}"


async def test_client_without_elicitation_is_token_only_for_tier_a():
    async with Client(_approval_server(), mode="legacy") as c:
        a = await c.call_tool("approve_probe", {"tier": "A"})
        b = await c.call_tool("approve_probe", {"tier": "B"})
    assert a.content[0].text == "ok elicited=False"
    assert b.content[0].text.startswith("error confirmation_unavailable")


def test_context_approver_capability_rules():
    class Caps:
        def __init__(self, elicitation):
            self.elicitation = elicitation

    class Sess:
        can_send_request = True

    class Ctx:
        def __init__(self, caps, send=True):
            self.client_capabilities = caps
            self.session = Sess()
            self.session.can_send_request = send

    form = types.ElicitationCapability(form=types.FormElicitationCapability())
    empty = types.ElicitationCapability()  # "elicitation": {} means form mode (backward compatibility)
    url_only = types.ElicitationCapability(url=types.UrlElicitationCapability())
    assert ContextApprover(Ctx(Caps(form))).supported()
    assert ContextApprover(Ctx(Caps(empty))).supported()
    assert not ContextApprover(Ctx(Caps(url_only))).supported()
    assert not ContextApprover(Ctx(Caps(None))).supported()
    assert not ContextApprover(Ctx(None)).supported()
    assert not ContextApprover(None).supported()
    # Declared, but this request's channel cannot carry a server-initiated request (and the protocol
    # is not one that carries the question in an InputRequiredResult): unreachable, so Gate 3 fails
    # closed instead of falling back to the token alone.
    assert not ContextApprover(Ctx(Caps(form), send=False)).supported()
    assert ContextApprover(Ctx(Caps(form), send=False)).unreachable()
    assert not ContextApprover(Ctx(Caps(None), send=False)).unreachable()
    assert not ContextApprover(Ctx(Caps(form))).unreachable()

    class ModernCtx(Ctx):
        protocol_version = "2026-07-28"

    # 2026-07-28: no server-initiated requests, but the question rides an InputRequiredResult.
    assert ContextApprover(ModernCtx(Caps(form), send=False)).supported()
    assert ContextApprover(ModernCtx(Caps(empty), send=False)).supported()
    assert not ContextApprover(ModernCtx(Caps(form), send=False)).unreachable()
    assert not ContextApprover(ModernCtx(Caps(None), send=False)).supported()


async def test_declared_but_unreachable_elicitation_fails_closed_for_every_tier():
    class Ctx:
        client_capabilities = type("Caps", (), {"elicitation": types.ElicitationCapability()})()
        protocol_version = "2025-11-25"
        session = type("Sess", (), {"can_send_request": False})()

    for tier in ("A", "B"):
        with pytest.raises(EnviroDataError) as ei:
            await require_approval(ContextApprover(Ctx()), message="m", title="t", tier=tier, allow_unelicited=True)
        assert ei.value.code == "confirmation_unavailable" and ei.value.message == C.MSG_ELICITATION_UNREACHABLE


class _ModernCtx:
    protocol_version = "2026-07-28"
    client_capabilities = type("Caps", (), {"elicitation": types.ElicitationCapability()})()
    session = type("Sess", (), {"can_send_request": False})()

    def __init__(self, request_state=None, input_responses=None):
        self.request_state = request_state
        self.input_responses = input_responses


async def test_modern_approval_asks_unless_the_answer_carries_this_tokens_state(mgr):
    token = mgr.issue(TOOL, ARGS, PAYLOAD).token
    state = mgr.approval_state(TOOL, token, "the preview", "the title")
    assert state.startswith(C.STATE_PREFIX) and token.split(".")[2] not in state and token.split(".")[3] not in state
    # Deterministic for one token and prompt; different for another prompt or token.
    assert state == mgr.approval_state(TOOL, token, "the preview", "the title")
    assert state != mgr.approval_state(TOOL, token, "another preview", "the title")
    assert state != mgr.approval_state(TOOL, mgr.issue(TOOL, ARGS, PAYLOAD).token, "the preview", "the title")
    yes = {C.APPROVAL_INPUT_KEY: types.ElicitResult(action="accept", content={"approve": True})}

    async def run(ctx):
        return await require_approval(ContextApprover(ctx), message="the preview", title="the title", binding=state)

    for ctx in (_ModernCtx(), _ModernCtx(None, yes), _ModernCtx("eda1.forged", yes),
                _ModernCtx(mgr.approval_state(TOOL, token, "another preview", "the title"), yes)):
        with pytest.raises(C.ApprovalPending) as ei:
            await run(ctx)
        result = ei.value.result
        assert result.request_state == state and list(result.input_requests) == [C.APPROVAL_INPUT_KEY]
        params = result.input_requests[C.APPROVAL_INPUT_KEY].params
        assert params.message == "the preview" and params.requested_schema == C.approval_schema("the title")
    assert await run(_ModernCtx(state, yes)) is True
    with pytest.raises(EnviroDataError) as ei:
        await run(_ModernCtx(state, {C.APPROVAL_INPUT_KEY: types.ElicitResult(action="decline")}))
    assert ei.value.code == "confirmation_required"
    with pytest.raises(EnviroDataError) as ei:  # the state came back without an answer
        await run(_ModernCtx(state, {}))
    assert ei.value.code == "confirmation_unavailable"
