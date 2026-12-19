"""Reads of the small text files inside ``.git`` that never read more than the file is allowed to hold.

``HEAD`` and a loose ref are one line; ``packed-refs`` and ``shallow`` grow with the repository but not without
end. A repository directory is untrusted input (a downloaded archive, a shared checkout): a multi-gigabyte
``HEAD`` must end in :class:`~aiogit.errors.CorruptDataError`, not in the memory of the process.
"""

from __future__ import annotations

from pathlib import Path

from ...errors import CorruptDataError

__all__ = [
    "MAX_PACKED_REFS_BYTES",
    "MAX_REF_FILE_BYTES",
    "MAX_SHALLOW_BYTES",
    "read_bounded_text",
]

# ``HEAD`` and a loose ref: an object id or ``ref: <name>``; a ref name is at most a path (4096 bytes) long.
MAX_REF_FILE_BYTES = 4096
MAX_PACKED_REFS_BYTES = 64 * 1024**2
MAX_SHALLOW_BYTES = 64 * 1024**2


def read_bounded_text(path: Path, limit: int, *, encoding: str = "utf-8") -> str:
    """The text of ``path``, decoded with ``errors="replace"``; :class:`CorruptDataError` if it holds over ``limit`` bytes.

    ``OSError`` (a missing or unreadable file) propagates as it does from ``Path.read_text``. At most
    ``limit + 1`` bytes are read, so the size of the file does not matter.
    """
    with path.open("rb") as handle:
        data = handle.read(limit + 1)
    if len(data) > limit:
        raise CorruptDataError(
            f"{path.name} is larger than the {limit} bytes it may hold, so it was not read. "
            f"hint: {path} is not a git file; check or remove it"
        )
    return data.decode(encoding, errors="replace")
