"""Reads that used to be unbounded: HEAD in a fetch, the tag record, the CLI's own file reads, the v1 ref
advertisement and the files of ``aiogit.core.objects.pack``.

A local file over its limit is :class:`CorruptDataError` and is not read; a server's answer over its limit is
:class:`SizeLimitError` while it is being read. Pack files are not capped by default.
"""

from __future__ import annotations

import io
import pathlib

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer
from packfab import pack_of

from aiogit import GitHTTPClient, PackFile, PackIndex, SizeLimitError, cli
from aiogit.core.objects import pack as packmod
from aiogit.core.protocol.pkt_line import FLUSH_PKT, encode_pkt
from aiogit.core.repository import boundedread, incremental
from aiogit.core.repository.fetch import NativePackStore
from aiogit.errors import CorruptDataError

OID = "a" * 40


def _git_dir(tmp_path: pathlib.Path) -> pathlib.Path:
    git_dir = tmp_path / ".git"
    (git_dir / "refs" / "heads").mkdir(parents=True)
    (git_dir / "objects" / "pack").mkdir(parents=True)
    (git_dir / "HEAD").write_text("ref: refs/heads/main\n")
    return git_dir


async def _run(*argv: str) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    return await cli.run(list(argv), out, err), out.getvalue(), err.getvalue()


# --------------------------------------------------------------------------
# HEAD in a fetch, the tag record
# --------------------------------------------------------------------------


def test_current_branch_reads_head_up_to_4_KiB(tmp_path) -> None:
    git_dir = _git_dir(tmp_path)
    assert incremental.current_branch(git_dir) == "main"
    (git_dir / "HEAD").write_bytes(b"ref: refs/heads/" + b"x" * 10_000)
    with pytest.raises(CorruptDataError, match="4096"):
        incremental.current_branch(git_dir)
    (git_dir / "HEAD").unlink()
    assert incremental.current_branch(git_dir) is None


def test_the_tag_record_has_a_size_ceiling(tmp_path, monkeypatch) -> None:
    from aiogit import ops

    git_dir = _git_dir(tmp_path)
    ops._write_tag_record(git_dir, "origin", {"refs/tags/v1": OID, "refs/tags/v2": OID})
    assert ops._read_tag_record(git_dir, "origin") == {"refs/tags/v1": OID, "refs/tags/v2": OID}
    monkeypatch.setattr(ops, "MAX_TAG_RECORD_BYTES", 40)
    with pytest.raises(CorruptDataError, match="origin"):
        ops._read_tag_record(git_dir, "origin")
    assert boundedread.MAX_TAG_RECORD_BYTES == 256 * 1024**2


def test_read_bounded_bytes_refuses_by_size_without_opening(tmp_path, monkeypatch) -> None:
    path = tmp_path / "f"
    path.write_bytes(b"x" * 100)
    assert boundedread.read_bounded_bytes(path, 100) == b"x" * 100
    opened: list[object] = []
    real = pathlib.Path.open
    monkeypatch.setattr(
        pathlib.Path, "open", lambda self, *a, **kw: opened.append(self) or real(self, *a, **kw)
    )
    with pytest.raises(CorruptDataError, match="99 bytes"):
        boundedread.read_bounded_bytes(path, 99)
    assert opened == []


# --------------------------------------------------------------------------
# the CLI's own reads
# --------------------------------------------------------------------------


async def test_info_on_a_huge_head_exits_with_the_local_code_instead_of_reading_it(
    tmp_path,
) -> None:
    git_dir = _git_dir(tmp_path)
    (git_dir / "HEAD").write_bytes(b"ref: refs/heads/" + b"x" * 10_000)
    code, _out, err = await _run("info", str(tmp_path))
    assert code == cli.EXIT_LOCAL and "HEAD" in err and "4096" in err


async def test_info_bounds_packed_refs_and_shallow(tmp_path, monkeypatch) -> None:
    git_dir = _git_dir(tmp_path)
    (git_dir / "packed-refs").write_text(f"{OID} refs/heads/main\n" * 3)
    code, out, _err = await _run("info", str(tmp_path))
    assert code == cli.EXIT_OK and OID in out
    monkeypatch.setattr(cli, "MAX_PACKED_REFS_BYTES", 20)
    code, _out, err = await _run("info", str(tmp_path))
    assert code == cli.EXIT_LOCAL and "packed-refs" in err
    monkeypatch.undo()

    (git_dir / "packed-refs").unlink()
    (git_dir / "shallow").write_text(OID + "\n")
    monkeypatch.setattr(cli, "MAX_SHALLOW_BYTES", 5)
    code, _out, err = await _run("info", str(tmp_path))
    assert code == cli.EXIT_LOCAL and "shallow" in err


# --------------------------------------------------------------------------
# GitHTTPClient.ls_refs
# --------------------------------------------------------------------------


def _advertisement(lines: list[bytes]) -> bytes:
    body = encode_pkt(b"# service=git-upload-pack\n") + FLUSH_PKT
    for i, line in enumerate(lines):
        body += encode_pkt(line + (b"\0agent=x\n" if i == 0 else b"\n"))
    return body + FLUSH_PKT


async def _serving(lines: list[bytes]) -> TestServer:
    async def handler(request: web.Request) -> web.Response:
        return web.Response(
            body=_advertisement(lines), content_type="application/x-git-upload-pack-advertisement"
        )

    app = web.Application()
    app.router.add_route("*", "/{tail:.*}", handler)
    server = TestServer(app)
    await server.start_server()
    return server


def _ref(i: int, name: str | None = None) -> bytes:
    return f"{OID} {name or f'refs/heads/b{i}'}".encode()


async def test_v1_ls_refs_stops_at_max_refs() -> None:
    server = await _serving([_ref(i) for i in range(50)])
    try:
        client = GitHTTPClient(f"http://{server.host}:{server.port}/r.git")
        assert len(await client.ls_refs()) == 50
        with pytest.raises(SizeLimitError, match="refs"):
            await client.ls_refs(max_refs=10)
        assert len(await client.ls_refs(max_refs=None)) == 50
    finally:
        await server.close()


async def test_v1_ls_refs_refuses_a_long_line_and_a_large_answer() -> None:
    server = await _serving([_ref(0), _ref(1, "refs/heads/" + "x" * 20_000)])
    try:
        client = GitHTTPClient(f"http://{server.host}:{server.port}/r.git")
        with pytest.raises(SizeLimitError, match="line"):
            await client.ls_refs()
        assert len(await client.ls_refs(max_line_bytes=None)) == 2
        with pytest.raises(SizeLimitError, match="bytes"):
            await client.ls_refs(max_line_bytes=None, max_response_bytes=1000)
    finally:
        await server.close()


# --------------------------------------------------------------------------
# pack.py
# --------------------------------------------------------------------------


def _stored(tmp_path: pathlib.Path) -> tuple[pathlib.Path, pathlib.Path]:
    git_dir = _git_dir(tmp_path)
    return NativePackStore(git_dir / "objects" / "pack").save(
        pack_of([("blob", b"one\n"), ("blob", b"two\n")])
    )


def test_a_pack_index_over_its_ceiling_is_refused_unread(tmp_path) -> None:
    _pack, idx = _stored(tmp_path)
    assert len(PackIndex(idx)) == 2
    with pytest.raises(CorruptDataError, match="idx"):
        PackIndex(idx, max_bytes=idx.stat().st_size - 1)
    assert len(PackIndex(idx, max_bytes=idx.stat().st_size)) == 2
    assert len(PackIndex(idx, max_bytes=None)) == 2
    assert packmod.MAX_IDX_BYTES == 2 * 1024**3


def test_a_pack_file_has_no_ceiling_unless_one_is_given(tmp_path) -> None:
    pack, _idx = _stored(tmp_path)
    size = pack.stat().st_size
    assert PackFile(pack).num_objects == 2
    with pytest.raises(CorruptDataError, match="pack-"):
        PackFile(pack, max_pack_bytes=size - 1)
    assert PackFile(pack, max_pack_bytes=size).num_objects == 2
    # the index limit is the index's alone: a tiny one refuses the idx, not the pack
    with pytest.raises(CorruptDataError, match="idx"):
        PackFile(pack, max_idx_bytes=10)
