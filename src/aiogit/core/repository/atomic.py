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

After the rename the parent directory is fsynced on POSIX (so the new name survives a power cut; Windows has no
such call and skips it). On Windows a rename refused with :class:`PermissionError` because another process has
the target open is retried a few times with a short backoff (:data:`REPLACE_BACKOFF_SECONDS`) and then raised as
:class:`~aiogit.errors.LocalRepositoryError` naming the file; any other error is raised at once.

A temporary or lock file is removed again whenever the write fails, including on ``KeyboardInterrupt`` and
task cancellation. A process killed outright can still leave one. A leftover ``.lock`` is reported by name, with
its age, on the next run rather than overwritten or deleted (that is what git does too). A leftover temporary
file is harmless but wasted space: :func:`sweep_stale_temps`, called at the start of clone, fetch and
bundle application, removes the ones this module named (see :data:`TEMP_NAME`) that are older than
:data:`STALE_TEMP_SECONDS`, and nothing else.

Order of writes elsewhere in the package follows git: objects (loose, or ``.pack`` then ``.idx`` last, so a
half-written pack is never advertised) before the refs that name them.
"""

from __future__ import annotations

import contextlib
import os
import re
import secrets
import time
from collections.abc import Callable, Iterable, Iterator
from pathlib import Path

from ...errors import AiogitError, LocalRepositoryError

__all__ = [
    "LockHeldError",
    "atomic_install_file",
    "atomic_symlink",
    "atomic_write_bytes",
    "atomic_write_chunks",
    "REPLACE_BACKOFF_SECONDS",
    "STALE_TEMP_SECONDS",
    "TEMP_NAME",
    "locked_write_bytes",
    "ref_lock",
    "sweep_stale_temps",
]

#: The exact shape of a temporary name made here: ``.<target name>.<pid>.<8 hex digits>.tmp``.
TEMP_NAME = re.compile(r"^\..+\.\d+\.[0-9a-f]{8}\.tmp$")

#: A temporary file untouched for this long (one day) belongs to a process that is gone: no write here takes
#: that long between creating the file and renaming it.
STALE_TEMP_SECONDS = 24 * 60 * 60


class LockHeldError(AiogitError):
    """``<file>.lock`` exists, so another process is updating ``<file>`` or died doing it."""

    kind = "lock-held"


#: Windows refuses to rename over a file another process has open (an antivirus scan, a ``git`` reading a pack).
#: That ends by itself, so a rename refused with :class:`PermissionError` is retried after each of these waits
#: (in seconds) before it is reported. POSIX has no such refusal and no retry.
REPLACE_BACKOFF_SECONDS = (0.05, 0.1, 0.2, 0.4, 0.8)

_WINDOWS = os.name == "nt"


def _fsync_dir(directory: Path) -> None:
    """Flush ``directory``'s entry for a rename to disk (POSIX; Windows cannot open a directory this way)."""
    if _WINDOWS:
        return
    try:
        fd = os.open(directory, os.O_RDONLY)
    except OSError:
        return
    try:
        _fsync_path(fd)
    finally:
        os.close(fd)


def _replace(src: Path, dst: Path, *, fsync: bool = True) -> None:
    """``os.replace(src, dst)``, then (POSIX) fsync the parent directory so the rename survives a power cut.

    On Windows a :class:`PermissionError` is retried after each wait in :data:`REPLACE_BACKOFF_SECONDS`; if it
    persists, :class:`~aiogit.errors.LocalRepositoryError` names ``dst``.
    """
    waits = iter(REPLACE_BACKOFF_SECONDS if _WINDOWS else ())
    while True:
        try:
            os.replace(src, dst)
            break
        except PermissionError as exc:
            wait = next(waits, None)
            if not _WINDOWS:
                raise
            if wait is None:
                raise LocalRepositoryError(
                    f"cannot replace {dst}: Windows refused the rename after "
                    f"{len(REPLACE_BACKOFF_SECONDS) + 1} attempts ({exc}), so another process "
                    "(git, an editor, a virus scanner) probably has it open. hint: close it and run again; "
                    "nothing was changed",
                    cause=exc,
                ) from exc
            time.sleep(wait)
    if fsync:
        _fsync_dir(dst.parent)


def _age_text(seconds: float) -> str:
    seconds = max(0, int(seconds))
    if seconds < 120:
        return f"{seconds} seconds"
    if seconds < 7200:
        return f"{seconds // 60} minutes"
    if seconds < 172800:
        return f"{seconds // 3600} hours"
    return f"{seconds // 86400} days"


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
        _replace(tmp, path, fsync=fsync)
    except BaseException:
        with contextlib.suppress(OSError):
            tmp.unlink()
        raise


def atomic_write_chunks(
    path: Path | str, chunks: Iterable[bytes | bytearray | memoryview], *, fsync: bool = True
) -> None:
    """:func:`atomic_write_bytes` for content produced piece by piece: nothing is held whole.

    ``chunks`` is consumed as it is written into the temporary file; an exception from it removes the
    temporary file and leaves ``path`` as it was.
    """
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp")
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0), 0o666)
        try:
            for chunk in chunks:
                view = memoryview(chunk)
                while view:
                    view = view[os.write(fd, view) :]
            if fsync:
                _fsync_path(fd)
        finally:
            os.close(fd)
        _replace(tmp, path, fsync=fsync)
    except BaseException:
        with contextlib.suppress(OSError):
            tmp.unlink()
        raise


_COPY_CHUNK = 1 << 20


def _file_chunks(path: Path) -> Iterator[bytes]:
    with path.open("rb") as handle:
        while chunk := handle.read(_COPY_CHUNK):
            yield chunk


def atomic_install_file(
    src: Path | str, dst: Path | str, *, move: bool = False, fsync: bool = True
) -> None:
    """Put the file ``src`` at ``dst`` so that ``dst`` is never seen half-written, without reading it whole.

    ``move=False`` copies it a megabyte at a time into a temporary file beside ``dst`` and renames that; ``src``
    stays. ``move=True`` renames ``src`` over ``dst`` (atomic, no copy) and, when the two are on different
    volumes and the rename is refused, falls back to the copy and then removes ``src``.
    """
    src, dst = Path(src), Path(dst)
    dst.parent.mkdir(parents=True, exist_ok=True)
    if move:
        try:
            _replace(src, dst, fsync=fsync)
            return
        except FileNotFoundError:
            raise
        except LocalRepositoryError:
            raise
        except OSError:
            pass  # most likely another volume: copy, then drop the source
    atomic_write_chunks(dst, _file_chunks(src), fsync=fsync)
    if move:
        src.unlink()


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
        _replace(tmp, path)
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
        try:
            age = f" (last modified {_age_text(time.time() - lock.stat().st_mtime)} ago)"
        except OSError:
            age = ""
        raise LockHeldError(
            f"cannot update {path}: {lock} exists{age}, so another git or aiogit process is updating it "
            f"or died doing so; an old lock is a dead process's. hint: if no such process is running, delete {lock} and run again"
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
        _replace(lock, path, fsync=fsync)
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


def sweep_stale_temps(
    root: Path | str, *, max_age: float = STALE_TEMP_SECONDS, now: float | None = None
) -> list[Path]:
    """Remove the temporary files an earlier killed process left under ``root``; return the paths removed.

    Only a regular file or symlink whose name matches :data:`TEMP_NAME` exactly and whose modification time is
    more than ``max_age`` seconds (default :data:`STALE_TEMP_SECONDS`) before ``now`` is removed. A ``.lock``
    file is never touched, nor is any other name, nor a directory, and symlinked directories are not entered.
    A file that cannot be inspected or removed is left; this never raises for the file system's errors, since a
    sweep is housekeeping and must not fail an operation.
    """
    cutoff = (time.time() if now is None else now) - max_age
    removed: list[Path] = []
    try:
        for directory, _dirs, names in os.walk(root):
            for name in names:
                if not TEMP_NAME.match(name):
                    continue
                path = Path(directory) / name
                try:
                    status = path.lstat()
                    if status.st_mtime <= cutoff and not path.is_dir():
                        path.unlink()
                        removed.append(path)
                except OSError:
                    continue
    except OSError:
        pass
    return removed
