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


def test_there_is_no_inflation_cap_unless_one_is_given() -> None:
    from aiogit.core.repository.fetch import DEFAULT_MAX_INFLATED_BYTES

    pack = _inflating_blob(4_000_000)
    assert DEFAULT_MAX_INFLATED_BYTES is None
    assert build_pack_index(pack)[:4] == b"\xfftOc"
    assert len(ObjectSet.from_packs([_bomb(12)]).objects) == 13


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


# --------------------------------------------------------------------------
# bounded buffers: the pack, ls-refs, bundle lists, pkt-lines, refs on disk
# --------------------------------------------------------------------------


from aiohttp import web  # noqa: E402
from aiohttp.test_utils import TestServer  # noqa: E402
from test_hardening import FakeStream  # noqa: E402

from aiogit.core.protocol import bundle as bundle_module  # noqa: E402
from aiogit.core.protocol.bundle import (  # noqa: E402
    fetch_bundle,
    list_bundles,
    parse_bundle_list,
    parse_bundle_list_file,
)
from aiogit.core.protocol.pkt_line import (  # noqa: E402
    FLUSH_PKT,
    MAX_pkt_LINE,
    PktLineReader,
    encode_pkt,
)
from aiogit.core.protocol.upload_pack import FetchResult, GitProtocolV2Client  # noqa: E402

OID = "a" * 40


def _pack_stream(chunks: int, size: int = 1000) -> bytes:
    body = encode_pkt(b"packfile\n")
    for _ in range(chunks):
        body += encode_pkt(b"\x01" + b"x" * size)
    return body + FLUSH_PKT


async def _read_pack(client: GitProtocolV2Client, data: bytes) -> FetchResult:
    result = FetchResult()
    reader = PktLineReader(FakeStream(data))
    await reader.read()  # the "packfile" header line
    await client._read_packfile(reader, result)
    return result


async def test_a_pack_over_the_ceiling_is_refused_even_with_no_max_bytes() -> None:
    client = GitProtocolV2Client("http://127.0.0.1:9/none", max_pack_bytes=5000)
    assert client.max_bytes is None
    with pytest.raises(SizeLimitError, match="max_pack_bytes"):
        await _read_pack(client, _pack_stream(10))
    assert len((await _read_pack(client, _pack_stream(4))).pack_data) == 4000


async def test_there_is_no_pack_ceiling_by_default() -> None:
    # no ceiling unless asked for: a 25 GiB pack must stay possible
    default = GitProtocolV2Client("http://127.0.0.1:9/none")
    assert default.max_pack_bytes is None and default.max_bytes is None
    assert len((await _read_pack(default, _pack_stream(10))).pack_data) == 10_000


def _pkt_bytes(length_field: int, payload: bytes = b"") -> bytes:
    return f"{length_field:04x}".encode() + payload


async def test_a_pkt_line_longer_than_65520_is_refused_and_65520_is_not() -> None:
    biggest = PktLineReader(FakeStream(_pkt_bytes(MAX_pkt_LINE, b"x" * (MAX_pkt_LINE - 4))))
    await biggest.read()
    assert len(biggest.last_payload) == MAX_pkt_LINE - 4
    for length in (MAX_pkt_LINE + 1, 0xFFFF):
        with pytest.raises(CorruptDataError, match="length"):
            await PktLineReader(FakeStream(_pkt_bytes(length, b"x" * 70_000))).read()


class _Server:
    """A loopback server whose ``ls-refs`` and ``bundle-uri`` answers are whatever the test sets."""

    def __init__(self, answer: list[bytes], download: bytes = b"") -> None:
        self.answer = answer
        self.download = download

    async def info_refs(self, request: web.Request) -> web.Response:
        body = encode_pkt(b"version 2\n") + encode_pkt(b"agent=test\n")
        body += encode_pkt(b"ls-refs\n") + encode_pkt(b"bundle-uri\n")
        body += encode_pkt(b"fetch=shallow\n") + encode_pkt(b"object-format=sha1\n") + FLUSH_PKT
        return web.Response(body=body, content_type="application/x-git-upload-pack-advertisement")

    async def upload_pack(self, request: web.Request) -> web.Response:
        await request.read()
        body = b"".join(encode_pkt(line) for line in self.answer) + FLUSH_PKT
        return web.Response(body=body, content_type="application/x-git-upload-pack-result")

    async def file(self, request: web.Request) -> web.Response:
        return web.Response(body=self.download)


async def _serve(server: _Server) -> TestServer:
    app = web.Application()
    app.router.add_get("/r.git/info/refs", server.info_refs)
    app.router.add_post("/r.git/git-upload-pack", server.upload_pack)
    app.router.add_get("/file", server.file)
    test_server = TestServer(app)
    await test_server.start_server()
    return test_server


def _url(test_server: TestServer, path: str = "r") -> str:
    return f"http://{test_server.host}:{test_server.port}/{path}"


def _ref_line(i: int, name: str | None = None) -> bytes:
    return f"{OID} {name or f'refs/heads/b{i}'}\n".encode()


async def test_ls_refs_stops_at_max_refs() -> None:
    test_server = await _serve(_Server([_ref_line(i) for i in range(50)]))
    try:
        client = GitProtocolV2Client(_url(test_server))
        assert len(await client.ls_refs()) == 50
        with pytest.raises(SizeLimitError, match="refs"):
            await client.ls_refs(max_refs=10)
        assert len(await client.ls_refs(max_refs=None)) == 50
    finally:
        await test_server.close()


async def test_ls_refs_refuses_a_long_line_and_a_large_answer() -> None:
    long_name = "refs/heads/" + "x" * 20_000
    test_server = await _serve(_Server([_ref_line(0), _ref_line(1, long_name)]))
    try:
        client = GitProtocolV2Client(_url(test_server))
        with pytest.raises(SizeLimitError, match="line"):
            await client.ls_refs()
        assert len(await client.ls_refs(max_line_bytes=None)) == 2
        with pytest.raises(SizeLimitError, match="bytes"):
            await client.ls_refs(max_line_bytes=None, max_response_bytes=1000)
    finally:
        await test_server.close()


async def test_list_bundles_stops_at_its_bounds() -> None:
    lines = [b"bundle.version=1\n"] + [
        f"bundle.b{i}.uri=http://h/{i}\n".encode() for i in range(40)
    ]
    test_server = await _serve(_Server(lines))
    try:
        client = GitProtocolV2Client(_url(test_server))
        assert len((await list_bundles(client)).bundles) == 40
        with pytest.raises(SizeLimitError, match="lines"):
            await list_bundles(client, max_lines=10)
        with pytest.raises(SizeLimitError, match="bytes"):
            await list_bundles(client, max_response_bytes=100)
        with pytest.raises(SizeLimitError, match="line"):
            await list_bundles(client, max_line_bytes=10)
    finally:
        await test_server.close()


def test_bundle_list_parsing_is_bounded() -> None:
    text = '[bundle]\n\tversion = 1\n[bundle "a"]\n\turi = https://h/a.bundle\n'
    assert len(parse_bundle_list_file(text, "https://h/list").bundles) == 1
    with pytest.raises(SizeLimitError, match="lines"):
        parse_bundle_list_file(text, "https://h/list", max_lines=2)
    with pytest.raises(SizeLimitError, match="bytes"):
        parse_bundle_list_file(text, "https://h/list", max_text_bytes=10)
    with pytest.raises(SizeLimitError, match="line"):
        parse_bundle_list_file("[bundle]\n" + "k = " + "v" * 20_000, "https://h/list")
    with pytest.raises(SizeLimitError, match="lines"):
        parse_bundle_list(["bundle.version=1"] * 5, max_lines=3)
    with pytest.raises(SizeLimitError, match="line"):
        parse_bundle_list(["bundle.x=" + "v" * 20_000])


async def test_a_bundle_download_has_a_ceiling_of_its_own() -> None:
    body = b"# v2 git bundle\n\n" + b"PACK" + b"\0" * 5000
    test_server = await _serve(_Server([], download=body))
    try:
        uri = _url(test_server, "file")
        with pytest.raises(SizeLimitError):
            await fetch_bundle(uri, max_download_bytes=1000)
        assert (await fetch_bundle(uri, max_download_bytes=None)).pack_data.startswith(b"PACK")
        assert (await fetch_bundle(uri)).pack_data.startswith(b"PACK")
    finally:
        await test_server.close()
    assert bundle_module.DEFAULT_MAX_DOWNLOAD_BYTES is None


def _repo(tmp_path):
    git_dir = tmp_path / ".git"
    (git_dir / "refs" / "heads").mkdir(parents=True)
    (git_dir / "HEAD").write_text("ref: refs/heads/main\n")
    return git_dir


def test_a_loose_ref_and_head_are_read_up_to_4_KiB(tmp_path) -> None:
    from aiogit.core.repository.refs import list_refs

    git_dir = _repo(tmp_path)
    (git_dir / "refs" / "heads" / "main").write_text(OID + "\n")
    assert list_refs(git_dir) == {"refs/heads/main": OID}
    (git_dir / "refs" / "heads" / "big").write_bytes(OID.encode() + b" " * 5000)
    with pytest.raises(CorruptDataError, match="4096"):
        list_refs(git_dir)


async def test_a_huge_head_is_corrupt_data_not_a_crash(tmp_path) -> None:
    from aiogit.core.repository.checkout import WorkingDirectoryChecker
    from aiogit.core.repository.refs import resolve_rev

    git_dir = _repo(tmp_path)
    (git_dir / "HEAD").write_bytes(b"ref: refs/heads/" + b"x" * 10_000)
    with pytest.raises(CorruptDataError):
        await WorkingDirectoryChecker(git_dir).get_current_commit()
    with pytest.raises(CorruptDataError):
        await resolve_rev(git_dir, "HEAD")


def test_packed_refs_and_shallow_have_a_size_ceiling(tmp_path, monkeypatch) -> None:
    from aiogit.core.repository import boundedread, graph, refs
    from aiogit.core.repository.refs import list_refs

    git_dir = _repo(tmp_path)
    (git_dir / "packed-refs").write_text(f"{OID} refs/heads/main\n" * 3)
    assert len(list_refs(git_dir)) == 1
    monkeypatch.setattr(refs, "MAX_PACKED_REFS_BYTES", 50)
    with pytest.raises(CorruptDataError, match="packed-refs"):
        list_refs(git_dir)

    (git_dir / "shallow").write_text(OID + "\n" * 10)
    assert graph.read_shallow(git_dir) == {OID}
    monkeypatch.setattr(graph, "MAX_SHALLOW_BYTES", 5)
    with pytest.raises(CorruptDataError, match="shallow"):
        graph.read_shallow(git_dir)
    assert boundedread.MAX_PACKED_REFS_BYTES == 64 * 1024**2
    assert boundedread.MAX_REF_FILE_BYTES == 4096


async def test_a_flood_of_shallow_lines_is_refused(monkeypatch) -> None:
    from aiogit.core.protocol import upload_pack

    monkeypatch.setattr(upload_pack, "MAX_SECTION_LINES", 3)
    client = GitProtocolV2Client("http://127.0.0.1:9/none")
    body = encode_pkt(b"shallow-info\n") + b"".join(
        encode_pkt(f"shallow {OID}\n".encode()) for _ in range(10)
    )
    with pytest.raises(SizeLimitError, match="shallow-info"):
        await client._read_response(PktLineReader(FakeStream(body + FLUSH_PKT)), FetchResult())
