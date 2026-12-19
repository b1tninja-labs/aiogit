"""The fetch client refuses an unadvertised filter and enforces a byte cap.

A loopback aiohttp server plays the remote with canned responses, so nothing here touches a real host.
"""

from __future__ import annotations

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from aiogit import AiogitError, FilterNotSupportedError, SizeLimitError
from aiogit.core.protocol.pkt_line import FLUSH_PKT, encode_pkt
from aiogit.core.protocol.upload_pack import GitProtocolV2Client
from aiogit.core.repository.fetch import fetch_missing_blobs, fetch_pack
from aiogit.core.repository.fetch import ObjectSet

OID = "a" * 40


def _advert(fetch_features: str) -> bytes:
    body = encode_pkt(b"version 2\n") + encode_pkt(b"agent=test\n")
    body += encode_pkt(f"fetch={fetch_features}\n".encode()) + encode_pkt(b"object-format=sha1\n")
    return body + FLUSH_PKT


def _pack_response(chunks: list[bytes]) -> bytes:
    body = encode_pkt(b"packfile\n")
    for chunk in chunks:
        body += encode_pkt(b"\x01" + chunk)
    return body + FLUSH_PKT


class _Remote:
    """A canned server: its advertisement, its pack reply, and every request body it saw."""

    def __init__(self, fetch_features: str, chunks: list[bytes]) -> None:
        self.fetch_features = fetch_features
        self.chunks = chunks
        self.requests: list[bytes] = []

    async def info_refs(self, request: web.Request) -> web.Response:
        return web.Response(
            body=_advert(self.fetch_features),
            content_type="application/x-git-upload-pack-advertisement",
        )

    async def upload_pack(self, request: web.Request) -> web.Response:
        self.requests.append(await request.read())
        return web.Response(
            body=_pack_response(self.chunks), content_type="application/x-git-upload-pack-result"
        )


async def _serve(remote: _Remote) -> TestServer:
    app = web.Application()
    app.router.add_get("/r.git/info/refs", remote.info_refs)
    app.router.add_post("/r.git/git-upload-pack", remote.upload_pack)
    server = TestServer(app)
    await server.start_server()
    return server


def _url(server: TestServer) -> str:
    return f"http://{server.host}:{server.port}/r"


async def test_a_filter_the_server_does_not_advertise_raises_before_any_pack_is_requested() -> None:
    remote = _Remote("shallow", [b"PACK" + b"x" * 100])
    server = await _serve(remote)
    try:
        client = GitProtocolV2Client(_url(server))
        with pytest.raises(FilterNotSupportedError, match="filter"):
            await client.fetch(want_oids=[OID], filter_spec="blob:none")
    finally:
        await server.close()
    assert remote.requests == []


async def test_a_listed_filter_is_sent_and_a_feature_that_only_contains_the_word_is_not_one() -> (
    None
):
    remote = _Remote("shallow filter", [b"PACK" + b"x" * 100])
    server = await _serve(remote)
    try:
        result = await GitProtocolV2Client(_url(server)).fetch(
            want_oids=[OID], filter_spec="blob:none"
        )
    finally:
        await server.close()
    assert result.pack_data.startswith(b"PACK")
    assert b"filter blob:none" in remote.requests[0]
    lookalike = _Remote("shallow filterable", [b"PACK"])
    server = await _serve(lookalike)
    try:
        with pytest.raises(FilterNotSupportedError):
            await GitProtocolV2Client(_url(server)).fetch(want_oids=[OID], filter_spec="blob:none")
    finally:
        await server.close()


async def test_require_filter_false_keeps_the_old_fallback_and_sends_no_filter_line() -> None:
    remote = _Remote("shallow", [b"PACK" + b"x" * 100])
    server = await _serve(remote)
    try:
        client = GitProtocolV2Client(_url(server), require_filter=False)
        result = await client.fetch(want_oids=[OID], filter_spec="blob:none")
    finally:
        await server.close()
    assert result.pack_data
    assert b"filter" not in remote.requests[0]


async def test_a_fetch_without_a_filter_needs_no_filter_feature() -> None:
    remote = _Remote("shallow", [b"PACK" + b"x" * 10])
    server = await _serve(remote)
    try:
        result = await GitProtocolV2Client(_url(server)).fetch(want_oids=[OID])
    finally:
        await server.close()
    assert result.pack_data


async def test_max_bytes_aborts_as_soon_as_the_total_passes_the_limit() -> None:
    chunks = [b"x" * 1000 for _ in range(10)]
    remote = _Remote("shallow filter", chunks)
    server = await _serve(remote)
    try:
        client = GitProtocolV2Client(_url(server), max_bytes=2500)
        with pytest.raises(SizeLimitError, match="2500") as caught:
            await client.fetch(want_oids=[OID])
    finally:
        await server.close()
    assert client.received == 3000  # stopped on the third chunk, not after all ten
    assert isinstance(caught.value, AiogitError)


async def test_a_pack_exactly_at_the_limit_passes_and_the_total_carries_over_to_the_next_fetch() -> (
    None
):
    chunks = [b"x" * 1000 for _ in range(2)]
    remote = _Remote("shallow filter", chunks)
    server = await _serve(remote)
    try:
        client = GitProtocolV2Client(_url(server), max_bytes=3000)
        first = await client.fetch(want_oids=[OID])
        assert len(first.pack_data) == 2000
        with pytest.raises(SizeLimitError):
            await client.fetch(want_oids=[OID])  # 2000 + 2000 > 3000
    finally:
        await server.close()


async def test_max_bytes_and_require_filter_pass_through_fetch_pack() -> None:
    remote = _Remote("shallow", [b"x" * 100])
    server = await _serve(remote)
    try:
        with pytest.raises(FilterNotSupportedError):
            await fetch_pack(_url(server), [OID], filter_spec="blob:none")
        with pytest.raises(SizeLimitError):
            await fetch_pack(_url(server), [OID], max_bytes=50)
        result = await fetch_pack(
            _url(server), [OID], filter_spec="blob:none", require_filter=False, max_bytes=500
        )
        assert result.pack_data
    finally:
        await server.close()


async def test_a_spent_budget_is_not_swallowed_by_the_blob_fetch_that_skips_failed_chunks() -> None:
    remote = _Remote("shallow filter", [b"x" * 1000])
    server = await _serve(remote)
    try:
        with pytest.raises(SizeLimitError):
            await fetch_missing_blobs(
                _url(server), needed={OID}, have=ObjectSet.from_packs([]), max_bytes=10
            )
        with pytest.raises(FilterNotSupportedError):
            remote.fetch_features = "shallow"
            await fetch_missing_blobs(
                _url(server), needed={OID}, have=ObjectSet.from_packs([]), filter_spec="blob:none"
            )
    finally:
        await server.close()


async def _clone_refs(monkeypatch: pytest.MonkeyPatch) -> None:
    from aiogit import ops

    async def refs(*args: object, **kwargs: object) -> dict[str, str]:
        return {"HEAD": OID, "refs/heads/main": OID}

    monkeypatch.setattr(ops, "ls_remote_or_raise", refs)


async def test_clone_reports_an_unadvertised_filter_by_kind_and_requests_no_pack(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from aiogit import ops

    await _clone_refs(monkeypatch)
    remote = _Remote("shallow", [b"PACK" + b"x" * 100])
    server = await _serve(remote)
    try:
        result = await ops.clone(
            _url(server), tmp_path / "c", filter_spec="blob:none", checkout=False
        )
        assert not result.success and result.error_kind == "filter-unsupported"
        assert isinstance(result.error_cause, FilterNotSupportedError)
        with pytest.raises(FilterNotSupportedError):
            await ops.clone_or_raise(
                _url(server), tmp_path / "d", filter_spec="blob:none", checkout=False
            )
        blobless = await ops.blobless_clone(_url(server), tmp_path / "e")
        assert blobless.error_kind == "filter-unsupported"
    finally:
        await server.close()
    assert remote.requests == []


async def test_clone_reports_a_spent_byte_cap_by_kind_and_stops_the_transfer(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from aiogit import ops

    await _clone_refs(monkeypatch)
    remote = _Remote("shallow filter", [b"x" * 1000 for _ in range(10)])
    server = await _serve(remote)
    try:
        result = await ops.clone(_url(server), tmp_path / "c", checkout=False, max_bytes=2500)
        assert not result.success and result.error_kind == "size-limit"
        with pytest.raises(SizeLimitError):
            await ops.clone_or_raise(_url(server), tmp_path / "d", checkout=False, max_bytes=2500)
    finally:
        await server.close()


async def test_fetch_and_parallel_clone_enforce_the_byte_cap(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from aiogit import ops

    await _clone_refs(monkeypatch)
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    remote = _Remote("shallow filter", [b"x" * 1000 for _ in range(10)])
    server = await _serve(remote)
    try:
        failed = await ops.fetch(_url(server), repo, max_bytes=2500)
        assert not failed.success and failed.error_kind == "size-limit"
        with pytest.raises(SizeLimitError):
            await ops.fetch_or_raise(_url(server), repo, max_bytes=2500)
        results = await ops.parallel_clone([_url(server)], tmp_path / "many", max_bytes=2500)
        assert results[_url(server)].error_kind == "size-limit"
    finally:
        await server.close()
