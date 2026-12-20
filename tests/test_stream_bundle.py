"""Bundles whose pack is a file: downloaded to one, applied from one, cloned through.

A bundle up to the streaming threshold is read into memory and applied as it always was; a larger one is written to a
file as it downloads, verified a megabyte at a time and indexed from the file. These tests lower the threshold to 0 so
that every bundle of the small fixtures is a file, and require the repository to hold what the in-memory path makes.
"""

from __future__ import annotations

import pathlib
from typing import Any

import pytest
import repodump
from aiohttp import web
from aiohttp.test_utils import TestServer
from conftest import FakeRepo
from test_bundle_e2e import NAME, _git_dir, _thin_history, linear, make_bundle, serve

from aiogit import (
    AiogitError,
    BundlePrerequisiteError,
    CorruptDataError,
    ObjectNotFoundError,
    SizeLimitError,
    apply_bundle,
    clone_with_bundle,
    fetch_bundle,
    parse_bundle,
    parse_bundle_file,
)
from aiogit.core.repository import indexer


async def _downloads(raw: bytes) -> tuple[TestServer, str]:
    async def give(_request: web.Request) -> web.Response:
        return web.Response(body=raw)

    app = web.Application()
    app.router.add_get("/b.bundle", give)
    server = TestServer(app)
    await server.start_server()
    return server, f"http://{server.host}:{server.port}/b.bundle"


def _names(directory: pathlib.Path) -> list[str]:
    return sorted(p.name for p in directory.iterdir())


def _bundle_bytes() -> tuple[FakeRepo, bytes]:
    repo = FakeRepo()
    (tip,) = linear(repo, 1)
    return repo, make_bundle(repo, {"refs/heads/main": tip})


# ----------------------------------------------------------------------------------------------------------------
# the download
# ----------------------------------------------------------------------------------------------------------------


async def test_a_bundle_downloaded_with_a_threshold_is_a_header_and_a_file(
    tmp_path: pathlib.Path,
) -> None:
    _, raw = _bundle_bytes()
    server, uri = await _downloads(raw)
    try:
        whole = await fetch_bundle(uri)
        with await fetch_bundle(uri, spool_threshold=0, temp_dir=tmp_path) as spooled:
            assert spooled.pack_path is not None and spooled.pack_data == b""
            assert spooled.pack_path.read_bytes() == whole.pack_data
            assert spooled.pack_path.parent == tmp_path
            assert (spooled.version, spooled.capabilities, spooled.refs) == (
                whole.version,
                whole.capabilities,
                whole.refs,
            )
            assert spooled.prerequisites == whole.prerequisites
            assert spooled.received_bytes == whole.received_bytes == len(raw)
            assert spooled.pack_size == len(whole.pack_data)
        assert _names(tmp_path) == [], "closing the bundle deletes the temporary file"
        # a threshold above the size keeps it in memory, as a bundle always was
        small = await fetch_bundle(uri, spool_threshold=1 << 30, temp_dir=tmp_path)
        assert small.pack_path is None and small.pack_data == whole.pack_data
    finally:
        await server.close()
    assert whole.pack_path is None, "without a threshold the bytes API is what it was"


async def test_the_size_bound_stops_a_spooled_download_and_leaves_no_file(
    tmp_path: pathlib.Path,
) -> None:
    _, raw = _bundle_bytes()
    server, uri = await _downloads(raw)
    try:
        for bound in (len(raw) // 2, len(raw) - 1):
            with pytest.raises(SizeLimitError):
                await fetch_bundle(
                    uri, max_bundle_bytes=bound, spool_threshold=0, temp_dir=tmp_path
                )
            assert _names(tmp_path) == []
    finally:
        await server.close()


async def test_a_download_that_is_not_a_bundle_or_has_no_pack_leaves_no_file(
    tmp_path: pathlib.Path,
) -> None:
    from aiogit import ProtocolError

    for raw in (b"# v2 git bundle\n" + b"a" * 40 + b" refs/heads/main\n\nNOT A PACK", b"# v2 git"):
        server, uri = await _downloads(raw)
        try:
            with pytest.raises(ProtocolError):
                await fetch_bundle(uri, spool_threshold=0, temp_dir=tmp_path)
        finally:
            await server.close()
        assert _names(tmp_path) == []


def test_a_bundle_on_disk_is_parsed_without_reading_its_pack(tmp_path: pathlib.Path) -> None:
    _, raw = _bundle_bytes()
    path = tmp_path / "x.bundle"
    path.write_bytes(raw)
    work = tmp_path / "work"
    work.mkdir()
    whole = parse_bundle(raw)
    with parse_bundle_file(path, temp_dir=work) as bundle:
        assert bundle.pack_path is not None and bundle.pack_path.read_bytes() == whole.pack_data
        assert (bundle.refs, bundle.prerequisites) == (whole.refs, whole.prerequisites)
    assert _names(work) == []
    path.write_bytes(raw[:30])
    with pytest.raises(AiogitError, match="header"):
        parse_bundle_file(path, temp_dir=work)
    assert _names(work) == []


# ----------------------------------------------------------------------------------------------------------------
# applying
# ----------------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("algo", ["sha1", "sha256"])
@pytest.mark.parametrize("consume", [False, True])
def test_a_thin_bundle_in_a_file_applies_as_the_one_in_memory_does(
    tmp_path: pathlib.Path, algo: str, consume: bool
) -> None:
    repo, c1, c2, full, thin = _thin_history(algo)
    heaps: list[pathlib.Path] = []
    for name, from_file in (("memory", False), ("file", True)):
        git_dir = _git_dir(tmp_path / name, algo)
        apply_bundle(git_dir, parse_bundle(full))
        if from_file:
            source = tmp_path / "thin.bundle"
            source.write_bytes(thin)
            with parse_bundle_file(source, temp_dir=tmp_path) as bundle:
                written = apply_bundle(git_dir, bundle, consume=consume)
                assert (bundle.pack_path is not None and bundle.pack_path.exists()) == (not consume)
        else:
            written = apply_bundle(git_dir, parse_bundle(thin))
        assert written == {"refs/heads/main": c2}
        heaps.append(git_dir)
    assert repodump.objects(heaps[1]) == repodump.objects(heaps[0])
    assert repodump.refs(heaps[1]) == repodump.refs(heaps[0])
    assert not repodump.pack_leftovers(heaps[1])
    from aiogit.core.repository.fetch import missing_delta_bases

    for pack in (heaps[1] / "objects" / "pack").glob("*.pack"):
        assert missing_delta_bases(pack.read_bytes(), algo) == [], "what is stored is whole"
    repodump_algo = {"sha1": repodump.fsck}.get(algo)
    if repodump_algo:
        repodump_algo(heaps[1])


def test_a_bundle_in_a_file_that_lacks_its_prerequisites_or_bases_writes_nothing(
    tmp_path: pathlib.Path,
) -> None:
    _, c1, _, full, thin = _thin_history("sha1")
    source = tmp_path / "thin.bundle"
    source.write_bytes(thin)
    git_dir = _git_dir(tmp_path / "r", "sha1")
    with parse_bundle_file(source, temp_dir=tmp_path) as bundle:
        with pytest.raises(BundlePrerequisiteError) as info:
            apply_bundle(git_dir, bundle)
        assert info.value.missing == [c1]
        assert _names(git_dir / "objects" / "pack") == []
        # a repository that claims the prerequisite but not what the thin pack leans on
        (git_dir / "objects" / c1[:2]).mkdir()
        (git_dir / "objects" / c1[:2] / c1[2:]).write_bytes(b"x")
        with pytest.raises(ObjectNotFoundError, match="the repository does not have"):
            apply_bundle(git_dir, bundle)
    assert _names(git_dir / "objects" / "pack") == []
    assert not (git_dir / "refs" / "heads" / "main").exists()


def test_a_bundle_in_a_file_with_a_damaged_pack_is_refused_before_anything_is_written(
    tmp_path: pathlib.Path,
) -> None:
    _, raw = _bundle_bytes()
    damaged = bytearray(raw)
    damaged[-30] ^= 0xFF
    source = tmp_path / "bad.bundle"
    source.write_bytes(bytes(damaged))
    git_dir = _git_dir(tmp_path / "r", "sha1")
    with parse_bundle_file(source, temp_dir=tmp_path) as bundle:
        with pytest.raises(CorruptDataError, match="trailing checksum"):
            apply_bundle(git_dir, bundle)
    assert _names(git_dir / "objects" / "pack") == []


def test_max_inflated_bytes_applies_to_a_bundle_in_a_file(tmp_path: pathlib.Path) -> None:
    _, raw = _bundle_bytes()
    source = tmp_path / "x.bundle"
    source.write_bytes(raw)
    git_dir = _git_dir(tmp_path / "r", "sha1")
    with parse_bundle_file(source, temp_dir=tmp_path) as bundle:
        with pytest.raises(SizeLimitError):
            apply_bundle(git_dir, bundle, max_inflated_bytes=10)
    assert _names(git_dir / "objects" / "pack") == []


# ----------------------------------------------------------------------------------------------------------------
# cloning through bundles
# ----------------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("algo", ["sha1", "sha256"])
async def test_a_bundle_clone_of_file_packs_holds_what_the_in_memory_clone_holds(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, algo: str
) -> None:
    repo = FakeRepo(algo)
    first, second = linear(repo, 2)
    bundle = make_bundle(
        repo, {"refs/heads/main": first}, caps=[f"object-format={algo}"] if algo != "sha1" else []
    )
    fake, server = await serve({NAME: repo}, files={"base": bundle}, entries=[("base", "base", 1)])
    try:
        small = await clone_with_bundle(
            fake.url(NAME), tmp_path / "small", auto_resolve_token=False
        )
        assert small.success, small.error
        from aiogit.core.protocol.upload_pack import GitProtocolV2Client
        from aiogit.core.repository.fetch import ObjectSet

        async def refuse(self: object, *a: object, **kw: object) -> object:
            raise AssertionError("the pack was taken as bytes")

        with monkeypatch.context() as m:
            m.setattr(indexer, "STREAMING_THRESHOLD_BYTES", 0)
            m.setattr(GitProtocolV2Client, "fetch", refuse)
            m.setattr(ObjectSet, "from_packs", lambda *a, **k: refuse(None))
            big = await clone_with_bundle(
                fake.url(NAME), tmp_path / "big", auto_resolve_token=False
            )
    finally:
        await server.close()
    assert big.success, big.error
    assert (big.commit_oid, big.pack_size, big.object_count, big.output) == (
        small.commit_oid,
        small.pack_size,
        small.object_count,
        small.output.replace(str(tmp_path / "small"), str(tmp_path / "big")),
    )
    assert repodump.dump(tmp_path / "big") == repodump.dump(tmp_path / "small")
    assert not repodump.pack_leftovers(tmp_path / "big" / ".git")
    if algo == "sha1":
        repodump.fsck(tmp_path / "big" / ".git")


async def test_a_bundle_clone_whose_incremental_pack_is_a_file_completes_it_from_the_bundle(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from conftest import BLOB  # noqa: F401

    repo, c1, c2, full, _thin = _thin_history("sha1")
    repo.thin = True
    bundle = make_bundle(repo, {"refs/heads/main": c1}, caps=[])
    fake, server = await serve({NAME: repo}, files={"base": bundle}, entries=[("base", "base", 1)])
    try:
        monkeypatch.setattr(indexer, "STREAMING_THRESHOLD_BYTES", 0)
        result = await clone_with_bundle(fake.url(NAME), tmp_path / "w", auto_resolve_token=False)
    finally:
        await server.close()
    assert result.success, result.error
    assert result.commit_oid == c2
    assert (tmp_path / "w" / "big.txt").read_bytes().endswith(b"one more line\n")
    assert not repodump.pack_leftovers(tmp_path / "w" / ".git")
    repodump.fsck(tmp_path / "w" / ".git")


async def test_a_bundle_clone_that_fails_leaves_no_download_behind(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = FakeRepo()
    first, _ = linear(repo, 2)
    bundle = make_bundle(repo, {"refs/heads/main": first})
    fake, server = await serve({NAME: repo}, files={"base": bundle}, entries=[("base", "base", 1)])
    dest: Any = tmp_path / "w"
    try:
        monkeypatch.setattr(indexer, "STREAMING_THRESHOLD_BYTES", 0)
        result = await clone_with_bundle(
            fake.url(NAME), dest, auto_resolve_token=False, max_bundle_bytes=len(bundle) - 5
        )
    finally:
        await server.close()
    assert not result.success and result.error_kind == "size-limit"
    assert not list((dest / ".git" / "objects" / "pack").glob(".*"))
    assert _names(dest / ".git" / "objects" / "pack") == []
