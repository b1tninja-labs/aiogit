"""One resolved token reaches every request of a clone, and no other host.

Everything runs against loopback servers; the token is read from the ``Authorization`` header of each request
the server saw, so a request that forgot it shows up as a gap rather than as a pass.
"""

from __future__ import annotations

import pathlib

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer
from test_bundle_apply import _bundle, _History, _Server

from aiogit import clone, clone_or_raise, clone_with_bundle
from aiogit.auth.credentials import CredentialManager

RESOLVED = "resolved-token"
EXPLICIT = "explicit-token"


def _fills(git_server) -> None:  # noqa: ANN001
    """The withheld-blobs repository needs ls-remote, a fetch and a fill fetch: at least four requests."""
    assert len(git_server.requests) >= 4
    assert len(git_server.requests_for("fetch")) >= 2


@pytest.fixture
def resolved(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    asked: list[str] = []

    def fake(self: CredentialManager, repo_url: str) -> str:
        asked.append(repo_url)
        return RESOLVED

    monkeypatch.setattr(CredentialManager, "get_token_for_url", fake)
    return asked


@pytest.mark.parametrize("entry", [clone, clone_or_raise])
async def test_an_explicit_token_is_on_every_request(entry, git_server, tmp_path) -> None:  # noqa: ANN001
    result = await entry(
        git_server.url("withheld/blobs"), tmp_path / "w", depth=1, token=EXPLICIT, timeout=60
    )
    assert result.success, result.error
    _fills(git_server)
    assert {r.authorization for r in git_server.requests} == {f"Bearer {EXPLICIT}"}


@pytest.mark.parametrize("entry", [clone, clone_or_raise])
async def test_an_auto_resolved_token_is_on_every_request(
    entry,  # noqa: ANN001
    git_server,
    tmp_path,
    resolved,
) -> None:
    result = await entry(git_server.url("withheld/blobs"), tmp_path / "w", depth=1, timeout=60)
    assert result.success, result.error
    _fills(git_server)
    assert {r.authorization for r in git_server.requests} == {f"Bearer {RESOLVED}"}
    assert len(resolved) == 1, "the token is resolved once per clone, not once per request"


async def test_an_explicit_token_is_not_replaced_by_a_resolved_one(
    git_server, tmp_path, resolved
) -> None:
    result = await clone(
        git_server.url("octocat/Hello-World"), tmp_path / "w", token=EXPLICIT, timeout=60
    )
    assert result.success, result.error
    assert {r.authorization for r in git_server.requests} == {f"Bearer {EXPLICIT}"}
    assert resolved == []


@pytest.mark.parametrize("entry", [clone, clone_or_raise])
async def test_without_a_token_no_request_carries_one(
    entry, git_server, tmp_path, resolved
) -> None:  # noqa: ANN001
    result = await entry(
        git_server.url("withheld/blobs"),
        tmp_path / "w",
        depth=1,
        auto_resolve_token=False,
        timeout=60,
    )
    assert result.success, result.error
    assert {r.authorization for r in git_server.requests} == {""}
    assert resolved == []


async def test_a_bundle_clone_sends_the_resolved_token_to_every_request_and_the_bundle_host(
    tmp_path: pathlib.Path, resolved
) -> None:
    h = _History()
    # c1 only, so the incremental fetch and the checkout both have to happen after the bundle
    bundle = _bundle({"refs/heads/main": h.c1_oid}, h.first_pack())
    site = _Server(h, {"base": bundle})
    seen: list[tuple[str, str]] = []

    @web.middleware
    async def record(request: web.Request, handler):  # noqa: ANN001, ANN202
        seen.append((request.path, request.headers.get("Authorization", "")))
        return await handler(request)

    app = web.Application(middlewares=[record])
    app.router.add_get("/r.git/info/refs", site.info_refs)
    app.router.add_post("/r.git/git-upload-pack", site.upload_pack)
    app.router.add_get("/bundles/{name}", site.bundle)
    server = TestServer(app)
    await server.start_server()
    site.base = f"http://{server.host}:{server.port}"
    try:
        result = await clone_with_bundle(
            f"http://{server.host}:{server.port}/r", tmp_path / "w", timeout=60
        )
    finally:
        await server.close()
    assert result.success, result.error
    assert site.downloads == ["base"] and len(site.fetches) == 1
    assert {path for path, _ in seen} >= {
        "/r.git/info/refs",
        "/r.git/git-upload-pack",
        "/bundles/base",
    }
    assert {auth for _, auth in seen} == {f"Bearer {RESOLVED}"}


async def test_a_bundle_on_another_host_does_not_get_the_token(tmp_path: pathlib.Path) -> None:
    """The bundle URI is on a different origin (localhost against 127.0.0.1): it is fetched without the token."""
    h = _History()
    bundle = _bundle({"refs/heads/main": h.c1_oid}, h.first_pack())
    site = _Server(h, {"base": bundle})
    other_seen: list[str] = []

    async def other_bundle(request: web.Request) -> web.Response:
        other_seen.append(request.headers.get("Authorization", ""))
        return web.Response(body=bundle)

    other_app = web.Application()
    other_app.router.add_get("/bundles/{name}", other_bundle)
    other = TestServer(other_app)
    await other.start_server()

    app = web.Application()
    app.router.add_get("/r.git/info/refs", site.info_refs)
    app.router.add_post("/r.git/git-upload-pack", site.upload_pack)
    server = TestServer(app)
    await server.start_server()
    # same loopback address, different port: a different netloc
    site.base = f"http://{other.host}:{other.port}"
    try:
        result = await clone_with_bundle(
            f"http://{server.host}:{server.port}/r", tmp_path / "w", token=EXPLICIT, timeout=60
        )
    finally:
        await server.close()
        await other.close()
    assert result.success, result.error
    assert other_seen == [""]
