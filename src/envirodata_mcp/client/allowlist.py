"""Request allowlist (design §3.1) with path normalization and the PII deny-list (§2.3).

Only listed (method, path-template) pairs may be sent. The path must already be in
canonical form: a path that normalization would change (percent-encoding, dot segments,
duplicate slashes, backslashes, control characters) is refused, so encoded variants such
as ``//projects/search-users`` or ``%2F`` never reach a template match. The deny-list runs
afterwards as an independent second check against the lower-cased normalized path.
"""

from __future__ import annotations

import posixpath
import re
import unicodedata
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from urllib.parse import unquote

from .errors import EnviroDataError

_TABLE = r"(?P<table>[a-z0-9_]{1,120})"
_INT = r"(?P<id>[0-9]{1,9})"
_UUID = r"(?P<uuid>[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})"
_JOB = r"(?P<job>[A-Za-z0-9_-]{1,64})"


@dataclass(frozen=True)
class Entry:
    row: int
    method: str
    template: str
    pattern: re.Pattern[str]
    tier: str  # public | session | account | writes
    milestone: str = "M1a"
    query_check: Callable[[Mapping[str, str]], bool] | None = None
    needs_known_table: bool = False
    # Row 21 (project file download): the path's project id must equal the requested project_id.
    project_scoped: bool = False


def _q_int(name: str) -> Callable[[Mapping[str, str]], bool]:
    def check(q: Mapping[str, str]) -> bool:
        v = q.get(name)
        return v is not None and v.isdigit() and len(v) <= 9

    return check


def _q_wms(q: Mapping[str, str]) -> bool:
    req = {k.upper(): v for k, v in q.items()}.get("REQUEST")
    return req in ("GetMap", "GetLegendGraphic")


def _q_none(q: Mapping[str, str]) -> bool:
    return not q


def _e(row, method, template, regex, tier, milestone="M1a", query_check=None, table=False,
       project_scoped=False) -> Entry:
    return Entry(row, method, template, re.compile(f"^{regex}$"), tier, milestone, query_check, table,
                 project_scoped)


# Row 21, the interim rule for project file downloads (design §3.1 row 21, §2.4 "URLs from the
# server"). The ``File.download_url`` pattern has never been seen (auth §8.1 Q2), so the rule is
# the narrowest reading of "only paths under /projects/{id}/, where {id} equals the requested
# project_id, that match no other API template and pass the deny-list" (local choice):
# - GET only, no query string, 1 to 4 path segments after the project id, each made of
#   ``[A-Za-z0-9._-]`` and starting with a letter or digit (no trailing slash, no dot segments);
# - the project id must equal the ``project_id`` the tool was asked for (``check_request``'s
#   ``project_id``); without one the row never matches;
# - the path must match no other row of the table, whatever its method (``/projects/{id}/detail``,
#   ``/projects/{id}/update``), and none of the site's known non-download project endpoints
#   (auth §4.1-§4.3: ``revise``, ``files/upload``, ``revisions/{n}/requeue``, ``shares``,
#   ``transfer-ownership``), and no segment may contain an action or account word
#   (``_PROJECT_FILE_VERBS``): each segment is split into tokens on ``-``, ``_`` and ``.`` and
#   every token is checked, so compound forms (``transfer-ownership``, ``delete-file``,
#   ``remove_file``, ``share_users``) are refused too. A file name that happens to contain such a
#   word is refused as well (the download then has to go through the projects page); the real
#   ``download_url`` shape will narrow this rule once it is captured (M3);
# - the deny-list still applies (``/projects/{id}/shares``, ``/projects/{id}/transfer-ownership``).
_FILE_SEG = r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}"
_PROJECT_FILE_VERBS = frozenset({
    "update", "revise", "requeue", "upload", "delete", "remove", "share", "shares", "transfer", "ownership",
    "owner", "edit", "create", "generate", "status", "detail", "search", "users", "user", "members", "member",
    "admin",
})
_TOKEN_SPLIT = re.compile(r"[-_.]+")
PROJECT_FILE_TEMPLATE = "/projects/{id}/{file_path}"
PROJECT_FILE_ROW = 21


ENTRIES: tuple[Entry, ...] = (
    _e(1, "GET", "/", r"/", "public"),
    _e(2, "GET", "/explore/", r"/explore/", "public"),
    _e(3, "GET", "/ogc/layers", r"/ogc/layers", "public"),
    _e(4, "GET", "/data/x", r"/data/x", "public", query_check=_q_int("group_id")),
    _e(5, "GET", "/ogc/attributes/{table}", rf"/ogc/attributes/{_TABLE}", "public", table=True),
    _e(6, "GET", "/ogc/attributes/{table}/values", rf"/ogc/attributes/{_TABLE}/values", "public", table=True),
    _e(7, "POST", "/ogc/identify", r"/ogc/identify", "public"),
    _e(8, "POST", "/ogc/geometry/{table}", rf"/ogc/geometry/{_TABLE}", "public", "M1b", table=True),
    _e(9, "GET", "/explore/api/placename-search", r"/explore/api/placename-search", "public"),
    _e(10, "GET", "/ogc/wms/{table}", rf"/ogc/wms/{_TABLE}", "public", "M1b", _q_wms, table=True),
    _e(11, "GET", "/data/download/layer/{id}", rf"/data/download/layer/{_INT}", "public"),
    _e(12, "GET", "/projects/api/saved-maps/by-uuid/{uuid}", rf"/projects/api/saved-maps/by-uuid/{_UUID}",
       "public"),
    # Later milestones: listed so the table is complete; their tiers are off in M1a.
    _e(13, "POST", "/auth/login", r"/auth/login", "session", "M2"),
    _e(14, "POST", "/auth/logout", r"/auth/logout", "session", "M2"),
    _e(15, "GET", "/explore/api/user-projects", r"/explore/api/user-projects", "account", "M2"),
    _e(16, "GET", "/projects/status", r"/projects/status", "account", "M2"),
    _e(17, "GET", "/projects/{id}/detail", rf"/projects/{_INT}/detail", "account", "M2"),
    _e(18, "GET", "/explore/api/reports", r"/explore/api/reports", "account", "M2"),
    _e(19, "GET", "/projects/api/reports", r"/projects/api/reports", "account", "M2"),
    _e(20, "GET", "/projects/api/saved-maps", r"/projects/api/saved-maps", "account", "M2"),
    # Row 21 (project file download): the interim rule above; only with a matching project_id.
    _e(21, "GET", PROJECT_FILE_TEMPLATE,
       rf"/projects/{_INT}/(?P<file_path>{_FILE_SEG}(?:/{_FILE_SEG}){{0,3}})", "account", "M2", _q_none,
       project_scoped=True),
    _e(22, "POST", "/explore/api/reports/{id}/generate", rf"/explore/api/reports/{_INT}/generate", "writes", "M3"),
    _e(23, "POST", "/explore/api/quick-report/generate", r"/explore/api/quick-report/generate", "writes", "M3"),
    _e(24, "GET", "/explore/api/reports/jobs/{job}/status", rf"/explore/api/reports/jobs/{_JOB}/status",
       "writes", "M3"),
    _e(25, "GET", "/explore/api/reports/jobs/{job}/result", rf"/explore/api/reports/jobs/{_JOB}/result",
       "writes", "M3"),
    _e(26, "POST", "/projects/api/saved-maps", r"/projects/api/saved-maps", "writes", "M3"),
    _e(27, "DELETE", "/projects/api/saved-maps/{id}", rf"/projects/api/saved-maps/{_INT}", "writes", "M3"),
    _e(28, "PATCH", "/projects/{id}/update", rf"/projects/{_INT}/update", "writes", "M3"),
)

# Second, independent check on the lower-cased normalized path (design §2.3).
DENY_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"^/projects/search-users(/.*)?$"),
    re.compile(r"^/data/list_uploads(/.*)?$"),
    re.compile(r"^/auth/signup(/.*)?$"),
    re.compile(r"^/auth/profile(/.*)?$"),
    re.compile(r"^/projects/[^/]+/shares(/.*)?$"),
    re.compile(r"^/projects/[^/]+/transfer-ownership(/.*)?$"),
    re.compile(r"^/admin(/.*)?$"),
    re.compile(r"^/explore/api/external-service-check(/.*)?$"),
)


def normalize_path(path: str) -> str:
    """Normalize a request path; raise ``forbidden_by_policy`` if it is unsafe."""
    if not path.startswith("/"):
        raise EnviroDataError("forbidden_by_policy", "request path must be absolute")
    decoded = unquote(path)
    if "%" in decoded or "\\" in decoded:
        raise EnviroDataError("forbidden_by_policy", "request path contains encoded or unsafe characters")
    if any(unicodedata.category(c) in ("Cc", "Cf") or c.isspace() for c in decoded):
        raise EnviroDataError("forbidden_by_policy", "request path contains control characters")
    collapsed = re.sub(r"/{2,}", "/", decoded)
    norm = posixpath.normpath(collapsed)
    if collapsed.endswith("/") and norm != "/":
        norm += "/"
    if not norm.startswith("/"):
        norm = "/" + norm
    return norm


def is_denied(normalized_path: str) -> bool:
    low = normalized_path.lower()
    return any(p.match(low) for p in DENY_PATTERNS)


def _project_file_path_ok(norm: str, params: Mapping[str, str], project_id: int | None) -> bool:
    """The extra conditions of row 21 (see ``PROJECT_FILE_TEMPLATE``)."""
    if project_id is None or isinstance(project_id, bool) or params.get("id") != str(project_id):
        return False
    if any(e.pattern.match(norm) for e in ENTRIES if e.row != PROJECT_FILE_ROW):
        return False
    for seg in params.get("file_path", "").lower().split("/"):
        if seg in _PROJECT_FILE_VERBS or any(tok in _PROJECT_FILE_VERBS for tok in _TOKEN_SPLIT.split(seg)):
            return False
    return True


@dataclass(frozen=True)
class Match:
    entry: Entry
    params: dict[str, str]

    @property
    def template(self) -> str:
        return self.entry.template


def check_request(
    method: str,
    path: str,
    query: Mapping[str, str] | None = None,
    *,
    enabled_tiers: frozenset[str] = frozenset({"public"}),
    known_table: Callable[[str], bool] | None = None,
    project_id: int | None = None,
) -> Match:
    """Return the matching allowlist entry, or raise ``forbidden_by_policy`` before any I/O.

    ``project_id`` is the project a project file download was requested for; row 21 matches only
    paths under that project (design §3.1 row 21).
    """
    method = method.upper()
    norm = normalize_path(path)
    if norm != path:
        raise EnviroDataError("forbidden_by_policy", "request path is not in canonical form")
    match: Match | None = None
    for entry in ENTRIES:
        if entry.method != method:
            continue
        m = entry.pattern.match(norm)
        if m:
            params = {k: v for k, v in m.groupdict().items() if v is not None}
            if entry.project_scoped and not _project_file_path_ok(norm, params, project_id):
                continue
            match = Match(entry, params)
            break
    if match is None:
        raise EnviroDataError("forbidden_by_policy", "request is not on the allowlist")
    if is_denied(norm):
        raise EnviroDataError("forbidden_by_policy", "request path is deny-listed")
    if match.entry.tier not in enabled_tiers:
        raise EnviroDataError("forbidden_by_policy", "the tier for this request is not enabled")
    if match.entry.query_check is not None and not match.entry.query_check(query or {}):
        raise EnviroDataError("forbidden_by_policy", "request query parameters are not permitted")
    if match.entry.needs_known_table and known_table is not None and not known_table(match.params.get("table", "")):
        raise EnviroDataError("forbidden_by_policy", "table is not in the catalog")
    return match
