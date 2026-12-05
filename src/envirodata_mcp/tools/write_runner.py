"""The generic runner for tier-A write tools (design §2.5, §7.1, §9.3; M3).

A write tool validates its inputs, does its read-only GETs, and builds a :class:`WritePlan` **on
every call** (the payload is rebuilt from the current inputs at confirm time). It then calls
:func:`run_write`:

Both branches need the writes tier (``forbidden_by_policy`` otherwise).

- **Preview** (``confirm`` false): no state-changing request. A confirmation token is issued for
  exactly this tool, these semantic arguments and this payload; the result is
  ``{preview, confirmation_token, expires_at}``.

- **Confirm** (``confirm`` true):

  1. a token is required (``confirmation_required``);
  2. the request budget must cover the write (and a pending login);
  3. the token is checked against the rebuilt payload (``confirmation_invalid``);
  4. Gate 3: an elicitation prompt when the client supports it (a decline or dismissal uses the
     token up and returns ``confirmation_required``); otherwise the token alone (tier A). On the
     2026-07-28 protocol the prompt is an ``InputRequiredResult`` (``ApprovalPending``, returned by
     ``run_tool``); the client retries the call with the answer and steps 1-4 run again. A client
     that declared elicitation on a request that cannot carry it fails closed;
  5. the token is consumed under the manager's lock, **before** the write;
  6. ``before_write`` runs (for example the report-job quota takes its slot);
  7. one state-changing request through the session's single-send path, inside a one-shot write
     permit (no retry, except the 302-to-login rule of §3.2);
  8. success needs one of the plan's 2xx statuses **and**, where the plan says the body has it,
     ``success: true``; any disagreement, or a body ``on_success`` cannot read, is
     ``outcome_unknown`` with the plan's fixed hint. So is any unexpected exception once the
     request may have been sent (it is never reported as a plain failure);
  9. one audit-log entry for every request that was sent (or may have been).
"""

from __future__ import annotations

import inspect
import logging
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from typing import Any, Literal

from mcp_types import ToolAnnotations
from pydantic import BaseModel, Field

from ..client.errors import HINTS, EnviroDataError
from ..client.session import WriteResponse, write_permit
from ..safety.confirm import MSG_NO_CONFIRMATION, Approver, PreviewOut, require_approval
from ..safety.provenance import CallContext
from .common import AppState

log = logging.getLogger("envirodata_mcp.writes")

MSG_WRITES_OFF = "write tools are not enabled for this server process"
MSG_NOT_CONFIRMED = "the site's answer does not confirm the change (its HTTP status and success flag disagree)"
MSG_UNREADABLE = "the site accepted the change, but its answer could not be read"
MSG_SEND_FAILED = "the change may have been sent, but the server could not handle the site's answer"
HINT_PREVIEW_FIRST = (
    "call the tool without confirm first, show the preview to the user, and confirm only after approval"
)


# Annotations for write tools (design §2.5 "Further rules"): never read-only, open world; not idempotent,
# except deletes, which are destructive and idempotent. destructiveHint is also true on irreversible tools.
WRITE_ANNOTATIONS = ToolAnnotations(read_only_hint=False, destructive_hint=False, idempotent_hint=False,
                                    open_world_hint=True)
IRREVERSIBLE_WRITE_ANNOTATIONS = ToolAnnotations(read_only_hint=False, destructive_hint=True,
                                                 idempotent_hint=False, open_world_hint=True)
DELETE_ANNOTATIONS = ToolAnnotations(read_only_hint=False, destructive_hint=True, idempotent_hint=True,
                                     open_world_hint=True)


@dataclass
class WritePlan:
    """Everything a write needs, rebuilt on every call (preview and confirm)."""

    tool: str
    method: Literal["POST", "PATCH", "DELETE"]
    path: str
    template: str
    payload: Any
    args: Mapping[str, Any]
    preview: PreviewOut
    approval_title: str
    outcome_unknown_hint: str
    tier: Literal["A", "B"] = "A"
    success_statuses: frozenset[int] = frozenset({200, 201})
    require_success_true: bool = True
    # Ids known before the write (a map id to delete, a project id), for the audit log.
    audit_ids: dict[str, Any] = field(default_factory=dict)


@dataclass
class WriteSuccess:
    """What ``on_success`` returns: the tool's result and the new ids for the audit log."""

    result: dict[str, Any]
    audit_ids: dict[str, Any] = field(default_factory=dict)


class PreviewFields(BaseModel):
    """Output fields of a preview call (design §9.3 "Common outputs"), for write tools' result models."""

    preview: PreviewOut | None = Field(None, description="without confirm: what the confirmed call would change")
    confirmation_token: str | None = Field(
        None, description="without confirm: pass it back with confirm=true after the user approves (single use)")
    expires_at: str | None = Field(None, description="without confirm: when the token expires (UTC, 10 minutes)")


OnSuccess = Callable[[WriteResponse], "WriteSuccess | Awaitable[WriteSuccess]"]


def _success_flag_ok(plan: WritePlan, resp: WriteResponse) -> bool:
    if resp.status not in plan.success_statuses:
        return False
    if plan.require_success_true:
        return isinstance(resp.body, dict) and resp.body.get("success") is True
    return True


def _outcome_unknown(plan: WritePlan, message: str, err: EnviroDataError | None = None) -> EnviroDataError:
    hint = plan.outcome_unknown_hint
    if err is not None and err.code == "outcome_unknown" and err.hint and err.hint != HINTS["outcome_unknown"]:
        hint = err.hint  # a more specific fixed hint from the tool (for example with a job_id)
    return EnviroDataError(
        "outcome_unknown", message, retryable=False, hint=hint,
        http_status=err.http_status if err is not None else None, endpoint_template=plan.template,
        details=err.details if err is not None and err.code == "outcome_unknown" else None,
    )


async def run_write(
    state: AppState,
    call: CallContext,
    plan: WritePlan,
    *,
    confirm: bool,
    confirmation_token: str | None,
    approver: Approver | None,
    on_success: OnSuccess,
    before_write: Callable[[], Any] | None = None,
    after_failure: Callable[[EnviroDataError], Any] | None = None,
) -> dict[str, Any]:
    """Preview or confirm one write (see the module docstring). Returns the preview fields, or the
    result from ``on_success``."""
    manager = state.confirmations
    session = state.require_session()
    if not session.writes_enabled:
        raise EnviroDataError("forbidden_by_policy", MSG_WRITES_OFF)
    if not confirm:
        issued = manager.issue(plan.tool, plan.args, plan.payload)
        log.info("write tool %s: preview issued", plan.tool)
        return {"preview": plan.preview.model_dump(mode="json"), "confirmation_token": issued.token,
                "expires_at": issued.expires_at}

    if not confirmation_token:
        raise EnviroDataError("confirmation_required", MSG_NO_CONFIRMATION, hint=HINT_PREVIEW_FIRST)
    call.budget.check_estimate(1 + (0 if session.logged_in else 1), what=plan.tool)
    manager.verify(plan.tool, plan.args, plan.payload, confirmation_token)
    try:
        elicited = await require_approval(
            approver, message=plan.preview.text, title=plan.approval_title, tier=plan.tier,
            allow_unelicited=state.settings.allow_unelicited_project_writes,
            binding=manager.approval_state(plan.tool, confirmation_token, plan.preview.text, plan.approval_title),
        )
    except EnviroDataError as err:
        if err.code == "confirmation_required":  # the user said no (or dismissed it): a new preview is needed
            await manager.discard(confirmation_token)
        log.info("write tool %s: not approved (%s)", plan.tool, err.code)
        raise
    await manager.consume(plan.tool, plan.args, plan.payload, confirmation_token)
    log.info("write tool %s: confirmed (%s)", plan.tool, "elicitation" if elicited else "token only")
    if before_write is not None:
        before_write()

    audit = state.get_audit()
    call.add_endpoint(plan.template)
    try:
        with write_permit():
            resp = await session.send_write(plan.method, plan.path, json_body=plan.payload)
    except EnviroDataError as err:
        if err.code == "outcome_unknown":
            err = _outcome_unknown(plan, err.message, err)
        audit.record(tool=plan.tool, endpoint_template=plan.template, ids=plan.audit_ids, outcome=err.code)
        if after_failure is not None:
            after_failure(err)
        log.info("write tool %s: %s", plan.tool, err.code)
        raise err from None
    except Exception as exc:
        # Anything else once the request may have been sent (an answer the parser chokes on, for
        # example): the change may have happened, so it is outcome_unknown with the plan's hint.
        log.error("write tool %s: handling the answer failed (%s)", plan.tool, type(exc).__name__)
        unknown = _outcome_unknown(plan, MSG_SEND_FAILED)
        audit.record(tool=plan.tool, endpoint_template=plan.template, ids=plan.audit_ids, outcome=unknown.code)
        if after_failure is not None:
            after_failure(unknown)
        raise unknown from None
    except BaseException:
        # Cancelled (or crashed) while the request may have been on its way.
        audit.record(tool=plan.tool, endpoint_template=plan.template, ids=plan.audit_ids, outcome="outcome_unknown")
        if after_failure is not None:
            after_failure(EnviroDataError("outcome_unknown", "the call was cancelled while the change was being sent"))
        raise
    call.mark_retrieved()

    if not _success_flag_ok(plan, resp):
        err = _outcome_unknown(plan, MSG_NOT_CONFIRMED)
        err.http_status = resp.status
        audit.record(tool=plan.tool, endpoint_template=plan.template, ids=plan.audit_ids, outcome=err.code)
        if after_failure is not None:
            after_failure(err)
        raise err
    try:
        out = on_success(resp)
        success = await out if inspect.isawaitable(out) else out
    except Exception as exc:  # noqa: BLE001 - the change was accepted; never report it as a plain failure
        err = exc if isinstance(exc, EnviroDataError) else None
        if err is None:
            log.error("write tool %s: reading the answer failed (%s)", plan.tool, type(exc).__name__)
        message = err.message if err is not None and err.code == "outcome_unknown" else MSG_UNREADABLE
        unknown = _outcome_unknown(plan, message, err)
        unknown.http_status = resp.status
        audit.record(tool=plan.tool, endpoint_template=plan.template, ids=plan.audit_ids, outcome=unknown.code)
        if after_failure is not None:
            after_failure(unknown)
        raise unknown from None
    ids = {**plan.audit_ids, **success.audit_ids}
    audit.record(tool=plan.tool, endpoint_template=plan.template, ids=ids, outcome="ok")
    log.info("write tool %s: ok", plan.tool)
    return success.result
