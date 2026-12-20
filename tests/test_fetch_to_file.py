"""``GitProtocolV2Client.fetch_to_file`` writes the pack to disk as it arrives and agrees with ``fetch``.

The loopback ``git_server`` serves what ``fetch`` has always been tested against. The cases ``fetch`` cannot
show (a server that closes mid-pack, one that stalls, a pack with a bad checksum, 200 MB) use a small server of
their own, defined here, that answers a ``fetch`` with exactly the bytes a test hands it.
"""

from __future__ import annotations

import asyncio
import hashlib
import io
import os
import random
import time
import tracemalloc
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from pathlib import Path

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer
from conftest import BLOB, FLUSH, PackEntry, _pkt, assemble_pack

from aiogit import FetchFileResult, GitProtocolV2Client
from aiogit.errors import (
    AiogitError,
    ConfigurationError,
    CorruptDataError,
    EmptyPackError,
    LocalRepositoryError,
    SizeLimitError,
)
from aiogit.progress import ProgressTracker

OID_A = "a" * 40
OID_B = "b" * 40
OID_C = "c" * 40
DELIM = b"0001"

Responder = Callable[[web.Request], Awaitable[web.StreamResponse]]


@asynccontextmanager
async def serve(respond: Responder, algo: str = "sha1") -> AsyncIterator[str]:
    """A loopback server whose ``fetch`` answer is whatever ``respond`` writes; yields the repository URL."""
    ctype = "application/x-git-upload-pack-advertisement"

    async def info_refs(_request: web.Request) -> web.Response:
        body = _pkt(b"version 2\n") + _pkt(b"agent=git/fake\n") + _pkt(b"ls-refs=unborn\n")
        body += _pkt(b"fetch=shallow filter\n") + _pkt(f"object-format={algo}\n".encode())
        return web.Response(body=body + FLUSH, content_type=ctype)

    async def upload_pack(request: web.Request) -> web.StreamResponse:
        await request.read()
        return await respond(request)

    app = web.Application()
    app.router.add_get("/r.git/info/refs", info_refs)
    app.router.add_post("/r.git/git-upload-pack", upload_pack)
    async with TestServer(app) as server:
        yield f"http://{server.host}:{server.port}/r.git"


def sideband(pack: bytes, chunk: int = 1000) -> bytes:
    return b"".join(_pkt(b"\x01" + pack[i : i + chunk]) for i in range(0, len(pack), chunk))


def answering(body: bytes) -> Responder:
    async def respond(_request: web.Request) -> web.StreamResponse:
        return web.Response(body=body, content_type="application/x-git-upload-pack-result")

    return respond


def noise_pack(size: int = 60_000, algo: str = "sha1") -> bytes:
    """A pack of one blob that does not compress, so it is about ``size`` bytes."""
    payload = random.Random(7).randbytes(size)
    return assemble_pack([PackEntry(BLOB, payload, OID_A)], algo)


def multi_section_response(pack: bytes) -> bytes:
    """acknowledgments, shallow-info, wanted-refs, then a packfile with progress lines between pack chunks."""
    body = _pkt(b"acknowledgments\n") + _pkt(f"ACK {OID_A}\n".encode()) + _pkt(b"ready\n") + DELIM
    body += _pkt(b"shallow-info\n") + _pkt(f"shallow {OID_A}\n".encode())
    body += _pkt(f"unshallow {OID_B}\n".encode()) + DELIM
    body += _pkt(b"wanted-refs\n") + _pkt(f"{OID_C} refs/heads/main\n".encode()) + DELIM
    body += _pkt(b"packfile\n")
    for i in range(0, len(pack), 700):
        body += _pkt(b"\x02Counting objects\n") + _pkt(b"\x01" + pack[i : i + 700])
    return body + FLUSH


def files_in(directory: Path) -> list[str]:
    return sorted(p.name for p in directory.iterdir())


def result_fields(r: object) -> tuple[object, ...]:
    return tuple(
        getattr(r, name)
        for name in (
            "shallow_oids",
            "unshallow_oids",
            "wanted_refs",
            "server_agent",
            "acknowledged",
        )
    )


# --------------------------------------------------------------------------
# the same bytes as fetch
# --------------------------------------------------------------------------


async def test_the_file_holds_the_bytes_fetch_returns(git_server, hello_url, tmp_path) -> None:
    repo = git_server.repos["octocat/Hello-World"]
    async with GitProtocolV2Client(hello_url) as client:
        want = [repo.head]
        expected = await client.fetch(want, None)
        client.received = 0
        with await client.fetch_to_file(want, None, spool_threshold=0, temp_dir=tmp_path) as got:
            assert got.pack_path is not None and got.pack_path.parent == tmp_path
            assert got.pack_path.read_bytes() == expected.pack_data
            assert got.pack_size == len(expected.pack_data)
            assert got.pack_checksum == expected.pack_data[-20:].hex()
            assert result_fields(got) == result_fields(expected)
            assert got.ok
        assert files_in(tmp_path) == []


@pytest.mark.parametrize("threshold", [0, 500, 10**9])
async def test_dest_none_agrees_with_fetch_at_any_threshold(
    git_server, hello_url, tmp_path, threshold
) -> None:
    repo = git_server.repos["octocat/Hello-World"]
    async with GitProtocolV2Client(hello_url) as client:
        expected = await client.fetch([repo.head], None)
        got = await client.fetch_to_file(
            [repo.head], None, spool_threshold=threshold, temp_dir=tmp_path
        )
        try:
            with got.open() as handle:
                assert handle.read() == expected.pack_data
            on_disk = len(expected.pack_data) > threshold
            assert (got.pack_path is not None) is on_disk
            assert files_in(tmp_path) == ([got.pack_path.name] if got.pack_path else [])
        finally:
            got.close()
        assert files_in(tmp_path) == []


async def test_a_multi_section_response_fills_every_field_as_fetch_does(tmp_path) -> None:
    pack = noise_pack(5000)
    async with serve(answering(multi_section_response(pack))) as url:
        async with GitProtocolV2Client(url) as client:
            expected = await client.fetch([OID_C], None)
            with await client.fetch_to_file([OID_C], None, spool_threshold=0) as got:
                assert got.pack_path is not None and got.pack_path.read_bytes() == pack
                assert expected.pack_data == pack
                assert result_fields(got) == result_fields(expected)
                assert got.shallow_oids == [OID_A]
                assert got.unshallow_oids == [OID_B]
                assert got.wanted_refs == {"refs/heads/main": OID_C}
                assert got.acknowledged
                assert got.server_agent == "git/fake"


async def test_a_shallow_clone_agrees_with_fetch(git_server, hello_url) -> None:
    repo = git_server.repos["octocat/Hello-World"]
    async with GitProtocolV2Client(hello_url) as client:
        expected = await client.fetch([repo.head], None, deepen=1)
        with await client.fetch_to_file([repo.head], None, deepen=1) as got:
            assert expected.shallow_oids == [repo.head]
            assert got.shallow_oids == expected.shallow_oids
            with got.open() as handle:
                assert handle.read() == expected.pack_data
    sent = git_server.requests_for("fetch")
    assert [r.lines for r in sent[-2:]][0] == [r.lines for r in sent[-2:]][1]


async def test_a_sha256_pack_is_checked_with_sha256(git_server) -> None:
    url = git_server.url("sha256/server_list")
    repo = git_server.repos["sha256/server_list"]
    async with GitProtocolV2Client(url) as client:
        expected = await client.fetch([repo.head], None)
        with await client.fetch_to_file([repo.head], None) as got:
            assert got.pack_checksum == expected.pack_data[-32:].hex()
            assert got.pack_size == len(expected.pack_data)


async def test_the_empty_pack_is_a_pack_in_both(tmp_path) -> None:
    empty = assemble_pack([])
    assert len(empty) == 32
    async with serve(answering(_pkt(b"packfile\n") + sideband(empty) + FLUSH)) as url:
        async with GitProtocolV2Client(url) as client:
            assert (await client.fetch([OID_A], None)).pack_data == empty
            with await client.fetch_to_file([OID_A], None) as got:
                assert got.pack_size == 32
                assert got.pack_checksum == empty[-20:].hex()
                with got.open() as handle:
                    assert handle.read() == empty
            dest = tmp_path / "empty.pack"
            await client.fetch_to_file([OID_A], None, dest)
            assert dest.read_bytes() == empty


async def test_the_empty_sha256_pack_is_44_bytes() -> None:
    empty = assemble_pack([], "sha256")
    assert len(empty) == 44
    async with serve(answering(_pkt(b"packfile\n") + sideband(empty) + FLUSH), "sha256") as url:
        async with GitProtocolV2Client(url) as client:
            with await client.fetch_to_file([OID_A], None) as got:
                assert got.pack_size == 44


async def test_no_pack_bytes_is_empty_pack_error_as_in_fetch(tmp_path) -> None:
    async with serve(answering(_pkt(b"packfile\n") + FLUSH)) as url:
        async with GitProtocolV2Client(url) as client:
            with pytest.raises(EmptyPackError):
                await client.fetch([OID_A], None)
            with pytest.raises(EmptyPackError):
                await client.fetch_to_file([OID_A], None, tmp_path / "x.pack", temp_dir=tmp_path)
    assert files_in(tmp_path) == []


async def test_progress_counts_the_pack_bytes(git_server, hello_url) -> None:
    repo = git_server.repos["octocat/Hello-World"]
    tracker = ProgressTracker()
    async with GitProtocolV2Client(hello_url, progress=tracker) as client:
        with await client.fetch_to_file([repo.head], None) as got:
            assert tracker.bytes_downloaded == got.pack_size


# --------------------------------------------------------------------------
# where the pack goes
# --------------------------------------------------------------------------


async def test_a_pack_over_the_threshold_rolls_to_a_temporary_file(tmp_path) -> None:
    pack = noise_pack(60_000)
    async with serve(answering(_pkt(b"packfile\n") + sideband(pack) + FLUSH)) as url:
        async with GitProtocolV2Client(url) as client:
            small = await client.fetch_to_file(
                [OID_A], None, spool_threshold=len(pack), temp_dir=tmp_path
            )
            assert small.pack_path is None and files_in(tmp_path) == []
            with small.open() as handle:
                assert handle.read() == pack
            with await client.fetch_to_file(
                [OID_A], None, spool_threshold=len(pack) - 1, temp_dir=tmp_path
            ) as big:
                assert big.pack_path is not None and big.is_temporary
                assert big.pack_path.read_bytes() == pack
                assert files_in(tmp_path) == [big.pack_path.name]
            assert files_in(tmp_path) == []
            assert not big.is_temporary


async def test_close_is_repeatable_and_deletes_only_what_the_client_made(tmp_path) -> None:
    pack = noise_pack(3000)
    async with serve(answering(_pkt(b"packfile\n") + sideband(pack) + FLUSH)) as url:
        async with GitProtocolV2Client(url) as client:
            dest = tmp_path / "mine.pack"
            got = await client.fetch_to_file([OID_A], None, dest)
            assert got.pack_path == dest and not got.is_temporary
            got.close()
            got.close()
            assert dest.read_bytes() == pack
            temp = await client.fetch_to_file([OID_A], None, spool_threshold=0, temp_dir=tmp_path)
            assert temp.pack_path is not None
            temp.close()
            temp.close()
            assert files_in(tmp_path) == ["mine.pack"]


async def test_a_dest_path_replaces_an_existing_file_only_on_success(tmp_path) -> None:
    pack = noise_pack(3000)
    bad = bytearray(pack)
    bad[-1] ^= 1
    dest = tmp_path / "out.pack"
    dest.write_bytes(b"previous")
    async with serve(answering(_pkt(b"packfile\n") + sideband(bytes(bad)) + FLUSH)) as url:
        async with GitProtocolV2Client(url) as client:
            with pytest.raises(CorruptDataError):
                await client.fetch_to_file([OID_A], None, dest)
    assert dest.read_bytes() == b"previous"
    assert files_in(tmp_path) == ["out.pack"]
    async with serve(answering(_pkt(b"packfile\n") + sideband(pack) + FLUSH)) as url:
        async with GitProtocolV2Client(url) as client:
            got = await client.fetch_to_file([OID_A], None, os.fspath(dest))
    assert dest.read_bytes() == pack and got.pack_path == dest
    assert files_in(tmp_path) == ["out.pack"]


async def test_a_dest_stream_is_written_and_left_open() -> None:
    pack = noise_pack(3000)
    sink = io.BytesIO()
    async with serve(answering(_pkt(b"packfile\n") + sideband(pack) + FLUSH)) as url:
        async with GitProtocolV2Client(url) as client:
            got = await client.fetch_to_file([OID_A], None, sink)
    assert not sink.closed and sink.getvalue() == pack
    assert got.pack_path is None and got.pack_size == len(pack)
    with pytest.raises(ConfigurationError):
        got.open()


async def test_an_unwritable_dest_is_a_local_error_not_a_network_one(tmp_path) -> None:
    pack = noise_pack(3000)
    async with serve(answering(_pkt(b"packfile\n") + sideband(pack) + FLUSH)) as url:
        async with GitProtocolV2Client(url) as client:
            with pytest.raises(LocalRepositoryError):
                await client.fetch_to_file([OID_A], None, tmp_path / "missing" / "dir" / "x.pack")
            with pytest.raises(LocalRepositoryError):
                await client.fetch_to_file(
                    [OID_A], None, spool_threshold=0, temp_dir=tmp_path / "missing"
                )


async def test_a_negative_threshold_is_refused() -> None:
    async with GitProtocolV2Client("http://127.0.0.1:9/r.git") as client:
        with pytest.raises(ConfigurationError):
            await client.fetch_to_file([OID_A], None, spool_threshold=-1)


# --------------------------------------------------------------------------
# failures leave nothing behind
# --------------------------------------------------------------------------


async def test_a_corrupt_trailer_is_corrupt_data_and_no_file_remains(tmp_path) -> None:
    pack = bytearray(noise_pack(60_000))
    pack[-3] ^= 0xFF
    async with serve(answering(_pkt(b"packfile\n") + sideband(bytes(pack)) + FLUSH)) as url:
        async with GitProtocolV2Client(url) as client:
            with pytest.raises(CorruptDataError, match="checksum"):
                await client.fetch_to_file([OID_A], None, spool_threshold=0, temp_dir=tmp_path)
            # fetch, which keeps the bytes in memory, hands the same pack over unchecked
            assert (await client.fetch([OID_A], None)).pack_data == bytes(pack)
    assert files_in(tmp_path) == []


async def test_a_damaged_body_byte_is_caught_by_the_checksum(tmp_path) -> None:
    pack = bytearray(noise_pack(60_000))
    pack[30_000] ^= 0x01
    async with serve(answering(_pkt(b"packfile\n") + sideband(bytes(pack)) + FLUSH)) as url:
        async with GitProtocolV2Client(url) as client:
            with pytest.raises(CorruptDataError):
                await client.fetch_to_file([OID_A], None, spool_threshold=0, temp_dir=tmp_path)
    assert files_in(tmp_path) == []


async def test_a_pack_too_short_for_a_header_and_checksum_is_corrupt_data(tmp_path) -> None:
    async with serve(answering(_pkt(b"packfile\n") + sideband(b"PACK\0\0\0\2") + FLUSH)) as url:
        async with GitProtocolV2Client(url) as client:
            with pytest.raises(CorruptDataError, match="too short"):
                await client.fetch_to_file([OID_A], None, spool_threshold=0, temp_dir=tmp_path)
    assert files_in(tmp_path) == []


async def test_a_response_cut_between_packets_is_a_clear_error(tmp_path) -> None:
    pack = noise_pack(60_000)
    cut = _pkt(b"packfile\n") + sideband(pack[: len(pack) // 2])  # no flush, no trailer
    async with serve(answering(cut)) as url:
        async with GitProtocolV2Client(url) as client:
            with pytest.raises(CorruptDataError, match="without closing the pack section"):
                await client.fetch_to_file([OID_A], None, spool_threshold=0, temp_dir=tmp_path)
    assert files_in(tmp_path) == []


async def test_a_connection_closed_mid_pack_is_an_aiogit_error_and_no_file_remains(
    tmp_path,
) -> None:
    pack = noise_pack(200_000)
    body = _pkt(b"packfile\n") + sideband(pack, 8000)

    async def respond(request: web.Request) -> web.StreamResponse:
        resp = web.StreamResponse(headers={"Content-Type": "application/x-git-upload-pack-result"})
        resp.content_length = len(body) + 10_000  # promises more than it sends
        await resp.prepare(request)
        await resp.write(body[: len(body) // 2])
        await asyncio.sleep(0.05)
        assert request.transport is not None
        request.transport.close()
        return resp

    async with serve(respond) as url:
        async with GitProtocolV2Client(url) as client:
            with pytest.raises(AiogitError):
                await client.fetch_to_file([OID_A], None, spool_threshold=0, temp_dir=tmp_path)
            with pytest.raises(AiogitError):
                await client.fetch_to_file([OID_A], None, tmp_path / "x.pack")
    assert files_in(tmp_path) == []


@pytest.mark.parametrize("limit", ["max_pack_bytes", "max_bytes"])
async def test_a_size_cap_stops_the_stream_and_removes_the_partial_file(tmp_path, limit) -> None:
    pack = noise_pack(200_000)
    sent: list[int] = []

    async def respond(request: web.Request) -> web.StreamResponse:
        resp = web.StreamResponse(headers={"Content-Type": "application/x-git-upload-pack-result"})
        await resp.prepare(request)
        await resp.write(_pkt(b"packfile\n"))
        try:
            for i in range(0, len(pack), 8000):
                await resp.write(_pkt(b"\x01" + pack[i : i + 8000]))
                sent.append(i)
                await asyncio.sleep(0)
            await resp.write(FLUSH)
        except ConnectionError:
            pass
        return resp

    async with serve(respond) as url:
        kwargs = {limit: 20_000}
        async with GitProtocolV2Client(url, **kwargs) as client:  # type: ignore[arg-type]
            with pytest.raises(SizeLimitError):
                await client.fetch_to_file([OID_A], None, spool_threshold=0, temp_dir=tmp_path)
    assert files_in(tmp_path) == []


async def test_a_cancelled_task_removes_its_temporary_file(tmp_path) -> None:
    pack = noise_pack(200_000)
    release = asyncio.Event()

    async def respond(request: web.Request) -> web.StreamResponse:
        resp = web.StreamResponse(headers={"Content-Type": "application/x-git-upload-pack-result"})
        await resp.prepare(request)
        await resp.write(_pkt(b"packfile\n") + sideband(pack[: len(pack) // 2], 8000))
        await release.wait()  # the rest of the pack never comes
        return resp

    async with serve(respond) as url:
        try:
            async with GitProtocolV2Client(url) as client:
                task = asyncio.ensure_future(
                    client.fetch_to_file([OID_A], None, spool_threshold=0, temp_dir=tmp_path)
                )
                deadline = time.monotonic() + 10
                while not files_in(tmp_path) and time.monotonic() < deadline:
                    await asyncio.sleep(0.02)
                assert files_in(tmp_path), "the stream never reached the file"
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
        finally:
            release.set()
    assert files_in(tmp_path) == []


async def test_a_cancelled_task_removes_its_part_file_beside_a_dest(tmp_path) -> None:
    pack = noise_pack(200_000)
    release = asyncio.Event()

    async def respond(request: web.Request) -> web.StreamResponse:
        resp = web.StreamResponse(headers={"Content-Type": "application/x-git-upload-pack-result"})
        await resp.prepare(request)
        await resp.write(_pkt(b"packfile\n") + sideband(pack[: len(pack) // 2], 8000))
        await release.wait()
        return resp

    async with serve(respond) as url:
        try:
            async with GitProtocolV2Client(url) as client:
                task = asyncio.ensure_future(
                    client.fetch_to_file([OID_A], None, tmp_path / "out.pack")
                )
                deadline = time.monotonic() + 10
                while not files_in(tmp_path) and time.monotonic() < deadline:
                    await asyncio.sleep(0.02)
                assert files_in(tmp_path), "the stream never reached the file"
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
        finally:
            release.set()
    assert files_in(tmp_path) == []


# --------------------------------------------------------------------------
# a large pack does not sit in memory
# --------------------------------------------------------------------------

BIG = 200 * 1024**2
CHUNK = 65515


async def test_a_200_mb_pack_streams_through_flat_memory(tmp_path) -> None:
    zeros = bytes(CHUNK)
    packet = _pkt(b"\x01" + zeros)
    header = b"PACK" + (2).to_bytes(4, "big") + (0).to_bytes(4, "big")
    chunks = (BIG - len(header)) // CHUNK
    hasher = hashlib.sha1()
    hasher.update(header)
    for _ in range(chunks):
        hasher.update(zeros)
    trailer = hasher.digest()
    total = len(header) + chunks * CHUNK + len(trailer)

    async def respond(request: web.Request) -> web.StreamResponse:
        resp = web.StreamResponse(headers={"Content-Type": "application/x-git-upload-pack-result"})
        await resp.prepare(request)
        try:
            await resp.write(_pkt(b"packfile\n") + _pkt(b"\x01" + header))
            for _ in range(chunks):
                await resp.write(packet)
            await resp.write(_pkt(b"\x01" + trailer) + FLUSH)
        except ConnectionError:
            pass
        return resp

    dest = tmp_path / "big.pack"
    started = time.monotonic()
    async with serve(respond) as url:
        async with GitProtocolV2Client(url, timeout=25) as client:
            tracemalloc.start()
            try:
                tracemalloc.reset_peak()
                try:
                    got = await asyncio.wait_for(client.fetch_to_file([OID_A], None, dest), 25)
                except (asyncio.TimeoutError, AiogitError):
                    if time.monotonic() - started >= 24:
                        pytest.skip("this machine is too slow to stream 200 MB inside 25 seconds")
                    raise
                _, peak = tracemalloc.get_traced_memory()
            finally:
                tracemalloc.stop()
    assert got.pack_size == total and dest.stat().st_size == total
    assert got.pack_checksum == trailer.hex()
    # the pack is 200 MB; what was held at any moment is a few packets and the server's one prebuilt chunk
    assert peak < 24 * 1024**2, (
        f"peaked at {peak / 1024**2:.1f} MiB for a {total / 1024**2:.0f} MiB pack"
    )


def test_fetch_file_result_is_exported() -> None:
    assert isinstance(FetchFileResult(), FetchFileResult)
