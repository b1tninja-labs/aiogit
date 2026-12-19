"""Bundle and bundle-list downloads run under the HTTP guards, with one deliberate exception: a bundle may live on
another host than the repository, so cross-host redirects are allowed for it and for nothing else.

Every server here is on loopback; two servers on two ports are two origins.
"""

from __future__ import annotations

import gzip
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from aiogit import fetch_bundle, fetch_bundle_list, list_bundles
from aiogit.core.protocol.bundle import fetch_bundle_or_list
from aiogit.core.protocol.pkt_line import FLUSH_PKT, encode_pkt
from aiogit.core.protocol.upload_pack import GitProtocolV2Client
from aiogit.core.transport.guarded import HttpPolicy
from aiogit.errors import ProtocolError, SizeLimitError

OID = "a" * 40
PACK = b"PACK\x00\x00\x00\x02\x00\x00\x00\x00" + b"\x00" * 20
BUNDLE = b"# v2 git bundle\n" + f"{OID} refs/heads/main\n\n".encode() + PACK


@asynccontextmanager
async def serve(app: web.Application) -> AsyncIterator[TestServer]:
    server = TestServer(app)
    await server.start_server()
    try:
        yield server
    finally:
        await server.close()


def _url(server: TestServer, path: str) -> str:
    return f"http://{server.host}:{server.port}{path}"


def _static(body: bytes, seen: list[str | None], *, gz: bool = False) -> web.Application:
    async def handler(request: web.Request) -> web.Response:
        seen.append(request.headers.get("Authorization"))
        if gz:
            return web.Response(body=gzip.compress(body), headers={"Content-Encoding": "gzip"})
        return web.Response(body=body)

    app = web.Application()
    app.router.add_get("/{tail:.*}", handler)
    return app


def _redirector(target: str, seen: list[str | None]) -> web.Application:
    async def handler(request: web.Request) -> web.Response:
        seen.append(request.headers.get("Authorization"))
        raise web.HTTPFound(target)

    app = web.Application()
    app.router.add_get("/{tail:.*}", handler)
    return app


async def test_a_bundle_redirected_to_another_host_is_followed_and_the_token_stays_behind() -> None:
    cdn_auth: list[str | None] = []
    host_auth: list[str | None] = []
    async with serve(_static(BUNDLE, cdn_auth)) as cdn:
        async with serve(_redirector(_url(cdn, "/b.bundle"), host_auth)) as host:
            bundle = await fetch_bundle(
                _url(host, "/b"), token="secret", repo_url=_url(host, "/r.git")
            )
    assert bundle.refs == {"refs/heads/main": OID}
    assert host_auth == ["Bearer secret"]
    assert cdn_auth == [None]


async def test_cross_host_is_allowed_for_a_bundle_even_under_a_policy_that_forbids_it() -> None:
    async with serve(_static(BUNDLE, [])) as cdn:
        async with serve(_redirector(_url(cdn, "/b"), [])) as host:
            policy = HttpPolicy(allow_cross_host_redirects=False)
            got = await fetch_bundle(_url(host, "/b"), policy=policy)
            assert got.pack_data == PACK
            listed = await fetch_bundle_or_list(_url(host, "/b"), policy=policy)
            assert getattr(listed, "pack_data", None) == PACK


async def test_a_bundle_list_may_come_from_another_host_too() -> None:
    text = b'[bundle]\n\tversion = 1\n[bundle "1"]\n\turi = one.bundle\n'
    async with serve(_static(text, [])) as cdn:
        async with serve(_redirector(_url(cdn, "/l/list"), [])) as host:
            listed = await fetch_bundle_list(_url(host, "/x"))
            # a relative uri resolves against the address the list was served from (after the redirect)
            assert [b.uri for b in listed.bundles] == [_url(cdn, "/l/one.bundle")]
            either = await fetch_bundle_or_list(_url(host, "/x"))
            assert [b.uri for b in either.bundles] == [_url(cdn, "/l/one.bundle")]  # type: ignore[union-attr]


async def test_a_bundle_uri_on_http_for_a_repository_on_https_is_refused_before_any_request() -> (
    None
):
    seen: list[str | None] = []
    async with serve(_static(BUNDLE, seen)) as cdn:
        uri = _url(cdn, "/b")
        for call in (fetch_bundle, fetch_bundle_or_list, fetch_bundle_list):
            with pytest.raises(ProtocolError, match="https but"):
                await call(uri, repo_url="https://git.example.invalid/r.git")
        assert seen == []
        got = await fetch_bundle(
            uri,
            repo_url="https://git.example.invalid/r.git",
            policy=HttpPolicy(allow_insecure_redirects=True),
        )
        assert got.pack_data == PACK


async def test_a_bundle_redirected_without_end_is_stopped_at_the_redirect_limit() -> None:
    async def loop(request: web.Request) -> web.Response:
        raise web.HTTPFound(str(request.url))

    app = web.Application()
    app.router.add_get("/{tail:.*}", loop)
    async with serve(app) as server:
        with pytest.raises(ProtocolError, match="more than 5 redirects"):
            await fetch_bundle(_url(server, "/b"))
        with pytest.raises(ProtocolError, match="more than 1 redirects"):
            await fetch_bundle_or_list(_url(server, "/b"), policy=HttpPolicy(max_redirects=1))


async def test_a_gzip_bundle_is_inflated_under_the_decoded_cap() -> None:
    body = BUNDLE + b"\x00" * 2_000_000
    async with serve(_static(body, [], gz=True)) as server:
        uri = _url(server, "/b")
        with pytest.raises(SizeLimitError, match="inflated"):
            await fetch_bundle(uri, policy=HttpPolicy(max_decoded_bytes=100_000))
        with pytest.raises(SizeLimitError, match="inflated"):
            await fetch_bundle_or_list(uri, policy=HttpPolicy(max_decoded_bytes=100_000))
        got = await fetch_bundle(uri)
        assert got.received_bytes == len(body)


async def test_list_bundles_follows_the_client_policy_for_its_post() -> None:
    posts: list[int] = []

    async def info_refs(request: web.Request) -> web.Response:
        body = encode_pkt(b"version 2\n") + encode_pkt(b"bundle-uri\n") + FLUSH_PKT
        return web.Response(body=body)

    async def upload_pack(request: web.Request) -> web.Response:
        posts.append(1)
        raise web.HTTPTemporaryRedirect(str(request.url))

    app = web.Application()
    app.router.add_get("/r.git/info/refs", info_refs)
    app.router.add_post("/r.git/git-upload-pack", upload_pack)
    async with serve(app) as server:
        client = GitProtocolV2Client(_url(server, "/r.git"), policy=HttpPolicy(max_redirects=2))
        with pytest.raises(ProtocolError, match="more than 2 redirects"):
            await list_bundles(client)
        assert len(posts) == 3
        with pytest.raises(ProtocolError, match="more than 1 redirects"):
            await list_bundles(client, policy=HttpPolicy(max_redirects=1))


MB3 = 3 * 1024 * 1024


async def test_a_bundle_over_the_list_limit_is_not_refused_by_its_content_length() -> None:
    body = BUNDLE + b"\x00" * MB3
    async with serve(_static(body, [])) as server:
        uri = _url(server, "/b")
        got = await fetch_bundle_or_list(uri)
        assert getattr(got, "received_bytes", 0) == len(body)
        # a bound that was asked for still refuses it, from the headers
        with pytest.raises(SizeLimitError, match="Content-Length"):
            await fetch_bundle_or_list(uri, max_bundle_bytes=2 * 1024 * 1024)
        with pytest.raises(SizeLimitError, match="Content-Length"):
            await fetch_bundle_or_list(uri, max_bytes=2 * 1024 * 1024)
        with pytest.raises(SizeLimitError, match="Content-Length"):
            await fetch_bundle_or_list(uri, max_download_bytes=2 * 1024 * 1024)


async def test_a_list_over_the_list_limit_is_refused_and_one_under_a_raised_limit_is_read() -> None:
    body = b"[bundle]\n\tversion = 1\n" + (b"# " + b"p" * 97 + b"\n") * (MB3 // 100)
    async with serve(_static(body, [])) as server:
        uri = _url(server, "/l")
        with pytest.raises(SizeLimitError, match="bundle list is larger"):
            await fetch_bundle_or_list(uri)
        got = await fetch_bundle_or_list(uri, max_list_bytes=4 * 1024 * 1024)
        assert getattr(got, "received_bytes", 0) == len(body)
        # a list is not helped by a generous bundle bound
        with pytest.raises(SizeLimitError):
            await fetch_bundle_or_list(uri, max_bundle_bytes=None, max_list_bytes=1_000_000)


def test_a_bundle_header_with_too_many_lines_or_a_line_too_long_is_refused() -> None:
    from aiogit.core.protocol.bundle import parse_bundle, parse_bundle_header

    magic = b"# v2 git bundle\n"
    refs = b"".join(f"{OID} refs/heads/b{i}\n".encode() for i in range(50))
    data = magic + refs + b"\n" + PACK
    assert len(parse_bundle_header(data)[2]) == 50
    with pytest.raises(SizeLimitError, match="more than the 49 lines"):
        parse_bundle_header(data, max_lines=49)
    assert len(parse_bundle_header(data, max_lines=50)[2]) == 50
    assert len(parse_bundle_header(data, max_lines=None)[2]) == 50

    prereqs = magic + b"".join(f"-{OID} c{i}\n".encode() for i in range(10)) + b"\n" + PACK
    with pytest.raises(SizeLimitError, match="more than the 9 lines"):
        parse_bundle_header(prereqs, max_lines=9)

    long_ref = magic + f"{OID} refs/heads/{'x' * 20_000}\n\n".encode() + PACK
    with pytest.raises(SizeLimitError, match="line 1 of the bundle header"):
        parse_bundle_header(long_ref)
    with pytest.raises(SizeLimitError, match="line 1 of the bundle header"):
        parse_bundle(long_ref)
    assert len(parse_bundle_header(long_ref, max_line_bytes=None)[2]) == 1
    long_prereq = magic + f"-{OID} {'y' * 20_000}\n\n".encode() + PACK
    with pytest.raises(SizeLimitError, match="line 1 of the bundle header"):
        parse_bundle_header(long_prereq)
    with pytest.raises(ProtocolError, match="not terminated"):
        parse_bundle_header(magic + f"{OID} refs/heads/m".encode())


async def test_a_downloaded_bundle_with_an_endless_ref_line_is_refused_while_parsing() -> None:
    body = b"# v2 git bundle\n" + f"{OID} refs/heads/{'x' * 20_000}\n\n".encode() + PACK
    async with serve(_static(body, [])) as server:
        with pytest.raises(SizeLimitError, match="bundle header"):
            await fetch_bundle(_url(server, "/b"))
        with pytest.raises(SizeLimitError, match="bundle header"):
            await fetch_bundle_or_list(_url(server, "/b"))


def _endless_header(sent: list[int], chunks: int = 300) -> web.Application:
    """A bundle whose first header line never ends: ``sent`` counts the 64 KiB chunks the server got to write."""

    async def handler(request: web.Request) -> web.StreamResponse:
        resp = web.StreamResponse()
        await resp.prepare(request)
        await resp.write(b"# v2 git bundle\n")
        try:
            for _ in range(chunks):
                sent.append(1)
                await resp.write(b"a" * 65536)
        except ConnectionError:
            pass
        return resp

    app = web.Application()
    app.router.add_get("/{tail:.*}", handler)
    return app


@pytest.mark.parametrize("call", [fetch_bundle, fetch_bundle_or_list])
async def test_an_overlong_header_line_with_no_newline_is_refused_while_streaming(call) -> None:  # noqa: ANN001
    sent: list[int] = []
    async with serve(_endless_header(sent)) as host:
        with pytest.raises(SizeLimitError, match="header"):
            await call(_url(host, "/b"))
    # nothing like the whole 19 MB was taken: the line limit is 16 KiB, so a few chunks are enough
    assert len(sent) < 100


async def test_a_header_line_just_under_the_limit_is_still_read() -> None:
    from aiogit.core.protocol.bundle import DEFAULT_MAX_HEADER_LINE_BYTES

    name = "a" * (DEFAULT_MAX_HEADER_LINE_BYTES - 100)
    body = b"# v2 git bundle\n" + f"{OID} refs/heads/{name}\n\n".encode() + PACK
    async with serve(_static(body, [])) as host:
        got = await fetch_bundle(_url(host, "/b"))
        assert list(got.refs) == [f"refs/heads/{name}"]
        either = await fetch_bundle_or_list(_url(host, "/b"), self_contained_only=True)
        assert getattr(either, "pack_data", None) == PACK
