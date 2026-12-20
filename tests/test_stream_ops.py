"""The high-level operations take packs that are files as well as packs that are in memory.

A pack up to ``indexer.STREAMING_THRESHOLD_BYTES`` (64 MiB) is received in memory and stored as it always was; a larger
one is written to a file as it arrives and indexed and installed from that file. These tests lower the threshold to 0
so that every pack of the small fixtures is a file, and require the repository that comes out to hold the same refs,
objects and working tree as the one the in-memory path makes. The measured end-to-end runs are in
``test_stream_ops_scale.py``.
"""

from __future__ import annotations

import pathlib
from collections.abc import Iterator
from typing import Any

import pytest
import repodump

from aiogit import clone_or_raise
from aiogit.core.repository import indexer


@pytest.fixture
def small_threshold(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Every pack is a file: the threshold below which a pack is held in memory is 0."""
    monkeypatch.setattr(indexer, "STREAMING_THRESHOLD_BYTES", 0)
    yield


def _loose(dest: pathlib.Path) -> list[str]:
    return [
        d.name + p.name
        for d in (dest / ".git" / "objects").iterdir()
        if len(d.name) == 2
        for p in d.iterdir()
    ]


CASES = {
    "withheld": ("withheld/blobs", {"depth": 1}),
    "blobless": ("octocat/Hello-World", {"filter_spec": "blob:none"}),
}


@pytest.mark.parametrize("case", CASES)
async def test_a_blob_fill_of_file_packs_makes_the_repository_the_loose_path_makes(
    git_server: Any, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    name, options = CASES[case]
    url = git_server.url(name)
    small = tmp_path / "small"
    assert (await clone_or_raise(url, small, timeout=60, **options)).success
    assert _loose(small), "the in-memory fill stores what it fetched as loose objects"

    with monkeypatch.context() as m:
        m.setattr(indexer, "STREAMING_THRESHOLD_BYTES", 0)
        big = tmp_path / "big"
        result = await clone_or_raise(url, big, timeout=60, **options)
    assert result.success
    # fetched in files, the blobs are in packs of their own, not written one by one
    assert not _loose(big)
    assert not repodump.pack_leftovers(big / ".git")
    assert repodump.dump(big) == repodump.dump(small)
    if case == "withheld":  # a blobless clone lacks the blobs of history on purpose
        repodump.fsck(big / ".git")


# ----------------------------------------------------------------------------------------------------------------
# clone and fetch: packs that are files
# ----------------------------------------------------------------------------------------------------------------


@pytest.fixture
def no_whole_packs(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fail any code that takes a pack as ``bytes`` from the client or resolves a pack in an ``ObjectSet``."""
    from aiogit.core.protocol.upload_pack import GitProtocolV2Client
    from aiogit.core.repository.fetch import ObjectSet

    async def refuse(self: object, *a: object, **kw: object) -> object:
        raise AssertionError("GitProtocolV2Client.fetch returns the pack as bytes")

    def resolve(*a: object, **kw: object) -> object:
        raise AssertionError("ObjectSet.from_packs resolves every object of the packs in memory")

    monkeypatch.setattr(GitProtocolV2Client, "fetch", refuse)
    monkeypatch.setattr(ObjectSet, "from_packs", resolve)


CLONES = {
    "plain": ("octocat/Hello-World", {}),
    "shallow": ("octocat/Hello-World", {"depth": 1}),
    "branches-and-tags": ("multi/refs", {"branches": "*", "tags": True}),
    "sha256": ("sha256/server_list", {}),
    "withheld": ("withheld/blobs", {"depth": 1}),
}


@pytest.mark.parametrize("case", CLONES)
async def test_a_clone_of_file_packs_holds_what_the_in_memory_clone_holds(
    git_server: Any, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    name, options = CLONES[case]
    url = git_server.url(name)
    small = await clone_or_raise(url, tmp_path / "small", timeout=60, **options)

    with monkeypatch.context() as m:
        m.setattr(indexer, "STREAMING_THRESHOLD_BYTES", 0)
        from aiogit.core.protocol.upload_pack import GitProtocolV2Client
        from aiogit.core.repository.fetch import ObjectSet

        async def refuse(self: object, *a: object, **kw: object) -> object:
            raise AssertionError("the pack was taken as bytes")

        m.setattr(GitProtocolV2Client, "fetch", refuse)
        m.setattr(ObjectSet, "from_packs", lambda *a, **k: refuse(None))
        big = await clone_or_raise(url, tmp_path / "big", timeout=60, **options)

    assert (big.pack_size, big.commit_oid, big.refs_updated) == (
        small.pack_size,
        small.commit_oid,
        small.refs_updated,
    )
    # object_count is the objects the packs hold: a blob fetched by the fill is in a pack of the file path and
    # loose on the in-memory one, which is the only difference between the two
    filled = 2 if case == "withheld" else 0
    assert big.object_count == small.object_count + filled
    assert not repodump.pack_leftovers(tmp_path / "big" / ".git")
    assert not any((tmp_path / "big" / ".git" / "objects" / "pack").glob(".*"))
    assert repodump.dump(tmp_path / "big") == repodump.dump(tmp_path / "small")
    if case != "sha256":
        repodump.fsck(tmp_path / "big" / ".git")


async def test_no_clone_path_takes_a_pack_as_bytes_when_the_pack_is_a_file(
    git_server: Any, tmp_path: pathlib.Path, small_threshold: None, no_whole_packs: None
) -> None:
    from aiogit import clone, fetch_or_raise

    result = await clone(git_server.url("octocat/Hello-World"), tmp_path / "w", timeout=60)
    assert result.success, result.error
    from test_incremental_fetch import _advance

    _advance(git_server.repos["octocat/Hello-World"])
    fetched = await fetch_or_raise(
        git_server.url("octocat/Hello-World"), tmp_path / "w", timeout=60
    )
    assert fetched.success and not fetched.up_to_date
    repodump.fsck(tmp_path / "w" / ".git")


async def test_an_incremental_fetch_of_file_packs_holds_what_the_in_memory_fetch_holds(
    git_server: Any, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from test_incremental_fetch import _advance

    from aiogit import fetch_or_raise

    name = "octocat/Hello-World"
    url = git_server.url(name)
    one, two = tmp_path / "one", tmp_path / "two"
    for dest in (one, two):
        assert (await clone_or_raise(url, dest, timeout=60)).success
    _advance(git_server.repos[name])
    small = await fetch_or_raise(url, one, timeout=60, tags=True)
    with monkeypatch.context() as m:
        m.setattr(indexer, "STREAMING_THRESHOLD_BYTES", 0)
        big = await fetch_or_raise(url, two, timeout=60, tags=True)
    assert (big.pack_size, big.object_count, big.refs_updated, big.up_to_date) == (
        small.pack_size,
        small.object_count,
        small.refs_updated,
        small.up_to_date,
    )
    assert repodump.dump(two) == repodump.dump(one)
    assert not repodump.pack_leftovers(two / ".git")
    repodump.fsck(two / ".git")


async def test_a_thin_pack_that_is_a_file_is_completed_from_the_repository(
    git_server: Any, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from test_thin_pack import NAME, _build

    from aiogit import fetch_or_raise
    from aiogit.core.repository.fetch import missing_delta_bases

    repo, c1, c2 = _build()
    git_server.repos[NAME] = repo
    repo.refs["refs/heads/main"] = c1
    dest = tmp_path / "w"
    with monkeypatch.context() as m:
        m.setattr(indexer, "STREAMING_THRESHOLD_BYTES", 0)
        assert (await clone_or_raise(git_server.url(NAME), dest, timeout=60)).success
        repo.set_branch("main", c2)
        result = await fetch_or_raise(git_server.url(NAME), dest, timeout=60)
    assert result.success and result.commit_oid == c2
    assert (dest / "big.txt").read_bytes().endswith(b"appended in the second commit\n")
    # the stored pack is whole: git reads it with nothing else
    for pack in (dest / ".git" / "objects" / "pack").glob("*.pack"):
        assert missing_delta_bases(pack.read_bytes()) == []
    repodump.fsck(dest / ".git")


async def test_a_thin_pack_that_cannot_be_completed_falls_back_to_the_whole_history(
    git_server: Any, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from test_incremental_fetch import _advance

    from aiogit import fetch_or_raise
    from aiogit.core.repository.fetch import NativePackStore
    from aiogit.errors import ThinPackError

    name = "octocat/Hello-World"
    dest = tmp_path / "w"
    assert (await clone_or_raise(git_server.url(name), dest, timeout=60)).success
    _advance(git_server.repos[name])
    real = NativePackStore.save_file
    calls: list[str] = []

    def cannot(self: NativePackStore, pack_path: object, **kw: object) -> object:
        if kw.get("fix_thin") and not calls:
            calls.append("refused")
            raise ThinPackError("a base is not here", missing=["ab" * 20])
        return real(self, pack_path, **kw)  # type: ignore[arg-type]

    with monkeypatch.context() as m:
        m.setattr(indexer, "STREAMING_THRESHOLD_BYTES", 0)
        m.setattr(NativePackStore, "save_file", cannot)
        result = await fetch_or_raise(git_server.url(name), dest, timeout=60)
    assert calls == ["refused"] and result.success
    assert (dest / "new.txt").read_bytes() == b"brand new\n"
    repodump.fsck(dest / ".git")


@pytest.mark.parametrize(
    ("options", "error"),
    [
        ({"max_inflated_bytes": 10}, "SizeLimitError"),
        ({"max_pack_bytes": 100}, "SizeLimitError"),
        ({"max_bytes": 100}, "SizeLimitError"),
    ],
)
async def test_the_limits_apply_to_file_packs(
    git_server: Any,
    tmp_path: pathlib.Path,
    small_threshold: None,
    options: dict[str, int],
    error: str,
) -> None:
    from aiogit import SizeLimitError

    with pytest.raises(SizeLimitError):
        await clone_or_raise(
            git_server.url("octocat/Hello-World"), tmp_path / "w", timeout=60, **options
        )
    assert not repodump.pack_leftovers(tmp_path / "w" / ".git")
    assert not list((tmp_path / "w" / ".git" / "objects" / "pack").glob(".*"))


@pytest.mark.parametrize("threshold", [0, 64 * 1024**2])
async def test_the_bases_a_thin_first_pack_lacks_are_requested_and_both_packs_installed(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, threshold: int
) -> None:
    """The first pack holds a delta whose base it does not (a server that withholds it). Whether that pack is in
    memory or a file, the base is requested with the commits it holds as ``have`` lines, and the thin pack is stored
    whole, with the base appended."""
    import hashlib

    from aiohttp import web
    from conftest import (
        BLOB,
        REF_DELTA,
        FLUSH,
        PackEntry,
        _make_delta,
        _parse_pkts,
        _pkt,
        assemble_pack,
    )
    from test_fetch_to_file import serve

    from aiogit import GitProtocolV2Client
    from aiogit.core.repository.checkout import ObjectExtractor
    from aiogit.core.repository.streamfetch import fetch_and_save_pack_set

    def oid(data: bytes) -> str:
        return hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()

    base = b"".join(b"base line %04d\n" % i for i in range(200))
    target = base + b"and a last line\n"
    other = b"a whole blob\n"
    first = assemble_pack(
        [
            PackEntry(BLOB, other, oid(other)),
            PackEntry(REF_DELTA, _make_delta(base, target), oid(target), base=oid(base)),
        ]
    )
    second = assemble_pack([PackEntry(BLOB, base, oid(base))])
    asked: list[list[str]] = []

    async def respond(request: web.Request) -> web.StreamResponse:
        lines = [p.decode().strip() for p in _parse_pkts(await request.read()) if p]
        wants = [ln[5:] for ln in lines if ln.startswith("want ")]
        asked.append(wants)
        pack = second if wants == [oid(base)] else first
        body = _pkt(b"packfile\n") + b"".join(
            _pkt(b"\x01" + pack[i : i + 1000]) for i in range(0, len(pack), 1000)
        )
        return web.Response(body=body + FLUSH, content_type="application/x-git-upload-pack-result")

    git_dir = tmp_path / ".git"
    (git_dir / "objects" / "pack").mkdir(parents=True)
    monkeypatch.setattr(indexer, "STREAMING_THRESHOLD_BYTES", threshold)
    async with serve(respond) as url:
        async with GitProtocolV2Client(url, timeout=30) as client:
            landed = await fetch_and_save_pack_set(client, git_dir, [oid(target), oid(other)])
    assert asked == [[oid(target), oid(other)], [oid(base)]]
    assert landed.pack_size == len(first) and landed.object_count == 3
    assert landed.packs is None  # a pack that needed its bases is never "held and stored as such"
    assert len(landed.paths) == 2
    extractor = ObjectExtractor(git_dir)
    assert await extractor.extract_object(oid(target)) == target
    assert await extractor.extract_object(oid(base)) == base
    assert not repodump.pack_leftovers(git_dir)
    for pack, _ in landed.paths:
        from aiogit.core.repository.fetch import missing_delta_bases

        assert missing_delta_bases(pack.read_bytes()) == []
