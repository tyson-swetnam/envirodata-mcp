"""The common output envelope: caveat, absence note, provenance and ``meta`` (design §9)."""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from pydantic import BaseModel, Field

from ..catalog.store import LayerRecord
from .disclaimer import DISCLAIMER, SOURCE, TERMS_URL
from .sanitize import CAP_NAME, sanitize_text

MAX_SOURCE_LINKS = 3


class Provenance(BaseModel):
    layer_id: int | None
    table: str
    title: str
    category: str | None = None
    original_sources: list[str] = Field(default_factory=list, description="at most 3 source links")
    source_links_total: int = 0
    endpoint: str
    volatile: bool = False
    cadence_note: str | None = None
    geometry_class_source: str | None = None
    hidden: bool = False


class Meta(BaseModel):
    retrieved_at: str | None = Field(None, description="ISO-8601 UTC time the response was received")
    source: str = SOURCE
    provenance: list[Provenance] = Field(default_factory=list)
    provenance_truncated: bool = Field(False, description="provenance shortened to fit the result size budget")
    provenance_omitted: int = Field(0, description="provenance entries dropped to fit the result size budget")
    catalog_version: str | None = None
    catalog_fetched_at: str | None = None
    disclaimer: str | None = None
    terms_url: str = TERMS_URL
    requests: int = 0
    catalog_requests: int = Field(0, description="catalog upkeep requests (outside the per-call budget)")
    elapsed_s: float = 0.0
    warnings: list[str] = Field(default_factory=list)
    # Account tools (M2) read no layer, so they cite the site endpoint templates they used.
    endpoints: list[str] = Field(default_factory=list,
                                 description="site endpoint templates this result was read from (account tools)")


def utc_now_iso() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def provenance_for(layer: LayerRecord, endpoint: str) -> Provenance:
    links = [sanitize_text(u, 500, html=False) or "" for u in layer.source_links]
    return Provenance(
        layer_id=layer.id,
        table=layer.name,
        title=sanitize_text(layer.title, CAP_NAME) or layer.name,
        category=layer.category,
        original_sources=links[:MAX_SOURCE_LINKS],
        source_links_total=len(links),
        endpoint=endpoint,
        volatile=layer.volatile,
        cadence_note=layer.cadence_note,
        geometry_class_source=layer.geometry_class_source if layer.geometry_class_source == "override" else None,
        hidden=layer.hidden,
    )


@dataclass
class CallContext:
    """Per-call bookkeeping: timing, warnings, provenance and the request budget."""

    budget: Any
    started: float = field(default_factory=time.monotonic)
    warnings: list[str] = field(default_factory=list)
    provenance: list[Provenance] = field(default_factory=list)
    retrieved_at: str | None = None
    catalog_version: str | None = None
    catalog_fetched_at: str | None = None
    endpoints: list[str] = field(default_factory=list)

    def warn(self, msg: str) -> None:
        if msg not in self.warnings:
            self.warnings.append(msg)

    def add_endpoint(self, template: str) -> None:
        if template not in self.endpoints:
            self.endpoints.append(template)

    def mark_retrieved(self) -> None:
        self.retrieved_at = utc_now_iso()

    def add_provenance(self, layer: LayerRecord, endpoint: str) -> None:
        if any(p.table == layer.name and p.endpoint == endpoint for p in self.provenance):
            return
        self.provenance.append(provenance_for(layer, endpoint))

    def meta(self, *, data: bool = True) -> Meta:
        return Meta(
            # Metadata-only results report when the catalog metadata was fetched.
            retrieved_at=self.retrieved_at or (utc_now_iso() if data else self.catalog_fetched_at),
            provenance=list(self.provenance),
            catalog_version=self.catalog_version,
            catalog_fetched_at=self.catalog_fetched_at,
            disclaimer=DISCLAIMER if data else None,
            requests=self.budget.used if self.budget else 0,
            catalog_requests=self.budget.catalog_requests if self.budget else 0,
            elapsed_s=round(time.monotonic() - self.started, 3),
            warnings=list(self.warnings),
            endpoints=list(self.endpoints),
        )
