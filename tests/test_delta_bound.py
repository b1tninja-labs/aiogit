"""``_apply_delta`` refuses a declared target no instruction sequence of that length could produce, and no other.

One git copy instruction is at most 8 bytes and copies up to 16 MiB - 1; the two-byte form ``0xC0 <b>`` copies
``b * 0x10000``. So a delta of a dozen bytes may legitimately rebuild tens of megabytes, which a ratio of 0x10000
output bytes per delta byte refused.
"""

from __future__ import annotations

import pytest

from aiogit.core.repository.fetch import _apply_delta, _max_delta_output
from aiogit.errors import CorruptDataError


def _varint(n: int) -> bytes:
    out = bytearray()
    while True:
        low = n & 0x7F
        n >>= 7
        out.append(low | (0x80 if n else 0))
        if not n:
            return bytes(out)


def _delta(src: int, target: int, instructions: bytes) -> bytes:
    return _varint(src) + _varint(target) + instructions


COPY_16M = b"\xc0\xff"  # size byte 0xFF in the 0x10000 place: 0xFF0000 bytes from offset 0


def test_a_copy_heavy_delta_of_a_dozen_bytes_applies() -> None:
    base = bytes(0xFF0000)
    delta = _delta(len(base), 2 * 0xFF0000, COPY_16M * 2)
    assert len(delta) < 16
    assert len(delta) * 0x10000 < 2 * 0xFF0000, "the old ratio refused this delta"
    assert _apply_delta(base, delta) == bytes(2 * 0xFF0000)


def test_a_one_byte_copy_still_yields_65536() -> None:
    base = bytes(range(256)) * 256
    assert _apply_delta(base, _delta(len(base), 0x10000, b"\x80")) == base


def test_a_declared_size_beyond_what_the_bytes_can_make_is_refused_before_building() -> None:
    base = bytes(0xFF0000)
    ceiling = _max_delta_output(4, len(base))
    assert ceiling == 2 * 0xFF0000
    # one past the ceiling is refused by the bound, not after building 32 MiB
    with pytest.raises(CorruptDataError, match="cannot produce"):
        _apply_delta(base, _delta(len(base), ceiling + 1, COPY_16M * 2))
    # a terabyte from a handful of bytes
    with pytest.raises(CorruptDataError, match="cannot produce"):
        _apply_delta(base, _delta(len(base), 1 << 40, COPY_16M * 2))


def test_the_bound_is_the_instructions_not_a_ratio_and_not_the_base_alone() -> None:
    # a base of 10 bytes cannot be copied from more than 10 bytes at a time
    assert _max_delta_output(2, 10) == 20
    assert _max_delta_output(3, 10) == 30  # three one-byte copies, better than a pair and a single
    assert _max_delta_output(2, 0) == 1  # one literal byte
    assert _max_delta_output(256, 0) == 254  # inserts only: 127 literals per 128 bytes
    # odd length with a large base: a pair of 0xFF0000 and a single of 0x10000
    assert _max_delta_output(3, 1 << 30) == 0xFF0000 + 0x10000
    base = bytes(10)
    with pytest.raises(CorruptDataError, match="cannot produce"):
        _apply_delta(base, _delta(10, 100_000, b"\x80\x80"))


def test_a_target_at_the_ceiling_that_the_instructions_do_not_reach_fails_later() -> None:
    base = bytes(0xFF0000)
    ceiling = _max_delta_output(2, len(base))
    with pytest.raises(CorruptDataError, match="declares a target"):
        _apply_delta(base, _delta(len(base), ceiling, b"\xc0\x01"))


def test_inserts_and_copies_still_round_trip() -> None:
    base = b"hello world"
    delta = _delta(len(base), 5 + 3, b"\x05HELLO" + b"\x91\x06\x03")
    assert _apply_delta(base, delta) == b"HELLOwor"
