"""Reads of the small text files inside ``.git`` that never read more than the file is allowed to hold.

``HEAD`` and a loose ref are one line; ``packed-refs`` and ``shallow`` grow with the repository but not without
end. A repository directory is untrusted input (a downloaded archive, a shared checkout): a multi-gigabyte
``HEAD`` must end in :class:`~aiogit.errors.CorruptDataError`, not in the memory of the process.
"""

from __future__ import annotations

from pathlib import Path
from typing import BinaryIO

from ...errors import CorruptDataError

__all__ = [
    "MAX_CONFIG_BYTES",
    "MAX_INDEX_BYTES",
    "MAX_INDEX_ENTRIES",
    "MAX_PACKED_REFS_BYTES",
    "MAX_REF_FILE_BYTES",
    "MAX_SHALLOW_BYTES",
    "MAX_TAG_RECORD_BYTES",
    "check_size",
    "read_bounded_bytes",
    "read_bounded_text",
]

# ``HEAD`` and a loose ref: an object id or ``ref: <name>``; a ref name is at most a path (4096 bytes) long.
MAX_REF_FILE_BYTES = 4096
# ``.git/config``: a few hundred bytes, tens of kilobytes with many remotes and branches.
MAX_CONFIG_BYTES = 16 * 1024**2
# ``.git/index``: 62 bytes and a path per tracked file; 1 GiB is some 10 million files, past any real repository.
MAX_INDEX_BYTES = 1024**3
MAX_INDEX_ENTRIES = 10_000_000
MAX_PACKED_REFS_BYTES = 64 * 1024**2
MAX_SHALLOW_BYTES = 64 * 1024**2
# The record of the tags a fetch stored from a remote (``.git/aiogit/remote-tags/<remote>``): a line per tag, written
# from an advertisement that may hold 1,000,000 refs of 256 MiB at most.
MAX_TAG_RECORD_BYTES = 256 * 1024**2


_CHUNK = 1 << 20


def _read_at_most(handle: BinaryIO, count: int, expected: int | None = None) -> bytes:
    """Up to ``count`` bytes from ``handle`` without ever allocating for more than the file holds.

    ``handle.read(count)`` allocates ``count`` bytes before it reads any, so a limit of 2 GiB cost 2 GiB of
    address space to read a 40-byte file. ``expected`` is the size the file had when it was last looked at: a
    first read of ``expected + 1`` bytes (one more than the file held, to see whether it grew) is taken in one
    piece, and anything beyond it is read in chunks.
    """
    first = min(count, _CHUNK if expected is None else expected + 1)
    data = handle.read(first)
    if len(data) < first or len(data) == count:
        return data
    parts = [data]
    have = len(data)
    while have < count:
        chunk = handle.read(min(_CHUNK, count - have))
        if not chunk:
            break
        parts.append(chunk)
        have += len(chunk)
    return b"".join(parts)


def _too_big(path: Path, limit: int, what: str | None) -> CorruptDataError:
    return CorruptDataError(
        f"{what or path.name} is larger than the {limit} bytes it may hold, so it was not read. "
        f"hint: {path} is not a usable git file; check or remove it"
    )


def check_size(path: Path, limit: int, *, what: str | None = None) -> int:
    """The size of ``path``, or :class:`CorruptDataError` (as :func:`read_bounded_bytes` raises) if it is over ``limit``.

    For a caller that maps the file instead of reading it. ``OSError`` propagates.
    """
    size = path.stat().st_size
    if size > limit:
        raise _too_big(path, limit, what)
    return size


def read_bounded_bytes(path: Path, limit: int, *, what: str | None = None) -> bytes:
    """The bytes of ``path``; :class:`CorruptDataError` if it holds over ``limit`` bytes.

    The size is checked first, so a file far over the limit is refused without being read; at most
    ``limit + 1`` bytes are read in any case, so a file that grows meanwhile cannot get past it, and memory is
    allocated for the file, not for the limit. ``OSError`` propagates as it does from ``Path.read_bytes``.
    ``what`` names the file in the message (default: its name).
    """
    size = check_size(path, limit, what=what)
    with path.open("rb") as handle:
        data = _read_at_most(handle, limit + 1, size)
    if len(data) > limit:
        raise _too_big(path, limit, what)
    return data


def read_bounded_text(path: Path, limit: int, *, encoding: str = "utf-8") -> str:
    """The text of ``path``, decoded with ``errors="replace"``; :class:`CorruptDataError` if it holds over ``limit`` bytes.

    ``OSError`` (a missing or unreadable file) propagates as it does from ``Path.read_text``. At most
    ``limit + 1`` bytes are read, so the size of the file does not matter, and memory is allocated for what the
    file holds, not for the limit.
    """
    with path.open("rb") as handle:
        data = _read_at_most(handle, limit + 1)
    if len(data) > limit:
        raise CorruptDataError(
            f"{path.name} is larger than the {limit} bytes it may hold, so it was not read. "
            f"hint: {path} is not a git file; check or remove it"
        )
    return data.decode(encoding, errors="replace")
