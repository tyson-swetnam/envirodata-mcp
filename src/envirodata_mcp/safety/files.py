"""No-overwrite file writing for downloads and their provenance sidecars (design §2.4 "Writing files").

- File names (from ``Content-Disposition`` or the server) are reduced to a basename, limited
  to ``[A-Za-z0-9._-]`` and 100 characters, and given the expected extension.
- Data goes to a temporary file in the target directory, opened with
  ``O_CREAT|O_EXCL|O_NOFOLLOW`` (mode 0600) relative to a descriptor of that directory.
- On completion the file is published under a unique final name with ``os.link`` (``linkat``,
  which fails on any existing name, a planted symlink included) and the temporary name is
  unlinked. Where hard links are not supported the data is copied into the final name opened
  with ``O_EXCL|O_NOFOLLOW``. Existing files are never overwritten: ``-1``, ``-2``, … is added.
- ``ENVIRODATA_DOWNLOAD_DIR`` is resolved with ``realpath()`` **once, when the server starts**
  (:class:`DownloadDir`). A symlinked download directory is therefore accepted as configured;
  if any component of the path is changed afterwards (for example the symlink re-pointed), the
  ``realpath()`` check fails and nothing is published. The final file's directory must resolve
  to that startup ``realpath()`` and the final name must be the inode that was written.
- Temporary and partial files are deleted on every error and on cancellation.

Paths and file contents are never logged.
"""

from __future__ import annotations

import contextlib
import errno
import os
import re
import secrets
import stat
import unicodedata
from pathlib import Path
from urllib.parse import unquote

from ..client.errors import EnviroDataError

MAX_NAME = 100
MAX_SUFFIX = 999
SIDECAR_SUFFIX = ".provenance.json"
_DISALLOWED = re.compile(r"[^A-Za-z0-9._-]+")
_O_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_O_CLOEXEC = getattr(os, "O_CLOEXEC", 0)
_O_DIRECTORY = getattr(os, "O_DIRECTORY", 0)
# linkat() failures that mean "this file system has no hard links": fall back to O_EXCL copy.
_NO_LINK = {errno.EPERM, errno.EACCES, errno.EXDEV, errno.EMLINK, errno.ENOSYS,
            getattr(errno, "ENOTSUP", errno.EPERM), getattr(errno, "EOPNOTSUPP", errno.EPERM)}

DIR_HINT = "check ENVIRODATA_DOWNLOAD_DIR: it must be a writable directory on a disk with free space"
POLICY_HINT = "the download directory must not change while the server runs; restart the server"


def _local_error(message: str) -> EnviroDataError:
    # The error taxonomy (design §10.4) has no code for local disk problems; a fixed hint
    # points at the configuration. Paths are not included.
    return EnviroDataError("invalid_input", message, hint=DIR_HINT)


def _policy_error(message: str) -> EnviroDataError:
    return EnviroDataError("forbidden_by_policy", message, hint=POLICY_HINT)


# ---------------------------------------------------------------------------------------------
# File names
# ---------------------------------------------------------------------------------------------
def filename_from_content_disposition(value: str | None) -> str | None:
    """The file name from a ``Content-Disposition`` header (``filename*=`` preferred), or None.

    The result is untrusted: pass it to :func:`safe_filename`.
    """
    if not value:
        return None
    star = re.search(r"filename\*\s*=\s*([^;]+)", value, re.I)
    if star:
        raw = star.group(1).strip().strip('"')
        parts = raw.split("'", 2)
        if len(parts) == 3:
            try:
                return unquote(parts[2], encoding=parts[0] or "utf-8", errors="replace")
            except LookupError:
                return unquote(parts[2], errors="replace")
    plain = re.search(r'filename\s*=\s*("((?:[^"\\]|\\.)*)"|[^;]*)', value, re.I)
    if plain:
        name = plain.group(2) if plain.group(2) is not None else plain.group(1)
        return re.sub(r"\\(.)", r"\1", name).strip()
    return None


def _clean_stem(raw: str) -> str:
    # Basename only: both separators, so "..\\..\\x" and "../../x" reduce to "x".
    base = raw.replace("\\", "/").rsplit("/", 1)[-1]
    # Fold accents to ASCII where possible (é -> e); anything else becomes "_".
    folded = unicodedata.normalize("NFKD", base).encode("ascii", "ignore").decode("ascii")
    stem = _DISALLOWED.sub("_", folded)
    if "." in stem:
        stem = stem.rsplit(".", 1)[0]  # the expected extension replaces whatever was there
    stem = re.sub(r"_{2,}", "_", stem)
    # No hidden files, no names that look like options, no "." / "..".
    return stem.strip("._-")


def safe_filename(raw: str | None, *, ext: str, fallback: str) -> str:
    """Reduce an untrusted name to ``<stem>.<ext>``: basename, ``[A-Za-z0-9._-]``, ≤100 characters.

    ``fallback`` (for example the table name) is used when nothing usable is left.
    """
    suffix = "." + ext
    stem = _clean_stem(raw or "")
    if not stem:
        stem = _clean_stem(fallback) or "download"
    return stem[: MAX_NAME - len(suffix)] + suffix


def numbered(name: str, i: int, *, max_len: int = MAX_NAME) -> str:
    """``name`` for i == 0, else ``<stem>-<i>.<ext>``, trimmed so the result stays within ``max_len``."""
    if i == 0:
        return name
    stem, dot, ext = name.rpartition(".")
    if not dot:
        stem, ext = name, ""
    tail = f"-{i}" + (f".{ext}" if ext else "")
    return stem[: max(1, max_len - len(tail))] + tail


# ---------------------------------------------------------------------------------------------
# The download directory
# ---------------------------------------------------------------------------------------------
def _makedirs_private(path: Path) -> None:
    """Create ``path`` and any missing parents with mode 0700."""
    missing: list[Path] = []
    p = path
    while not os.path.lexists(p):
        missing.append(p)
        if p.parent == p:
            break
        p = p.parent
    for d in reversed(missing):
        try:
            os.mkdir(d, 0o700)
        except FileExistsError:
            continue
        os.chmod(d, 0o700)  # in case the umask removed owner bits


class DownloadDir:
    """``ENVIRODATA_DOWNLOAD_DIR`` with its ``realpath()`` taken once, at server start."""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self.real = os.path.realpath(self.path)

    def open(self) -> int:
        """Create the directory if needed and return a descriptor of it, after the realpath check."""
        try:
            _makedirs_private(self.path)
        except OSError:
            raise _local_error("the download directory could not be created") from None
        if os.path.realpath(self.path) != self.real:
            raise _policy_error("the download directory resolves to a different place than at startup")
        try:
            fd = os.open(self.real, os.O_RDONLY | _O_DIRECTORY | _O_NOFOLLOW | _O_CLOEXEC)
        except OSError:
            raise _local_error("the download directory cannot be opened") from None
        try:
            st = os.fstat(fd)
            if not stat.S_ISDIR(st.st_mode):
                raise _local_error("the download path is not a directory")
            cur = os.stat(self.path)
            if (cur.st_dev, cur.st_ino) != (st.st_dev, st.st_ino):
                raise _policy_error("the download directory changed while it was opened")
        except BaseException:
            os.close(fd)
            raise
        return fd

    def check_published(self, name: str, dir_fd: int, ino: tuple[int, int]) -> str:
        """Return the final path if it lies in the startup realpath and is the inode we wrote."""
        final = os.path.join(self.real, name)
        if os.path.realpath(os.path.dirname(final)) != self.real:
            raise _policy_error("the download directory changed while saving")
        try:
            via_fd = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
            via_path = os.stat(final, follow_symlinks=False)
        except OSError:
            raise _policy_error("the saved file disappeared while saving") from None
        if {(via_fd.st_dev, via_fd.st_ino), (via_path.st_dev, via_path.st_ino)} != {ino}:
            raise _policy_error("the download directory changed while saving")
        return final


def _lexists_at(name: str, dir_fd: int) -> bool:
    try:
        os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
    except FileNotFoundError:
        return False
    except OSError:
        return True  # unreadable: treat as taken
    return True


# ---------------------------------------------------------------------------------------------
# One file being written
# ---------------------------------------------------------------------------------------------
class PendingFile:
    """A temporary file in the download directory, later published under a unique name or deleted.

    Use as a context manager: leaving the block without :meth:`publish` (an error, or
    ``asyncio.CancelledError``) deletes the temporary file.
    """

    def __init__(self, ddir: DownloadDir, dir_fd: int, label: str) -> None:
        self.ddir = ddir
        self.dir_fd = dir_fd
        self.bytes = 0
        self._published: str | None = None
        self._fd: int | None = None
        self._temp_live = False
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | _O_NOFOLLOW | _O_CLOEXEC
        stem = _clean_stem(label)[:40] or "download"
        for _ in range(5):
            name = f".{stem}.{secrets.token_hex(8)}.part"
            try:
                self._fd = os.open(name, flags, 0o600, dir_fd=dir_fd)
            except FileExistsError:
                continue  # a planted name (symlink or file): pick another
            except OSError:
                raise _local_error("a temporary file could not be created in the download directory") from None
            self.temp_name = name
            self._temp_live = True
            break
        else:
            raise _local_error("a temporary file could not be created in the download directory")

    def __enter__(self) -> PendingFile:
        return self

    def __exit__(self, *exc: object) -> None:
        self.discard()

    def write(self, data: bytes) -> None:
        assert self._fd is not None
        view = memoryview(data)
        try:
            while view:
                n = os.write(self._fd, view)
                view = view[n:]
        except OSError:
            raise _local_error("writing to the download directory failed") from None
        self.bytes += len(data)

    def publish(self, name: str, *, skip_if_exists: tuple[str, ...] = (), max_len: int = MAX_NAME) -> str:
        """Publish under ``name`` or ``name-1``, ``name-2``, …; never overwrite. Return the final path.

        A candidate is also skipped when ``candidate + s`` exists for any ``s`` in
        ``skip_if_exists`` (keeps a file and its sidecar paired). Numbered names are trimmed
        to ``max_len`` characters.
        """
        assert self._fd is not None and self._published is None
        try:
            os.fsync(self._fd)
            st = os.fstat(self._fd)
        except OSError:
            raise _local_error("writing to the download directory failed") from None
        ino = (st.st_dev, st.st_ino)
        for i in range(MAX_SUFFIX + 1):
            cand = numbered(name, i, max_len=max_len)
            if any(_lexists_at(cand + s, self.dir_fd) for s in skip_if_exists):
                continue
            try:
                os.link(self.temp_name, cand, src_dir_fd=self.dir_fd, dst_dir_fd=self.dir_fd,
                        follow_symlinks=False)
            except FileExistsError:
                continue
            except OSError as exc:
                if exc.errno not in _NO_LINK:
                    raise _local_error("the downloaded file could not be published") from None
                copied = self._copy_exclusive(cand)
                if copied is None:
                    continue
                ino = copied
            self._published = cand
            break
        else:
            raise _local_error("too many files with this name in the download directory")
        self._unlink(self.temp_name)
        self._temp_live = False
        try:
            return self.ddir.check_published(self._published, self.dir_fd, ino)
        except BaseException:
            self._unlink(self._published)
            self._published = None
            raise

    def _copy_exclusive(self, cand: str) -> tuple[int, int] | None:
        """Copy the temporary file into ``cand`` opened with O_EXCL; None if the name is taken."""
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | _O_NOFOLLOW | _O_CLOEXEC
        try:
            out = os.open(cand, flags, 0o600, dir_fd=self.dir_fd)
        except FileExistsError:
            return None
        except OSError:
            raise _local_error("the downloaded file could not be published") from None
        try:
            src = os.open(self.temp_name, os.O_RDONLY | _O_NOFOLLOW | _O_CLOEXEC, dir_fd=self.dir_fd)
            try:
                while chunk := os.read(src, 1 << 20):
                    view = memoryview(chunk)
                    while view:
                        view = view[os.write(out, view):]
            finally:
                os.close(src)
            os.fsync(out)
            st = os.fstat(out)
        except BaseException:
            os.close(out)
            self._unlink(cand)
            raise
        os.close(out)
        return (st.st_dev, st.st_ino)

    def _unlink(self, name: str) -> None:
        with contextlib.suppress(OSError):
            os.unlink(name, dir_fd=self.dir_fd)

    def discard(self) -> None:
        """Close and delete the temporary file (a published file is kept)."""
        if self._fd is not None:
            with contextlib.suppress(OSError):
                os.close(self._fd)
            self._fd = None
        if self._temp_live:
            self._unlink(self.temp_name)
            self._temp_live = False

    def unpublish(self) -> None:
        """Delete the published file (when a later step, such as the sidecar, failed)."""
        if self._published is not None:
            self._unlink(self._published)
            self._published = None


def write_new_file(ddir: DownloadDir, dir_fd: int, name: str, data: bytes, *, max_len: int = MAX_NAME) -> str:
    """Write ``data`` to a new file named ``name`` (or ``name-N``) with the same rules; return its path."""
    with PendingFile(ddir, dir_fd, name) as pf:
        pf.write(data)
        return pf.publish(name, max_len=max_len)
