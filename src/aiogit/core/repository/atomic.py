"""Crash-safe writes: a file under its final name is either the old content or the whole new content.

Two ways of getting there, both ending in :func:`os.replace` (atomic on POSIX and on Windows):

* :func:`atomic_write_bytes` writes a uniquely named temporary file beside the target, flushes and fsyncs it,
  then renames it over the target. For files nothing else coordinates on: objects, packs, indexes, the working
  tree, aiogit's own records.
* :func:`locked_write_bytes` and :func:`ref_lock` follow git's lock protocol for the files git itself
  updates (refs, ``HEAD``, ``packed-refs``, ``index``, ``shallow``, ``config``): create ``<file>.lock`` with
  ``O_EXCL``, write the new content into it, rename it over ``<file>``. A ``.lock`` that already exists means
  a git or aiogit process is mid-update or was killed mid-update; it is never deleted on a guess, the writer
  stops with :class:`LockHeldError` naming it.

A temporary or lock file is removed again whenever the write fails, including on ``KeyboardInterrupt`` and
task cancellation. A process killed outright can still leave one; that is what git does too, and a leftover
``.lock`` is reported by name on the next run rather than overwritten.

Order of writes elsewhere in the package follows git: objects (loose, or ``.pack`` then ``.idx`` last, so a
half-written pack is never advertised) before the refs that name them.
"""

from __future__ import annotations

import contextlib
import os
import secrets
from collections.abc import Callable, Iterator
from pathlib import Path

from ...errors import AiogitError

__all__ = [
    "LockHeldError",
    "atomic_symlink",
    "atomic_write_bytes",
    "locked_write_bytes",
    "ref_lock",
]


class LockHeldError(AiogitError):
    """``<file>.lock`` exists, so another process is updating ``<file>`` or died doing it."""

    kind = "lock-held"


def _fsync_path(fd: int) -> None:
    try:
        os.fsync(fd)
    except OSError:
        # a file system that cannot fsync (some network and virtual ones) is no reason to fail the write
        pass


def _write_new(
    path: Path,
    data: bytes,
    *,
    fsync: bool,
    exclusive: bool,
    before_replace: Callable[[Path], None] | None,
) -> None:
    flags = os.O_WRONLY | os.O_CREAT | getattr(os, "O_BINARY", 0)
    if exclusive:
        flags |= os.O_EXCL
    fd = os.open(path, flags, 0o666)
    try:
        view = memoryview(data)
        while view:
            view = view[os.write(fd, view) :]
        if fsync:
            _fsync_path(fd)
    finally:
        os.close(fd)
    if before_replace is not None:
        before_replace(path)


def atomic_write_bytes(
    path: Path | str,
    data: bytes,
    *,
    fsync: bool = True,
    before_replace: Callable[[Path], None] | None = None,
) -> None:
    """Write ``data`` to ``path`` so that ``path`` is never seen half-written.

    The parent directory is created. ``before_replace`` is called with the temporary file's path just before
    the rename, to set a mode on the file that is about to appear. ``fsync=False`` skips the flush to disk (the
    working tree, which git does not fsync either); the rename is atomic regardless.
    """
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp")
    try:
        _write_new(tmp, data, fsync=fsync, exclusive=True, before_replace=before_replace)
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            tmp.unlink()
        raise


def atomic_symlink(path: Path | str, target: str) -> bool:
    """Make ``path`` a symlink to ``target``, replacing whatever file or link was there in one rename.

    Returns ``False``, having changed nothing, when the platform cannot make a symlink. A failure of the
    rename itself is raised, with the temporary link removed.
    """
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp")
    try:
        tmp.symlink_to(target)
    except (OSError, NotImplementedError):
        return False
    try:
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            tmp.unlink()
        raise
    return True


def _lock_path(path: Path) -> Path:
    return path.with_name(path.name + ".lock")


def _take(path: Path) -> Path:
    """Create ``<path>.lock`` exclusively, or refuse naming it."""
    lock = _lock_path(path)
    lock.parent.mkdir(parents=True, exist_ok=True)
    try:
        fd = os.open(lock, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0), 0o666)
    except FileExistsError:
        raise LockHeldError(
            f"cannot update {path}: {lock} exists, so another git or aiogit process is updating it "
            f"or died doing so. hint: if no such process is running, delete {lock} and run again"
        ) from None
    os.close(fd)
    return lock


def locked_write_bytes(path: Path | str, data: bytes, *, fsync: bool = True) -> None:
    """Replace ``path`` with ``data`` under git's ``<path>.lock`` protocol.

    Raises :class:`LockHeldError` when ``<path>.lock`` already exists; nothing is changed then. When the
    write fails the lock is removed and ``path`` keeps its old content.
    """
    path = Path(path)
    lock = _take(path)
    try:
        _write_new(lock, data, fsync=fsync, exclusive=False, before_replace=None)
        os.replace(lock, path)
    except BaseException:
        with contextlib.suppress(OSError):
            lock.unlink()
        raise


@contextlib.contextmanager
def ref_lock(path: Path | str) -> Iterator[None]:
    """Hold ``<path>.lock`` while the body changes ``path`` some other way (a deletion).

    Raises :class:`LockHeldError` if the lock exists. The lock is removed when the body ends, or fails.
    """
    lock = _take(Path(path))
    try:
        yield
    finally:
        with contextlib.suppress(OSError):
            lock.unlink()
