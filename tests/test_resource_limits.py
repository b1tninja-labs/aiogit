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
