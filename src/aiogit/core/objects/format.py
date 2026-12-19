"""The object format (hash algorithm) of a repository: ``sha1`` or ``sha256``.

A repository has one object format for its whole life. It is recorded in ``.git/config`` as
``extensions.objectformat`` (with ``core.repositoryformatversion = 1``); a repository without the key is
``sha1``. Everything that hashes an object, reads or writes a raw object id, or checks the length of a hex id
takes its algorithm from here, so a SHA-256 repository is not silently treated as SHA-1.
"""

from __future__ import annotations

import hashlib
import re
from pathlib import Path

from ...errors import ConfigurationError, ProtocolError
from ..repository.boundedread import MAX_CONFIG_BYTES, read_bounded_text

__all__ = [
    "ALGORITHMS",
    "DEFAULT_FORMAT",
    "check_format",
    "empty_blob_oid",
    "format_of_hex",
    "hash_object",
    "hex_len",
    "raw_len",
    "read_object_format",
    "require_same_format",
]

DEFAULT_FORMAT = "sha1"

# algorithm name -> length of a raw object id in bytes
ALGORITHMS: dict[str, int] = {"sha1": 20, "sha256": 32}

_EMPTY_BLOB = b"blob 0\0"

_KEY = re.compile(r"^\s*objectformat\s*=\s*(\S+)", re.IGNORECASE | re.MULTILINE)


def check_format(name: str) -> str:
    """``name`` if it is an object format this library handles, else :class:`ConfigurationError`."""
    if name not in ALGORITHMS:
        raise ConfigurationError(
            f"unsupported object format {name!r}. hint: aiogit handles {' and '.join(ALGORITHMS)}"
        )
    return name


def raw_len(algo: str) -> int:
    """Bytes in a raw object id of ``algo`` (20 or 32)."""
    return ALGORITHMS[check_format(algo)]


def hex_len(algo: str) -> int:
    """Characters in a hex object id of ``algo`` (40 or 64)."""
    return raw_len(algo) * 2


def format_of_hex(oid: str) -> str:
    """The object format a full hex object id is written in, by its length."""
    for algo, size in ALGORITHMS.items():
        if len(oid) == size * 2:
            return algo
    sizes = " or ".join(str(hex_len(a)) for a in ALGORITHMS)
    raise ProtocolError(f"{oid!r} is not a full object id ({sizes} hex digits)")


def hash_object(algo: str, kind: bytes, body: bytes) -> bytes:
    """The raw object id git gives an object of type ``kind`` (``b'blob'`` and so on) with this body."""
    header = kind + b" " + str(len(body)).encode() + b"\x00"
    return hashlib.new(check_format(algo), header + body).digest()


def empty_blob_oid(algo: str) -> str:
    """The hex id of the empty blob, which git never stores but always knows."""
    return hashlib.new(check_format(algo), _EMPTY_BLOB).hexdigest()


def read_object_format(git_dir: Path | str) -> str:
    """The object format recorded in ``git_dir/config`` (``extensions.objectformat``), ``sha1`` when absent.

    Raises :class:`ConfigurationError` for a format this library does not know, and
    :class:`~aiogit.errors.CorruptDataError` for a ``config`` over 16 MiB, which is not read.
    """
    try:
        text = read_bounded_text(Path(git_dir) / "config", MAX_CONFIG_BYTES)
    except OSError:
        return DEFAULT_FORMAT
    match = _KEY.search(text)
    return check_format(match.group(1).lower()) if match else DEFAULT_FORMAT


def require_same_format(repo_format: str, other_format: str, *, what: str) -> None:
    """Raise :class:`ProtocolError` when ``what`` (a server, a bundle) uses a different hash than the repository."""
    if repo_format != other_format:
        raise ProtocolError(
            f"{what} uses {other_format} object ids but the repository uses {repo_format}; "
            "a repository cannot mix hash algorithms. hint: clone into a new directory "
            f"to get a {other_format} repository"
        )
