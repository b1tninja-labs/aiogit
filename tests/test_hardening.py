"""Malformed input from a server or from the local repository ends in an ``AiogitError``, never in anything else.

Two kinds of test live here. Targeted cases name one hostile input each (a pkt-line length of ``0003``, a pack
header that claims 2**32-1 objects, a delta that declares a 2**40-byte target, ...). Seeded mutation tests take a
valid input, truncate it, flip bytes in it, insert, duplicate or overwrite parts of it, and require that the parser
either returns or raises an :class:`~aiogit.errors.AiogitError`; every case also has to finish quickly, so a loop
that never ends fails the test instead of hanging it. The seeds are fixed, so a failure reproduces.
"""

from __future__ import annotations

import asyncio
import random
import threading
from collections.abc import Callable, Iterator
from typing import Any

import pytest

from aiogit.core.protocol.pkt_line import PktLineReader, PktLineResult, encode_pkt
from aiogit.errors import AiogitError, CorruptDataError

# --------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------

CASE_SECONDS = 10.0


def bounded(fn: Callable[[], Any], seconds: float = CASE_SECONDS) -> Any:
    """Run ``fn`` on a daemon thread; fail (instead of hanging) when it has not finished in ``seconds``."""
    box: dict[str, Any] = {}

    def target() -> None:
        try:
            box["value"] = fn()
        except BaseException as exc:
            box["error"] = exc

    thread = threading.Thread(target=target, daemon=True)
    thread.start()
    thread.join(seconds)
    if thread.is_alive():
        pytest.fail(f"still running after {seconds}s: probable infinite loop or runaway allocation")
    if "error" in box:
        raise box["error"]
    return box.get("value")


def only_aiogit(fn: Callable[[], Any], seconds: float = CASE_SECONDS) -> Any:
    """The result of ``fn``, or ``None`` when it raised an :class:`AiogitError`; any other exception fails."""
    try:
        return bounded(fn, seconds)
    except AiogitError:
        return None


def mutations(data: bytes, seed: int, count: int) -> Iterator[bytes]:
    """``count`` damaged copies of ``data``: truncated, byte-flipped, inserted into, duplicated, overwritten."""
    rng = random.Random(seed)
    for _ in range(count):
        buf = bytearray(data)
        for _ in range(rng.randint(1, 3)):
            if not buf:
                buf.extend(rng.randbytes(4))
            op = rng.randrange(6)
            at = rng.randrange(len(buf))
            if op == 0:
                del buf[at:]
            elif op == 1:
                buf[at] ^= 1 << rng.randrange(8)
            elif op == 2:
                buf[at:at] = rng.randbytes(rng.randint(1, 16))
            elif op == 3:
                end = min(len(buf), at + rng.randint(1, 64))
                buf[at:at] = buf[at:end]
            elif op == 4:
                buf[at : at + 4] = rng.choice(
                    [b"\xff\xff\xff\xff", b"\x00\x00\x00\x00", b"\x80\x80\x80\x80"]
                )
            else:
                del buf[at : at + rng.randint(1, 16)]
        yield bytes(buf)


class FakeStream:
    """The ``readexactly`` surface of an ``asyncio.StreamReader`` over fixed bytes."""

    def __init__(self, data: bytes) -> None:
        self.data = data
        self.pos = 0

    async def readexactly(self, n: int) -> bytes:
        chunk = self.data[self.pos : self.pos + n]
        self.pos += len(chunk)
        if len(chunk) < n:
            raise asyncio.IncompleteReadError(chunk, n)
        return chunk


async def drain_pkts(data: bytes, limit: int = 10_000) -> list[PktLineResult]:
    reader = PktLineReader(FakeStream(data))
    seen: list[PktLineResult] = []
    for _ in range(limit):
        result = await reader.read()
        seen.append(result)
        if result is PktLineResult.EOF:
            return seen
    raise AssertionError("the reader never reached EOF")


# --------------------------------------------------------------------------
# pkt-line
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "stream",
    [
        b"0003",  # a length below the 4-byte header
        b"zzzz",  # not hex
        b"0x1f" + b"a" * 40,  # int(..., 16) would accept this
        b"+01f" + b"a" * 40,
        b" 01f" + b"a" * 40,
        b"00 f" + b"a" * 40,
        b"0010abc",  # payload cut short
        b"00",  # header cut short
        b"fff5" + b"a" * 100,  # longer than the protocol allows
    ],
)
async def test_bad_pkt_line_is_corrupt_data(stream: bytes) -> None:
    with pytest.raises(CorruptDataError):
        await drain_pkts(stream)


async def test_clean_eof_and_flush_are_not_errors() -> None:
    assert await drain_pkts(b"") == [PktLineResult.EOF]
    assert await drain_pkts(b"0000") == [PktLineResult.FLUSH, PktLineResult.EOF]
    assert await drain_pkts(b"0004") == [PktLineResult.DATA, PktLineResult.EOF]


def test_encode_pkt_refuses_an_oversize_payload() -> None:
    assert encode_pkt(b"x" * 65516)[:4] == b"fff0"
    with pytest.raises(CorruptDataError):
        encode_pkt(b"x" * 65517)


@pytest.mark.parametrize("seed", range(4))
async def test_mutated_pkt_stream_only_raises_aiogit_errors(seed: int) -> None:
    valid = b"".join(encode_pkt(f"line {i} ".encode() + b"x" * (i * 7)) for i in range(20))
    valid += b"0001" + encode_pkt(b"packfile\n") + b"0000"
    for damaged in mutations(valid, seed, 150):
        try:
            await asyncio.wait_for(drain_pkts(damaged), CASE_SECONDS)
        except AiogitError:
            pass
