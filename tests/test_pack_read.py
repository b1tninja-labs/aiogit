"""Unit tests for chunked pack entry reading (_read_deflated).

The decompressor is fed in 64 KiB chunks rather than the whole remainder of
the pack per entry. These tests cover the boundaries that matter: entries
smaller than a chunk, entries spanning several chunks, and truncation.
"""

from __future__ import annotations

import struct
import zlib

import pytest

from aiogit.core.repository.fetch import (
    _DEFLATE_CHUNK,
    _read_deflated,
    _walk_pack_entries,
)
from aiogit.errors import CorruptDataError


def _zlib_blob(body: bytes) -> bytes:
    return zlib.compress(body)


def test_single_chunk_entry():
    """An entry smaller than one chunk reads in one call."""
    body = bytes(range(256)) * 4  # 1 KiB
    data = _zlib_blob(body) + b"TAIL"
    out, pos = _read_deflated(data, 0)
    assert out == body
    assert pos == len(data) - len(b"TAIL")


def test_entry_spanning_multiple_chunks():
    """A payload larger than the chunk size is reassembled correctly."""
    body = bytes((i * 31) & 0xFF for i in range(_DEFLATE_CHUNK * 3))
    data = _zlib_blob(body) + b"TAIL"
    out, pos = _read_deflated(data, 0)
    assert out == body
    assert pos == len(data) - len(b"TAIL")


def test_empty_payload():
    """A zero-length entry (e.g. an empty blob) works."""
    data = _zlib_blob(b"") + b"TAIL"
    out, pos = _read_deflated(data, 0)
    assert out == b""
    assert pos == len(data) - len(b"TAIL")


def test_truncated_pack_raises():
    """A pack cut off mid-entry does not loop forever."""
    # Larger than one chunk so the truncation lands mid-stream, not at the
    # zlib header.
    body = bytes((i * 13) & 0xFF for i in range(_DEFLATE_CHUNK * 2))
    full = _zlib_blob(body)
    truncated = full[: len(full) // 2]
    with pytest.raises(CorruptDataError):
        _read_deflated(truncated, 0)


def test_walk_finds_correct_end_offsets():
    """Walking a multi-entry pack records each entry's exact compressed end.

    The end offset is what the pack CRC and the index depend on; if the
    chunked reader mis-locates a boundary, every following entry is corrupt.
    """
    bodies = [
        b"blob " + str(len(b)).encode() + b"\x00" + b
        for b in (bytes((i * 17 + j) & 0xFF for j in range(100 + i * 50)) for i in range(5))
    ]
    entries = b"".join(
        bytes([(3 << 4) | 0x0F | 0x80]) + _varint(len(b) - 12) + _zlib_blob(b) for b in bodies
    )
    pack = b"PACK" + struct.pack(">II", 2, 5) + entries

    walked = _walk_pack_entries(pack)
    assert len(walked) == 5
    # Each entry's data must round-trip to what we wrote.
    for i, (entry, body) in enumerate(zip(walked, bodies)):
        assert entry.obj_type == 3
        assert entry.data == body
        # The end offset must point at the start of the next entry (or the
        # trailing checksum for the last one).
        expected_end = 12 + sum(
            1 + len(_varint(len(b) - 12)) + len(_zlib_blob(b)) for b in bodies[: i + 1]
        )
        assert entry.end == expected_end


def _varint(value: int) -> bytes:
    out = bytearray()
    while True:
        b = value & 0x7F
        value >>= 7
        if value:
            b |= 0x80
        out.append(b)
        if not value:
            return bytes(out)
