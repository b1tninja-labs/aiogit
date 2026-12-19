"""Resource limits: a pack's trailing hash, the total a pack may inflate to, and bounded reads of server text and refs."""

from __future__ import annotations

import hashlib

import pytest

from aiogit.core.repository.fetch import NativePackStore, ObjectSet, build_pack_index
from aiogit.errors import CorruptDataError
from packfab import pack_of

# --------------------------------------------------------------------------
# pack trailer checksum
# --------------------------------------------------------------------------


def _good() -> bytes:
    return pack_of([("blob", b"one\n"), ("blob", b"two\n")])


def _bad_trailer(pack: bytes) -> bytes:
    return pack[:-1] + bytes([pack[-1] ^ 0xFF])


def test_build_pack_index_refuses_a_pack_whose_trailer_does_not_match() -> None:
    assert build_pack_index(_good())[:4] == b"\xfftOc"
    with pytest.raises(CorruptDataError, match="checksum"):
        build_pack_index(_bad_trailer(_good()))


def test_build_pack_index_refuses_a_pack_with_a_flipped_body_byte() -> None:
    pack = bytearray(_good())
    pack[-25] ^= 0x01
    with pytest.raises(CorruptDataError):
        build_pack_index(bytes(pack))


def test_the_store_writes_nothing_for_a_pack_with_a_bad_trailer(tmp_path) -> None:
    store = NativePackStore(tmp_path / "pack")
    with pytest.raises(CorruptDataError, match="checksum"):
        store.save(_bad_trailer(_good()))
    assert list((tmp_path / "pack").iterdir()) == []


def test_the_store_refuses_a_bad_extra_pack_before_writing_any(tmp_path) -> None:
    store = NativePackStore(tmp_path / "pack")
    with pytest.raises(CorruptDataError, match="checksum"):
        store.save(_good(), extra_packs=[_bad_trailer(pack_of([("blob", b"x\n")]))])
    assert list((tmp_path / "pack").iterdir()) == []


def test_the_store_accepts_a_good_pack(tmp_path) -> None:
    pack_path, idx_path = NativePackStore(tmp_path / "pack").save(_good())
    assert pack_path.exists() and idx_path.exists()


def test_a_sha256_pack_is_checked_against_a_sha256_trailer() -> None:
    body = _good()[:-20]
    assert build_pack_index(body + hashlib.sha256(body).digest(), algo="sha256")[:4] == b"\xfftOc"
    with pytest.raises(CorruptDataError, match="sha256 checksum"):
        build_pack_index(body + hashlib.sha256(body + b"x").digest(), algo="sha256")
    with pytest.raises(CorruptDataError, match="checksum"):  # a sha1 trailer on a sha256 pack
        build_pack_index(body + hashlib.sha1(body).digest() + b"\0" * 12, algo="sha256")


def test_an_object_set_does_not_need_the_trailer() -> None:
    # ObjectSet only reads entries; the trailer is checked where a pack is stored or indexed
    assert len(ObjectSet.from_packs([_good()]).objects) == 2


# --------------------------------------------------------------------------
# total inflation budget
# --------------------------------------------------------------------------

import struct  # noqa: E402
import zlib  # noqa: E402

from aiogit.errors import AiogitError, SizeLimitError  # noqa: E402


def _seal(entries: list[bytes]) -> bytes:
    body = b"PACK" + struct.pack(">II", 2, len(entries)) + b"".join(entries)
    return body + hashlib.sha1(body).digest()


def _header(kind: int, size: int) -> bytes:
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


def _doubling_delta(length: int) -> bytes:
    """A delta whose target is its ``length``-byte base twice over (copies of at most 0x10000 bytes each)."""
    ops = bytearray()
    for _ in range(2):
        done = 0
        while done < length:
            chunk = min(0x10000, length - done)
            flags, operands = 0x80, bytearray()
            for i in range(3):  # the offset: three bytes is enough here
                if (done >> (8 * i)) & 0xFF:
                    flags |= 1 << i
                    operands.append((done >> (8 * i)) & 0xFF)
            if chunk != 0x10000:  # a size of 0 means 0x10000
                for i in range(2):
                    if (chunk >> (8 * i)) & 0xFF:
                        flags |= 1 << (4 + i)
                        operands.append((chunk >> (8 * i)) & 0xFF)
            ops += bytes([flags]) + bytes(operands)
            done += chunk
    return _varint(length) + _varint(2 * length) + bytes(ops)


def _bomb(links: int, base: int = 1024) -> bytes:
    """A blob of ``base`` bytes and ``links`` OFS_DELTAs, each doubling the one before: a few hundred bytes
    on the wire that reconstruct ``base * 2**links`` bytes."""
    blob = _header(3, base) + zlib.compress(b"a" * base)
    entries = [blob]
    previous_start, size = 12, base
    offset = 12
    for _ in range(links):
        start = offset + sum(len(e) for e in entries)
        delta = _doubling_delta(size)
        entries.append(_header(6, len(delta)) + _ofs(start - previous_start) + zlib.compress(delta))
        previous_start, size = start, size * 2
    return _seal(entries)


def _inflating_blob(size: int) -> bytes:
    return _seal([_header(3, size) + zlib.compress(b"\0" * size)])


def test_a_pack_that_inflates_past_the_cap_is_refused() -> None:
    pack = _inflating_blob(4_000_000)
    assert len(pack) < 10_000
    with pytest.raises(SizeLimitError, match="max_inflated_bytes"):
        build_pack_index(pack, max_inflated_bytes=1_000_000)
    with pytest.raises(SizeLimitError):
        ObjectSet.from_packs([pack], max_inflated_bytes=1_000_000)
    assert issubclass(SizeLimitError, AiogitError)


def test_the_cap_can_be_lifted_and_the_default_admits_a_normal_pack() -> None:
    pack = _inflating_blob(4_000_000)
    assert build_pack_index(pack, max_inflated_bytes=None)[:4] == b"\xfftOc"
    assert build_pack_index(pack)[:4] == b"\xfftOc"  # well under the 2 GiB default


def test_a_delta_chain_that_doubles_is_refused_by_its_output() -> None:
    pack = _bomb(12)  # 1 KiB * 2**12 = 4 MiB at the end, 8 MiB across the chain
    assert len(pack) < 2_000
    assert len(ObjectSet.from_packs([pack], max_inflated_bytes=None).objects) == 13
    with pytest.raises(SizeLimitError, match="delta"):
        ObjectSet.from_packs([pack], max_inflated_bytes=1_000_000)


def test_the_store_applies_the_cap_and_writes_no_index(tmp_path) -> None:
    store = NativePackStore(tmp_path / "pack", max_inflated_bytes=1_000_000)
    with pytest.raises(SizeLimitError):
        store.save(_bomb(12))
    assert not list((tmp_path / "pack").glob("*.idx"))


def test_a_delta_chain_within_the_cap_is_stored(tmp_path) -> None:
    _, idx = NativePackStore(tmp_path / "pack").save(_bomb(4))
    assert idx.exists()
