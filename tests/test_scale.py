"""Scale properties: what must hold when a pack or an index is large, checked on small synthetic data."""

from __future__ import annotations

import hashlib
from pathlib import Path

import pytest

from aiogit.core.objects.pack import PackIndex
from aiogit.core.repository.fetch import _encode_idx


def _row(i: int, offset: int) -> tuple[bytes, int, int]:
    return hashlib.sha1(b"%d" % i).digest(), i, offset


def test_an_index_writer_puts_every_offset_from_2_gib_up_in_the_large_table(tmp_path: Path) -> None:
    # 2**33 has bit 31 clear, so testing that bit (instead of the value) tried to pack it into 4 bytes and crashed
    offsets = [12, 2**31 - 1, 2**31, 2**32 - 1, 2**32, 2**33, 2**33 + 2**31, 2**40]
    rows = sorted(_row(i, off) for i, off in enumerate(offsets))
    path = tmp_path / "pack-x.idx"
    path.write_bytes(_encode_idx(rows, b"\0" * 40))
    index = PackIndex(path, "sha1")
    assert [(bytes.fromhex(o), index.get_offset(o)) for o in index.oids] == [
        (name, off) for name, _crc, off in rows
    ]
    assert index.large_offsets == [off for _name, _crc, off in rows if off >= 2**31]


def test_a_bounded_read_allocates_for_the_file_not_for_the_limit(tmp_path: Path) -> None:
    import tracemalloc

    from aiogit.core.repository.boundedread import read_bounded_bytes, read_bounded_text

    small = tmp_path / "small"
    small.write_bytes(b"x" * 100)
    tracemalloc.start()
    try:
        assert read_bounded_bytes(small, 2 * 1024**3) == b"x" * 100
        assert read_bounded_text(small, 2 * 1024**3) == "x" * 100
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert peak < 4 * 1024**2


def test_a_bounded_read_still_stops_at_the_limit(tmp_path: Path) -> None:
    import pytest

    from aiogit.errors import CorruptDataError
    from aiogit.core.repository.boundedread import read_bounded_bytes, read_bounded_text

    big = tmp_path / "big"
    big.write_bytes(b"y" * (3 * 1024**2 + 5))
    assert read_bounded_bytes(big, 3 * 1024**2 + 5) == big.read_bytes()
    assert read_bounded_text(big, 3 * 1024**2 + 5) == big.read_text()
    with pytest.raises(CorruptDataError):
        read_bounded_bytes(big, 3 * 1024**2 + 4)
    with pytest.raises(CorruptDataError):
        read_bounded_text(big, 3 * 1024**2 + 4)


# --------------------------------------------------------------------------
# PackIndex: the fan-out table and a binary search, no list of every name
# --------------------------------------------------------------------------


def _names(n: int) -> list[bytes]:
    return sorted(hashlib.sha1(b"name %d" % i).digest() for i in range(n))


def _big_index(tmp_path: Path, n: int) -> tuple[Path, list[bytes]]:
    names = _names(n)
    rows = [
        (name, i & 0xFFFFFFFF, 12 + i * 40 + (2**33 if i % 7 == 0 else 0))
        for i, name in enumerate(names)
    ]
    path = tmp_path / "big.idx"
    path.write_bytes(_encode_idx(rows, b"\0" * 40))
    return path, names


def test_index_lookups_do_not_scan_and_loading_builds_no_list(tmp_path: Path) -> None:
    import time
    import tracemalloc

    path, names = _big_index(tmp_path, 300_000)
    tracemalloc.start()
    try:
        index = PackIndex(path, "sha1")
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    # the file itself is about 8 MB; a list of 300k hex names and 300k offsets would add some 40 MB more
    assert peak < 12 * 1024**2

    wanted = names[-1500:] + names[:1500]
    start = time.perf_counter()
    found = [index.get_offset(name.hex()) for name in wanted]
    missing = [index.get_offset(hashlib.sha1(b"absent %d" % i).hexdigest()) for i in range(1500)]
    elapsed = time.perf_counter() - start
    assert missing == [None] * 1500
    position = {name: i for i, name in enumerate(names)}
    assert found == [12 + position[n] * 40 + (2**33 if position[n] % 7 == 0 else 0) for n in wanted]
    # a scan of the names is 150k comparisons a lookup, some seconds in all
    assert elapsed < 1.0


def test_the_lazy_sequences_behave_like_the_lists_they_replace(tmp_path: Path) -> None:
    path, names = _big_index(tmp_path, 2000)
    index = PackIndex(path, "sha1")
    hexes = [n.hex() for n in names]
    assert index.oids == hexes and hexes == list(index.oids)
    assert (
        index.oids[0] == hexes[0] and index.oids[-1] == hexes[-1] and index.oids[3:6] == hexes[3:6]
    )
    assert index.crc32s == list(range(2000))
    assert index.offsets[7] == 12 + 7 * 40 + 2**33 and index.offsets[8] == 12 + 8 * 40
    assert len(index.oids) == len(index) == 2000
    assert hexes[700] in index.oids and hexes[700] in index and "0" * 40 not in index.oids
    assert index.oids.index(hexes[1234]) == 1234
    assert set(index.oids) == set(hexes)
    with pytest.raises(ValueError):
        index.oids.index("0" * 40)
    with pytest.raises(IndexError):
        index.oids[2000]
    assert index.get_crc32(hexes[9]) == 9 and index.get_crc32("f" * 40) is None
    assert index.get_oid(5) == hexes[5]


def test_find_accepts_only_the_names_the_index_holds(tmp_path: Path) -> None:
    path, names = _big_index(tmp_path, 50)
    index = PackIndex(path, "sha1")
    name = names[10].hex()
    assert index.find(name) == 10
    for bad in (name.upper(), name[:-1], name + "0", "", "zz" * 20, " " + name[1:]):
        assert index.find(bad) is None and index.get_offset(bad) is None


def test_an_index_whose_names_disagree_with_its_fan_out_is_still_searched(tmp_path: Path) -> None:
    import struct

    # a name starting 0x01 filed under bucket 255, as the hardening tests build one
    data = bytearray(b"\xfftOc" + struct.pack(">I", 2))
    data += struct.pack(">256I", *([0] * 255 + [2])) + b"\x01" * 20 + b"\x02" * 20
    data += struct.pack(">II", 1, 2) + struct.pack(">II", 100, 200) + b"\0" * 40
    index = PackIndex(_write(tmp_path / "odd.idx", bytes(data)), "sha1")
    assert index.get_offset("02" * 20) == 200 and index.get_offset("01" * 20) == 100
    assert index.get_offset("03" * 20) is None


def _write(path: Path, data: bytes) -> Path:
    path.write_bytes(data)
    return path


# --------------------------------------------------------------------------
# PackFile: mapped while read, nothing copied beyond the entry
# --------------------------------------------------------------------------


def _pack_dir_with_blobs(tmp_path: Path, count: int) -> tuple[Path, list[tuple[str, bytes]]]:
    import random
    import sys

    sys.path.insert(0, str(Path(__file__).parent))
    import packfab

    from aiogit.core.repository.fetch import build_pack_index

    rng = random.Random(1)
    blobs = [rng.randbytes(100) for _ in range(count)]
    pack = packfab.pack_of([("blob", b) for b in blobs])
    pack_dir = tmp_path / "repo" / ".git" / "objects" / "pack"
    pack_dir.mkdir(parents=True)
    path = pack_dir / "pack-1.pack"
    path.write_bytes(pack)
    path.with_suffix(".idx").write_bytes(build_pack_index(pack))
    return path, [(packfab.oid_of("blob", b), b) for b in blobs]


def test_reading_an_object_copies_the_entry_and_not_the_rest_of_the_pack(tmp_path: Path) -> None:
    import tracemalloc

    from aiogit.core.objects.pack import PackFile

    path, blobs = _pack_dir_with_blobs(tmp_path, 6000)
    assert path.stat().st_size > 600_000
    pack = PackFile(path, algo="sha1")
    tracemalloc.start()
    try:
        for oid, body in blobs[::97]:
            found = pack.get_object(oid)
            assert found is not None and found.data == body
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    # the old read took data[pos:], up to the whole pack, for every object
    assert peak < 150_000


def test_a_pack_file_leaves_nothing_mapped_between_reads_and_releases_on_close(
    tmp_path: Path,
) -> None:
    from aiogit.core.objects.pack import PackFile

    path, blobs = _pack_dir_with_blobs(tmp_path, 20)
    pack = PackFile(path, algo="sha1")
    first = pack.get_object(blobs[3][0])
    assert first is not None and first.data == blobs[3][1]
    # rewriting a mapped file fails on Windows, so this holds only if the read left no map behind
    path.write_bytes(path.read_bytes())

    with PackFile(path, algo="sha1") as held:
        assert held.get_object(blobs[4][0]) is not None
        assert held._mapped.held
        assert held.get_object(blobs[5][0]) is not None  # nested reads share the hold
        assert held._mapped.held
    assert not held._mapped.held
    path.write_bytes(path.read_bytes())

    held.__enter__()
    assert held._mapped.held
    held.close()
    assert not held._mapped.held
    path.unlink()
    path.with_suffix(".idx").unlink()
