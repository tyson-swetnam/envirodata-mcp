"""download_layer mode="save" (design §9.1 download_layer, §2.4 "Writing files", §10.1-§10.3).

One streamed ``GET /data/download/layer/{id}?format=`` (never HEAD) into
``ENVIRODATA_DOWNLOAD_DIR``:

- blocked, hidden and non-UI layers are refused before any request; a 403 is ``download_blocked``;
- the 10-saves-per-hour quota (``safety/quotas.py``) is taken just before the request;
- ``max_mb``: a ``Content-Length`` over the cap aborts before the body is read, otherwise the
  stream is aborted as soon as it passes the cap (``too_large``);
- Content-Type and magic bytes must match the format (eval M1b 12e), else ``upstream_error``;
- SHA-256 is computed while streaming; progress is bytes received out of Content-Length;
- the file is written with the no-overwrite rules (``safety/files.py``) and gets a
  ``<file>.provenance.json`` sidecar; on any error or cancellation nothing is left behind.

Logs carry the layer id, format and byte count only (never paths or contents).
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
from dataclasses import dataclass

from .. import __version__
from ..catalog.store import LayerRecord
from ..client.errors import EnviroDataError
from ..models import DownloadSaveResult, LayerBrief
from ..safety.disclaimer import CAVEAT, CONTACT, DISCLAIMER, SOURCE, TERMS_URL
from ..safety.files import (
    MAX_NAME,
    SIDECAR_SUFFIX,
    PendingFile,
    filename_from_content_disposition,
    safe_filename,
    write_new_file,
)
from ..safety.provenance import CallContext, provenance_for, utc_now_iso
from ..safety.sanitize import CAP_NAME, sanitize_text
from .common import AppState, Progress, layer_brief

log = logging.getLogger("envirodata_mcp.tools")

DOWNLOAD = "/data/download/layer/{id}"
MB = 1024 * 1024
# Bytes looked at for the magic-number check (KML and GeoJSON may start with whitespace).
HEAD_BYTES = 1024
PROGRESS_STEP_BYTES = 1 * MB
PROGRESS_STEPS = 50

SAVE_NOTE = (
    "Saved for the user's own use: the file must not be redistributed; refer data requests to the original "
    "data owner. The provenance sidecar records the source, retrieval time, checksum and terms."
)
USE_NOTE = (
    "This file was downloaded from EnviroData-NM for the user's own use. It must not be redistributed to "
    "outside parties; refer data requests to the original data owner."
)
TOO_LARGE_HINT = "raise max_mb (up to ENVIRODATA_MAX_DOWNLOAD_MB), choose another format, or use mode=\"link\""
MISMATCH_HINT = "the site did not return the expected file; try again later or use mode=\"link\""


@dataclass(frozen=True)
class FormatSpec:
    ext: str
    content_types: frozenset[str]
    magic: bytes
    text: bool  # leading BOM/whitespace allowed before the magic


# Observed in eval M1b 12e; a few standard aliases are accepted, the magic bytes are mandatory.
FORMATS: dict[str, FormatSpec] = {
    "geojson": FormatSpec("geojson", frozenset({"application/json", "application/geo+json"}), b"{", True),
    "shp": FormatSpec("zip", frozenset({"application/zip", "application/x-zip-compressed"}), b"PK\x03\x04", False),
    "gpkg": FormatSpec("gpkg", frozenset({"application/geopackage+sqlite3", "application/x-sqlite3",
                                          "application/vnd.sqlite3"}), b"SQLite format 3\x00", False),
    "kml": FormatSpec("kml", frozenset({"application/vnd.google-earth.kml+xml", "application/xml", "text/xml"}),
                      b"<?xml", True),
}


def magic_ok(spec: FormatSpec, head: bytes) -> bool:
    if spec.text:
        if head.startswith(b"\xef\xbb\xbf"):
            head = head[3:]
        head = head.lstrip(b" \t\r\n")
    return head.startswith(spec.magic)


def _mismatch(message: str) -> EnviroDataError:
    return EnviroDataError("upstream_error", message, endpoint_template=DOWNLOAD, hint=MISMATCH_HINT)


def _too_large(max_mb: int, *, known: int | None) -> EnviroDataError:
    details: dict[str, int] = {"max_mb": max_mb}
    if known is not None:
        details["content_length"] = known
    return EnviroDataError(
        "too_large", f"the file is larger than max_mb={max_mb} MB", endpoint_template=DOWNLOAD,
        hint=TOO_LARGE_HINT, details=details,
    )


def sidecar_document(rec: LayerRecord, *, fmt: str, file_name: str, source_url: str, retrieved_at: str,
                     size: int, sha256: str, content_type: str, catalog_version: str | None) -> dict:
    """The provenance sidecar: code-owned texts plus the layer's catalog metadata. No user data."""
    prov = provenance_for(rec, DOWNLOAD)
    return {
        "file": file_name,
        "layer": {"id": rec.id, "name": rec.name, "title": sanitize_text(rec.title, CAP_NAME) or rec.name},
        "format": fmt,
        "source": SOURCE,
        "source_url": source_url,
        "retrieved_at": retrieved_at,
        "bytes": size,
        "sha256": sha256,
        "content_type": content_type,
        "original_sources": prov.original_sources,
        "catalog_version": catalog_version,
        "caveat": CAVEAT,
        "disclaimer": DISCLAIMER,
        "terms_url": TERMS_URL,
        "use_note": USE_NOTE,
        "contact": CONTACT,
        "generator": f"envirodata-mcp/{__version__}",
    }


async def save_layer(
    state: AppState, call: CallContext, rec: LayerRecord, *, format: str, max_mb: int,
    progress: Progress | None = None,
) -> DownloadSaveResult:
    """Stream one whole-layer export into the download folder (the caller has validated ``rec``)."""
    assert rec.id is not None
    spec = FORMATS[format]
    cap = max_mb * MB
    path = f"/data/download/layer/{rec.id}"
    params = {"format": format}
    source_url = state.client.url_for(path, params)  # allowlist check, before any I/O
    call.budget.check_estimate(1, what="this download")
    ddir = state.get_downloads()
    dir_fd = ddir.open()
    try:
        state.get_save_quota().take()  # counts every attempt that sends the request
        call.add_provenance(rec, DOWNLOAD)
        async with state.client.stream_get(path, params) as resp:
            call.mark_retrieved()
            retrieved_at = call.retrieved_at or utc_now_iso()
            ctype = resp.content_type
            if ctype not in spec.content_types:
                err = _mismatch(f"the site returned an unexpected Content-Type for format {format}")
                err.server_message = sanitize_text(ctype, 80) or None
                raise err
            total = resp.content_length
            if total is not None and total > cap:
                raise _too_large(max_mb, known=total)
            name = safe_filename(filename_from_content_disposition(resp.content_disposition), ext=spec.ext,
                                 fallback=rec.name)
            digest = hashlib.sha256()
            head = bytearray()
            checked = False
            received = 0
            next_report = 0
            step = max(PROGRESS_STEP_BYTES, (total or 0) // PROGRESS_STEPS)
            with PendingFile(ddir, dir_fd, name) as pending:
                while True:
                    chunk = await resp.read_chunk()
                    if chunk is None:
                        break
                    if not chunk:
                        continue
                    received += len(chunk)
                    if received > cap:
                        raise _too_large(max_mb, known=total)
                    digest.update(chunk)
                    if not checked:
                        head += chunk
                        if len(head) < HEAD_BYTES:
                            continue
                        if not magic_ok(spec, bytes(head)):
                            raise _mismatch(f"the file content does not look like {format}")
                        checked = True
                        pending.write(bytes(head))
                        head.clear()
                    else:
                        pending.write(chunk)
                    if progress is not None and received >= next_report:
                        next_report = received + step
                        await progress(received, total, "bytes received")
                if not checked:
                    if not head:
                        raise EnviroDataError("empty_response", "the site returned an empty file",
                                              endpoint_template=DOWNLOAD)
                    if not magic_ok(spec, bytes(head)):
                        raise _mismatch(f"the file content does not look like {format}")
                    pending.write(bytes(head))
                if total is not None and received != total and resp.content_encoding is None:
                    raise _mismatch("the file ended before its announced size")
                if progress is not None:
                    await progress(received, total, "bytes received")
                sha = digest.hexdigest()
                final_path = pending.publish(name, skip_if_exists=(SIDECAR_SUFFIX,))
                try:
                    doc = sidecar_document(
                        rec, fmt=format, file_name=os.path.basename(final_path), source_url=source_url,
                        retrieved_at=retrieved_at, size=received, sha256=sha, content_type=ctype,
                        catalog_version=call.catalog_version)
                    data = (json.dumps(doc, indent=2, ensure_ascii=False) + "\n").encode("utf-8")
                    sidecar = write_new_file(ddir, dir_fd, os.path.basename(final_path) + SIDECAR_SUFFIX, data,
                                             max_len=MAX_NAME + len(SIDECAR_SUFFIX) + 4)
                except BaseException:
                    pending.unpublish()  # every saved file has its sidecar, or neither is kept
                    raise
    finally:
        os.close(dir_fd)
    log.info("download_layer saved layer %s format %s: %d bytes", rec.id, format, received)
    return DownloadSaveResult(
        layer=LayerBrief(**layer_brief(rec)), format=format, path=final_path, bytes=received, sha256=sha,
        content_type=ctype, provenance_sidecar=sidecar, note=SAVE_NOTE, meta=call.meta(),
    )
