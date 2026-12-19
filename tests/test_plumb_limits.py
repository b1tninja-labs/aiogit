"""The opt-in limits reach every request and every pack store of the high-level operations.

``max_pack_bytes``, ``max_inflated_bytes`` and ``policy`` exist on the clients and the pack store; these tests
prove that ``clone``, ``fetch``, ``blobless_clone``, ``fetch_pack_set`` and the CLI hand them down, over a loopback
server. Nothing is on by default.
"""

from __future__ import annotations

import io
import pathlib
from typing import Any

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from aiogit import (
    GitHTTPClient,
    GitProtocolV2Client,
    ProtocolError,
    SizeLimitError,
    cli,
    clone,
    clone_or_raise,
    fetch,
    fetch_or_raise,
    fetch_pack_set,
    ops,
)
from aiogit.core.transport.guarded import HttpPolicy

NAME = "octocat/Hello-World"


def _advance(repo) -> str:  # noqa: ANN001
    old = repo.head
    new = repo.commit(
        repo.snapshot({"README": b"Hello World!\nchanged\n", "new.txt": b"new\n" * 50}),
        [old],
        "Next",
        1_300_000_300,
    )
    repo.set_branch("master", new)
    return new


async def _cloned(git_server, dest: pathlib.Path) -> None:  # noqa: ANN001
    assert (await clone(git_server.url(NAME), dest, timeout=60)).success


async def _run(*argv: str) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    return await cli.run(list(argv), out, err), out.getvalue(), err.getvalue()


# --------------------------------------------------------------------------
# max_pack_bytes
# --------------------------------------------------------------------------


async def test_clone_or_raise_takes_a_per_request_pack_ceiling(git_server, tmp_path) -> None:  # noqa: ANN001
    with pytest.raises(SizeLimitError):
        await clone_or_raise(git_server.url(NAME), tmp_path / "c", timeout=60, max_pack_bytes=1)
    ok = await clone_or_raise(git_server.url(NAME), tmp_path / "ok", timeout=60)
    assert ok.success


async def test_clone_reports_the_pack_ceiling_as_a_size_limit_result(git_server, tmp_path) -> None:  # noqa: ANN001
    result = await clone(git_server.url(NAME), tmp_path / "c", timeout=60, max_pack_bytes=1)
    assert not result.success and result.error_kind == "size-limit"


async def test_fetch_takes_a_per_request_pack_ceiling(git_server, tmp_path) -> None:  # noqa: ANN001
    dest = tmp_path / "w"
    await _cloned(git_server, dest)
    _advance(git_server.repos[NAME])
    before = (dest / ".git" / "refs" / "heads" / "master").read_text()
    with pytest.raises(SizeLimitError):
        await fetch_or_raise(git_server.url(NAME), dest, timeout=60, max_pack_bytes=1)
    assert (dest / ".git" / "refs" / "heads" / "master").read_text() == before
    result = await fetch(git_server.url(NAME), dest, timeout=60, max_pack_bytes=1)
    assert result.error_kind == "size-limit"


async def test_fetch_pack_set_takes_a_pack_ceiling(git_server) -> None:  # noqa: ANN001
    wants = [git_server.repos[NAME].head]
    with pytest.raises(SizeLimitError):
        await fetch_pack_set(git_server.url(NAME), wants, timeout=60, max_pack_bytes=1)
    packs, _ = await fetch_pack_set(git_server.url(NAME), wants, timeout=60)
    assert packs


async def test_blobless_clone_takes_the_ceilings(git_server, tmp_path) -> None:  # noqa: ANN001
    result = await ops.blobless_clone(
        git_server.url(NAME), tmp_path / "b", timeout=60, max_pack_bytes=1
    )
    assert result.error_kind == "size-limit"


# --------------------------------------------------------------------------
# max_inflated_bytes
# --------------------------------------------------------------------------


async def test_clone_takes_an_inflation_cap_and_stores_nothing_over_it(
    git_server, tmp_path
) -> None:  # noqa: ANN001
    dest = tmp_path / "c"
    with pytest.raises(SizeLimitError, match="inflate"):
        await clone_or_raise(git_server.url(NAME), dest, timeout=60, max_inflated_bytes=8)
    assert not list((dest / ".git" / "objects" / "pack").glob("*"))
    result = await clone(git_server.url(NAME), tmp_path / "d", timeout=60, max_inflated_bytes=8)
    assert result.error_kind == "size-limit"
    ok = await clone_or_raise(
        git_server.url(NAME), tmp_path / "ok", timeout=60, max_inflated_bytes=10_000_000
    )
    assert ok.success


async def test_fetch_takes_an_inflation_cap_and_moves_no_ref(git_server, tmp_path) -> None:  # noqa: ANN001
    dest = tmp_path / "w"
    await _cloned(git_server, dest)
    _advance(git_server.repos[NAME])
    before = (dest / ".git" / "refs" / "heads" / "master").read_text()
    packs_before = set((dest / ".git" / "objects" / "pack").glob("*"))
    with pytest.raises(SizeLimitError):
        await fetch_or_raise(git_server.url(NAME), dest, timeout=60, max_inflated_bytes=8)
    assert (dest / ".git" / "refs" / "heads" / "master").read_text() == before
    assert set((dest / ".git" / "objects" / "pack").glob("*")) == packs_before
    ok = await fetch_or_raise(git_server.url(NAME), dest, timeout=60, max_inflated_bytes=10_000_000)
    assert ok.success


async def test_fetch_pack_set_inflation_cap_is_unchanged_by_the_plumbing(git_server) -> None:  # noqa: ANN001
    wants = [git_server.repos[NAME].head]
    with pytest.raises(SizeLimitError):
        await fetch_pack_set(git_server.url(NAME), wants, timeout=60, max_inflated_bytes=8)


# --------------------------------------------------------------------------
# policy: constructed clients carry it, and a redirect is judged by it
# --------------------------------------------------------------------------


def _spy(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, HttpPolicy | None]]:
    seen: list[tuple[str, HttpPolicy | None]] = []

    class SpyHttp(GitHTTPClient):
        def __init__(self, *a: Any, **kw: Any) -> None:
            seen.append(("http", kw.get("policy")))
            super().__init__(*a, **kw)

    class SpyV2(GitProtocolV2Client):
        def __init__(self, *a: Any, **kw: Any) -> None:
            seen.append(("v2", kw.get("policy")))
            self.requested_max_pack = kw.get("max_pack_bytes")
            super().__init__(*a, **kw)

    monkeypatch.setattr(ops, "GitHTTPClient", SpyHttp)
    monkeypatch.setattr(ops, "GitProtocolV2Client", SpyV2)
    return seen


async def test_every_client_of_a_clone_and_a_fetch_gets_the_policy(
    git_server,  # noqa: ANN001
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    policy = HttpPolicy(max_redirects=1, read_timeout=9.0)
    seen = _spy(monkeypatch)
    dest = tmp_path / "w"
    assert (await clone(git_server.url(NAME), dest, timeout=60, policy=policy)).success
    _advance(git_server.repos[NAME])
    assert (await fetch(git_server.url(NAME), dest, timeout=60, policy=policy)).success
    assert {kind for kind, _ in seen} == {"http", "v2"}
    assert all(p is policy for _, p in seen), seen
    seen.clear()
    assert await ops.ls_remote(git_server.url(NAME), policy=policy)
    assert seen == [("http", policy)]


def _redirector(target_base: str) -> web.Application:
    async def handler(request: web.Request) -> web.Response:
        raise web.HTTPTemporaryRedirect(location=target_base + request.path_qs)

    app = web.Application()
    app.router.add_route("*", "/{tail:.*}", handler)
    return app


async def test_a_cross_host_redirect_is_refused_unless_the_policy_allows_it(
    git_server,  # noqa: ANN001
    tmp_path,
) -> None:
    async with TestServer(_redirector(f"http://{git_server.host}:{git_server.port}")) as hop:
        url = f"http://{hop.host}:{hop.port}/{NAME}.git"
        with pytest.raises(ProtocolError, match="another host"):
            await clone_or_raise(url, tmp_path / "a", timeout=60)
        with pytest.raises(ProtocolError, match="more than 0 redirects"):
            await clone_or_raise(
                url,
                tmp_path / "b",
                timeout=60,
                policy=HttpPolicy(max_redirects=0, allow_cross_host_redirects=True),
            )
        ok = await clone_or_raise(
            url,
            tmp_path / "c",
            timeout=60,
            policy=HttpPolicy(allow_cross_host_redirects=True),
        )
        assert ok.success


# --------------------------------------------------------------------------
# the CLI
# --------------------------------------------------------------------------


async def test_clone_and_fetch_flags_build_the_policy_and_the_cap(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    seen: list[dict[str, object]] = []

    async def fake(url: str, dest: object, **kwargs: object) -> ops.NativeGitResult:
        seen.append(kwargs)
        return ops.NativeGitResult(True, "", "", 0, commit_oid="a" * 40)

    monkeypatch.setattr(ops, "clone_or_raise", fake)
    monkeypatch.setattr(ops, "fetch_or_raise", fake)
    for command in ("clone", "fetch"):
        assert (await _run(command, "http://x/r", str(tmp_path / "d"), "-q"))[0] == 0
        assert (
            await _run(
                command,
                "http://x/r",
                str(tmp_path / "d"),
                "-q",
                "--max-inflated-bytes",
                "123",
                "--max-redirects",
                "2",
                "--allow-cross-host-redirects",
                "--read-timeout",
                "7.5",
            )
        )[0] == 0
    plain_clone, full_clone, plain_fetch, full_fetch = seen
    for plain in (plain_clone, plain_fetch):
        assert plain["max_inflated_bytes"] is None and plain["policy"] is None
    for full in (full_clone, full_fetch):
        assert full["max_inflated_bytes"] == 123
        assert full["policy"] == HttpPolicy(
            max_redirects=2, allow_cross_host_redirects=True, read_timeout=7.5
        )


async def test_a_single_policy_flag_keeps_the_other_defaults(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    seen: list[dict[str, object]] = []

    async def fake(url: str, dest: object, **kwargs: object) -> ops.NativeGitResult:
        seen.append(kwargs)
        return ops.NativeGitResult(True, "", "", 0, commit_oid="a" * 40)

    monkeypatch.setattr(ops, "clone_or_raise", fake)
    await _run("clone", "http://x/r", str(tmp_path / "d"), "-q", "--read-timeout", "3")
    assert seen[0]["policy"] == HttpPolicy(read_timeout=3.0)


async def test_a_negative_limit_is_a_usage_error(tmp_path) -> None:
    with pytest.raises(SystemExit) as caught:
        await _run("clone", "http://x/r", "--max-redirects", "-1")
    assert caught.value.code == cli.EXIT_USAGE


async def test_cli_inflation_cap_reaches_the_pack_store(git_server, tmp_path) -> None:  # noqa: ANN001
    code, _out, err = await _run(
        "clone", git_server.url(NAME), str(tmp_path / "c"), "-q", "--max-inflated-bytes", "8"
    )
    assert code == cli.EXIT_SIZE_LIMIT, err
