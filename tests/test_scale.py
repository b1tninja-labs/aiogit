"""Scale properties: what must hold when a pack or an index is large, checked on small synthetic data."""

from __future__ import annotations

import hashlib
import struct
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

    from aiogit.core.repository.boundedread import read_bounded_bytes, read_bounded_text
    from aiogit.errors import CorruptDataError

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


# --------------------------------------------------------------------------
# ObjectExtractor: one object through the index, not every object of every pack
# --------------------------------------------------------------------------


def _hdr(code: int, size: int) -> bytes:
    first = (code << 4) | (size & 0x0F)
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
        low = n & 0x7F
        n >>= 7
        out.append(low | (0x80 if n else 0))
        if not n:
            return bytes(out)


def _append_delta(base: bytes, tail: bytes) -> bytes:
    """A git delta: copy all of ``base`` (it is under 64 KiB), then insert ``tail`` (under 128 bytes)."""
    copy = bytes([0x80 | 0x10 | 0x20]) + len(base).to_bytes(2, "little") if base else b""
    return _varint(len(base)) + _varint(len(base) + len(tail)) + copy + bytes([len(tail)]) + tail


def _neg(distance: int) -> bytes:
    out = [distance & 0x7F]
    distance >>= 7
    while distance:
        distance -= 1
        out.append(0x80 | (distance & 0x7F))
        distance >>= 7
    return bytes(reversed(out))


def _repo_with_deltas(
    tmp_path: Path, chains: int = 3, depth: int = 6
) -> tuple[Path, dict[str, bytes]]:
    """A repository whose one pack holds blobs as plain entries, OFS_DELTA chains and one REF_DELTA."""
    import zlib

    from aiogit.core.repository.fetch import build_pack_index

    body = bytearray(b"PACK" + struct.pack(">II", 2, chains * depth + 1))
    wanted: dict[str, bytes] = {}

    def oid_of(data: bytes) -> str:
        return hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()

    for c in range(chains):
        prev = b"base %d\n" % c * 30
        prev_at = len(body)
        body += _hdr(3, len(prev)) + zlib.compress(prev)
        wanted[oid_of(prev)] = prev
        for d in range(1, depth):
            tail = b"link %d.%d\n" % (c, d)
            data = prev + tail
            delta = _append_delta(prev, tail)
            at = len(body)
            body += _hdr(6, len(delta)) + _neg(at - prev_at) + zlib.compress(delta)
            wanted[oid_of(data)] = data
            prev, prev_at = data, at
    anchor = b"anchor\n" * 10
    anchor_oid = oid_of(anchor)
    # the last entry is a REF_DELTA on a blob stored earlier in the pack: the first chain's base
    first = next(iter(wanted.values()))
    tail = b"by name\n"
    delta = _append_delta(first, tail)
    body += _hdr(7, len(delta)) + bytes.fromhex(oid_of(first)) + zlib.compress(delta)
    wanted[oid_of(first + tail)] = first + tail
    assert anchor_oid not in wanted
    pack = bytes(body) + hashlib.sha1(bytes(body)).digest()
    pack_dir = tmp_path / ".git" / "objects" / "pack"
    pack_dir.mkdir(parents=True)
    (pack_dir / "pack-d.pack").write_bytes(pack)
    (pack_dir / "pack-d.idx").write_bytes(build_pack_index(pack))
    return tmp_path / ".git", wanted


async def test_the_extractor_reads_deltas_through_the_index_without_resolving_the_pack(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from aiogit.core.repository import fetch
    from aiogit.core.repository.checkout import ObjectExtractor

    git_dir, wanted = _repo_with_deltas(tmp_path)
    assert len(wanted) == 19

    def forbidden(*args: object, **kwargs: object) -> None:
        raise AssertionError("the whole pack was resolved to read one object")

    monkeypatch.setattr(fetch.ObjectSet, "from_packs", forbidden)
    extractor = ObjectExtractor(git_dir)
    for oid, body in wanted.items():
        assert await extractor.extract_object(oid) == body
    assert await extractor.extract_object("0" * 40) is None


async def test_an_index_that_points_at_the_wrong_entry_falls_back_to_reading_the_pack(
    tmp_path: Path,
) -> None:
    from aiogit.core.repository.checkout import ObjectExtractor

    git_dir, wanted = _repo_with_deltas(tmp_path, chains=2, depth=3)
    idx_path = next((git_dir / "objects" / "pack").glob("*.idx"))
    data = bytearray(idx_path.read_bytes())
    count = struct.unpack(">I", data[8 + 255 * 4 : 8 + 256 * 4])[0]
    offsets_at = 8 + 256 * 4 + count * 24
    first, second = (
        bytes(data[offsets_at : offsets_at + 4]),
        bytes(data[offsets_at + 4 : offsets_at + 8]),
    )
    data[offsets_at : offsets_at + 4], data[offsets_at + 4 : offsets_at + 8] = second, first
    idx_path.write_bytes(bytes(data))
    extractor = ObjectExtractor(git_dir)
    for oid, body in wanted.items():
        assert await extractor.extract_object(oid) == body


async def test_an_extractor_cap_refuses_one_object_that_is_too_large_in_a_pack(
    tmp_path: Path,
) -> None:
    from aiogit.core.repository.checkout import ObjectExtractor
    from aiogit.errors import SizeLimitError

    git_dir, wanted = _repo_with_deltas(tmp_path, chains=1, depth=4)
    biggest = max(wanted, key=lambda o: len(wanted[o]))
    smallest = min(wanted, key=lambda o: len(wanted[o]))
    capped = ObjectExtractor(git_dir, max_inflated_bytes=len(wanted[smallest]) + 5)
    assert await capped.extract_object(smallest) == wanted[smallest]
    with pytest.raises(SizeLimitError):
        await capped.extract_object(biggest)


async def test_no_pack_stays_mapped_after_a_read_unless_the_extractor_is_held(
    tmp_path: Path,
) -> None:
    from aiogit.core.repository.atomic import atomic_write_bytes
    from aiogit.core.repository.checkout import ObjectExtractor

    git_dir, wanted = _repo_with_deltas(tmp_path)
    pack = next((git_dir / "objects" / "pack").glob("*.pack"))
    first, other, last = next(iter(wanted)), list(wanted)[8], list(wanted)[-1]
    oid = first
    extractor = ObjectExtractor(git_dir)
    assert await extractor.extract_object(oid) == wanted[oid]
    pack.write_bytes(pack.read_bytes())  # a mapped file cannot be rewritten on Windows
    atomic_write_bytes(pack, pack.read_bytes())  # nor replaced
    with extractor:
        assert await extractor.extract_object(other) == wanted[other]
        assert extractor._store.packs()[0].mapped.held  # type: ignore[index]
    assert not extractor._store.packs()[0].mapped.held  # type: ignore[index]
    pack.write_bytes(pack.read_bytes())
    with extractor.hold():
        assert await extractor.extract_object(last) == wanted[last]
    extractor.close()
    pack.unlink()
    pack.with_suffix(".idx").unlink()


async def test_a_checkout_and_a_walk_leave_no_pack_mapped(tmp_path: Path) -> None:
    import sys
    import zlib

    sys.path.insert(0, str(Path(__file__).parent))
    import packfab

    from aiogit.core.repository.checkout import ObjectExtractor
    from aiogit.core.repository.fetch import build_pack_index
    from aiogit.core.repository.graph import CommitGraph

    repo = packfab.Repo()
    pack = packfab.pack_of(
        [
            ("commit", repo._objects["commit"]),
            ("tree", repo._objects["tree"]),
            ("blob", repo.first),
            ("blob", repo.second),
        ]
    )
    git_dir = tmp_path / ".git"
    pack_dir = git_dir / "objects" / "pack"
    pack_dir.mkdir(parents=True)
    pack_path = pack_dir / "pack-c.pack"
    pack_path.write_bytes(pack)
    pack_path.with_suffix(".idx").write_bytes(build_pack_index(pack))
    assert zlib.crc32(pack)

    extractor = ObjectExtractor(git_dir)
    await extractor.checkout_commit(repo.commit_oid, tmp_path)
    assert (tmp_path / "a.txt").read_bytes() == repo.first
    pack_path.write_bytes(pack)  # would fail on Windows if the checkout left the pack mapped
    graph = CommitGraph(git_dir)
    assert [c.oid async for c in graph.walk([repo.commit_oid])] == [repo.commit_oid]
    pack_path.write_bytes(pack)
    walker = graph.walk([repo.commit_oid])
    assert (await walker.__anext__()).oid == repo.commit_oid
    await walker.aclose()
    pack_path.write_bytes(pack)


async def test_a_commit_graph_keeps_a_bounded_number_of_commits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import zlib

    from aiogit.core.repository import graph as graph_module
    from aiogit.core.repository.graph import CommitGraph

    git_dir = tmp_path / ".git"
    parent = None
    oids = []
    for i in range(200):
        text = f"tree {'0' * 40}\n" + (f"parent {parent}\n" if parent else "")
        text += f"author a <a@x> {i} +0000\ncommitter a <a@x> {i} +0000\n\nm{i}\n"
        raw = b"commit %d\0" % len(text) + text.encode()
        parent = hashlib.sha1(raw).hexdigest()
        path = git_dir / "objects" / parent[:2] / parent[2:]
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(zlib.compress(raw))
        oids.append(parent)
    monkeypatch.setattr(graph_module, "_CACHE_COMMITS", 20)
    graph = CommitGraph(git_dir)
    walked = [c.oid async for c in graph.walk([oids[-1]])]
    assert walked == oids[::-1]
    assert len(graph._cache) <= 20


# --------------------------------------------------------------------------
# indexing a pack walks (and inflates) it once
# --------------------------------------------------------------------------


def test_saving_a_pack_and_asking_for_its_missing_bases_walk_it_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import zlib

    from aiogit.core.repository import fetch
    from aiogit.core.repository.fetch import NativePackStore, missing_delta_bases

    body = bytearray(b"PACK" + struct.pack(">II", 2, 3))
    base = b"hello base\n" * 20
    body += _hdr(3, len(base)) + zlib.compress(base)
    missing = hashlib.sha1(b"not here").digest()
    delta = _append_delta(base, b"!")
    body += _hdr(7, len(delta)) + missing + zlib.compress(delta)
    delta2 = _append_delta(base, b"?")
    body += _hdr(7, len(delta2)) + hashlib.sha1(b"blob %d\0" % len(base) + base).digest()
    body += zlib.compress(delta2)
    pack = bytes(body) + hashlib.sha1(bytes(body)).digest()

    walks = []
    real = fetch._walk_pack_entries

    def counted(*args: object, **kwargs: object) -> object:
        walks.append(1)
        return real(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(fetch, "_walk_pack_entries", counted)
    assert missing_delta_bases(pack) == [missing]
    assert len(walks) == 1
    walks.clear()
    # the pack is thin (its first delta's base is nowhere): saving it fails, after walking it once
    with pytest.raises(fetch.ThinPackError):
        NativePackStore(tmp_path / "objects" / "pack", "sha1").save(pack)
    assert len(walks) == 1
    # a complete pack is indexed from that one walk
    complete = fetch.build_pack_index(pack_of_plain := _plain_pack(), None)
    walks.clear()
    _path, idx = NativePackStore(tmp_path / "again" / "pack", "sha1").save(pack_of_plain)
    assert len(walks) == 1 and idx.read_bytes() == complete


def _plain_pack() -> bytes:
    import zlib

    objects = [b"one\n" * 30, b"two\n" * 30, b"three\n" * 30]
    body = b"PACK" + struct.pack(">II", 2, len(objects))
    for data in objects:
        body += _hdr(3, len(data)) + zlib.compress(data)
    return body + hashlib.sha1(body).digest()


# --------------------------------------------------------------------------
# checkout: work per file, not per file times files
# --------------------------------------------------------------------------


def _loose_commit(git_dir: Path, files: dict[str, bytes], parent: str | None = None) -> str:
    """Write a commit whose tree holds ``files`` (each in a directory ``d/``) as loose objects; return its id."""
    import zlib

    def put(kind: bytes, body: bytes) -> str:
        raw = kind + b" %d\0" % len(body) + body
        oid = hashlib.sha1(raw).hexdigest()
        path = git_dir / "objects" / oid[:2] / oid[2:]
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(zlib.compress(raw))
        return oid

    inner = b"".join(
        b"100644 " + name.encode() + b"\0" + bytes.fromhex(put(b"blob", data))
        for name, data in sorted(files.items())
    )
    root = b"40000 d\0" + bytes.fromhex(put(b"tree", inner))
    text = f"tree {put(b'tree', root)}\n" + (f"parent {parent}\n" if parent else "")
    text += "author a <a@x> 1 +0000\ncommitter a <a@x> 1 +0000\n\nm\n"
    return put(b"commit", text.encode())


async def test_a_checkout_computes_what_it_keeps_once_and_looks_at_each_directory_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from aiogit.core.repository import checkout
    from aiogit.core.repository.checkout import ObjectExtractor

    git_dir = tmp_path / ".git"
    many = {f"f{i}.txt": b"%d\n" % i for i in range(60)}
    older = _loose_commit(git_dir, many)
    newer = _loose_commit(git_dir, {"f0.txt": b"0\n"}, parent=older)

    keeps = []
    real_keep = checkout._keep_paths
    monkeypatch.setattr(checkout, "_keep_paths", lambda new: keeps.append(1) or real_keep(new))
    looks: list[str] = []
    real_kind = checkout._kind

    def counted(path: Path) -> str | None:
        looks.append(path.name)
        return real_kind(path)

    monkeypatch.setattr(checkout, "_kind", counted)

    await ObjectExtractor(git_dir).checkout_commit(older, tmp_path)
    assert (
        looks.count("d") == 1 and len(looks) == 61
    )  # the directory once, then each of the 60 files
    await ObjectExtractor(git_dir).checkout_commit(newer, tmp_path)
    assert sorted(p.name for p in (tmp_path / "d").iterdir()) == ["f0.txt"]
    # 59 files left the tree; what the new tree keeps was worked out once for them, not once each
    assert len(keeps) == 2


async def test_counting_the_objects_of_the_packs_reads_the_indexes_not_the_objects(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import sys

    sys.path.insert(0, str(Path(__file__).parent))
    import packfab

    from aiogit.core.repository import fetch
    from aiogit.core.repository.checkout import ObjectExtractor
    from aiogit.core.repository.fetch import build_pack_index

    pack_dir = tmp_path / ".git" / "objects" / "pack"
    pack_dir.mkdir(parents=True)
    blobs = [b"%d\n" % i * 20 for i in range(5)]
    for name, chosen in (("a", blobs[:3]), ("b", blobs[2:]), ("c", blobs[4:])):
        pack = packfab.pack_of([("blob", b) for b in chosen])
        (pack_dir / f"pack-{name}.pack").write_bytes(pack)
        (pack_dir / f"pack-{name}.idx").write_bytes(build_pack_index(pack))
    expected = len(await ObjectExtractor(tmp_path / ".git").list_objects())
    assert expected == 5  # blobs 2 and 4 are in two packs each

    def forbidden(*args: object, **kwargs: object) -> None:
        raise AssertionError("the objects were read to count them")

    monkeypatch.setattr(fetch.ObjectSet, "from_packs", forbidden)
    assert await ObjectExtractor(tmp_path / ".git").count_pack_objects() == expected
