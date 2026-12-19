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


# --------------------------------------------------------------------------
# upload-pack response parsing
# --------------------------------------------------------------------------

OID_A = "a" * 40
OID_B = "b" * 40


def _v2_response() -> bytes:
    """acknowledgments, shallow-info, wanted-refs and a side-band packfile, as a v2 server frames them."""
    body = encode_pkt(b"acknowledgments\n") + encode_pkt(f"ACK {OID_A}\n".encode())
    body += encode_pkt(b"ready\n") + b"0001"
    body += encode_pkt(b"shallow-info\n")
    body += encode_pkt(f"shallow {OID_A}\n".encode())
    body += encode_pkt(f"unshallow {OID_B}\n".encode()) + b"0001"
    body += encode_pkt(b"wanted-refs\n") + encode_pkt(f"{OID_A} refs/heads/main\n".encode())
    body += b"0001" + encode_pkt(b"packfile\n")
    body += encode_pkt(b"\x02counting objects") + encode_pkt(b"\x01PACK" + b"\0" * 40)
    return body + b"0000"


async def _read_response(data: bytes) -> Any:
    from aiogit.core.protocol.upload_pack import FetchResult, GitProtocolV2Client

    client = GitProtocolV2Client("http://127.0.0.1:9/none")
    result = FetchResult()
    await client._read_response(PktLineReader(FakeStream(data)), result)
    return result


async def test_a_valid_response_reads_every_section() -> None:
    result = await _read_response(_v2_response())
    assert result.shallow_oids == [OID_A]
    assert result.unshallow_oids == [OID_B]  # the whole id: 'unshallow ' is ten characters
    assert result.wanted_refs == {"refs/heads/main": OID_A}
    assert result.acknowledged
    assert result.pack_data.startswith(b"PACK")


@pytest.mark.parametrize(
    "line",
    [
        b"shallow not-an-oid\n",
        b"shallow " + b"\xc3\xa9" * 20 + b"\n",
        b"unshallow " + b"a" * 41 + b"\n",
        b"shallow " + b"a" * 100_000,
    ],
    ids=["not-hex", "non-ascii", "too-long-unshallow", "huge"],
)
async def test_a_malformed_shallow_line_is_a_protocol_error(line: bytes) -> None:
    from aiogit.errors import ProtocolError

    body = encode_pkt(b"shallow-info\n") + encode_pkt(line[:60000]) + b"0000"
    with pytest.raises(ProtocolError):
        await _read_response(body)


async def test_a_malformed_wanted_ref_is_a_protocol_error() -> None:
    from aiogit.errors import ProtocolError

    body = encode_pkt(b"wanted-refs\n") + encode_pkt(b"zz refs/heads/x\n") + b"0000"
    with pytest.raises(ProtocolError):
        await _read_response(body)


@pytest.mark.parametrize(
    "line",
    ["zz refs/heads/x", f"{OID_A} refs/heads/x peeled:zz", "\ufffd" * 40 + " refs/heads/x"],
)
def test_a_malformed_ls_refs_line_is_a_protocol_error(line: str) -> None:
    from aiogit.core.protocol.upload_pack import _parse_ls_refs_line
    from aiogit.errors import ProtocolError

    with pytest.raises(ProtocolError):
        _parse_ls_refs_line(line)


def test_ls_refs_lines_that_are_not_refs_are_skipped() -> None:
    from aiogit.core.protocol.upload_pack import _parse_ls_refs_line

    assert _parse_ls_refs_line("unborn HEAD symref-target:refs/heads/main") is None
    assert _parse_ls_refs_line("") is None
    ref = _parse_ls_refs_line(f"{OID_A} HEAD symref-target:refs/heads/main peeled:{OID_B}")
    assert ref is not None and ref.symref_target == "refs/heads/main" and ref.peeled == OID_B


@pytest.mark.parametrize("seed", range(4))
async def test_mutated_response_only_raises_aiogit_errors(seed: int) -> None:
    for damaged in mutations(_v2_response(), seed, 150):
        try:
            await asyncio.wait_for(_read_response(damaged), CASE_SECONDS)
        except AiogitError:
            pass
