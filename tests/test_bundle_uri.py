"""bundle-uri: the list command, the bundle file format and the download cap, against canned loopback responses."""

from __future__ import annotations

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from aiogit import (
    ProtocolError,
    SizeLimitError,
    UnsupportedSchemeError,
    fetch_bundle,
    list_bundles,
    parse_bundle,
)
from aiogit.core.protocol.bundle import parse_bundle_header, parse_bundle_list
from aiogit.core.protocol.pkt_line import FLUSH_PKT, encode_pkt
from aiogit.core.protocol.upload_pack import GitProtocolV2Client

OID = "a" * 40
PREREQ = "b" * 40
PACK = b"PACK\x00\x00\x00\x02" + b"\x00" * 24


def _bundle(version: int = 2, refs: str = f"{OID} refs/heads/main\n", prereq: bool = True) -> bytes:
    head = b"# v2 git bundle\n" if version == 2 else b"# v3 git bundle\n@object-format=sha1\n"
    body = (
        head + (f"-{PREREQ} a commit message\n".encode() if prereq else b"") + refs.encode() + b"\n"
    )
    return body + PACK


def test_the_bundle_list_lines_become_settings_and_bundles_with_dotted_ids_and_extra_keys() -> None:
    parsed = parse_bundle_list(
        [
            "bundle.version=1",
            "bundle.mode=all",
            "bundle.base.uri=https://cdn.example/base.bundle",
            "bundle.base.creationToken=1",
            "bundle.v1.2.uri=https://cdn.example/two.bundle",
            "bundle.empty.creationToken=3",
            "unrelated=line",
        ]
    )
    assert parsed.settings == {"version": "1", "mode": "all"}
    assert [(b.id, b.uri) for b in parsed.bundles] == [
        ("base", "https://cdn.example/base.bundle"),
        ("v1.2", "https://cdn.example/two.bundle"),
    ]
    assert parsed.bundles[0].extra == {"creationToken": "1"}


def test_a_v2_and_a_v3_bundle_header_give_refs_prerequisites_capabilities_and_the_pack() -> None:
    for version in (2, 3):
        bundle = parse_bundle(_bundle(version))
        assert bundle.version == version
        assert bundle.refs == {"refs/heads/main": OID}
        assert bundle.prerequisites == [PREREQ]
        assert bundle.pack_data == PACK
        assert bundle.capabilities == ({} if version == 2 else {"object-format": "sha1"})


def test_a_file_that_is_not_a_bundle_or_has_no_pack_or_no_header_end_is_refused() -> None:
    with pytest.raises(ProtocolError, match="not a git bundle"):
        parse_bundle(b"PACK....")
    with pytest.raises(ProtocolError, match="no pack"):
        parse_bundle(_bundle()[: -len(PACK)] + b"junk")
    with pytest.raises(ProtocolError, match="not terminated"):
        parse_bundle_header(b"# v2 git bundle\n" + OID.encode() + b" refs/heads/main")


class _Site:
    def __init__(self, advertise: bool, uris: list[str], files: dict[str, bytes]) -> None:
        self.advertise, self.uris, self.files = advertise, uris, files
        self.commands: list[bytes] = []
        self.auth: list[str | None] = []

    async def info_refs(self, request: web.Request) -> web.Response:
        body = encode_pkt(b"version 2\n") + encode_pkt(b"object-format=sha1\n")
        if self.advertise:
            body += encode_pkt(b"bundle-uri\n")
        return web.Response(body=body + FLUSH_PKT)

    async def upload_pack(self, request: web.Request) -> web.Response:
        self.commands.append(await request.read())
        body = encode_pkt(b"bundle.version=1\n") + encode_pkt(b"bundle.mode=all\n")
        for index, uri in enumerate(self.uris):
            body += encode_pkt(f"bundle.b{index}.uri={uri}\n".encode())
        return web.Response(body=body + FLUSH_PKT)

    async def bundle(self, request: web.Request) -> web.Response:
        self.auth.append(request.headers.get("Authorization"))
        data = self.files.get(request.match_info["name"])
        return web.Response(status=404) if data is None else web.Response(body=data)


async def _serve(site: _Site) -> TestServer:
    app = web.Application()
    app.router.add_get("/r.git/info/refs", site.info_refs)
    app.router.add_post("/r.git/git-upload-pack", site.upload_pack)
    app.router.add_get("/bundles/{name}", site.bundle)
    server = TestServer(app)
    await server.start_server()
    return server


async def test_list_bundles_sends_the_command_and_returns_the_advertised_uris() -> None:
    site = _Site(True, ["http://x.invalid/a"], {})
    server = await _serve(site)
    try:
        listed = await list_bundles(GitProtocolV2Client(f"http://{server.host}:{server.port}/r"))
    finally:
        await server.close()
    assert [b.uri for b in listed.bundles] == ["http://x.invalid/a"]
    assert listed.settings["mode"] == "all"
    assert b"command=bundle-uri" in site.commands[0] and b"object-format=sha1" in site.commands[0]


async def test_list_bundles_refuses_a_server_that_does_not_advertise_the_command_before_asking() -> (
    None
):
    site = _Site(False, [], {})
    server = await _serve(site)
    try:
        with pytest.raises(ProtocolError, match="does not advertise bundle-uri"):
            await list_bundles(GitProtocolV2Client(f"http://{server.host}:{server.port}/r"))
    finally:
        await server.close()
    assert site.commands == []


async def test_fetch_bundle_downloads_parses_and_stops_at_max_bytes() -> None:
    site = _Site(True, [], {"ok": _bundle(), "big": _bundle() + b"x" * 300_000})
    server = await _serve(site)
    base = f"http://{server.host}:{server.port}/bundles/"
    try:
        bundle = await fetch_bundle(base + "ok")
        assert bundle.refs == {"refs/heads/main": OID} and bundle.pack_data == PACK
        with pytest.raises(SizeLimitError, match="aborted"):
            await fetch_bundle(base + "big", max_bytes=100_000)
        with pytest.raises(ProtocolError, match="404"):
            await fetch_bundle(base + "missing")
        with pytest.raises(UnsupportedSchemeError):
            await fetch_bundle("file:///etc/passwd")
    finally:
        await server.close()


async def test_the_repository_token_goes_only_to_the_repository_host() -> None:
    site = _Site(True, [], {"ok": _bundle()})
    server = await _serve(site)
    repo = f"http://{server.host}:{server.port}/r"
    base = f"http://{server.host}:{server.port}/bundles/ok"
    try:
        await fetch_bundle(base, token="secret", repo_url=repo)
        await fetch_bundle(base, token="secret", repo_url="http://other.invalid/r")
        await fetch_bundle(base, token="secret")
    finally:
        await server.close()
    assert site.auth == ["Bearer secret", None, None]


_LIST = """[bundle]
\tversion = 1
\tmode = all
\theuristic = creationToken

[bundle "100"]
\turi = 100.bundle
\tcreationToken = 100

[bundle "200"]
\turi = https://other.example/200.bundle
\tcreationToken = 200

[other]
\turi = ignored

[bundle "nouri"]
\tcreationToken = 3
"""


def test_a_bundle_list_file_gives_settings_and_bundles_with_relative_uris_resolved() -> None:
    from aiogit.core.protocol.bundle import parse_bundle_list_file

    parsed = parse_bundle_list_file(_LIST, "https://cdn.example/a/b/bundle-list")
    assert parsed.settings == {"version": "1", "mode": "all", "heuristic": "creationToken"}
    assert [(b.id, b.uri) for b in parsed.bundles] == [
        ("100", "https://cdn.example/a/b/100.bundle"),
        ("200", "https://other.example/200.bundle"),
    ]
    assert parsed.bundles[0].extra == {"creationToken": "100"}


async def test_fetch_bundle_list_downloads_parses_and_is_capped() -> None:
    from aiogit import fetch_bundle_list

    async def handler(request: web.Request) -> web.Response:
        return web.Response(text=_LIST)

    app = web.Application()
    app.router.add_get("/l/bundle-list", handler)
    server = TestServer(app)
    await server.start_server()
    url = f"http://{server.host}:{server.port}/l/bundle-list"
    try:
        listed = await fetch_bundle_list(url)
        assert listed.bundles[0].uri == f"http://{server.host}:{server.port}/l/100.bundle"
        with pytest.raises(SizeLimitError):
            await fetch_bundle_list(url, max_bytes=50)
    finally:
        await server.close()


def test_v3_capabilities_filter_and_object_format_are_read_and_defaults_apply() -> None:
    v3 = (
        b"# v3 git bundle\n@object-format=sha256\n@filter=blob:none\n"
        + f"{OID} refs/heads/main\n\n".encode()
    )
    bundle = parse_bundle(v3 + PACK)
    assert bundle.object_format == "sha256" and bundle.filter == "blob:none"
    plain = parse_bundle(_bundle(2))
    assert plain.object_format == "sha1" and plain.filter is None
    assert parse_bundle(_bundle(3)).object_format == "sha1"
