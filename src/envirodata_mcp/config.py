"""Configuration: process-environment flags and the explicit credentials env file.

Trust rules (design §2.2):

- Every flag, limit and directory is read **only** from the real process environment
  (the MCP client configuration the user wrote).
- Credentials may come from the process environment, or from a dotenv file named by an
  explicit, absolute ``ENVIRODATA_ENV_FILE`` (itself a process-env variable). There is no
  ``./.env`` default; the working directory is never searched.
- The env file is refused unless it is a regular file owned by the current uid with no
  group/world permission bits. Only the two credential keys are read from it.
- ``ENVIRODATA_BASE_URL`` is honoured only when ``ENVIRODATA_TESTING=1`` is in the process
  environment; testing mode never loads credentials.

When credentials are configured and testing mode is off, the authenticated read-only tools
(M2) are registered and the session manager logs in lazily on the first account call. With
``ENVIRODATA_ENABLE_WRITES=1`` as well, the tier-A write tools are registered (M3).
"""

from __future__ import annotations

import io
import os
import stat
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

from dotenv import dotenv_values
from pydantic import SecretStr

from . import PRODUCTION_ORIGIN

CREDENTIAL_KEYS = ("ENVIRODATA_USERNAME", "ENVIRODATA_PASSWORD")

# Hard limits (local choices, design §3.5 / §10.1).
MAX_RPS = 1.0
MIN_RPS = 0.05
MIN_TIMEOUT_S = 30.0
DEFAULT_MAX_REQUESTS = 60
MAX_REQUESTS_CEILING = 120
DEFAULT_RESULT_CHARS = 20_000
RESULT_CHARS_RANGE = (5_000, 60_000)
DEFAULT_DOWNLOAD_MB = 100
DOWNLOAD_MB_CEILING = 1024


class ConfigError(Exception):
    """A configuration value is unusable."""


def _flag(env: Mapping[str, str], name: str) -> tuple[bool, str]:
    raw = env.get(name)
    if raw is None or raw.strip() == "":
        return False, "default"
    return raw.strip().lower() in {"1", "true", "yes", "on"}, "process env"


def _float(env: Mapping[str, str], name: str, default: float, warnings: list[str]) -> float:
    raw = env.get(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        value = float(raw)
    except ValueError:
        warnings.append(f"{name} is not a number; using the default")
        return default
    if value != value or value in (float("inf"), float("-inf")):
        warnings.append(f"{name} is not finite; using the default")
        return default
    return value


def _int(env: Mapping[str, str], name: str, default: int, warnings: list[str]) -> int:
    raw = env.get(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        return int(raw)
    except ValueError:
        warnings.append(f"{name} is not an integer; using the default")
        return default


def _default_cache_dir(env: Mapping[str, str]) -> Path:
    xdg = env.get("XDG_CACHE_HOME")
    base = Path(xdg) if xdg and os.path.isabs(xdg) else Path.home() / ".cache"
    return base / "envirodata-mcp"


@dataclass
class EnvFileResult:
    credentials: dict[str, str] = field(default_factory=dict)
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


def load_env_file(path_str: str, *, uid: int | None = None) -> EnvFileResult:
    """Read credentials from an explicit dotenv file, enforcing the mode/owner rules.

    The file is opened with ``O_NOFOLLOW`` and checked with ``fstat`` on the open
    descriptor, so the checked file is the file that is read. Values are never logged.
    """
    res = EnvFileResult()
    if not os.path.isabs(path_str):
        res.errors.append("ENVIRODATA_ENV_FILE must be an absolute path; env file refused")
        return res
    uid = os.getuid() if uid is None else uid
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
    try:
        fd = os.open(path_str, flags)
    except OSError:
        res.errors.append(f"env file {path_str} cannot be opened (missing, a symlink, or unreadable); refused")
        return res
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            res.errors.append(f"env file {path_str} is not a regular file; refused")
            return res
        if st.st_mode & 0o077:
            res.errors.append(
                f"env file {path_str} is group- or world-accessible (mode {stat.S_IMODE(st.st_mode):o}); "
                "refused. Run: chmod 600 <file>"
            )
            return res
        if st.st_uid != uid:
            res.errors.append(f"env file {path_str} is not owned by the current user; refused")
            return res
        with os.fdopen(os.dup(fd), "r", encoding="utf-8") as fh:
            text = fh.read(64 * 1024)
    finally:
        os.close(fd)
    values = dotenv_values(stream=io.StringIO(text))
    for key, value in values.items():
        if key in CREDENTIAL_KEYS:
            if value:
                res.credentials[key] = value
        else:
            # Name the key, never the value.
            res.warnings.append(f"env file key {key} ignored (only credentials are read from the env file)")
    return res


@dataclass
class Settings:
    origin: str
    testing: bool
    username: SecretStr | None
    password: SecretStr | None
    credentials_source: str | None
    enable_writes: bool
    enable_project_writes: bool
    allow_unelicited_project_writes: bool
    allow_delete_any_saved_map: bool
    enable_hidden_tables: bool
    rate_limit_rps: float
    timeout_s: float
    max_requests_per_call: int
    max_result_chars: int
    download_dir: Path
    files_dir: Path | None
    cache_dir: Path
    catalog_disk_cache: bool
    max_download_mb: int
    max_query_aoi_km2: float
    max_report_aoi_km2: float
    audit_log: Path | None
    log_level: str
    flag_sources: dict[str, str] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)

    @property
    def has_credentials(self) -> bool:
        return self.username is not None and self.password is not None

    @property
    def is_production_origin(self) -> bool:
        return self.origin == PRODUCTION_ORIGIN

    def tiers(self) -> dict[str, bool]:
        """Which tool tiers the configuration asks for.

        ``account`` registers the authenticated read-only tools (M2). ``writes`` registers the
        tier-A write tools and enables the allowlist's write rows (M3): it needs the flag **and** an
        account (testing mode off), design §2.5 Gate 1.
        """
        account = self.has_credentials and not self.testing
        return {
            "public": True,
            "account": account,
            "writes": account and self.enable_writes,
            # Tier B is not shipped in v1, whatever the flags say.
            "project_writes": False,
        }


def load_settings(environ: Mapping[str, str] | None = None) -> Settings:
    """Build settings from the process environment (never from a dotenv file)."""
    env = dict(os.environ if environ is None else environ)
    warnings: list[str] = []
    errors: list[str] = []
    sources: dict[str, str] = {}

    testing, sources["ENVIRODATA_TESTING"] = _flag(env, "ENVIRODATA_TESTING")

    origin = PRODUCTION_ORIGIN
    base = env.get("ENVIRODATA_BASE_URL")
    if base:
        if not testing:
            warnings.append("ENVIRODATA_BASE_URL ignored: it is honoured only with ENVIRODATA_TESTING=1")
        else:
            parts = urlsplit(base)
            if parts.scheme != "https" or not parts.hostname or parts.path not in ("", "/") or parts.query:
                raise ConfigError("ENVIRODATA_BASE_URL must be a bare https origin such as https://host:port")
            origin = f"https://{parts.netloc}"
            sources["ENVIRODATA_BASE_URL"] = "process env"

    # Credentials: never in testing mode.
    username = password = None
    cred_source = None
    if testing:
        if any(k in env for k in CREDENTIAL_KEYS) or env.get("ENVIRODATA_ENV_FILE"):
            warnings.append("testing mode: credentials are never loaded")
    else:
        proc_user, proc_pass = env.get("ENVIRODATA_USERNAME"), env.get("ENVIRODATA_PASSWORD")
        if proc_user and proc_pass:
            username, password = SecretStr(proc_user), SecretStr(proc_pass)
            cred_source = "process env"
        elif env.get("ENVIRODATA_ENV_FILE"):
            path = env["ENVIRODATA_ENV_FILE"]
            res = load_env_file(path)
            errors.extend(res.errors)
            warnings.extend(res.warnings)
            u, p = res.credentials.get("ENVIRODATA_USERNAME"), res.credentials.get("ENVIRODATA_PASSWORD")
            if u and p:
                username, password = SecretStr(u), SecretStr(p)
                cred_source = f"env file {path}"
            elif not res.errors:
                warnings.append("env file holds no complete credential pair; account tools stay off")

    flags = {}
    for name in (
        "ENVIRODATA_ENABLE_WRITES",
        "ENVIRODATA_ENABLE_PROJECT_WRITES",
        "ENVIRODATA_ALLOW_UNELICITED_PROJECT_WRITES",
        "ENVIRODATA_ALLOW_DELETE_ANY_SAVED_MAP",
        "ENVIRODATA_ENABLE_HIDDEN_TABLES",
        "ENVIRODATA_CATALOG_DISK_CACHE",
    ):
        flags[name], sources[name] = _flag(env, name)

    rps = _float(env, "ENVIRODATA_RATE_LIMIT_RPS", MAX_RPS, warnings)
    if rps > MAX_RPS:
        warnings.append("ENVIRODATA_RATE_LIMIT_RPS can only lower the rate; clamped to 1.0")
        rps = MAX_RPS
    if rps < MIN_RPS:
        warnings.append(f"ENVIRODATA_RATE_LIMIT_RPS below {MIN_RPS}; clamped")
        rps = MIN_RPS

    timeout = _float(env, "ENVIRODATA_TIMEOUT_S", MIN_TIMEOUT_S, warnings)
    if timeout < MIN_TIMEOUT_S:
        warnings.append("ENVIRODATA_TIMEOUT_S below the 30 s minimum; raised to 30")
        timeout = MIN_TIMEOUT_S

    max_req = _int(env, "ENVIRODATA_MAX_REQUESTS_PER_CALL", DEFAULT_MAX_REQUESTS, warnings)
    max_req = max(1, min(max_req, MAX_REQUESTS_CEILING))

    max_chars = _int(env, "ENVIRODATA_MAX_RESULT_CHARS", DEFAULT_RESULT_CHARS, warnings)
    max_chars = max(RESULT_CHARS_RANGE[0], min(max_chars, RESULT_CHARS_RANGE[1]))

    max_dl = _int(env, "ENVIRODATA_MAX_DOWNLOAD_MB", DEFAULT_DOWNLOAD_MB, warnings)
    max_dl = max(1, min(max_dl, DOWNLOAD_MB_CEILING))

    def _dir(name: str, default: Path | None) -> Path | None:
        raw = env.get(name)
        if not raw:
            return default
        p = Path(raw).expanduser()
        if not p.is_absolute():
            warnings.append(f"{name} must be absolute; using the default")
            return default
        return p

    download_dir = _dir("ENVIRODATA_DOWNLOAD_DIR", Path.home() / "EnviroData-NM" / "downloads")
    files_dir = _dir("ENVIRODATA_FILES_DIR", None)
    cache_dir = _dir("ENVIRODATA_CACHE_DIR", _default_cache_dir(env))
    audit = _dir("ENVIRODATA_AUDIT_LOG", None)

    q_km2 = _float(env, "ENVIRODATA_MAX_QUERY_AOI_KM2", 25_000.0, warnings)
    r_km2 = _float(env, "ENVIRODATA_MAX_REPORT_AOI_KM2", 1_000.0, warnings)
    if q_km2 <= 0:
        q_km2 = 25_000.0
    if r_km2 <= 0:
        r_km2 = 1_000.0

    level = (env.get("ENVIRODATA_LOG_LEVEL") or "INFO").upper()
    if level not in {"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"}:
        warnings.append("ENVIRODATA_LOG_LEVEL not recognised; using INFO")
        level = "INFO"

    assert download_dir is not None and cache_dir is not None
    return Settings(
        origin=origin,
        testing=testing,
        username=username,
        password=password,
        credentials_source=cred_source,
        enable_writes=flags["ENVIRODATA_ENABLE_WRITES"],
        enable_project_writes=flags["ENVIRODATA_ENABLE_PROJECT_WRITES"],
        allow_unelicited_project_writes=flags["ENVIRODATA_ALLOW_UNELICITED_PROJECT_WRITES"],
        allow_delete_any_saved_map=flags["ENVIRODATA_ALLOW_DELETE_ANY_SAVED_MAP"],
        enable_hidden_tables=flags["ENVIRODATA_ENABLE_HIDDEN_TABLES"],
        rate_limit_rps=rps,
        timeout_s=timeout,
        max_requests_per_call=max_req,
        max_result_chars=max_chars,
        download_dir=download_dir,
        files_dir=files_dir,
        cache_dir=cache_dir,
        catalog_disk_cache=flags["ENVIRODATA_CATALOG_DISK_CACHE"],
        max_download_mb=max_dl,
        max_query_aoi_km2=q_km2,
        max_report_aoi_km2=r_km2,
        audit_log=audit,
        log_level=level,
        flag_sources=sources,
        warnings=warnings,
        errors=errors,
    )


def startup_report(settings: Settings) -> str:
    """One stderr block: tiers, flag sources, credential source (never values), testing mode."""
    tiers = settings.tiers()
    src = settings.flag_sources
    lines = [
        "envirodata-mcp startup",
        f"  origin: {settings.origin}{' (TESTING MODE)' if settings.testing else ''}",
        f"  testing mode: {'on' if settings.testing else 'off'} ({src.get('ENVIRODATA_TESTING', 'default')})",
        "  tier public: on",
        "  tier account: "
        + ("on: credentials configured; account tools on" if tiers["account"]
           else "off (testing mode)" if settings.testing else "off (no credentials)")
        + f" (credentials: {settings.credentials_source or 'none'})",
        "  tier writes: "
        + ("on: tier-A write tools registered" if tiers["writes"]
           else "off: needs an account" if settings.enable_writes else "off")
        + f" (ENVIRODATA_ENABLE_WRITES={'1' if settings.enable_writes else '0'}, "
        f"{src.get('ENVIRODATA_ENABLE_WRITES', 'default')})",
        f"  write options: delete any saved map {'on' if settings.allow_delete_any_saved_map else 'off'} "
        f"({src.get('ENVIRODATA_ALLOW_DELETE_ANY_SAVED_MAP', 'default')}); "
        f"audit log {'on' if settings.audit_log is not None else 'off'}",
        f"  tier project writes: not shipped in v1 ({src.get('ENVIRODATA_ENABLE_PROJECT_WRITES', 'default')})",
        f"  hidden tables: {'on' if settings.enable_hidden_tables else 'off'} "
        f"({src.get('ENVIRODATA_ENABLE_HIDDEN_TABLES', 'default')})",
        f"  catalog disk cache: {'on' if settings.catalog_disk_cache else 'off'} "
        f"({src.get('ENVIRODATA_CATALOG_DISK_CACHE', 'default')})",
        f"  rate: {settings.rate_limit_rps:g} req/s; budget {settings.max_requests_per_call} req/call; "
        f"result budget {settings.max_result_chars} chars",
    ]
    for e in settings.errors:
        lines.append(f"  ERROR: {e}")
    for w in settings.warnings:
        lines.append(f"  warning: {w}")
    return "\n".join(lines)
