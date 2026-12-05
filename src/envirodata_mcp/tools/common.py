"""Shared tool plumbing: app state, the per-call wrapper, error results and size budget."""

from __future__ import annotations

import logging
import os
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from mcp_types import CallToolResult, ImageContent, InputRequiredResult, TextContent
from pydantic import BaseModel, ValidationError

from ..catalog.fields import FieldCache
from ..catalog.store import Catalog, CatalogStore, LayerRecord
from ..client.budget import RequestBudget, budget_scope
from ..client.errors import EnviroDataError
from ..client.http import EnviroDataClient
from ..client.session import SessionManager
from ..config import Settings
from ..safety.audit import AuditLog
from ..safety.budget import Path, enforce_result_budget, serialize
from ..safety.confirm import ApprovalPending, Approver, ConfirmationManager, ContextApprover
from ..safety.files import DownloadDir
from ..safety.provenance import CallContext
from ..safety.quotas import ReportJobQuota, SaveQuota
from ..safety.sanitize import sanitize_text

log = logging.getLogger("envirodata_mcp.tools")

Progress = Callable[[float, float | None, str | None], Awaitable[None]]


@dataclass
class AppState:
    settings: Settings
    client: EnviroDataClient
    catalog: CatalogStore
    fields: FieldCache
    extra: dict[str, Any] = field(default_factory=dict)
    # ENVIRODATA_DOWNLOAD_DIR, realpath() taken when the state is built (server start).
    downloads: DownloadDir | None = None
    # Created on the first save (it touches ENVIRODATA_CACHE_DIR).
    save_quota: SaveQuota | None = None
    # The authenticated session (design §3.2): present only when credentials are configured and
    # testing mode is off. It has its own client and cookie jar; ``client`` above stays anonymous.
    session: SessionManager | None = None
    # M3 write tools (design §2.5): confirmation tokens (random per-process HMAC key), the
    # per-process report-job quota, the optional audit log (created on first use), and the
    # factory that turns a request context into an elicitation approver (injectable for tests).
    confirmations: ConfirmationManager = field(default_factory=ConfirmationManager)
    report_jobs: ReportJobQuota = field(default_factory=ReportJobQuota)
    audit: AuditLog | None = None
    approver_factory: Callable[[Any], Approver] = ContextApprover

    @property
    def writes_enabled(self) -> bool:
        """Tier-A write tools are registered: ``ENVIRODATA_ENABLE_WRITES=1`` and an account is
        configured (testing mode off), so the session's allowlist includes the ``writes`` rows."""
        return self.session is not None and self.session.writes_enabled

    def get_audit(self) -> AuditLog:
        if self.audit is None:
            self.audit = AuditLog(self.settings.audit_log)
        return self.audit

    def approver(self, ctx: Any) -> Approver:
        return self.approver_factory(ctx)

    def require_session(self) -> SessionManager:
        """The session for an account tool, or ``auth_required`` / ``auth_failed`` before any I/O."""
        if self.session is None:
            raise EnviroDataError("auth_required", "no EnviroData-NM account is configured")
        if self.session.disabled:
            raise self.session.disabled_error()
        return self.session

    def get_downloads(self) -> DownloadDir:
        if self.downloads is None:
            self.downloads = DownloadDir(self.settings.download_dir)
        return self.downloads

    def get_save_quota(self) -> SaveQuota:
        if self.save_quota is None:
            self.save_quota = SaveQuota(self.settings.cache_dir)
        return self.save_quota

    async def get_catalog(self, call: CallContext, progress: Progress | None = None) -> Catalog:
        async def cat_progress(i: int, n: int, msg: str) -> None:
            if progress is not None:
                await progress(i, n, msg)

        cat = await self.catalog.get(warnings=call.warnings, progress=cat_progress)
        call.catalog_version = cat.version
        call.catalog_fetched_at = cat.fetched_at_iso
        return cat

    def note_catalog(self, call: CallContext) -> None:
        """Record the catalog version in meta without building the catalog."""
        cat = self.catalog.current
        if cat is not None:
            call.catalog_version = cat.version
            call.catalog_fetched_at = cat.fetched_at_iso


def layer_brief(rec: LayerRecord) -> dict[str, Any]:
    return {"id": rec.id, "name": rec.name, "title": rec.title}


def require_queryable(rec: LayerRecord) -> None:
    if not rec.queryable:
        raise EnviroDataError("invalid_input", "hidden table queryability not yet verified")


def error_result(err: EnviroDataError) -> CallToolResult:
    body = {"error": err.to_dict()}
    return CallToolResult(content=[TextContent(type="text", text=serialize(body))], structuredContent=body,
                          isError=True)


def ok_result(data: dict[str, Any], images: list[ImageContent] | None = None) -> CallToolResult:
    # The same JSON goes out twice (structuredContent and, for older clients, TextContent);
    # run_tool budgets each copy at half of ENVIRODATA_MAX_RESULT_CHARS (design §10.1).
    # Images (render_map) follow the text; they are capped by bytes by the tool, not by characters.
    content: list[TextContent | ImageContent] = [TextContent(type="text", text=serialize(data))]
    content.extend(images or [])
    return CallToolResult(content=content, structuredContent=data)


MAX_VALIDATION_PROBLEMS = 10


def validation_error(tool: str, exc: ValidationError) -> EnviroDataError:
    """Map an argument-schema failure to ``invalid_filter``/``invalid_input`` (design §10.4).

    Only locations and pydantic's own messages are kept; the rejected input values are not
    echoed and are never logged.
    """
    errors = exc.errors(include_url=False, include_input=False, include_context=False)
    code = "invalid_input"
    problems: list[dict[str, str]] = []
    for e in errors:
        loc = [str(p) for p in e.get("loc", ())]
        if loc and loc[0] == "filters":
            code = "invalid_filter"
        if len(problems) < MAX_VALIDATION_PROBLEMS:
            problems.append({"field": sanitize_text(".".join(loc), 120) or "",
                             "problem": sanitize_text(e.get("msg"), 160) or ""})
    log.info("tool %s rejected arguments: %s", tool, sorted({p["field"] for p in problems}))
    return EnviroDataError(code, "the arguments do not match the tool's input schema",
                           details={"problems": problems, "problems_total": len(errors)})


def _crash_site(exc: BaseException) -> str:
    tb = exc.__traceback__
    while tb is not None and tb.tb_next is not None:
        tb = tb.tb_next
    if tb is None:
        return "?"
    return f"{os.path.basename(tb.tb_frame.f_code.co_filename)}:{tb.tb_lineno}"


async def run_tool(
    state: AppState,
    name: str,
    impl: Callable[[CallContext], Awaitable[BaseModel | dict[str, Any]]],
    *,
    data: bool = True,
    row_paths: tuple[Path, ...] = (),
    feature_paths: tuple[Path, ...] = (),
    finalize: Callable[[dict[str, Any]], None] | None = None,
    images: list[ImageContent] | None = None,
) -> CallToolResult | InputRequiredResult:
    """Run one tool call inside its own request budget and build the result envelope.

    A write tool's approval question on the 2026-07-28 protocol (``ApprovalPending``) is returned
    as its ``InputRequiredResult``: the client asks the user and retries the call.

    ``images`` is a list the tool implementation fills (render_map); on success its items are
    appended to the result content after the text and are not counted against the character
    budget. They are dropped on error.
    """
    budget = RequestBudget(state.settings.max_requests_per_call)
    call = CallContext(budget=budget)
    try:
        with budget_scope(budget):
            result = await impl(call)
    except ApprovalPending as pending:
        log.info("tool %s: waiting for the user's approval (input required)", name)
        return pending.result
    except EnviroDataError as err:
        log.info("tool %s failed: %s", name, err.code)
        return error_result(err)
    except Exception as exc:  # noqa: BLE001 - never leak internals
        # Type and raising location only: exception text can carry coordinates, filter values
        # or row data (design §2.2), so neither str(exc) nor the traceback is logged.
        log.error("tool %s crashed: %s at %s", name, type(exc).__name__, _crash_site(exc))
        return error_result(EnviroDataError("upstream_error", "internal error while handling the request"))
    payload = result.model_dump(mode="json", by_alias=True) if isinstance(result, BaseModel) else result
    payload["meta"] = call.meta(data=data).model_dump(mode="json")
    # Text + structured copies together must fit ENVIRODATA_MAX_RESULT_CHARS.
    payload = enforce_result_budget(
        payload, state.settings.max_result_chars // 2, row_paths=row_paths, feature_paths=feature_paths,
        finalize=finalize,
    )
    if payload.get("truncated"):
        meta = payload.get("meta") or {}
        warn = "result truncated to fit the result size budget"
        if warn not in meta.get("warnings", []):
            meta.setdefault("warnings", []).append(warn)
    return ok_result(payload, images)
