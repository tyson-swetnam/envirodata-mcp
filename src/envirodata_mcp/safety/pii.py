"""PII scrubber for authenticated responses (design §2.3 #2-#3).

Applied by the session manager to **every** JSON body from an authenticated request, before
any tool sees it (defense in depth; public attribute rows are data and are never scrubbed):

- **Drop** keys named ``email`` (also ``*_email`` / ``email*``), ``phone*``, ``fax*``,
  ``address*``, ``zip_code``, ``first_name`` and ``last_name`` (case-insensitive, at any depth).
- **Replace** the values of identity keys (``username``, ``owner``, ``user``, ``organization``,
  ``submitted_by``, ``created_by``, ``uploaded_by``, ``updated_by``, ``modified_by``, ``deleted_by``,
  ``creator``, and every ``*_username`` / ``username_*`` / ``user_name`` / ``*_user_name`` key such as
  the observed ``creator_username`` of report templates, eval-auth §10) with stable per-process placeholders
  ``[user-1]``, ``[user-2]``, ... The current user, recognised by user id or by the salted hash
  of the username, becomes ``you``. An identity value that is an object such as
  ``{"id": 7, "username": "...", "email": "..."}`` is replaced as a whole. ``organization``
  values get their own ``[org-N]`` placeholders (organisation ids and user ids are different
  number spaces, so an organisation is never mistaken for "you").
  A name key and its id key in the same object (``creator_username`` next to ``created_by``, see
  ``LINKED_IDENTITY_KEYS``) describe one person and share one placeholder.
- **Redact** every email-shaped substring left anywhere (values and keys) to ``[redacted-email]``.

Usernames are never stored in clear: the placeholder table is keyed by a salted SHA-256 (the
salt is random per process) or by the numeric user id.
"""

from __future__ import annotations

import hashlib
import os
import re
from typing import Any

REDACTED_EMAIL = "[redacted-email]"
YOU = "you"

EMAIL_RE = re.compile(r"[A-Za-z0-9._%+'-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}")

DROP_EXACT = frozenset({"email", "zip_code", "first_name", "last_name"})
DROP_PREFIXES = ("phone", "fax", "address", "email")
DROP_SUFFIXES = ("_email",)
IDENTITY_KEYS = frozenset(
    {"username", "owner", "user", "organization", "submitted_by", "created_by", "uploaded_by",
     "updated_by", "modified_by", "deleted_by", "creator", "user_name"}
)
# Key shapes equivalent to ``username`` (observed: ``creator_username`` on report templates).
IDENTITY_PREFIXES = ("username_",)
IDENTITY_SUFFIXES = ("_username", "_user_name")
# A name key and the id key describing the same person in one object: their values are combined
# into one identity, so both get the same placeholder (eval-auth §10: template items carry
# ``created_by: <user id>`` and ``creator_username``).
LINKED_IDENTITY_KEYS = {
    "creator_username": "created_by",
    "owner_username": "owner",
    "uploader_username": "uploaded_by",
    "submitter_username": "submitted_by",
    "updater_username": "updated_by",
}
MAX_DEPTH = 64


def redact_emails(text: str) -> str:
    return EMAIL_RE.sub(REDACTED_EMAIL, text) if "@" in text else text


def is_identity_key(key: str) -> bool:
    k = key.lower()
    return k in IDENTITY_KEYS or k.startswith(IDENTITY_PREFIXES) or k.endswith(IDENTITY_SUFFIXES)


def _drop_key(key: str) -> bool:
    k = key.lower()
    return k in DROP_EXACT or k.startswith(DROP_PREFIXES) or k.endswith(DROP_SUFFIXES)


class PiiScrubber:
    """Stateful scrubber: placeholders stay stable for the life of the process."""

    def __init__(self, salt: bytes | None = None) -> None:
        self._salt = salt if salt is not None else os.urandom(16)
        self._placeholders: dict[tuple[str, str, str], str] = {}
        self._counts: dict[str, int] = {}
        self._me_ids: set[str] = set()
        self._me_hashes: set[str] = set()

    # -- identity --------------------------------------------------------------------------
    def hash_name(self, name: str) -> str:
        """Salted SHA-256 of a username (whitespace-stripped, case-folded)."""
        return hashlib.sha256(self._salt + name.strip().casefold().encode("utf-8")).hexdigest()

    def set_current_user(self, user_id: Any, usernames: list[str] | tuple[str, ...] = ()) -> None:
        """Remember who "you" are. ``usernames`` are hashed at once and not kept."""
        self._me_ids = {str(user_id)} if _is_id(user_id) else set()
        self._me_hashes = {self.hash_name(u) for u in usernames if isinstance(u, str) and u.strip()}

    def clear_current_user(self) -> None:
        self._me_ids = set()
        self._me_hashes = set()

    def _placeholder(self, ns: str, keys: list[tuple[str, str]]) -> str:
        nkeys = [(ns, t, k) for t, k in keys]
        for k in nkeys:
            if k in self._placeholders:
                ph = self._placeholders[k]
                break
        else:
            self._counts[ns] = self._counts.get(ns, 0) + 1
            ph = f"[{ns}-{self._counts[ns]}]"
        for k in nkeys:
            self._placeholders.setdefault(k, ph)
        return ph

    def identity(self, value: Any, ns: str = "user") -> Any:
        """The placeholder for one identity value (``None`` and empty values stay as they are)."""
        if value is None or value == "" or isinstance(value, bool):
            return value
        if isinstance(value, list):
            return [self.identity(v, ns) for v in value]
        keys: list[tuple[str, str]] = []
        if isinstance(value, dict):
            uid = value.get("id")
            if uid is None:
                uid = value.get("user_id")
            if _is_id(uid):
                keys.append(("id", str(uid)))
            for name_key in ("username", "name", "email"):
                v = value.get(name_key)
                if isinstance(v, str) and v.strip():
                    keys.append(("name", self.hash_name(v)))
        elif _is_id(value):
            keys.append(("id", str(value)))
            if isinstance(value, str):
                keys.append(("name", self.hash_name(value)))
        elif isinstance(value, str):
            keys.append(("name", self.hash_name(value)))
        else:
            return f"[{ns}]"
        if not keys:
            return f"[{ns}]"
        if ns == "user" and any(
            (t == "id" and k in self._me_ids) or (t == "name" and k in self._me_hashes) for t, k in keys
        ):
            return YOU
        return self._placeholder(ns, keys)

    # -- scrubbing ---------------------------------------------------------------------------
    def scrub(self, obj: Any, _depth: int = 0) -> Any:
        """Return a scrubbed copy of a parsed JSON value."""
        if _depth > MAX_DEPTH:
            return None
        if isinstance(obj, str):
            return redact_emails(obj)
        if isinstance(obj, list):
            return [self.scrub(v, _depth + 1) for v in obj]
        if isinstance(obj, dict):
            out: dict[str, Any] = {}
            linked = _linked_identities(obj)
            for key, value in obj.items():
                k = key if isinstance(key, str) else str(key)
                if _drop_key(k):
                    continue
                if is_identity_key(k):
                    ns = "org" if k.lower() == "organization" else "user"
                    out[redact_emails(k)] = self.identity(linked.get(k.lower(), value), ns)
                else:
                    out[redact_emails(k)] = self.scrub(value, _depth + 1)
            return out
        return obj


def _linked_identities(obj: dict[Any, Any]) -> dict[str, Any]:
    """Combined identity objects for linked name/id key pairs present in ``obj`` (lower-cased keys)."""
    lower = {k.lower(): v for k, v in obj.items() if isinstance(k, str)}
    out: dict[str, Any] = {}
    for name_key, id_key in LINKED_IDENTITY_KEYS.items():
        name, uid = lower.get(name_key), lower.get(id_key)
        if isinstance(name, str) and name.strip() and _is_id(uid):
            combined = {"id": uid, "username": name}
            out[name_key] = out[id_key] = combined
    return out


def _is_id(value: Any) -> bool:
    if isinstance(value, bool):
        return False
    if isinstance(value, int):
        return True
    return isinstance(value, str) and value.isdigit() and len(value) <= 18
