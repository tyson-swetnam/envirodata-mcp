"""In-memory tables of the tier-A write tools (design §7.1; M3).

One :class:`WriteTables` per server process (kept in ``AppState.extra``):

- ``created_maps``: the saved maps created by ``save_map_view`` in this process (id, uuid and the
  sanitized name). ``delete_saved_map`` deletes only these by default (design §7.1).
- ``jobs``: the report jobs created by ``generate_report`` in this process. ``get_report_job``
  follows only these (design §7.1 "get_report_job restriction"); the site has no job-list endpoint.

Nothing here is persisted or logged: a restart forgets every entry (local choice, as the design
says "in-memory"). ``sleep`` and ``clock`` drive report-job polling and are injectable for tests.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any, Literal

import anyio

from .common import AppState

MAX_CREATED_MAPS = 1000
MAX_JOBS = 100
_KEY = "write_tables"


@dataclass
class CreatedMap:
    id: int
    uuid: str
    name: str | None  # sanitized (cap 255); shown quoted in the delete preview only


@dataclass
class ReportJob:
    job_id: str
    kind: Literal["template", "quick"]
    template_id: int | None
    layer_ids: list[int]
    created: float  # WriteTables.clock() at creation (the 15-minute polling ceiling counts from here)
    slot: int | None  # the ReportJobQuota running slot
    status: str = "running"
    percent: float | None = None
    current_step: str | None = None
    completed_steps: int | None = None
    total_steps: int | None = None
    error: str | None = None
    finished: bool = False  # done, error or given up locally (the running slot was freed)
    pdf: dict[str, Any] | None = None  # the saved PDF's {path, bytes, sha256, provenance_sidecar}
    # Serializes the PDF download, so concurrent followers of one job save it once.
    pdf_lock: asyncio.Lock = field(default_factory=asyncio.Lock, compare=False, repr=False)


@dataclass
class WriteTables:
    created_maps: dict[int, CreatedMap] = field(default_factory=dict)
    jobs: dict[str, ReportJob] = field(default_factory=dict)
    sleep: Callable[[float], Awaitable[None]] = anyio.sleep
    clock: Callable[[], float] = time.monotonic

    def add_map(self, m: CreatedMap) -> None:
        self.created_maps.pop(m.id, None)
        while len(self.created_maps) >= MAX_CREATED_MAPS:
            del self.created_maps[next(iter(self.created_maps))]
        self.created_maps[m.id] = m

    def map_by_uuid(self, uuid: str) -> CreatedMap | None:
        u = uuid.lower()
        return next((m for m in self.created_maps.values() if m.uuid == u), None)

    def add_job(self, job: ReportJob) -> None:
        self.jobs.pop(job.job_id, None)
        while len(self.jobs) >= MAX_JOBS:
            # Drop the oldest finished job first; never an unfinished one unless all are.
            old = next((k for k, j in self.jobs.items() if j.finished), None) or next(iter(self.jobs))
            del self.jobs[old]
        self.jobs[job.job_id] = job


def write_tables(state: AppState) -> WriteTables:
    tables = state.extra.get(_KEY)
    if not isinstance(tables, WriteTables):
        tables = WriteTables()
        state.extra[_KEY] = tables
    return tables
