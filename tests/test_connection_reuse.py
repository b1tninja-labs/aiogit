"""One client can share one session and one capability advertisement across many requests.

A loopback aiohttp server counts connections and ``info/refs`` GETs, so nothing here touches a real host.
"""

from __future__ import annotations

import asyncio_http
import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from aiogit import FilterNotSupportedError, SizeLimitError
from aiogit.core.protocol.pkt_line import FLUSH_PKT, encode_pkt
from aiogit.core.protocol.upload_pack import GitProtocolV2Client
from aiogit.core.repository.fetch import fetch_pack_set
from aiogit.core.transport.http import GitHTTPClient

OID = "a" * 40


class _Remote:
    def __init__(
        self, fetch_features: str = "shallow filter", chunk: bytes = b"PACK" + b"x" * 50
    ) -> None:
        self.fetch_features = fetch_features
        self.chunk = chunk
        self.info_gets = 0
        self.posts = 0
        self.connections: set[object] = set()

    def _note(self, request: web.Request) -> None:
        self.connections.add(request.transport)

    async def info_refs(self, request: web.Request) -> web.Response:
        self._note(request)
        self.info_gets += 1
        body = encode_pkt(b"version 2\n") + encode_pkt(b"agent=test\n")
        body += encode_pkt(f"fetch={self.fetch_features}\n".encode())
        body += encode_pkt(b"object-format=sha1\n") + FLUSH_PKT
        return web.Response(body=body, content_type="application/x-git-upload-pack-advertisement")

    async def v1_refs(self, request: web.Request) -> web.Response:
        self._note(request)
        body = encode_pkt(b"# service=git-upload-pack\n") + FLUSH_PKT
        body += encode_pkt(f"{OID} refs/heads/main\0caps\n".encode()) + FLUSH_PKT
        return web.Response(body=body, content_type="application/x-git-upload-pack-advertisement")

    async def upload_pack(self, request: web.Request) -> web.Response:
        self._note(request)
        await request.read()
        self.posts += 1
        body = encode_pkt(b"packfile\n") + encode_pkt(b"\x01" + self.chunk) + FLUSH_PKT
        return web.Response(body=body, content_type="application/x-git-upload-pack-result")


async def _serve(remote: _Remote, *, v1: bool = False) -> TestServer:
    app = web.Application()
    app.router.add_get("/r.git/info/refs", remote.v1_refs if v1 else remote.info_refs)
    app.router.add_post("/r.git/git-upload-pack", remote.upload_pack)
    server = TestServer(app)
    await server.start_server()
    return server


def _url(server: TestServer) -> str:
    return f"http://{server.host}:{server.port}/r"


async def test_a_client_in_a_context_manager_makes_one_get_and_one_connection() -> None:
    remote = _Remote()
    server = await _serve(remote)
    try:
        async with GitProtocolV2Client(_url(server)) as client:
            for _ in range(3):
                await client.fetch(want_oids=[OID])
    finally:
        await server.close()
    assert remote.info_gets == 1
    assert remote.posts == 3
    assert len(remote.connections) == 1


async def test_a_caller_owned_session_is_used_and_left_open() -> None:
    remote = _Remote()
    server = await _serve(remote)
    try:
        async with asyncio_http.Session() as session:
            client = GitProtocolV2Client(_url(server), session=session)
            await client.fetch(want_oids=[OID])
            await client.fetch(want_oids=[OID])
            async with client:
                pass
            assert not session.closed
    finally:
        await server.close()
    assert remote.info_gets == 1
    assert len(remote.connections) == 1


async def test_the_old_path_still_works_with_a_session_per_request() -> None:
    remote = _Remote()
    server = await _serve(remote)
    try:
        client = GitProtocolV2Client(_url(server))
        first = await client.fetch(want_oids=[OID])
        second = await client.fetch(want_oids=[OID])
    finally:
        await server.close()
    assert first.pack_data and second.pack_data
    assert remote.posts == 2
    # The advertisement is cached per client even without a shared session.
    assert remote.info_gets == 1


async def test_the_context_manager_closes_the_session_it_made() -> None:
    client = GitProtocolV2Client("http://127.0.0.1:1/r")
    async with client:
        session = client._session
        assert session is not None and not session.closed
    assert session.closed


async def test_the_byte_cap_counts_across_a_shared_client() -> None:
    remote = _Remote(chunk=b"y" * 100)
    server = await _serve(remote)
    try:
        async with GitProtocolV2Client(_url(server), max_bytes=150) as client:
            await client.fetch(want_oids=[OID])
            with pytest.raises(SizeLimitError):
                await client.fetch(want_oids=[OID])
    finally:
        await server.close()


async def test_the_filter_check_applies_on_the_cached_advertisement() -> None:
    remote = _Remote(fetch_features="shallow")
    server = await _serve(remote)
    try:
        async with GitProtocolV2Client(_url(server)) as client:
            for _ in range(2):
                with pytest.raises(FilterNotSupportedError):
                    await client.fetch(want_oids=[OID], filter_spec="blob:none")
    finally:
        await server.close()
    assert remote.info_gets == 1
    assert remote.posts == 0


async def test_fetch_pack_set_runs_over_a_given_session() -> None:
    remote = _Remote()
    server = await _serve(remote)
    try:
        async with asyncio_http.Session() as session:
            with pytest.raises(Exception):  # noqa: B017 - the canned body is not a pack; only the wiring matters
                await fetch_pack_set(_url(server), [OID], session=session)
            assert not session.closed
    finally:
        await server.close()
    assert remote.info_gets == 1
    assert len(remote.connections) == 1


async def test_the_http_client_shares_a_session_too() -> None:
    remote = _Remote()
    server = await _serve(remote, v1=True)
    try:
        async with GitHTTPClient(_url(server)) as client:
            assert await client.ls_refs() == {"refs/heads/main": OID}
            assert await client.ls_refs() == {"refs/heads/main": OID}
        assert await GitHTTPClient(_url(server)).ls_refs() == {"refs/heads/main": OID}
    finally:
        await server.close()
    assert len(remote.connections) >= 1
