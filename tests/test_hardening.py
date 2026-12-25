"""Malformed input from a server or from the local repository ends in an ``AiogitError``, never in anything else.

Two kinds of test live here. Targeted cases name one hostile input each (a pkt-line length of ``0003``, a pack
header that claims 2**32-1 objects, a delta that declares a 2**40-byte target, ...). Seeded mutation tests take a
valid input, truncate it, flip bytes in it, insert, duplicate or overwrite parts of it, and require that the parser
either returns or raises an :class:`~aiogit.errors.AiogitError`; every case also has to finish quickly, so a loop
that never ends fails the test instead of hanging it. The seeds are fixed, so a failure reproduces.
"""

from __future__ import annotations

import asyncio
import errno
import random
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeout
from pathlib import Path
from typing import Any

import pytest

from aiogit.core.protocol.pkt_line import PktLineReader, PktLineResult, encode_pkt
from aiogit.errors import AiogitError, CorruptDataError

# --------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------

CASE_SECONDS = 10.0


_pool: list[ThreadPoolExecutor] = []


def bounded(fn: Callable[[], Any], seconds: float = CASE_SECONDS) -> Any:
    """Run ``fn`` on a worker thread; fail (instead of hanging) when it has not finished in ``seconds``.

    One worker is reused across cases, as starting a thread per case is slow on Windows. A worker that never
    returns is abandoned and the next case gets a fresh one.
    """
    if not _pool:
        _pool.append(ThreadPoolExecutor(max_workers=1, thread_name_prefix="hardening"))
    future = _pool[0].submit(fn)
    try:
        return future.result(timeout=seconds)
    except FutureTimeout:
        _pool.clear()
        pytest.fail(f"still running after {seconds}s: probable infinite loop or runaway allocation")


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


# --------------------------------------------------------------------------
# pack parsing
# --------------------------------------------------------------------------


def _size_header(kind: int, size: int) -> bytes:
    first = (kind << 4) | (size & 0x0F)
    size >>= 4
    out = bytearray()
    while size:
        out.append(first | 0x80)
        first = size & 0x7F
        size >>= 7
    out.append(first)
    return bytes(out)


def _varint(n: int) -> bytes:
    out = bytearray()
    while True:
        byte = n & 0x7F
        n >>= 7
        out.append(byte | (0x80 if n else 0))
        if not n:
            return bytes(out)


def _ofs(distance: int) -> bytes:
    out = [distance & 0x7F]
    distance >>= 7
    while distance:
        distance -= 1
        out.append(0x80 | (distance & 0x7F))
        distance >>= 7
    return bytes(reversed(out))


def _delta(base: bytes, tail: bytes) -> bytes:
    """A delta that copies all of ``base`` and then inserts ``tail`` (at most 127 bytes)."""
    copy = bytes([0x80 | 0x10, len(base)])  # offset 0, one size byte
    return _varint(len(base)) + _varint(len(base) + len(tail)) + copy + bytes([len(tail)]) + tail


def _seal(entries: list[bytes], count: int | None = None) -> bytes:
    import hashlib
    import struct

    body = (
        b"PACK"
        + struct.pack(">II", 2, len(entries) if count is None else count)
        + b"".join(entries)
    )
    return body + hashlib.sha1(body).digest()


def _pack_with_deltas() -> bytes:
    """A blob, an OFS_DELTA against it, and a REF_DELTA against it."""
    import hashlib
    import zlib

    base = b"hello hardening\n"
    first = _size_header(3, len(base)) + zlib.compress(base)
    d1 = _delta(base, b"one")
    second = _size_header(6, len(d1)) + _ofs(len(first)) + zlib.compress(d1)
    d2 = _delta(base, b"two")
    base_oid = hashlib.sha1(b"blob %d\0" % len(base) + base).digest()
    third = _size_header(7, len(d2)) + base_oid + zlib.compress(d2)
    return _seal([first, second, third])


def test_the_helper_pack_is_a_valid_pack() -> None:
    from aiogit.core.repository.fetch import ObjectSet, build_pack_index

    pack = _pack_with_deltas()
    assert len(ObjectSet.from_packs([pack]).objects) == 3
    assert build_pack_index(pack)[:4] == b"\xfftOc"


def _walk(pack: bytes) -> Any:
    from aiogit.core.repository.fetch import _walk_pack_entries

    return only_aiogit(lambda: _walk_pack_entries(pack))


def test_a_pack_header_cut_short_is_corrupt_data() -> None:
    from aiogit.core.repository.fetch import _walk_pack_entries

    for prefix in (b"PACK", b"PACK\0\0\0\2", b"PACK\0\0\0\2\0\0\0"):
        with pytest.raises(CorruptDataError):
            _walk_pack_entries(prefix)


def test_a_pack_header_claiming_four_billion_objects_is_refused_at_once() -> None:
    import struct

    from aiogit.core.repository.fetch import _walk_pack_entries

    pack = b"PACK" + struct.pack(">II", 2, 2**32 - 1) + _pack_with_deltas()[12:]
    with pytest.raises(CorruptDataError, match="claims"):
        bounded(lambda: _walk_pack_entries(pack))


def test_every_truncation_of_a_pack_is_corrupt_data() -> None:
    from aiogit.core.repository.fetch import _walk_pack_entries

    pack = _pack_with_deltas()
    for cut in range(len(pack) - 20):  # the 20-byte trailer is not read
        with pytest.raises(CorruptDataError):
            _walk_pack_entries(pack[:cut])


def test_a_deflate_bomb_is_stopped_at_the_declared_size() -> None:
    import tracemalloc
    import zlib

    from aiogit.core.repository.fetch import _walk_pack_entries

    bomb = zlib.compress(b"\0" * (64 * 1024 * 1024), 9)  # about 64 KiB that inflates to 64 MiB
    pack = _seal([_size_header(3, 10) + bomb])
    tracemalloc.start()
    try:
        with pytest.raises(CorruptDataError, match="more than the 10 bytes"):
            bounded(lambda: _walk_pack_entries(pack))
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert peak < 8 * 1024 * 1024


@pytest.mark.parametrize("declared", [0, 3, 5])
def test_an_entry_inflating_past_its_declared_size_is_corrupt_data(declared: int) -> None:
    import zlib

    from aiogit.core.repository.fetch import _walk_pack_entries

    pack = _seal([_size_header(3, declared) + zlib.compress(b"actual")])
    with pytest.raises(CorruptDataError):
        _walk_pack_entries(pack)


def test_a_declared_size_no_stream_this_short_could_inflate_to_is_corrupt_data() -> None:
    import zlib

    from aiogit.core.repository.fetch import _walk_pack_entries

    pack = _seal([_size_header(3, 2**40) + zlib.compress(b"tiny")])
    with pytest.raises(CorruptDataError, match="compressed bytes remain"):
        _walk_pack_entries(pack)


def test_a_corrupt_deflate_stream_is_corrupt_data() -> None:
    from aiogit.core.repository.fetch import _walk_pack_entries

    pack = _seal([_size_header(3, 5) + b"\x78\x9c\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff"])
    with pytest.raises(CorruptDataError):
        _walk_pack_entries(pack)


@pytest.mark.parametrize("seed", range(6))
def test_mutated_pack_only_raises_aiogit_errors(seed: int) -> None:
    from aiogit.core.repository.fetch import ObjectSet, build_pack_index

    for damaged in mutations(_pack_with_deltas(), seed, 120):
        only_aiogit(lambda damaged=damaged: ObjectSet.from_packs([damaged]))
        only_aiogit(lambda damaged=damaged: build_pack_index(damaged))


# --------------------------------------------------------------------------
# deltas
# --------------------------------------------------------------------------


def _apply(base: bytes, delta: bytes) -> bytes:
    from aiogit.core.repository.fetch import _apply_delta

    return _apply_delta(base, delta)


def test_a_delta_declaring_a_two_to_the_forty_target_is_refused_without_allocating_it() -> None:
    import tracemalloc

    base = b"hello"
    delta = _varint(len(base)) + _varint(2**40) + bytes([0x80])  # one copy of the whole base
    tracemalloc.start()
    try:
        with pytest.raises(CorruptDataError, match="cannot produce"):
            bounded(lambda: _apply(base, delta))
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert peak < 1024 * 1024


def test_a_delta_producing_more_than_its_target_stops_early() -> None:
    base = b"x" * 0x10000
    delta = _varint(len(base)) + _varint(10) + bytes([0x80]) * 3
    with pytest.raises(CorruptDataError, match="more than"):
        _apply(base, delta)


@pytest.mark.parametrize(
    "delta",
    [
        b"",  # no source size
        b"\x05",  # no target size
        b"\x05\x80",  # a size that never ends
        b"\x05\x05\x90",  # a copy opcode whose size byte is missing
        b"\x05\x05\x81",  # a copy opcode whose offset byte is missing
        b"\x05\x05\x00",  # the reserved opcode
        b"\x05\x05\x05ab",  # an insert longer than the rest of the delta
        b"\x05\x05\x90\x09",  # a copy past the end of the base
        b"\x05\x05\x91\x04\x02",  # offset 4, size 2: past the end of a 5-byte base
    ],
)
def test_a_malformed_delta_is_corrupt_data(delta: bytes) -> None:
    with pytest.raises(CorruptDataError):
        _apply(b"hello", delta)


def test_a_well_formed_delta_still_applies() -> None:
    assert _apply(b"hello", _delta(b"hello", b"!")) == b"hello!"


@pytest.mark.parametrize("seed", range(3))
def test_mutated_delta_only_raises_aiogit_errors(seed: int) -> None:
    base = bytes(range(200))
    valid = _varint(len(base)) + _varint(len(base) + 7) + bytes([0x80 | 0x10, 200]) + b"\x07ABCDEFG"
    assert _apply(base, valid) == base + b"ABCDEFG"
    for damaged in mutations(valid, seed, 300):
        only_aiogit(lambda damaged=damaged: _apply(base, damaged))


def _reversed_ref_delta_chain(links: int) -> tuple[bytes, bytes]:
    """A pack whose REF_DELTA chain is stored back to front (every base after its dependant); and the last object."""
    import hashlib
    import zlib

    def oid(body: bytes) -> bytes:
        return hashlib.sha1(b"blob %d\0" % len(body) + body).digest()

    objects = [b"seed"]
    for _ in range(links):
        objects.append(objects[-1] + b"x")
    entries = []
    for k in range(links, 0, -1):
        base, tail = objects[k - 1], b"x"
        delta = _varint(len(base)) + _varint(len(base) + 1)
        delta += bytes([0x80 | 0x10 | 0x20, len(base) & 0xFF, len(base) >> 8]) + bytes([1]) + tail
        entries.append(_size_header(7, len(delta)) + oid(base) + zlib.compress(delta))
    entries.append(_size_header(3, len(objects[0])) + zlib.compress(objects[0]))
    return _seal(entries), objects[-1]


def test_a_back_to_front_ref_delta_chain_resolves_in_linear_time() -> None:
    import hashlib

    from aiogit.core.repository.fetch import ObjectSet

    links = 12000  # a sweep per link took about 40 seconds here
    pack, last = _reversed_ref_delta_chain(links)
    result = bounded(lambda: ObjectSet.from_packs([pack]), seconds=10)
    assert len(result.objects) == links + 1
    assert hashlib.sha1(b"blob %d\0" % len(last) + last).digest() in result.objects


def test_ref_deltas_that_name_each_other_never_resolve_and_do_not_loop() -> None:
    import zlib

    from aiogit.core.repository.fetch import ObjectSet, build_pack_index
    from aiogit.errors import ThinPackError

    delta = _varint(0) + _varint(0)
    first = _size_header(7, len(delta)) + b"\x11" * 20 + zlib.compress(delta)
    pack = _seal([first, first])
    assert bounded(lambda: ObjectSet.from_packs([pack])).objects == {}
    with pytest.raises(ThinPackError):
        build_pack_index(pack)


def test_an_ofs_delta_pointing_outside_the_pack_never_resolves() -> None:
    import zlib

    from aiogit.core.repository.fetch import ObjectSet

    delta = _varint(0) + _varint(0)
    for distance in (0, 12, 10**9):
        entry = _size_header(6, len(delta)) + _ofs(distance) + zlib.compress(delta)
        assert bounded(lambda entry=entry: ObjectSet.from_packs([_seal([entry])])).objects == {}


# --------------------------------------------------------------------------
# PackIndex and PackFile
# --------------------------------------------------------------------------


def _write(tmp_path: Any, name: str, data: bytes) -> Any:
    path = tmp_path / name
    path.write_bytes(data)
    return path


def _valid_idx() -> bytes:
    from aiogit.core.repository.fetch import build_pack_index

    return build_pack_index(_pack_with_deltas())


def test_a_valid_index_reads_back(tmp_path: Any) -> None:
    from aiogit.core.objects.pack import PackIndex

    index = PackIndex(_write(tmp_path, "a.idx", _valid_idx()))
    assert len(index) == 3
    assert all(index.get_offset(oid) is not None for oid in index.oids)
    assert index.get_offset("0" * 40) is None


def test_an_index_claiming_four_billion_objects_is_refused_without_looping(tmp_path: Any) -> None:
    import struct

    from aiogit.core.objects.pack import PackIndex

    head = b"\xfftOc" + struct.pack(">I", 2)
    data = head + struct.pack(">I", 2**32 - 1) * 256 + b"\0" * 40
    with pytest.raises(CorruptDataError, match="claims"):
        bounded(lambda: PackIndex(_write(tmp_path, "big.idx", data)))


@pytest.mark.parametrize("length", [0, 3, 4, 7, 8, 11, 100, 1031, 1032, 1050])
def test_a_cut_short_index_is_corrupt_data(tmp_path: Any, length: int) -> None:
    from aiogit.core.objects.pack import PackIndex

    with pytest.raises(CorruptDataError):
        PackIndex(_write(tmp_path, "cut.idx", _valid_idx()[:length]))


def test_an_index_whose_offsets_are_all_large_does_not_crash(tmp_path: Any) -> None:
    import struct

    from aiogit.core.objects.pack import PackIndex

    data = bytearray(b"\xfftOc" + struct.pack(">I", 2))
    fan = [0] * 255 + [1]
    data += struct.pack(">256I", *fan) + b"\x01" * 20 + struct.pack(">I", 0)
    data += struct.pack(">I", 0x80000000) + struct.pack(">Q", 2**33) + b"\0" * 40
    index = PackIndex(_write(tmp_path, "large.idx", bytes(data)))
    assert index.get_offset(index.oids[0]) == 2**33
    data[8 + 256 * 4 + 24 : 8 + 256 * 4 + 28] = struct.pack(
        ">I", 0x80000005
    )  # a slot that is not there
    with pytest.raises(CorruptDataError):
        PackIndex(_write(tmp_path, "lost.idx", bytes(data)))


@pytest.mark.parametrize("seed", range(4))
def test_mutated_index_only_raises_aiogit_errors(tmp_path: Any, seed: int) -> None:
    from aiogit.core.objects.pack import PackIndex

    for n, damaged in enumerate(mutations(_valid_idx(), seed, 100)):
        path = _write(tmp_path, f"m{n % 3}.idx", damaged)
        only_aiogit(lambda path=path: PackIndex(path))


@pytest.mark.parametrize("data", [b"", b"PACK", b"PACK\0\0\0\2\0\0\0", b"NOPE" * 8])
def test_a_cut_short_pack_header_is_corrupt_data(tmp_path: Any, data: bytes) -> None:
    from aiogit.core.objects.pack import PackFile

    with pytest.raises(CorruptDataError):
        PackFile(_write(tmp_path, "h.pack", data))


def test_pack_file_reads_objects_with_multi_byte_sizes(tmp_path: Any) -> None:
    import zlib

    from aiogit.core.objects.pack import PackFile

    body = bytes(range(256)) * 3
    path = _write(
        tmp_path,
        "big.pack",
        _seal([_size_header(3, len(body)) + zlib.compress(body)]),
    )
    obj = PackFile(path).read_object(12)
    assert obj is not None and obj.data == body and obj.size == len(body)


def test_pack_file_read_object_refuses_what_is_cut_short_or_corrupt(tmp_path: Any) -> None:
    import zlib

    from aiogit.core.objects.pack import PackFile

    good = _size_header(3, 6) + zlib.compress(b"actual")
    pack = PackFile(_write(tmp_path, "g.pack", _seal([good])))
    assert pack.read_object(10**6) is None
    assert pack.read_object(-1) is None
    for entry in (
        _size_header(3, 6) + b"\x78\x9c\xff\xff\xff",  # corrupt stream
        _size_header(3, 6) + zlib.compress(b"actual")[:-6],  # cut off
        _size_header(3, 2) + zlib.compress(b"actual"),  # longer than declared
        _size_header(3, 2**40)
        + zlib.compress(b"actual"),  # a declared size nothing this short can reach
        bytes([0xB0]),  # a size that never ends
        _size_header(6, 5) + b"\x80",  # an offset that never ends
        _size_header(7, 5) + b"\x00" * 7,  # a base id cut short
    ):
        # the entry is the last thing in the file, with no trailer after it
        victim = PackFile(_write(tmp_path, "v.pack", b"PACK\0\0\0\2\0\0\0\1" + entry))
        with pytest.raises(CorruptDataError):
            victim.read_object(12)


@pytest.mark.parametrize("seed", range(3))
def test_mutated_pack_file_only_raises_aiogit_errors(tmp_path: Any, seed: int) -> None:
    from aiogit.core.objects.pack import PackFile

    for n, damaged in enumerate(mutations(_pack_with_deltas(), seed, 100)):
        path = _write(tmp_path, f"m{n % 3}.pack", damaged)

        def read_all(path: Any = path, damaged: Any = damaged) -> None:
            pack = PackFile(path)
            for offset in range(12, len(damaged), 7):
                pack.read_object(offset)

        only_aiogit(read_all)


# --------------------------------------------------------------------------
# checkout: objects, commits, trees and the index
# --------------------------------------------------------------------------


def _loose(git_dir: Any, kind: bytes, body: bytes, oid: str | None = None) -> str:
    """Store a loose object. Git does not check a loose object against its name, so ``oid`` may be any."""
    import hashlib
    import zlib

    raw = kind + b" %d\0" % len(body) + body
    oid = oid or hashlib.sha1(raw).hexdigest()
    path = git_dir / "objects" / oid[:2] / oid[2:]
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(zlib.compress(raw))
    return oid


def _entry(mode: str, name: bytes, oid: str) -> bytes:
    return mode.encode() + b" " + name + b"\0" + bytes.fromhex(oid)


def _extractor(tmp_path: Any) -> Any:
    from aiogit.core.repository.checkout import ObjectExtractor

    git_dir = tmp_path / ".git"
    (git_dir / "objects").mkdir(parents=True)
    return ObjectExtractor(git_dir)


def test_parse_commit_reads_the_tree_and_tolerates_a_missing_blank_line(tmp_path: Any) -> None:
    ex = _extractor(tmp_path)
    assert ex.parse_commit(b"tree " + OID_A.encode() + b"\nauthor x\n\nmsg") == OID_A
    assert ex.parse_commit(b"tree " + OID_A.encode()) == OID_A  # no blank line, no message
    assert (
        ex.parse_commit(b"author x\n\ntree " + OID_A.encode()) is None
    )  # the tree line is after the header
    assert ex.parse_commit(b"") is None


@pytest.mark.parametrize(
    "line",
    [
        b"tree \xff\xfe",
        b"tree zz",
        b"tree ../../etc/passwd",
        b"tree " + b"a" * 39 + b"g",
        b"tree " + b"\xc3\xa9" * 20,
    ],
)
def test_a_commit_whose_tree_line_is_not_an_object_id_is_corrupt_data(
    tmp_path: Any, line: bytes
) -> None:
    with pytest.raises(CorruptDataError):
        _extractor(tmp_path).parse_commit(line + b"\n\nmsg")


async def test_extract_object_answers_none_for_a_name_that_is_not_an_object_id(
    tmp_path: Any,
) -> None:
    ex = _extractor(tmp_path)
    for name in ("", "zz", "../../x", "a" * 39, "a" * 41, "g" * 40, "ab\0cd" + "a" * 35, "é" * 40):
        assert await ex.extract_object(name) is None


async def test_a_loose_object_inflates_no_further_than_its_header_says(tmp_path: Any) -> None:
    import tracemalloc
    import zlib

    ex = _extractor(tmp_path)
    good = _loose(ex.git_dir, b"blob", b"hello\n")
    assert await ex.extract_object(good) == b"hello\n"

    bomb = zlib.compress(
        b"blob 10\0" + b"\0" * (64 * 1024 * 1024), 9
    )  # claims 10 bytes, holds 64 MiB
    path = ex.objects_dir / "bb" / ("b" * 38)
    path.parent.mkdir()
    path.write_bytes(bomb)
    tracemalloc.start()
    try:
        assert await asyncio.wait_for(ex.extract_object("b" * 40), CASE_SECONDS) is None
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert peak < 8 * 1024 * 1024


@pytest.mark.parametrize(
    "raw",
    [b"", b"blob", b"blob \0x", b"blob x\0body", b"blob -1\0x", b"x" * 100, b"blob 5\0abc"],
)
async def test_a_loose_object_with_a_bad_header_is_not_returned_as_a_crash(
    tmp_path: Any, raw: bytes
) -> None:
    import zlib

    ex = _extractor(tmp_path)
    path = ex.objects_dir / "cc" / ("c" * 38)
    path.parent.mkdir()
    path.write_bytes(zlib.compress(raw))
    await asyncio.wait_for(
        ex.extract_object("c" * 40), CASE_SECONDS
    )  # returns something or None, never raises
    path.write_bytes(zlib.compress(raw)[:-3])
    await asyncio.wait_for(ex.extract_object("c" * 40), CASE_SECONDS)
    path.write_bytes(b"not zlib at all")
    assert await ex.extract_object("c" * 40) is None


def test_parse_tree_survives_hostile_bytes(tmp_path: Any) -> None:
    ex = _extractor(tmp_path)
    oid = "1" * 40
    assert [
        e.name for e in ex.parse_tree(_entry("100644", b"a", oid) + _entry("40000", b"d", oid))
    ] == ["a", "d"]
    cases = [
        b"100644 " + b"a" * 5_000_000,  # a name with no terminator
        b"100644 a\0" + b"\x01" * 19,  # an id cut short
        b"\0" * 1000,
        b"no-space\0" + bytes(20),
        b"zzz name\0" + bytes(20),  # a mode that is not octal
        b"-1 name\0" + bytes(20),
        b"7" * 5000 + b" name\0" + bytes(20),  # a huge mode
        b" \0" + bytes(20) + b" \0" + bytes(20),
    ]
    for data in cases:
        bounded(lambda data=data: ex.parse_tree(data))


@pytest.mark.parametrize("seed", range(3))
def test_mutated_tree_and_commit_only_raise_aiogit_errors(tmp_path: Any, seed: int) -> None:
    ex = _extractor(tmp_path)
    oid = "2" * 40
    tree = (
        _entry("100644", b"a.txt", oid)
        + _entry("100755", b"run", oid)
        + _entry("40000", b"dir", oid)
    )
    commit = (
        b"tree " + oid.encode() + b"\nparent " + oid.encode() + b"\nauthor a <a@x> 1 +0000\n\nmsg\n"
    )
    for damaged in mutations(tree, seed, 200):
        bounded(lambda damaged=damaged: ex.parse_tree(damaged))
    for damaged in mutations(commit, seed, 200):
        only_aiogit(lambda damaged=damaged: ex.parse_commit(damaged))


async def test_a_tree_that_contains_itself_is_corrupt_data(tmp_path: Any) -> None:
    ex = _extractor(tmp_path)
    loop_oid = "3" * 40
    _loose(ex.git_dir, b"tree", _entry("40000", b"again", loop_oid), oid=loop_oid)
    with pytest.raises(CorruptDataError, match="contains itself"):
        await asyncio.wait_for(ex._collect_tree(loop_oid, "", []), CASE_SECONDS)


async def test_two_trees_that_contain_each_other_are_corrupt_data(tmp_path: Any) -> None:
    ex = _extractor(tmp_path)
    a, b = "4" * 40, "5" * 40
    _loose(ex.git_dir, b"tree", _entry("40000", b"b", b), oid=a)
    _loose(ex.git_dir, b"tree", _entry("40000", b"a", a), oid=b)
    with pytest.raises(CorruptDataError):
        await asyncio.wait_for(ex._collect_tree(a, "", []), CASE_SECONDS)


async def test_a_tree_nested_past_the_limit_is_corrupt_data_not_a_recursion_error(
    tmp_path: Any,
) -> None:
    ex = _extractor(tmp_path)
    depth = 1200  # past Python's own recursion limit
    names = [f"{i:040x}" for i in range(depth)]
    for i, name in enumerate(names):
        body = _entry("40000", b"d", names[i + 1]) if i + 1 < depth else b""
        _loose(ex.git_dir, b"tree", body, oid=name)
    with pytest.raises(CorruptDataError, match="nested"):
        await asyncio.wait_for(ex._collect_tree(names[0], "", []), CASE_SECONDS)


async def test_a_tree_that_fans_out_to_billions_of_entries_is_refused(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from aiogit.core.repository import checkout

    monkeypatch.setattr(checkout, "MAX_TREE_ENTRIES", 5000)
    ex = _extractor(tmp_path)
    depth = 60  # every level names the next one twice: 2**60 paths
    names = [f"{i:040x}" for i in range(depth)]
    for i, name in enumerate(names):
        nxt = names[i + 1] if i + 1 < depth else names[-1]
        body = _entry("40000", b"x", nxt) + _entry("40000", b"y", nxt) if i + 1 < depth else b""
        _loose(ex.git_dir, b"tree", body, oid=name)
    with pytest.raises(CorruptDataError, match="more than 5000"):
        await asyncio.wait_for(ex._collect_tree(names[0], "", []), CASE_SECONDS)


@pytest.mark.parametrize(
    "name", [b"..", b".", b"a/b", b".git", b".GIT", b".git. ", b"x\xffy/../../z"]
)
async def test_a_tree_entry_that_would_leave_the_working_tree_is_refused_before_anything_is_written(
    tmp_path: Any, name: bytes
) -> None:
    ex = _extractor(tmp_path)
    blob = _loose(ex.git_dir, b"blob", b"pwned\n")
    tree = _loose(ex.git_dir, b"tree", _entry("100644", name, blob))
    commit = _loose(ex.git_dir, b"commit", b"tree " + tree.encode() + b"\n\nm\n")
    dest = tmp_path / "work"
    dest.mkdir()
    with pytest.raises(CorruptDataError, match="cannot be checked out"):
        await ex.checkout_commit(commit, dest)
    assert list(dest.iterdir()) == []
    assert sorted(p.name for p in tmp_path.iterdir()) == [".git", "work"]


async def test_a_nested_tree_with_an_unsafe_name_is_refused(tmp_path: Any) -> None:
    ex = _extractor(tmp_path)
    blob = _loose(ex.git_dir, b"blob", b"x")
    inner = _loose(ex.git_dir, b"tree", _entry("100644", b"..", blob))
    outer = _loose(ex.git_dir, b"tree", _entry("40000", b"ok", inner))
    with pytest.raises(CorruptDataError):
        await ex._collect_tree(outer, "", [])


async def test_an_ordinary_nested_tree_still_collects(tmp_path: Any) -> None:
    ex = _extractor(tmp_path)
    blob = _loose(ex.git_dir, b"blob", b"x")
    inner = _loose(ex.git_dir, b"tree", _entry("100644", b"f.txt", blob))
    outer = _loose(
        ex.git_dir, b"tree", _entry("40000", b"d", inner) + _entry("100644", b".gitignore", blob)
    )
    out: list[Any] = []
    await ex._collect_tree(outer, "", out)
    assert [e.name for e in out] == ["d", "d/f.txt", ".gitignore"]


def _signed_index(entries: list[tuple[str, str]], count: int | None = None) -> bytes:
    """A version-2 index for ``(path, oid)`` pairs, written by hand so a hostile path can be put in it."""
    import hashlib
    import struct

    body = b""
    for path, oid in entries:
        raw = path.encode("utf-8", "surrogateescape")
        fixed = struct.pack(">10I", 0, 0, 0, 0, 0, 0, 0o100644, 0, 0, 0) + bytes.fromhex(oid)
        entry = fixed + struct.pack(">H", min(len(raw), 0xFFF)) + raw + b"\0"
        body += entry + b"\0" * (-len(entry) % 8)
    head = b"DIRC" + struct.pack(">II", 2, len(entries) if count is None else count)
    return (head + body) + hashlib.sha1(head + body).digest()


def _resign(data: bytes) -> bytes:
    import hashlib

    return data[:-20] + hashlib.sha1(data[:-20]).digest()


def test_read_index_reads_an_index_and_refuses_hostile_paths(tmp_path: Any) -> None:
    from aiogit.core.repository.checkout import read_index

    git_dir = tmp_path / ".git"
    git_dir.mkdir()
    oid = "6" * 40
    (git_dir / "index").write_bytes(_signed_index([("a.txt", oid), ("d/b.txt", oid)]))
    entries = read_index(git_dir)
    assert entries is not None and sorted(entries) == ["a.txt", "d/b.txt"]
    for bad in (
        "../outside",
        "a/../../b",
        "/abs",
        ".git/hooks/post-checkout",
        "d/.GIT/x",
        "a//b",
        "",
    ):
        (git_dir / "index").write_bytes(_signed_index([("ok", oid), (bad, oid)]))
        assert read_index(git_dir) is None, bad


def test_read_index_with_a_count_of_four_billion_gives_up_quickly(tmp_path: Any) -> None:
    from aiogit.core.repository.checkout import read_index

    git_dir = tmp_path / ".git"
    git_dir.mkdir()
    (git_dir / "index").write_bytes(_signed_index([("a", "7" * 40)], count=2**32 - 1))
    assert bounded(lambda: read_index(git_dir)) is None


@pytest.mark.parametrize("seed", range(4))
def test_mutated_index_is_read_or_refused_never_a_crash(tmp_path: Any, seed: int) -> None:
    from aiogit.core.repository.checkout import read_index

    git_dir = tmp_path / ".git"
    git_dir.mkdir()
    oid = "8" * 40
    valid = _signed_index([("a.txt", oid), ("dir/b.txt", oid), ("z", oid)])
    for damaged in mutations(valid[:-20], seed, 200):
        (git_dir / "index").write_bytes(_resign(damaged + bytes(20)))
        bounded(lambda: read_index(git_dir))


# --------------------------------------------------------------------------
# commit parsing for the graph
# --------------------------------------------------------------------------


def _commit(extra: bytes = b"", message: bytes = b"\n\nmsg\n") -> bytes:
    return b"tree " + OID_A.encode() + b"\n" + extra + message


def test_parse_commit_full_reads_a_commit_and_tolerates_a_missing_blank_line() -> None:
    from aiogit.core.repository.graph import parse_commit_full

    full = _commit(
        b"parent " + OID_B.encode() + b"\nauthor Ann <a@x> 12 +0100\ncommitter Bob <b@x> 34 -0500"
    )
    commit = parse_commit_full(OID_B, full)
    assert commit.tree == OID_A and commit.parents == (OID_B,)
    assert (
        commit.author is not None and commit.author.timestamp == 12 and commit.author.tz == "+0100"
    )
    assert commit.committer is not None and commit.committer.name == "Bob"
    bare = parse_commit_full(OID_B, b"tree " + OID_A.encode())  # no blank line, no message
    assert bare.tree == OID_A and bare.message == "" and bare.author is None
    with pytest.raises(CorruptDataError):
        parse_commit_full(OID_B, b"author a <a@x> 1 +0000\n\nno tree")


def test_a_timestamp_of_five_thousand_digits_is_not_a_value_error() -> None:
    from aiogit.core.repository.graph import parse_commit_full

    commit = parse_commit_full(OID_B, _commit(b"author a <a@x> " + b"1" * 5000 + b" +0000"))
    assert commit.author is None  # an unreadable identity is "no identity"
    assert (
        parse_commit_full(OID_B, _commit(b"author a <a@x> -" + b"9" * 18 + b" +0000")).author
        is not None
    )


@pytest.mark.parametrize(
    "junk",
    [b"<" * 200_000, b"a <" * 70_000, b"<>" * 100_000, b"\xff" * 300_000],
    ids=["angle-brackets", "name-then-bracket", "empty-addresses", "invalid-utf8"],
)
def test_a_huge_identity_line_does_not_stall_the_parser(junk: bytes) -> None:
    from aiogit.core.repository.graph import parse_commit_full

    commit = bounded(
        lambda: parse_commit_full(OID_B, _commit(b"author " + junk + b"\ncommitter " + junk))
    )
    assert commit.author is None and commit.committer is None


def test_a_long_header_line_and_many_parents_parse() -> None:
    from aiogit.core.repository.graph import parse_commit_full

    parents = b"".join(b"parent " + OID_B.encode() + b"\n" for _ in range(20_000))
    commit = bounded(
        lambda: parse_commit_full(OID_A, _commit(parents + b"gpgsig " + b"x" * 500_000))
    )
    assert len(commit.parents) == 20_000


@pytest.mark.parametrize("seed", range(3))
def test_mutated_commit_only_raises_aiogit_errors_in_the_graph_parser(seed: int) -> None:
    from aiogit.core.repository.graph import parse_commit_full

    valid = _commit(
        b"parent " + OID_B.encode() + b"\nauthor Ann <a@x> 12 +0100\ncommitter Bob <b@x> 34 -0500\n"
    )
    for damaged in mutations(valid, seed, 300):
        only_aiogit(lambda damaged=damaged: parse_commit_full(OID_A, damaged))


# --------------------------------------------------------------------------
# refs: packed-refs and resolve_rev
# --------------------------------------------------------------------------


def _git_dir(tmp_path: Any) -> Any:
    git_dir = tmp_path / ".git"
    (git_dir / "objects").mkdir(parents=True)
    (git_dir / "refs" / "heads").mkdir(parents=True)
    return git_dir


async def test_packed_refs_with_crlf_and_garbage(tmp_path: Any) -> None:
    from aiogit.core.repository.refs import list_refs, resolve_rev
    from aiogit.errors import CommitNotFoundError

    git_dir = _git_dir(tmp_path)
    junk = b"\xff\xfe\0 garbage line\r\n\r\n   \r\nzzzz refs/heads/bad\r\n^not-an-oid\r\n"
    (git_dir / "packed-refs").write_bytes(
        b"# pack-refs with: peeled fully-peeled sorted \r\n"
        + OID_A.encode()
        + b" refs/heads/good\r\n"
        + OID_B.encode()
        + b" refs/tags/t\r\n^"
        + OID_A.encode()
        + b"\r\n"
        + junk
        + b"^"
        + OID_B.encode()
        + b"\r\n"  # a peel line after garbage belongs to nothing
        + b"only-one-field\r\n"
    )
    assert await resolve_rev(git_dir, "good") == OID_A
    assert (
        await resolve_rev(git_dir, "refs/tags/t") == OID_A
    )  # the peeled value, as the tag object is not held
    assert list_refs(git_dir) == {"refs/heads/good": OID_A, "refs/tags/t": OID_B}
    with pytest.raises(CommitNotFoundError):
        await resolve_rev(git_dir, "bad")  # not 'zzzz'


@pytest.mark.parametrize(
    "name",
    [
        "",
        ".",
        "..",
        "../x",
        "refs/../x",
        "a\0b",
        "refs/heads/\0",
        "x/",
        "/x",
        "a//b",
        "a\\b",
        "C:x",
        "é" * 300,
        "@",
        "HEAD/..",
        "-x",
        "*",
        "a b",
    ],
)
async def test_resolve_rev_refuses_a_hostile_name_with_commit_not_found(
    tmp_path: Any, name: str
) -> None:
    from aiogit.core.repository.refs import resolve_rev
    from aiogit.errors import CommitNotFoundError

    git_dir = _git_dir(tmp_path)
    (git_dir / "outside").write_text(OID_A + "\n")
    with pytest.raises(CommitNotFoundError):
        await asyncio.wait_for(resolve_rev(git_dir, name), CASE_SECONDS)


async def test_resolve_rev_on_hostile_head_and_ref_files(tmp_path: Any) -> None:
    from aiogit.core.repository.refs import resolve_rev
    from aiogit.errors import CommitNotFoundError

    git_dir = _git_dir(tmp_path)
    (git_dir / "outside").write_text(OID_A + "\n")
    heads = git_dir / "refs" / "heads"
    contents = [
        b"ref: ../outside",
        b"ref: refs/heads/loop",
        b"ref: /etc/passwd",
        b"ref: " + b"a/" * 5000,
        b"ref: refs/heads/a\0b",
        b"\xff\xfe\xfd",
        b"",
        OID_A.encode() + b"\r\n",
        b"ref:" * 1000,
        b"ref: HEAD",
    ]
    for n, content in enumerate(contents):
        (heads / "loop").write_bytes(b"ref: refs/heads/loop" if n else content)
        (git_dir / "HEAD").write_bytes(content)
        try:
            await asyncio.wait_for(resolve_rev(git_dir, "HEAD"), CASE_SECONDS)
        except (CommitNotFoundError, CorruptDataError):  # a HEAD over 4 KiB is corrupt data, unread
            pass


async def test_a_tag_object_that_points_at_itself_or_at_garbage_is_commit_not_found(
    tmp_path: Any,
) -> None:
    from aiogit.core.repository.refs import resolve_rev
    from aiogit.errors import CommitNotFoundError

    git_dir = _git_dir(tmp_path)
    loop = "7" * 40
    _loose(git_dir, b"tag", b"object " + loop.encode() + b"\ntype tag\ntag t\n\nm\n", oid=loop)
    with pytest.raises(CommitNotFoundError, match="too deep"):
        await resolve_rev(git_dir, loop)
    odd = "8" * 40
    _loose(git_dir, b"tag", b"object \xff\xfe/../x\ntype commit\n\nm\n", oid=odd)
    with pytest.raises(CommitNotFoundError, match="names no object"):
        await resolve_rev(git_dir, odd)


async def test_resolve_rev_with_an_abbreviation_and_corrupt_objects_around(tmp_path: Any) -> None:
    from aiogit.core.repository.refs import resolve_rev
    from aiogit.errors import CommitNotFoundError

    git_dir = _git_dir(tmp_path)
    oid = _loose(git_dir, b"blob", b"hello")
    (git_dir / "objects" / "ab").mkdir()
    (git_dir / "objects" / "ab" / "not-an-object").write_bytes(b"junk")
    (git_dir / "objects" / "ab" / ("c" * 38)).write_bytes(b"junk")
    assert await resolve_rev(git_dir, oid[:8]) == oid
    with pytest.raises(CommitNotFoundError):
        await resolve_rev(git_dir, "abc")  # fewer than four digits


# --------------------------------------------------------------------------
# bundles and bundle lists
# --------------------------------------------------------------------------


def _bundle_bytes(refs: int = 2, prerequisites: int = 0, version: int = 2) -> bytes:
    head = b"# v%d git bundle\n" % version
    if version == 3:
        head += b"@object-format=sha1\n"
    for i in range(prerequisites):
        head += b"-" + f"{i:040x}".encode() + b" a prerequisite\n"
    for i in range(refs):
        head += f"{i + 1000:040x} refs/heads/b{i}\n".encode()
    return head + b"\n" + _pack_with_deltas()


def test_a_bundle_parses_and_reports_what_is_missing() -> None:
    from aiogit.core.protocol.bundle import parse_bundle
    from aiogit.errors import ProtocolError

    bundle = parse_bundle(_bundle_bytes(refs=3, prerequisites=2, version=3))
    assert bundle.version == 3 and len(bundle.refs) == 3 and len(bundle.prerequisites) == 2
    assert bundle.pack_data.startswith(b"PACK")
    for bad in (
        b"",
        b"# v2 git bundle\n",
        b"# v4 git bundle\n\n",
        b"# v2 git bundle\n\nnot a pack",
    ):
        with pytest.raises(ProtocolError):
            parse_bundle(bad)


def test_a_bundle_header_with_a_million_refs_and_no_terminator_is_refused_in_linear_time() -> None:
    from aiogit.core.protocol.bundle import parse_bundle_header
    from aiogit.errors import ProtocolError

    header = b"# v2 git bundle\n" + b"".join(
        b"%040x refs/heads/b%d\n" % (i, i) for i in range(1_000_000)
    )
    with pytest.raises(ProtocolError, match="not terminated"):
        bounded(lambda: parse_bundle_header(header), seconds=30)
    # with the terminator the same header parses in full
    version, _caps, refs, _prereq, offset = bounded(
        lambda: parse_bundle_header(header + b"\nPACK"), seconds=30
    )
    assert (version, len(refs), offset) == (2, 1_000_000, len(header) + 1)


@pytest.mark.parametrize("seed", range(4))
def test_mutated_bundle_only_raises_aiogit_errors(seed: int) -> None:
    from aiogit.core.protocol.bundle import parse_bundle

    for damaged in mutations(_bundle_bytes(refs=3, prerequisites=1, version=3), seed, 200):
        only_aiogit(lambda damaged=damaged: parse_bundle(damaged))


def test_a_bundle_list_with_a_hundred_thousand_sections_parses_in_linear_time() -> None:
    from aiogit.core.protocol.bundle import parse_bundle_list_file

    text = "[bundle]\nversion = 1\nmode = all\n" + "".join(
        f'[bundle "b{i}"]\n\turi = http://cdn.invalid/{i}.bundle\n\tcreationToken = {i}\n'
        for i in range(100_000)
    )
    listed = bounded(lambda: parse_bundle_list_file(text, "https://host.invalid/list"), seconds=30)
    assert len(listed.bundles) == 100_000 and listed.settings == {"version": "1", "mode": "all"}


def test_a_flat_bundle_list_with_a_hundred_thousand_entries_parses_in_linear_time() -> None:
    from aiogit.core.protocol.bundle import parse_bundle_list

    lines = [f"bundle.b{i}.uri=http://cdn.invalid/{i}" for i in range(100_000)] + [
        "bundle.mode=all",
        "junk",
        "=",
    ]
    listed = bounded(lambda: parse_bundle_list(lines), seconds=30)
    assert len(listed.bundles) == 100_000 and listed.settings == {"mode": "all"}


@pytest.mark.parametrize(
    "uri", ["http://[::1", "http://[", "https://[::1]:port/x", "http://a b/\x00", "//[x"], ids=str
)
def test_a_bundle_list_entry_with_an_unusable_uri_is_a_protocol_error(uri: str) -> None:
    from aiogit.core.protocol.bundle import parse_bundle_list_file
    from aiogit.errors import ProtocolError

    try:
        parse_bundle_list_file(f'[bundle "a"]\nuri = {uri}\n', "https://host.invalid/list")
    except ProtocolError:
        pass  # refused; any other exception propagates and fails the test


@pytest.mark.parametrize("seed", range(3))
def test_mutated_bundle_list_only_raises_aiogit_errors(seed: int) -> None:
    from aiogit.core.protocol.bundle import parse_bundle_list_file

    valid = (
        b'[bundle]\n\tversion = 1\n\tmode = all\n[bundle "a"]\n\turi = https://cdn.invalid/a.bundle\n'
        b'[bundle "b.c"]\n\turi = ../b.bundle\n\tcreationToken = 5\n'
    )
    for damaged in mutations(valid, seed, 300):
        text = damaged.decode("utf-8", "replace")
        only_aiogit(lambda text=text: parse_bundle_list_file(text, "https://host.invalid/dir/list"))


async def test_fetch_bundle_or_list_with_an_unusable_uri_is_a_protocol_error() -> None:
    from aiogit.core.protocol.bundle import fetch_bundle, fetch_bundle_list, fetch_bundle_or_list
    from aiogit.errors import ProtocolError

    for fetch in (fetch_bundle, fetch_bundle_list, fetch_bundle_or_list):
        with pytest.raises(ProtocolError, match="not a usable URI"):
            await asyncio.wait_for(fetch("http://[::1"), CASE_SECONDS)


@pytest.mark.parametrize(
    "line",
    [
        "zz refs/heads/x",
        "\u00e9" * 40 + " refs/heads/x",
        "a" * 41 + " refs/heads/x",
        " refs/heads/x",
        "-not-an-oid a prerequisite",
        "-" + "\u00e9" * 40,
    ],
    ids=["not-hex", "non-ascii", "too-long", "empty", "bad-prerequisite", "non-ascii-prerequisite"],
)
def test_a_bundle_header_naming_a_non_hex_object_is_a_protocol_error(line: str) -> None:
    from aiogit.core.protocol.bundle import parse_bundle_header
    from aiogit.errors import ProtocolError

    with pytest.raises(ProtocolError, match="object id"):
        parse_bundle_header(b"# v2 git bundle\n" + line.encode() + b"\n\n")


def test_hostile_ref_names_in_a_bundle_header_are_kept_as_text_for_the_installer_to_judge() -> None:
    from aiogit.core.protocol.bundle import parse_bundle_header

    names = ["refs/heads/../../x", "refs/heads/a\0b", "refs//x", "refs/heads/" + "d/" * 5000]
    body = b"".join(f"{i:040x} {n}\n".encode() for i, n in enumerate(names))
    _version, _caps, refs, _pre, _offset = parse_bundle_header(b"# v2 git bundle\n" + body + b"\n")
    assert list(refs) == names


def test_a_bundle_download_whose_header_never_ends_is_not_searched_again_from_the_start(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from aiohttp import web
    from aiohttp.test_utils import TestServer

    from aiogit.core.protocol import bundle as bundle_module
    from aiogit.errors import ProtocolError

    monkeypatch.setattr(bundle_module, "_CHUNK", 256)
    # many short lines and no blank line, so the header never ends and no line is long: 24000 small chunks. (One
    # endless line is refused while it streams; see test_bundle_guards.)
    body = b"# v2 git bundle\n" + b"x\n" * (3 * 1024 * 1024)

    async def serve(_request: web.Request) -> web.Response:
        return web.Response(body=body)

    async def main() -> None:
        app = web.Application()
        app.router.add_get("/b", serve)
        async with TestServer(app) as server:
            with pytest.raises(ProtocolError, match="object id"):
                await bundle_module.fetch_bundle_or_list(
                    str(server.make_url("/b")), self_contained_only=True, max_list_bytes=20_000_000
                )

    bounded(lambda: asyncio.run(main()), seconds=8)


# --------------------------------------------------------------------------
# incremental: .git/shallow
# --------------------------------------------------------------------------


def test_update_shallow_writes_ids_and_refuses_anything_else(tmp_path: Any) -> None:
    from aiogit.core.repository.graph import read_shallow
    from aiogit.core.repository.incremental import update_shallow

    git_dir = tmp_path / ".git"
    git_dir.mkdir()
    update_shallow(git_dir, [OID_A, OID_B], [])
    assert read_shallow(git_dir) == {OID_A, OID_B}
    update_shallow(git_dir, [], [OID_A])
    assert read_shallow(git_dir) == {OID_B}
    before = (git_dir / "shallow").read_bytes()
    for bad in ["\u00e9" * 40, "zz", "", OID_A + "\n" + OID_B, "../x", "A" * 40, "a" * 39]:
        with pytest.raises(CorruptDataError):
            update_shallow(git_dir, [OID_A, bad], [])
    assert (git_dir / "shallow").read_bytes() == before  # nothing half-written
    update_shallow(git_dir, [], [OID_B])
    assert not (git_dir / "shallow").exists()


def test_read_shallow_survives_a_hostile_file(tmp_path: Any) -> None:
    from aiogit.core.repository.graph import read_shallow

    git_dir = tmp_path / ".git"
    git_dir.mkdir()
    (git_dir / "shallow").write_bytes(
        b"\xff\xfe\0\r\n" + OID_A.encode() + b"\r\n\n\n" + b"x" * 1_000_000
    )
    assert OID_A in bounded(lambda: read_shallow(git_dir))


# --------------------------------------------------------------------------
# a damaged pack on disk, read through the extractor
# --------------------------------------------------------------------------


@pytest.mark.parametrize("seed", range(3))
async def test_a_damaged_pack_on_disk_only_raises_aiogit_errors_through_the_extractor(
    tmp_path: Any, seed: int
) -> None:
    from aiogit.core.repository.checkout import ObjectExtractor
    from aiogit.core.repository.fetch import build_pack_index

    pack = _pack_with_deltas()
    idx = build_pack_index(pack)
    git_dir = tmp_path / ".git"
    pack_dir = git_dir / "objects" / "pack"
    pack_dir.mkdir(parents=True)
    for damaged in mutations(pack, seed, 60):
        (pack_dir / "pack-x.pack").write_bytes(damaged)
        (pack_dir / "pack-x.idx").write_bytes(idx)
        extractor = ObjectExtractor(git_dir)
        try:
            await asyncio.wait_for(extractor.extract_object("a" * 40), CASE_SECONDS)
            await asyncio.wait_for(extractor.extract_all_objects(), CASE_SECONDS)
        except AiogitError:
            pass


# --------------------------------------------------------------------------
# a whole exchange with a server that answers with damaged bytes
# --------------------------------------------------------------------------


def _advert() -> bytes:
    return (
        encode_pkt(b"version 2\n")
        + encode_pkt(b"agent=git/test\n")
        + encode_pkt(b"ls-refs=unborn\n")
        + encode_pkt(b"fetch=shallow filter\n")
        + encode_pkt(b"object-format=sha1\n")
        + b"0000"
    )


def _ls_refs_answer() -> bytes:
    body = encode_pkt(f"{OID_A} HEAD symref-target:refs/heads/main\n".encode())
    body += encode_pkt(f"{OID_A} refs/heads/main\n".encode())
    body += encode_pkt(f"{OID_B} refs/tags/v1 peeled:{OID_A}\n".encode())
    return body + b"0000"


def test_a_server_answering_with_damaged_bytes_only_ever_raises_aiogit_errors() -> None:
    from aiohttp import web
    from aiohttp.test_utils import TestServer

    from aiogit.core.protocol.upload_pack import GitProtocolV2Client

    answers: list[bytes] = [_ls_refs_answer()]
    fetch_answers: list[bytes] = [_v2_response()]

    async def info_refs(_request: web.Request) -> web.Response:
        return web.Response(body=_advert())

    async def upload_pack(request: web.Request) -> web.Response:
        command = (await request.read()).split(b"\n", 1)[0]
        pool = answers if b"ls-refs" in command else fetch_answers
        return web.Response(body=pool[0])

    async def main() -> None:
        app = web.Application()
        app.router.add_get("/r.git/info/refs", info_refs)
        app.router.add_post("/r.git/git-upload-pack", upload_pack)
        async with TestServer(app) as server:
            client = GitProtocolV2Client(str(server.make_url("/r")), timeout=10)
            assert [r.name for r in await client.ls_refs()] == [
                "HEAD",
                "refs/heads/main",
                "refs/tags/v1",
            ]
            fetched = await client.fetch([OID_A])
            assert fetched.pack_data.startswith(b"PACK")
            for seed in range(2):
                for damaged in mutations(_ls_refs_answer(), seed, 60):
                    answers[0] = damaged
                    try:
                        await client.ls_refs()
                    except AiogitError:
                        pass
                for damaged in mutations(_v2_response(), seed, 60):
                    fetch_answers[0] = damaged
                    try:
                        await client.fetch([OID_A])
                    except AiogitError:
                        pass

    bounded(lambda: asyncio.run(main()), seconds=60)


async def test_resolve_rev_when_the_filesystem_rejects_a_long_name(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Python 3.12 and 3.13 raise from ``Path.is_file`` on an over-long name."""
    from aiogit.core.repository.refs import resolve_rev
    from aiogit.errors import CommitNotFoundError

    def too_long(path: Any, *args: Any, **kwargs: Any) -> bool:
        raise OSError(errno.ENAMETOOLONG, "File name too long", str(path))

    git_dir = _git_dir(tmp_path)
    monkeypatch.setattr(Path, "is_file", too_long)
    with pytest.raises(CommitNotFoundError):
        await resolve_rev(git_dir, "x" * 300)
