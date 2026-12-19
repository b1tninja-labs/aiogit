"""The HTTP layer under hostile servers: decompression bombs, redirects, stalls and slow drips.

Every server here is on loopback. ``GitProtocolV2Client.discover_capabilities`` and ``GitHTTPClient.ls_refs``
are the vehicles; the behaviour under test lives in ``aiogit.core.transport.guarded``.
"""

from __future__ import annotations

import asyncio
import gzip
import time
import zlib
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from typing import Any

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from aiogit.core.protocol.upload_pack import GitProtocolV2Client
from aiogit.core.transport.guarded import HttpPolicy, guarded_request
from aiogit.core.transport.http import GitHTTPClient
from aiogit.errors import ProtocolError, SizeLimitError, TimeoutError_

Handler = Callable[[web.Request], Awaitable[web.StreamResponse]]


def _pkt(data: bytes) -> bytes:
    return f"{len(data) + 4:04x}".encode() + data


ADVERT = _pkt(b"version 2\n") + _pkt(b"agent=git/fake\n") + _pkt(b"fetch=shallow\n") + b"0000"
# Valid pkt-lines (a 64 MiB advertisement of one repeated capability) that shrink to about 64 KiB on the wire.
_BOMB_BODY = (_pkt(b"version 2\n") + _pkt(b"k=" + b"v" * 65000)) * 1000
ADVERT_V1 = (
    _pkt(b"# service=git-upload-pack\n") + b"0000" + _pkt(b"a" * 40 + b" HEAD\0agent=x\n") + b"0000"
)


@asynccontextmanager
async def serve(handler: Handler) -> AsyncIterator[TestServer]:
    app = web.Application()
    app.router.add_route("*", "/{tail:.*}", handler)
    server = TestServer(app)
    await server.start_server()
    try:
        yield server
    finally:
        await server.close()


def _url(server: TestServer, path: str = "/r.git") -> str:
    return f"http://{server.host}:{server.port}{path}"


def _encoded(body: bytes, encoding: str) -> bytes:
    if encoding == "gzip":
        return gzip.compress(body)
    if encoding == "deflate":
        return zlib.compress(body)
    raw = zlib.compressobj(wbits=-zlib.MAX_WBITS)
    return raw.compress(body) + raw.flush()


# ---- decompression


@pytest.mark.parametrize("encoding", ["gzip", "deflate", "raw-deflate"])
async def test_compressed_advertisement_is_decoded(encoding: str) -> None:
    header = "deflate" if encoding == "raw-deflate" else encoding

    async def handler(request: web.Request) -> web.StreamResponse:
        return web.Response(body=_encoded(ADVERT, encoding), headers={"Content-Encoding": header})

    async with serve(handler) as server:
        caps = await GitProtocolV2Client(_url(server)).discover_capabilities()
    assert caps["agent"] == "git/fake"


@pytest.mark.parametrize("encoding", ["gzip", "deflate"])
async def test_decompression_bomb_is_refused_in_v2_client(encoding: str) -> None:
    bomb = _encoded(_BOMB_BODY, encoding)
    assert len(bomb) < 200_000

    async def handler(request: web.Request) -> web.StreamResponse:
        return web.Response(body=bomb, headers={"Content-Encoding": encoding})

    async with serve(handler) as server:
        client = GitProtocolV2Client(_url(server), policy=HttpPolicy(max_decoded_bytes=1024 * 1024))
        with pytest.raises(SizeLimitError) as info:
            await client.discover_capabilities()
    assert "max_decoded_bytes" in str(info.value)


async def test_decompression_bomb_is_refused_in_v1_client() -> None:
    bomb = _encoded(ADVERT_V1[:-4] + _BOMB_BODY, "gzip")

    async def handler(request: web.Request) -> web.StreamResponse:
        return web.Response(body=bomb, headers={"Content-Encoding": "gzip"})

    async with serve(handler) as server:
        client = GitHTTPClient(_url(server), policy=HttpPolicy(max_decoded_bytes=1024 * 1024))
        with pytest.raises(SizeLimitError):
            await client.ls_refs()


async def test_bomb_in_an_error_body_does_not_inflate_unbounded() -> None:
    bomb = gzip.compress(b"E" * (64 * 1024 * 1024))

    async def handler(request: web.Request) -> web.StreamResponse:
        return web.Response(status=500, body=bomb, headers={"Content-Encoding": "gzip"})

    async with serve(handler) as server:
        from aiogit.errors import ServerError

        with pytest.raises(ServerError):
            await GitHTTPClient(_url(server)).ls_refs()


async def test_decoded_cap_counts_decoded_bytes_not_wire_bytes() -> None:
    body = ADVERT_V1 + _pkt(b"b" * 40 + b" refs/heads/x\n") * 1

    async def handler(request: web.Request) -> web.StreamResponse:
        return web.Response(body=gzip.compress(body), headers={"Content-Encoding": "gzip"})

    async with serve(handler) as server:
        refs = await GitHTTPClient(
            _url(server), policy=HttpPolicy(max_decoded_bytes=10_000)
        ).ls_refs()
    assert refs["HEAD"] == "a" * 40


async def test_truncated_compressed_body_is_a_protocol_error() -> None:
    async def handler(request: web.Request) -> web.StreamResponse:
        return web.Response(body=gzip.compress(ADVERT)[:-12], headers={"Content-Encoding": "gzip"})

    async with serve(handler) as server:
        with pytest.raises(ProtocolError):
            await GitProtocolV2Client(_url(server)).discover_capabilities()


async def test_corrupt_compressed_body_is_a_protocol_error() -> None:
    async def handler(request: web.Request) -> web.StreamResponse:
        return web.Response(
            body=b"\x1f\x8b" + b"not gzip at all" * 4, headers={"Content-Encoding": "gzip"}
        )

    async with serve(handler) as server:
        with pytest.raises(ProtocolError):
            await GitProtocolV2Client(_url(server)).discover_capabilities()


async def test_unknown_content_encoding_is_refused() -> None:
    async def handler(request: web.Request) -> web.StreamResponse:
        return web.Response(body=ADVERT, headers={"Content-Encoding": "compress"})

    async with serve(handler) as server:
        with pytest.raises(ProtocolError, match="Content-Encoding"):
            await GitProtocolV2Client(_url(server)).discover_capabilities()


# ---- redirects


async def test_redirect_on_the_same_host_is_followed() -> None:
    async def handler(request: web.Request) -> web.StreamResponse:
        if request.path.startswith("/old"):
            raise web.HTTPFound("/new.git/info/refs?service=git-upload-pack")
        return web.Response(body=ADVERT)

    async with serve(handler) as server:
        caps = await GitProtocolV2Client(_url(server, "/old.git")).discover_capabilities()
    assert caps["agent"] == "git/fake"


async def test_redirect_to_another_host_is_refused_and_not_contacted() -> None:
    seen: list[str] = []

    async def target(request: web.Request) -> web.StreamResponse:
        seen.append(request.headers.get("Authorization", ""))
        return web.Response(body=ADVERT)

    async with serve(target) as other:

        async def handler(request: web.Request) -> web.StreamResponse:
            raise web.HTTPFound(_url(other, "/r.git/info/refs"))

        async with serve(handler) as server:
            client = GitProtocolV2Client(_url(server), token="sekrit")
            with pytest.raises(ProtocolError, match="another host"):
                await client.discover_capabilities()
    assert seen == []


async def test_allowed_cross_host_redirect_does_not_forward_authorization() -> None:
    seen: list[str] = []
    first: list[str] = []

    async def target(request: web.Request) -> web.StreamResponse:
        seen.append(request.headers.get("Authorization", ""))
        return web.Response(body=ADVERT)

    async with serve(target) as other:

        async def handler(request: web.Request) -> web.StreamResponse:
            first.append(request.headers.get("Authorization", ""))
            raise web.HTTPFound(_url(other, "/r.git/info/refs"))

        async with serve(handler) as server:
            client = GitProtocolV2Client(
                _url(server), token="sekrit", policy=HttpPolicy(allow_cross_host_redirects=True)
            )
            caps = await client.discover_capabilities()
    assert caps["agent"] == "git/fake"
    assert first == ["Bearer sekrit"]
    assert seen == [""]


async def test_redirect_loop_stops_at_the_limit() -> None:
    hits: list[str] = []

    async def handler(request: web.Request) -> web.StreamResponse:
        hits.append(request.path)
        raise web.HTTPFound(f"/hop{len(hits)}.git/info/refs")

    async with serve(handler) as server:
        client = GitProtocolV2Client(_url(server), policy=HttpPolicy(max_redirects=3))
        with pytest.raises(ProtocolError, match="more than 3 redirects"):
            await client.discover_capabilities()
    assert len(hits) == 4


async def test_redirect_without_location_is_a_protocol_error() -> None:
    async def handler(request: web.Request) -> web.StreamResponse:
        return web.Response(status=302)

    async with serve(handler) as server:
        with pytest.raises(ProtocolError, match="Location"):
            await GitProtocolV2Client(_url(server)).discover_capabilities()


async def test_redirect_to_a_non_http_scheme_is_refused() -> None:
    async def handler(request: web.Request) -> web.StreamResponse:
        return web.Response(status=302, headers={"Location": "file:///etc/passwd"})

    async with serve(handler) as server:
        with pytest.raises(ProtocolError, match="not followed"):
            await GitProtocolV2Client(_url(server)).discover_capabilities()


async def test_post_redirect_307_resends_the_body() -> None:
    bodies: list[bytes] = []

    async def handler(request: web.Request) -> web.StreamResponse:
        if request.path == "/a":
            return web.Response(status=307, headers={"Location": "/b"})
        bodies.append(await request.read())
        return web.Response(body=b"ok")

    async with serve(handler) as server:
        async with (
            __import__("aiohttp").ClientSession() as session,
            guarded_request(
                session, "POST", _url(server, "/a"), headers={}, timeout=5, data=b"payload"
            ) as resp,
        ):
            assert resp.status == 200
    assert bodies == [b"payload"]


class _FakeResponse:
    def __init__(self, status: int, location: str, url: str) -> None:
        self.status = status
        self.headers = {"Location": location}
        self.url = url
        self.content = None

    async def __aenter__(self) -> _FakeResponse:
        return self

    async def __aexit__(self, *exc: object) -> None:
        return None


class _FakeSession:
    def __init__(self, location: str) -> None:
        self.location = location
        self.calls: list[str] = []

    def request(self, method: str, url: str, **kwargs: Any) -> _FakeResponse:
        self.calls.append(url)
        return _FakeResponse(302, self.location, url)


async def test_https_to_http_downgrade_is_refused() -> None:
    session = _FakeSession("http://example.test/r.git/info/refs")
    with pytest.raises(ProtocolError, match="https to http"):
        async with guarded_request(
            session,  # type: ignore[arg-type]
            "GET",
            "https://example.test/r.git/info/refs",
            headers={},
            timeout=5,
            policy=HttpPolicy(allow_cross_host_redirects=True),
        ):
            pass
    assert session.calls == ["https://example.test/r.git/info/refs"]


async def test_https_to_http_downgrade_needs_its_own_opt_in() -> None:
    session = _FakeSession("http://example.test/r.git/info/refs")
    policy = HttpPolicy(allow_insecure_redirects=True, max_redirects=1)
    # Allowed past the scheme check; the fake keeps redirecting, so the hop limit ends it.
    with pytest.raises(ProtocolError, match="more than 1 redirects"):
        async with guarded_request(
            session,  # type: ignore[arg-type]
            "GET",
            "https://example.test/r.git/info/refs",
            headers={},
            timeout=5,
            policy=policy,
        ):
            pass


# ---- timeouts


async def _stall_after(request: web.Request, first: bytes, pause: float) -> web.StreamResponse:
    resp = web.StreamResponse(
        headers={"Content-Type": "application/x-git-upload-pack-advertisement"}
    )
    await resp.prepare(request)
    await resp.write(first)
    await asyncio.sleep(pause)
    return resp


async def test_total_timeout_applies_to_a_body_that_stalls_midway() -> None:
    async def handler(request: web.Request) -> web.StreamResponse:
        return await _stall_after(request, ADVERT[:10], 30)

    async with serve(handler) as server:
        started = time.monotonic()
        with pytest.raises(TimeoutError_):
            await GitProtocolV2Client(_url(server), timeout=1).discover_capabilities()
        assert time.monotonic() - started < 10


async def test_read_timeout_ends_a_stall_before_the_total_timeout() -> None:
    async def handler(request: web.Request) -> web.StreamResponse:
        return await _stall_after(request, ADVERT[:10], 30)

    async with serve(handler) as server:
        client = GitProtocolV2Client(_url(server), timeout=60, policy=HttpPolicy(read_timeout=0.3))
        started = time.monotonic()
        with pytest.raises(TimeoutError_):
            await client.discover_capabilities()
        assert time.monotonic() - started < 10


async def test_read_timeout_in_the_v1_client() -> None:
    async def handler(request: web.Request) -> web.StreamResponse:
        return await _stall_after(request, ADVERT_V1[:10], 30)

    async with serve(handler) as server:
        client = GitHTTPClient(_url(server), timeout=60, policy=HttpPolicy(read_timeout=0.3))
        with pytest.raises(TimeoutError_):
            await client.ls_refs()


async def test_slow_drip_body_hits_the_total_timeout() -> None:
    async def handler(request: web.Request) -> web.StreamResponse:
        resp = web.StreamResponse()
        await resp.prepare(request)
        for byte in ADVERT:
            await resp.write(bytes([byte]))
            await asyncio.sleep(0.25)
        return resp

    async with serve(handler) as server:
        # Each byte arrives inside the read timeout, so only the total timeout can end it.
        client = GitProtocolV2Client(_url(server), timeout=1, policy=HttpPolicy(read_timeout=5))
        started = time.monotonic()
        with pytest.raises(TimeoutError_):
            await client.discover_capabilities()
        assert time.monotonic() - started < 10
