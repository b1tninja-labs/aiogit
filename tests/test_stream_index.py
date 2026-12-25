"""The streaming indexer (``core/repository/indexer.py``): same index as the whole-pack code, without the bodies.

Every pack here is synthetic (``tests/packstream.py``) and everything is offline. Equivalence is checked byte for byte
against :func:`build_pack_index`, which is the specification of what an index looks like; git, when it is installed,
is a second opinion.
"""

from __future__ import annotations

import hashlib
import io
import os
import shutil
import subprocess
import sys
import textwrap
import threading
import time
from pathlib import Path
from typing import Any

import packstream
import pytest
from packstream import reseal, seal

from aiogit.core.repository import indexer
from aiogit.core.repository.fetch import (
    NativePackStore,
    ObjectSet,
    _encode_idx,
    build_pack_index,
    pack_checksum,
)
from aiogit.core.repository.indexer import PackIndexResult, index_pack
from aiogit.errors import ConfigurationError, CorruptDataError, SizeLimitError, ThinPackError

GIT = shutil.which("git")
needs_git = pytest.mark.skipif(GIT is None, reason="git is not installed")

SHAPES = {
    "plain": packstream.plain,
    "ofs_chain": packstream.ofs_chain,
    "ofs_tree": packstream.ofs_tree,
    "ref_deltas": packstream.ref_deltas,
    "mixed": packstream.mixed,
    "duplicates": packstream.duplicates,
}


def _old(pack: bytes, algo: str = "sha1") -> bytes:
    return build_pack_index(pack, algo=algo, streaming=False)


# ----------------------------------------------------------------------------------------------------------------
# the same index as the whole-pack code
# ----------------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("algo", ["sha1", "sha256"])
@pytest.mark.parametrize("shape", SHAPES)
def test_the_index_is_byte_for_byte_the_whole_pack_index(shape: str, algo: str) -> None:
    pack = SHAPES[shape](algo)
    result = index_pack(pack, algo=algo)
    assert result.idx_bytes() == _old(pack, algo)
    assert result.checksum == pack[-hashlib.new(algo).digest_size :]
    assert result.count == len(result.names) == len(result.offsets) == len(result.crc32s)


def test_what_the_result_says_about_the_pack() -> None:
    pack = packstream.mixed()
    result = index_pack(pack)
    objects = ObjectSet.from_packs([pack]).objects
    assert sorted(result.names) == sorted(objects)
    assert list(result.names) == sorted(result.names)
    by_name = {name: (kind, len(body)) for name, (kind, body) in objects.items()}
    for name, kind, size in zip(result.names, result.types, result.sizes, strict=True):
        assert by_name[name] == (kind, size)
    assert result.object_counts == {"commit": 1, "tree": 3, "blob": 4, "tag": 0}
    assert result.ofs_deltas == 2 and result.ref_deltas == 2 and result.deltas == 4
    assert result.thin_bases == 0
    assert result.pack_name == f"pack-{result.checksum.hex()}"
    assert len(result.offsets) == 8 and min(result.offsets) == 12


def test_the_object_counts_by_type() -> None:
    result = index_pack(packstream.plain())
    assert result.object_counts == {"commit": 1, "tree": 1, "blob": 31, "tag": 1}
    assert result.deltas == 0


def test_a_hundred_thousand_small_objects() -> None:
    pack = packstream.many_small(100_000)
    started = time.perf_counter()
    result = index_pack(pack)
    assert time.perf_counter() - started < 50
    assert result.count == 100_000
    assert result.idx_bytes() == _old(pack)


def test_an_empty_pack_is_an_empty_pack() -> None:
    pack = seal([])
    result = index_pack(pack)
    assert result.count == 0 and result.object_counts == {
        "commit": 0,
        "tree": 0,
        "blob": 0,
        "tag": 0,
    }
    assert len(result.idx_bytes()) == 8 + 1024 + 40
    with pytest.raises(CorruptDataError, match="no entries"):
        _old(pack)
    with pytest.raises(CorruptDataError, match="no entries"):
        build_pack_index(pack, streaming=True)


def test_a_thin_pack_is_completed_from_a_function() -> None:
    base, thin = packstream.thin()
    expected = build_pack_index(thin, object_set=ObjectSet.from_packs([base, thin]), pack_index=1)
    held = ObjectSet.from_packs([base]).objects

    def repository(oid: str) -> tuple[int, bytes] | None:
        return held.get(bytes.fromhex(oid))

    result = index_pack(thin, repository=repository)
    assert result.idx_bytes() == expected
    assert result.thin_bases == 2 and result.count == 5


def test_a_thin_pack_is_completed_from_the_repository_directory(tmp_path: Path) -> None:
    base, thin = packstream.thin()
    git_dir = tmp_path / "repo" / ".git"
    NativePackStore(git_dir / "objects" / "pack").save(base)
    expected = build_pack_index(thin, object_set=ObjectSet.from_packs([base, thin]), pack_index=1)
    assert index_pack(thin, repository=git_dir).idx_bytes() == expected
    # and the store knows its own repository
    pack_path, idx_path = NativePackStore(git_dir / "objects" / "pack").save(
        thin, streaming=True, repository=True
    )
    assert idx_path.read_bytes() == expected and pack_path.exists()


def test_a_thin_pack_is_completed_from_a_loose_base(tmp_path: Path) -> None:
    import zlib

    base, thin = packstream.thin()
    git_dir = tmp_path / ".git"
    (git_dir / "objects" / "pack").mkdir(parents=True)
    for oid, (kind, body) in ObjectSet.from_packs([base]).objects.items():
        name = {1: b"commit", 2: b"tree", 3: b"blob", 4: b"tag"}[kind]
        target = git_dir / "objects" / oid.hex()[:2] / oid.hex()[2:]
        target.parent.mkdir(exist_ok=True)
        target.write_bytes(zlib.compress(name + b" %d\0" % len(body) + body))
    expected = build_pack_index(thin, object_set=ObjectSet.from_packs([base, thin]), pack_index=1)
    assert index_pack(thin, repository=git_dir).idx_bytes() == expected


def test_a_completed_thin_pack_is_self_contained_and_consistent(tmp_path: Path) -> None:
    base, thin = packstream.thin()
    held = ObjectSet.from_packs([base]).objects

    def repository(oid: str) -> tuple[int, bytes] | None:
        return held.get(bytes.fromhex(oid))

    source = tmp_path / "thin.pack"
    source.write_bytes(thin)
    done = tmp_path / "done.pack"
    result = index_pack(source, repository=repository, complete_to=done)
    assert source.read_bytes() == thin, "the source is not touched"
    assert result.pack_path == done and result.thin_bases == 2
    assert result.count == 5 + 2 and result.pack_size == done.stat().st_size
    data = done.read_bytes()
    assert result.checksum == data[-20:] == hashlib.sha1(data[:-20]).digest()
    # read on its own, with nothing to lean on, the completed pack gives the very same index
    alone = index_pack(data)
    assert alone.idx_bytes() == result.idx_bytes() == _old(data)
    assert alone.thin_bases == 0
    # and a pack that is not thin is not copied
    plain = tmp_path / "plain.pack"
    plain.write_bytes(packstream.mixed())
    assert index_pack(plain, complete_to=tmp_path / "never.pack").pack_path is None
    assert not (tmp_path / "never.pack").exists()
    with pytest.raises(ThinPackError):
        index_pack(source, complete_to=tmp_path / "x.pack")
    assert not (tmp_path / "x.pack").exists()


def test_a_thin_pack_without_its_base_is_refused() -> None:
    _base, thin = packstream.thin()
    with pytest.raises(ThinPackError, match="repository="):
        index_pack(thin)
    with pytest.raises(ThinPackError, match="neither in the pack nor in the repository"):
        index_pack(thin, repository=lambda oid: None)
    with pytest.raises(ThinPackError):
        build_pack_index(thin, streaming=True)


def test_a_base_that_is_in_the_repository_but_is_not_an_object_is_refused() -> None:
    _base, thin = packstream.thin()
    with pytest.raises(ThinPackError):
        index_pack(thin, repository=lambda oid: (6, b"not a whole object"))


def test_a_small_cache_rebuilds_bases_and_changes_nothing() -> None:
    rebuilt = 0
    real = indexer._Indexer._whole

    def counting(self: Any, entry: int) -> tuple[int, bytes]:
        nonlocal rebuilt
        rebuilt += 1
        return real(self, entry)

    for shape in ("ofs_chain", "ofs_tree", "mixed", "duplicates"):
        pack = SHAPES[shape]()
        expected = _old(pack)
        rebuilt = 0
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(indexer._Indexer, "_whole", counting)
            roomy = index_pack(pack)
            roomy_rebuilds = rebuilt
            rebuilt = 0
            tiny = index_pack(pack, base_cache_bytes=1024)
            zero = index_pack(pack, base_cache_bytes=0)
        assert roomy.idx_bytes() == tiny.idx_bytes() == zero.idx_bytes() == expected, shape
        if shape == "ofs_tree":
            assert rebuilt > roomy_rebuilds, "a 1 KiB cache must have had to rebuild a base"


def test_a_deep_chain_with_a_tiny_cache() -> None:
    pack = packstream.ofs_chain(depth=300)
    assert index_pack(pack, base_cache_bytes=1).idx_bytes() == _old(pack)


def test_a_negative_cache_is_refused() -> None:
    with pytest.raises(ConfigurationError):
        index_pack(packstream.plain(), base_cache_bytes=-1)


# ----------------------------------------------------------------------------------------------------------------
# where the pack comes from
# ----------------------------------------------------------------------------------------------------------------


def test_every_kind_of_source_gives_the_same_index(tmp_path: Path) -> None:
    import mmap

    pack = packstream.mixed()
    expected = _old(pack)
    path = tmp_path / "p.pack"
    path.write_bytes(pack)
    assert index_pack(path).idx_bytes() == expected
    assert index_pack(str(path)).idx_bytes() == expected
    assert index_pack(bytearray(pack)).idx_bytes() == expected
    assert index_pack(memoryview(pack)).idx_bytes() == expected
    assert index_pack(io.BytesIO(pack)).idx_bytes() == expected
    with path.open("rb") as handle:
        assert index_pack(handle).idx_bytes() == expected
    with (
        path.open("rb") as handle,
        mmap.mmap(handle.fileno(), 0, access=mmap.ACCESS_READ) as mapped,
    ):
        assert index_pack(mapped).idx_bytes() == expected
    # a pack that starts part way into a file (a bundle: header, then the pack)
    with (tmp_path / "b.bundle").open("w+b") as bundle:
        bundle.write(b"# v2 git bundle\n\n")
        start = bundle.tell()
        bundle.write(pack)
        bundle.seek(start)
        assert index_pack(bundle).idx_bytes() == expected
    assert path.read_bytes() == pack, "the source is left alone"
    # a file that cannot be mapped is read by seeking
    assert index_pack(_Unmappable(pack)).idx_bytes() == expected


class _Unmappable(io.BytesIO):
    def fileno(self) -> int:
        raise OSError("no descriptor")


def test_a_stream_that_cannot_seek_names_its_remedy() -> None:
    class Pipe(io.RawIOBase):
        def readable(self) -> bool:
            return True

        def seekable(self) -> bool:
            return False

        def read(self, n: int = -1) -> bytes:
            return b""

        def seek(self, *a: Any) -> int:
            raise io.UnsupportedOperation("seek")

        def tell(self) -> int:
            raise io.UnsupportedOperation("tell")

    with pytest.raises(ConfigurationError, match="hint"):
        index_pack(Pipe())
    with pytest.raises(ConfigurationError):
        index_pack(12345)  # type: ignore[arg-type]


def test_a_missing_file_is_an_aiogit_error(tmp_path: Path) -> None:
    with pytest.raises(CorruptDataError):
        index_pack(tmp_path / "nope.pack")


def test_the_mapping_is_released(tmp_path: Path) -> None:
    path = tmp_path / "p.pack"
    path.write_bytes(packstream.plain())
    index_pack(path)
    path.unlink()  # a mapped file cannot be deleted on Windows
    assert not path.exists()


# ----------------------------------------------------------------------------------------------------------------
# the .idx on disk
# ----------------------------------------------------------------------------------------------------------------


def test_offsets_past_two_gib_go_in_the_eight_byte_table() -> None:
    rows = [
        (bytes([i]) * 20, 0xDEAD0000 + i, off)
        for i, off in enumerate([12, 2**31 - 1, 2**31, 2**32 + 5, 3 * 2**31, 2**40 + 7, 100])
    ]
    pack_like = b"\x00" * 64 + b"\x11" * 20
    rows.sort(key=lambda row: row[0])
    expected = _encode_idx(rows, pack_like)
    result = PackIndexResult(
        algo="sha1",
        pack_size=len(pack_like),
        checksum=pack_checksum(pack_like),
        names=[r[0] for r in rows],
        offsets=[r[2] for r in rows],
        crc32s=[r[1] for r in rows],
        types=[3] * len(rows),
        sizes=[1] * len(rows),
        object_counts={},
        ofs_deltas=0,
        ref_deltas=0,
        thin_bases=0,
    )
    assert result.idx_bytes() == expected
    assert b"".join(result.idx_chunks()) == expected


def test_write_idx_is_atomic_and_leaves_no_temporary(tmp_path: Path) -> None:
    result = index_pack(packstream.plain())
    target = tmp_path / "x" / "pack.idx"
    assert result.write_idx(target) == target and result.idx_path == target
    assert target.read_bytes() == result.idx_bytes()
    assert [p.name for p in target.parent.iterdir()] == ["pack.idx"]
    again = index_pack(packstream.plain(), idx_path=tmp_path / "y.idx")
    assert (
        again.idx_path == tmp_path / "y.idx"
        and (tmp_path / "y.idx").read_bytes() == target.read_bytes()
    )


def test_a_failure_while_writing_leaves_the_old_index(tmp_path: Path) -> None:
    result = index_pack(packstream.plain())
    target = tmp_path / "pack.idx"
    target.write_bytes(b"old")

    def broken() -> Any:
        yield b"new"
        raise OSError("disk full")

    from aiogit.core.repository.atomic import atomic_write_chunks

    with pytest.raises(OSError):
        atomic_write_chunks(target, broken())
    assert target.read_bytes() == b"old"
    assert [p.name for p in tmp_path.iterdir()] == ["pack.idx"]
    del result


# ----------------------------------------------------------------------------------------------------------------
# NativePackStore and build_pack_index
# ----------------------------------------------------------------------------------------------------------------


class _Spy:
    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.calls: list[int] = []
        real = indexer.index_pack

        def spy(source: Any, **kw: Any) -> Any:
            self.calls.append(len(source) if isinstance(source, (bytes, bytearray)) else -1)
            return real(source, **kw)

        monkeypatch.setattr(indexer, "index_pack", spy)


def test_small_packs_keep_the_whole_pack_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    spy = _Spy(monkeypatch)
    pack = packstream.mixed()
    NativePackStore(tmp_path / "a" / "objects" / "pack").save(pack)
    assert build_pack_index(pack)[:4] == b"\xfftOc"
    assert spy.calls == []
    assert indexer.STREAMING_THRESHOLD_BYTES == 64 * 1024**2
    assert indexer.DEFAULT_BASE_CACHE_BYTES == 256 * 1024**2


def test_a_pack_over_the_threshold_is_streamed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    spy = _Spy(monkeypatch)
    pack = packstream.mixed()
    store = NativePackStore(tmp_path / "a" / "objects" / "pack")
    _pack_path, idx_path = store.save(pack, stream_threshold=len(pack) - 1)
    assert spy.calls == [len(pack)]
    assert build_pack_index(pack, stream_threshold=len(pack) - 1) == idx_path.read_bytes()
    assert len(spy.calls) == 2
    # at the threshold exactly, and with streaming=False, the old path
    build_pack_index(pack, stream_threshold=len(pack))
    build_pack_index(pack, streaming=False, stream_threshold=1)
    store.save(pack, streaming=False, stream_threshold=1)
    assert len(spy.calls) == 2


def test_streaming_saves_the_same_files_as_the_old_path(tmp_path: Path) -> None:
    for shape, build in SHAPES.items():
        pack = build()
        old_dir, new_dir = tmp_path / shape / "old", tmp_path / shape / "new"
        old_pack, old_idx = NativePackStore(old_dir, "sha1").save(pack, streaming=False)
        new_pack, new_idx = NativePackStore(new_dir, "sha1").save(pack, streaming=True)
        assert old_pack.name == new_pack.name
        assert old_pack.read_bytes() == new_pack.read_bytes()
        assert old_idx.read_bytes() == new_idx.read_bytes(), shape
        assert sorted(p.name for p in new_dir.iterdir()) == [new_idx.name, new_pack.name]


def test_streaming_with_extra_packs_installs_each_pair(tmp_path: Path) -> None:
    base, thin = packstream.thin()
    store = NativePackStore(tmp_path / "r" / ".git" / "objects" / "pack", "sha1")
    pairs = store.save_set(base, [thin], streaming=True)
    assert len(pairs) == 2 and all(p.exists() and i.exists() for p, i in pairs)
    expected = build_pack_index(thin, object_set=ObjectSet.from_packs([base, thin]), pack_index=1)
    assert pairs[1][1].read_bytes() == expected


def test_streaming_refuses_what_the_old_path_refuses(tmp_path: Path) -> None:
    store = NativePackStore(tmp_path / "objects" / "pack", "sha1")
    pack = packstream.plain()
    with pytest.raises(CorruptDataError):
        store.save(pack[:-1], streaming=True)
    with pytest.raises(CorruptDataError):
        store.save(b"", streaming=True)
    with pytest.raises(CorruptDataError, match="no entries"):
        store.save(seal([]), streaming=True)
    with pytest.raises(ConfigurationError):
        build_pack_index(pack, object_set=ObjectSet.from_packs([pack]), streaming=True)
    assert list((tmp_path / "objects" / "pack").iterdir()) == []


def test_the_cap_applies_to_the_streaming_path(tmp_path: Path) -> None:
    pack = packstream.ofs_chain(depth=30)
    store = NativePackStore(tmp_path / "pack", "sha1", max_inflated_bytes=1000)
    with pytest.raises(SizeLimitError):
        store.save(pack, streaming=True)
    with pytest.raises(SizeLimitError):
        build_pack_index(pack, streaming=True, max_inflated_bytes=1000)
    assert not (tmp_path / "pack").exists() or list((tmp_path / "pack").iterdir()) == []


def test_save_file_installs_without_reading_the_pack(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pack = packstream.mixed()
    src = tmp_path / "incoming.pack"
    src.write_bytes(pack)
    store = NativePackStore(tmp_path / "repo" / "objects" / "pack", "sha1")
    pack_path, idx_path = store.save_file(src)
    assert src.exists() and pack_path.read_bytes() == pack
    assert idx_path.read_bytes() == _old(pack)
    assert pack_path.name == f"pack-{hashlib.sha1(pack[:-20]).hexdigest()}.pack"
    # a second time: the same files, nothing changes
    assert store.save_file(src) == (pack_path, idx_path)
    # move=True: the source is gone, the result is the same
    other = NativePackStore(tmp_path / "other" / "objects" / "pack", "sha1")
    moved_pack, moved_idx = other.save_file(src, move=True)
    assert (
        not src.exists()
        and moved_pack.read_bytes() == pack
        and moved_idx.read_bytes() == idx_path.read_bytes()
    )
    # the same pack again, as a move, when it is already there: the source is still consumed
    src.write_bytes(pack)
    assert other.save_file(src, move=True) == (moved_pack, moved_idx)
    assert not src.exists()
    # and a pack indexed where it already lies
    assert other.save_file(moved_pack) == (moved_pack, moved_idx)


def test_save_file_writes_the_index_last(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from aiogit.core.repository import atomic, fetch

    pack = packstream.mixed()
    src = tmp_path / "incoming.pack"
    src.write_bytes(pack)
    order: list[str] = []
    real_install, real_chunks = atomic.atomic_install_file, atomic.atomic_write_chunks

    def install(s: Any, d: Any, **kw: Any) -> None:
        order.append(Path(d).suffix)
        real_install(s, d, **kw)

    def chunks(p: Any, c: Any, **kw: Any) -> None:
        order.append(Path(p).suffix)
        real_chunks(p, c, **kw)

    monkeypatch.setattr(fetch, "atomic_install_file", install)
    monkeypatch.setattr(indexer, "atomic_write_chunks", chunks)
    NativePackStore(tmp_path / "r" / "pack", "sha1").save_file(src)
    assert order == [".pack", ".idx"]


def test_save_file_refuses_a_bad_pack_before_writing_anything(tmp_path: Path) -> None:
    pack = packstream.mixed()
    store = NativePackStore(tmp_path / "r" / "pack", "sha1")
    for name, data in {
        "short": pack[:-3],
        "flipped": pack[:30] + bytes([pack[30] ^ 1]) + pack[31:],
        "junk": b"not a pack at all, not even close",
        "empty": b"",
        "no-objects": seal([]),
    }.items():
        src = tmp_path / f"{name}.pack"
        src.write_bytes(data)
        with pytest.raises(CorruptDataError):
            store.save_file(src)
        assert src.exists(), "a refused source is not consumed"
    assert list((tmp_path / "r" / "pack").iterdir()) == []
    with pytest.raises(SizeLimitError):
        NativePackStore(tmp_path / "s" / "pack", "sha1", max_inflated_bytes=100).save_file(
            _write(tmp_path / "ok.pack", pack)
        )


def _write(path: Path, data: bytes) -> Path:
    path.write_bytes(data)
    return path


def test_install_across_volumes_falls_back_to_a_copy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from aiogit.core.repository import atomic

    src = tmp_path / "a.bin"
    src.write_bytes(b"x" * 3_000_000)
    real = atomic.os.replace
    calls: list[str] = []

    def replace(a: Any, b: Any) -> None:
        calls.append(str(a))
        if Path(a) == src:
            raise OSError(18, "cross-device link")
        real(a, b)

    monkeypatch.setattr(atomic.os, "replace", replace)
    atomic.atomic_install_file(src, tmp_path / "d" / "b.bin", move=True)
    assert (tmp_path / "d" / "b.bin").read_bytes() == b"x" * 3_000_000
    assert not src.exists()
    assert [p.name for p in (tmp_path / "d").iterdir()] == ["b.bin"]


# ----------------------------------------------------------------------------------------------------------------
# git's opinion
# ----------------------------------------------------------------------------------------------------------------


def _git(*args: str, cwd: Path) -> subprocess.CompletedProcess[str]:
    env = {
        k: v
        for k, v in os.environ.items()
        if k.lower() not in ("http_proxy", "https_proxy", "all_proxy")
    }
    return subprocess.run([GIT or "git", *args], capture_output=True, text=True, cwd=cwd, env=env)


def _init(path: Path, algo: str) -> Path:
    path.mkdir(parents=True)
    out = _git("init", "-q", f"--object-format={algo}", cwd=path)
    assert out.returncode == 0, out.stderr
    return path


@needs_git
@pytest.mark.parametrize("algo", ["sha1", "sha256"])
@pytest.mark.parametrize("shape", ["plain", "ofs_chain", "ofs_tree", "ref_deltas", "mixed"])
def test_git_index_pack_writes_the_same_index(shape: str, algo: str, tmp_path: Path) -> None:
    repo = _init(tmp_path / "repo", algo)
    pack = SHAPES[shape](algo)
    src = tmp_path / "in.pack"
    src.write_bytes(pack)
    ours = index_pack(src, algo=algo)
    out = _git("index-pack", "-o", str(tmp_path / "git.idx"), str(src), cwd=repo)
    if out.returncode != 0:
        pytest.skip(f"this git refuses the synthetic pack: {out.stderr.strip()}")
    assert (tmp_path / "git.idx").read_bytes() == ours.idx_bytes()


@needs_git
@pytest.mark.parametrize("algo", ["sha1", "sha256"])
def test_git_verify_pack_and_fsck_accept_what_save_file_installs(algo: str, tmp_path: Path) -> None:
    repo = _init(tmp_path / "repo", algo)
    pack_dir = repo / ".git" / "objects" / "pack"
    for shape in ("ofs_tree", "ref_deltas", "ofs_chain"):
        src = tmp_path / f"{shape}.pack"
        src.write_bytes(SHAPES[shape](algo))
        pack_path, idx_path = NativePackStore(pack_dir).save_file(src, move=True)
        out = _git("verify-pack", "-v", str(idx_path), cwd=repo)
        assert out.returncode == 0, out.stdout + out.stderr
        rows = [
            ln
            for ln in out.stdout.splitlines()
            if " blob " in ln or " tree " in ln or " commit " in ln
        ]
        result = index_pack(pack_path, algo=algo)
        assert len(rows) == result.count
        listed = {ln.split()[0] for ln in rows}
        assert listed == {n.hex() for n in result.names}
    out = _git("fsck", "--full", cwd=repo)
    assert out.returncode == 0, out.stdout + out.stderr


@needs_git
def test_git_reads_a_thin_pack_completed_by_us(tmp_path: Path) -> None:
    repo = _init(tmp_path / "repo", "sha1")
    pack_dir = repo / ".git" / "objects" / "pack"
    base, thin = packstream.thin()
    NativePackStore(pack_dir).save(base)
    pack_path, idx_path = NativePackStore(pack_dir).save(thin, streaming=True, fix_thin=True)
    out = _git("verify-pack", "-v", str(idx_path), cwd=repo)
    assert out.returncode == 0, out.stdout + out.stderr
    assert _git("fsck", "--full", cwd=repo).returncode == 0
    result = index_pack(pack_path)  # self-contained now: no repository needed
    assert result.count == 5 + 2 and result.thin_bases == 0
    for name in result.names:
        shown = _git("cat-file", "-p", name.hex(), cwd=repo)
        assert shown.returncode == 0, shown.stderr
    assert sorted(p.name for p in pack_dir.iterdir() if not p.name.startswith("pack-")) == []


@needs_git
def test_git_index_pack_fix_thin_finds_the_same_objects(tmp_path: Path) -> None:
    repo = _init(tmp_path / "repo", "sha1")
    pack_dir = repo / ".git" / "objects" / "pack"
    base, thin = packstream.thin()
    NativePackStore(pack_dir).save(base)
    src = tmp_path / "thin.pack"
    src.write_bytes(thin)
    before = {p.name for p in pack_dir.glob("*.idx")}
    env = {k: v for k, v in os.environ.items() if k.lower() not in ("http_proxy", "https_proxy")}
    out = subprocess.run(
        [GIT or "git", "index-pack", "--fix-thin", "--stdin"],
        input=thin,
        capture_output=True,
        cwd=repo,
        env=env,
    )
    assert out.returncode == 0, out.stderr
    (made,) = [p for p in pack_dir.glob("*.idx") if p.name not in before]
    ours = index_pack(src, repository=repo / ".git", complete_to=tmp_path / "ours.pack")
    git_idx = made.read_bytes()
    git_names = {git_idx[1032 + i * 20 : 1052 + i * 20] for i in range(len(ours))}
    assert git_names == set(ours.names)


# ----------------------------------------------------------------------------------------------------------------
# a pack that does not fit in memory
# ----------------------------------------------------------------------------------------------------------------

_MEASURE = textwrap.dedent(
    """
    import ctypes, os, sys, threading, time
    from pathlib import Path

    def private_peak_mib():
        if os.name == "nt":
            from ctypes import wintypes

            class C(ctypes.Structure):
                _fields_ = [("cb", wintypes.DWORD), ("PageFaultCount", wintypes.DWORD),
                            ("PeakWorkingSetSize", ctypes.c_size_t), ("WorkingSetSize", ctypes.c_size_t),
                            ("QuotaPeakPagedPoolUsage", ctypes.c_size_t), ("QuotaPagedPoolUsage", ctypes.c_size_t),
                            ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t), ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                            ("PagefileUsage", ctypes.c_size_t), ("PeakPagefileUsage", ctypes.c_size_t)]

            c = C(); c.cb = ctypes.sizeof(C)
            k = ctypes.WinDLL("kernel32", use_last_error=True); p = ctypes.WinDLL("psapi", use_last_error=True)
            p.GetProcessMemoryInfo.argtypes = [wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD]
            k.GetCurrentProcess.restype = wintypes.HANDLE
            p.GetProcessMemoryInfo(k.GetCurrentProcess(), ctypes.byref(c), c.cb)
            return c.PeakPagefileUsage / 2**20
        with open("/proc/self/status") as f:
            for line in f:
                if line.startswith("RssAnon:"):
                    return int(line.split()[1]) / 1024
        raise SystemExit(3)

    sys.path.insert(0, sys.argv[1])
    from aiogit.core.repository.indexer import index_pack
    from aiogit.core.repository.fetch import NativePackStore

    path, mode = Path(sys.argv[2]), sys.argv[3]
    try:
        before = private_peak_mib()
    except Exception:
        raise SystemExit(3)
    peak = [before]
    stop = threading.Event()

    def sample():
        while not stop.is_set():
            peak[0] = max(peak[0], private_peak_mib())
            time.sleep(0.005)

    if os.name != "nt":
        threading.Thread(target=sample, daemon=True).start()
    if mode == "save_file":
        NativePackStore(path.parent / "repo" / "objects" / "pack", "sha1").save_file(path)
        count = 0
    else:
        count = index_pack(path, base_cache_bytes=int(sys.argv[4])).count
    stop.set()
    peak[0] = max(peak[0], private_peak_mib())
    print("RESULT", count, round(peak[0] - before, 1))
    """
)


def _measured(tmp_path: Path, pack: Path, mode: str, cache: int = 0) -> tuple[int, float]:
    script = tmp_path / "measure.py"
    script.write_text(_MEASURE)
    env = {k: v for k, v in os.environ.items() if k.lower() not in ("http_proxy", "https_proxy")}
    src = str(Path(indexer.__file__).resolve().parents[3])
    out = subprocess.run(
        [sys.executable, str(script), src, str(pack), mode, str(cache)],
        capture_output=True,
        text=True,
        timeout=55,
        env=env,
    )
    if out.returncode == 3:
        pytest.skip("this platform cannot measure private memory")
    assert out.returncode == 0, out.stdout + out.stderr
    line = next(ln for ln in out.stdout.splitlines() if ln.startswith("RESULT"))
    count, growth = line.split()[1:]
    return int(count), float(growth)


@pytest.fixture(scope="module")
def big_pack(tmp_path_factory: pytest.TempPathFactory) -> tuple[Path, int]:
    directory = tmp_path_factory.mktemp("big")
    path = directory / "big.pack"
    count = packstream.write_big_pack(path, 300 * 1024**2)
    return path, count


def test_a_300_mb_pack_indexes_in_well_under_100_mb(
    tmp_path: Path, big_pack: tuple[Path, int]
) -> None:
    path, expected = big_pack
    assert path.stat().st_size > 280 * 1024**2
    count, growth = _measured(tmp_path, path, "index", indexer.DEFAULT_BASE_CACHE_BYTES)
    assert count == expected
    assert growth < 60, (
        f"indexing a {path.stat().st_size >> 20} MiB pack grew memory by {growth} MiB"
    )


def test_a_300_mb_pack_with_a_tiny_cache(tmp_path: Path, big_pack: tuple[Path, int]) -> None:
    path, expected = big_pack
    count, growth = _measured(tmp_path, path, "index", 1024)
    assert count == expected and growth < 60


def test_save_file_of_a_300_mb_pack(tmp_path: Path, big_pack: tuple[Path, int]) -> None:
    path, _ = big_pack
    work = tmp_path / "w"
    work.mkdir()
    local = work / "big.pack"
    os.link(path, local) if hasattr(os, "link") else shutil.copyfile(path, local)
    _, growth = _measured(work, local, "save_file")
    assert growth < 60
    (installed,) = (work / "repo" / "objects" / "pack").glob("*.idx")
    assert installed.stat().st_size > 8 + 1024


def test_the_big_pack_index_agrees_with_the_whole_pack_code_on_a_slice(tmp_path: Path) -> None:
    path = tmp_path / "small-big.pack"
    count = packstream.write_big_pack(path, 6 * 1024**2, object_size=1 << 15)
    data = path.read_bytes()
    result = index_pack(path)
    assert result.count == count
    assert result.idx_bytes() == _old(data)


# ----------------------------------------------------------------------------------------------------------------
# hostile input
# ----------------------------------------------------------------------------------------------------------------


def test_a_pack_header_claiming_four_billion_objects() -> None:
    import struct

    pack = b"PACK" + struct.pack(">II", 2, 0xFFFFFFFF) + b"\x00" * 20
    with pytest.raises(CorruptDataError, match="claims"):
        index_pack(pack)


def test_a_declared_size_no_stream_could_fill() -> None:
    import zlib

    entry = packstream.entry_header(3, 2**40) + zlib.compress(b"tiny")
    with pytest.raises(CorruptDataError):
        index_pack(seal([entry]))


def test_a_stream_that_is_longer_or_shorter_than_it_declares() -> None:
    import zlib

    body = b"x" * 100
    longer = packstream.entry_header(3, 50) + zlib.compress(body)
    shorter = packstream.entry_header(3, 200) + zlib.compress(body)
    for entry in (longer, shorter):
        with pytest.raises(CorruptDataError):
            index_pack(seal([entry]))


def test_a_deflate_bomb_stops_at_its_declared_size() -> None:
    import zlib

    bomb = zlib.compress(b"\0" * (50 * 1024**2), 9)
    entry = packstream.entry_header(3, 1000) + bomb
    with pytest.raises(CorruptDataError):
        index_pack(seal([entry]))


def test_the_inflated_cap_is_on_the_sum_of_the_declared_sizes() -> None:
    pack = packstream.plain()
    total = sum(len(body) for _, body in ObjectSet.from_packs([pack]).objects.values())
    with pytest.raises(SizeLimitError, match="max_inflated_bytes"):
        index_pack(pack, max_inflated_bytes=total - 1)
    assert index_pack(pack, max_inflated_bytes=total).count == 34


def test_the_inflated_cap_is_on_what_the_deltas_reconstruct() -> None:
    import zlib

    base = os.urandom(5000)
    # a delta that copies the whole base twice: tiny on the wire, 10000 bytes out, declared honestly
    copy = bytes([0x80 | 0x10 | 0x20, 5000 & 0xFF, 5000 >> 8])

    def varint(value: int) -> bytes:
        out = bytearray()
        while True:
            byte = value & 0x7F
            value >>= 7
            out.append(byte | 0x80 if value else byte)
            if not value:
                return bytes(out)

    delta = varint(5000) + varint(10000) + copy + copy
    first = packstream.entry_header(3, len(base)) + zlib.compress(base)
    from conftest import _ofs_encode

    second = packstream.entry_header(6, len(delta)) + _ofs_encode(len(first)) + zlib.compress(delta)
    pack = seal([first, second])
    assert index_pack(pack, max_inflated_bytes=10000).count == 2
    with pytest.raises(SizeLimitError):
        index_pack(pack, max_inflated_bytes=9999)


def test_a_bad_trailer_and_trailing_junk_and_a_short_file() -> None:
    pack = packstream.mixed()
    with pytest.raises(CorruptDataError, match="checksum"):
        index_pack(pack[:-1] + bytes([pack[-1] ^ 1]))
    with pytest.raises(CorruptDataError):
        index_pack(reseal(pack[:-20] + b"junk" + pack[-20:]))
    for size in (0, 4, 11, 12, 31):
        with pytest.raises(CorruptDataError):
            index_pack(pack[:size])
    with pytest.raises(CorruptDataError, match="not a pack"):
        index_pack(b"NOPE" + pack[4:])
    with pytest.raises(CorruptDataError, match="version"):
        index_pack(reseal(pack[:7] + b"\x09" + pack[8:]))


def test_an_ofs_delta_with_a_base_that_is_not_an_entry() -> None:
    import zlib

    from conftest import _make_delta, _ofs_encode

    base = b"abc" * 100
    first = packstream.entry_header(3, len(base)) + zlib.compress(base)
    delta = _make_delta(base, base + b"d")
    for back in (len(first) - 3, len(first) + 5, 10**6):
        bad = packstream.entry_header(6, len(delta)) + _ofs_encode(back) + zlib.compress(delta)
        with pytest.raises(CorruptDataError):
            index_pack(seal([first, bad]))


def test_a_ref_delta_cycle_is_thin_not_endless() -> None:
    import zlib

    from conftest import _make_delta

    a, b = b"a" * 50, b"b" * 50
    oa = hashlib.sha1(b"blob 50\0" + a).digest()
    ob = hashlib.sha1(b"blob 50\0" + b).digest()
    da = packstream.entry_header(7, len(_make_delta(b, a))) + ob + zlib.compress(_make_delta(b, a))
    db = packstream.entry_header(7, len(_make_delta(a, b))) + oa + zlib.compress(_make_delta(a, b))
    pack = seal([da, db])
    with pytest.raises(ThinPackError):
        index_pack(pack)
    with pytest.raises(ThinPackError):
        index_pack(pack, repository=lambda oid: None)


def test_a_delta_that_does_not_fit_its_base() -> None:
    import zlib

    from conftest import _make_delta, _ofs_encode

    base = b"abc" * 100
    first = packstream.entry_header(3, len(base)) + zlib.compress(base)
    delta = _make_delta(base + b"longer", base + b"longer!")  # made against a different base
    bad = packstream.entry_header(6, len(delta)) + _ofs_encode(len(first)) + zlib.compress(delta)
    with pytest.raises(CorruptDataError, match="base"):
        index_pack(seal([first, bad]))


def test_an_unknown_object_type_and_a_truncated_header() -> None:
    import zlib

    bad = packstream.entry_header(5, 3) + zlib.compress(b"abc")
    with pytest.raises(CorruptDataError, match="type"):
        index_pack(seal([bad]))
    with pytest.raises(CorruptDataError):
        index_pack(seal([b"\xff" * 20]))
    with pytest.raises(CorruptDataError):
        index_pack(seal([bytes([0x73]) + b"\x00" * 5]))  # a REF_DELTA whose name is cut short


def test_deep_chains_do_not_recurse() -> None:
    pack = packstream.ofs_chain(depth=1200)
    assert index_pack(pack).count == 1201


# --- seeded mutations ---------------------------------------------------------------------------------------------


def _mutated(pack: bytes, seed: int, count: int) -> Any:
    from test_hardening import mutations

    for variant in mutations(pack, seed, count):
        yield variant
        yield reseal(variant)  # the same damage under a trailer that agrees with it


@pytest.mark.parametrize(
    "shape,seed", [("mixed", 11), ("ofs_tree", 12), ("ref_deltas", 13), ("duplicates", 14)]
)
def test_mutations_end_in_a_result_or_an_aiogit_error(shape: str, seed: int) -> None:
    from test_hardening import only_aiogit

    pack = SHAPES[shape]()
    index_pack(pack)  # the undamaged pack is fine
    survivors = 0
    for variant in _mutated(pack, seed, 150):
        got = only_aiogit(
            lambda v=variant: index_pack(v, base_cache_bytes=512, max_inflated_bytes=10**7)
        )
        if got is not None:
            survivors += 1
            # whatever survived is a self-consistent index, and the whole-pack code agrees about it
            assert got.idx_bytes()[:4] == b"\xfftOc"
            try:
                old = build_pack_index(variant, streaming=False)
            except Exception:
                continue
            assert old == got.idx_bytes()
    assert survivors < 300


def test_mutations_of_a_thin_pack_with_a_repository() -> None:
    from test_hardening import only_aiogit

    base, thin = packstream.thin()
    held = ObjectSet.from_packs([base]).objects

    def repository(oid: str) -> tuple[int, bytes] | None:
        return held.get(bytes.fromhex(oid))

    for variant in _mutated(thin, 15, 120):
        only_aiogit(lambda v=variant: index_pack(v, repository=repository, base_cache_bytes=256))


def test_mutations_through_a_file_object() -> None:
    from test_hardening import only_aiogit

    pack = packstream.mixed()
    for variant in _mutated(pack, 16, 60):
        only_aiogit(lambda v=variant: index_pack(_Unmappable(v)))


def test_it_does_not_hold_the_stream_open_across_a_failure(tmp_path: Path) -> None:
    path = tmp_path / "bad.pack"
    path.write_bytes(packstream.mixed()[:-5])
    with pytest.raises(CorruptDataError):
        index_pack(path)
    path.unlink()
    assert threading.active_count() >= 1 and not path.exists()
