"""clone_with_bundle through bundle list files, against loopback servers only."""

from __future__ import annotations

import pathlib

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer
from test_bundle_apply import _bundle, _fsck, _History, _Server

from aiogit import clone_with_bundle
from aiogit.core.protocol.pkt_line import FLUSH_PKT, encode_pkt
from aiogit.ops import NativeGitResult


class _ListServer(_Server):
    """Answers ``bundle-uri`` with the entries in ``entries`` (id -> relative uri) and serves ``files``."""

    def __init__(
        self,
        h: _History,
        files: dict[str, bytes],
        entries: dict[str, str],
        mode: str = "all",
    ) -> None:
        super().__init__(h, {})
        self.files, self.entries, self.mode = files, entries, mode
        self.served: list[str] = []

    async def upload_pack(self, request: web.Request) -> web.Response:
        data = await request.read()
        if b"command=bundle-uri" in data:
            body = encode_pkt(b"bundle.version=1\n") + encode_pkt(
                f"bundle.mode={self.mode}\n".encode()
            )
            for name, path in self.entries.items():
                body += encode_pkt(f"bundle.{name}.uri={self.base}/{path}\n".encode())
            return web.Response(body=body + FLUSH_PKT)
        return await super().upload_pack(request)

    async def file(self, request: web.Request) -> web.Response:
        path = request.match_info["path"]
        self.served.append(path)
        return web.Response(body=self.files[path])


async def _serve_lists(site: _ListServer) -> TestServer:
    app = web.Application()
    app.router.add_get("/r.git/info/refs", site.info_refs)
    app.router.add_post("/r.git/git-upload-pack", site.upload_pack)
    app.router.add_get("/{path:.*}", site.file)
    server = TestServer(app)
    await server.start_server()
    site.base = f"http://{server.host}:{server.port}"
    return server


def _list_file(entries: dict[str, int | None], mode: str = "all") -> bytes:
    text = f"[bundle]\n\tversion = 1\n\tmode = {mode}\n\theuristic = creationToken\n"
    for uri, token in entries.items():
        text += f'\n[bundle "{uri}"]\n\turi = {uri}\n'
        if token is not None:
            text += f"\tcreationToken = {token}\n"
    return text.encode()


async def _clone(site: _ListServer, dest: pathlib.Path) -> NativeGitResult:
    server = await _serve_lists(site)
    try:
        return await clone_with_bundle(
            f"http://{server.host}:{server.port}/r", dest, auto_resolve_token=False
        )
    finally:
        await server.close()


class _Three(_History):
    """c1 and c2 as in _History, and c3 on top."""

    def __init__(self) -> None:
        super().__init__()
        from test_bundle_apply import _commit, _full, _oid, _pack

        self.c3 = _commit(self.tree_oid, self.c2_oid, "three")
        self.c3_oid = _oid(b"commit", self.c3)
        self._third = _pack([_full(b"commit", self.c3)])

    def third_pack(self) -> bytes:
        return self._third

    def files(self) -> dict[str, bytes]:
        return {
            "full.bundle": _bundle({"refs/heads/main": self.c1_oid}, self.first_pack()),
            "inc1.bundle": _bundle(
                {"refs/heads/main": self.c2_oid}, self.second_pack(), [self.c1_oid]
            ),
            "inc2.bundle": _bundle(
                {"refs/heads/main": self.c3_oid}, self.third_pack(), [self.c2_oid]
            ),
        }


async def test_a_bundle_uri_entry_that_is_a_list_is_followed_in_creation_order(
    tmp_path: pathlib.Path,
) -> None:
    h = _Three()
    files = h.files()
    # listed out of order: only the creation tokens put the full bundle first
    files["list"] = _list_file({"inc2.bundle": 30, "full.bundle": 10, "inc1.bundle": 20})
    site = _ListServer(h, files, {"all": "list"})
    result = await _clone(site, tmp_path / "w")
    assert result.success, result.error
    assert site.served == ["list", "full.bundle", "inc1.bundle", "inc2.bundle"]
    assert site.fetches == []  # head c2 is inside the bundles; no pack is needed
    _fsck(tmp_path / "w" / ".git")


async def test_a_list_nested_once_is_flattened_and_deeper_nesting_is_refused(
    tmp_path: pathlib.Path,
) -> None:
    h = _Three()
    files = h.files()
    files["inner"] = _list_file({"inc1.bundle": 2, "inc2.bundle": 3})
    files["outer"] = _list_file({"full.bundle": 1, "inner": 2})
    site = _ListServer(h, files, {"o": "outer"})
    result = await _clone(site, tmp_path / "w")
    assert result.success, result.error
    assert site.served == ["outer", "full.bundle", "inner", "inc1.bundle", "inc2.bundle"]

    files["deep"] = _list_file({"inner": 1})
    files["outer"] = _list_file({"deep": 1})
    site = _ListServer(h, files, {"o": "outer"})
    result = await _clone(site, tmp_path / "x")
    assert not result.success and "nested deeper" in result.error


async def test_a_list_that_names_itself_or_an_ancestor_is_refused_as_a_cycle(
    tmp_path: pathlib.Path,
) -> None:
    h = _Three()
    files = h.files()
    files["a"] = _list_file({"b": 1})
    files["b"] = _list_file({"a": 1})
    site = _ListServer(h, files, {"x": "a"})
    result = await _clone(site, tmp_path / "w")
    assert not result.success and "cycle" in result.error

    files["self"] = _list_file({"self": 1})
    site = _ListServer(h, files, {"x": "self"})
    result = await _clone(site, tmp_path / "y")
    assert not result.success and "cycle" in result.error


async def test_mode_any_takes_the_newest_bundle_only_when_it_is_self_sufficient(
    tmp_path: pathlib.Path,
) -> None:
    h = _Three()
    files = h.files()
    # the newest is incremental: the first (oldest) is taken and the rest is fetched
    files["list"] = _list_file({"full.bundle": 1, "inc1.bundle": 2, "inc2.bundle": 3}, mode="any")
    site = _ListServer(h, files, {"l": "list"})
    result = await _clone(site, tmp_path / "w")
    assert result.success, result.error
    assert site.served == ["list", "inc2.bundle", "full.bundle"]
    assert len(site.fetches) == 1
    # the newest is a full bundle: it is the one taken
    files["fullnew.bundle"] = _bundle(
        {"refs/heads/main": h.c2_oid},
        _pack_all(h),
    )
    files["list"] = _list_file({"full.bundle": 1, "fullnew.bundle": 2}, mode="any")
    site = _ListServer(h, files, {"l": "list"})
    result = await _clone(site, tmp_path / "v")
    assert result.success, result.error
    assert site.served == ["list", "fullnew.bundle"] and site.fetches == []
    _fsck(tmp_path / "v" / ".git")


def _pack_all(h: _History) -> bytes:
    from test_bundle_apply import _full, _pack

    return _pack(
        [
            _full(b"blob", h.blob),
            _full(b"tree", h.tree),
            _full(b"commit", h.c1),
            _full(b"commit", h.c2),
        ]
    )


async def test_an_empty_list_falls_back_to_a_plain_clone(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from aiogit import ops

    async def fake_clone(repo_url: str, dest: pathlib.Path, **kw: object) -> ops.NativeGitResult:
        return ops.NativeGitResult(True, "plain", "", 0)

    monkeypatch.setattr(ops, "clone", fake_clone)
    h = _Three()
    site = _ListServer(h, {"list": b"[bundle]\n\tversion = 1\n"}, {"l": "list"})
    result = await _clone(site, tmp_path / "w")
    assert result.output == "plain"


async def test_the_budget_counts_lists_and_bundles_exactly(tmp_path: pathlib.Path) -> None:
    h = _Three()
    files = h.files()
    files["list"] = _list_file({"full.bundle": 1, "inc1.bundle": 2, "inc2.bundle": 3})
    total = sum(len(files[n]) for n in ("list", "full.bundle", "inc1.bundle", "inc2.bundle"))
    for limit, ok in ((total, True), (total - 1, False)):
        site = _ListServer(h, files, {"all": "list"})
        server = await _serve_lists(site)
        try:
            result = await clone_with_bundle(
                f"http://{server.host}:{server.port}/r",
                tmp_path / f"w{limit}",
                auto_resolve_token=False,
                max_bytes=limit,
            )
        finally:
            await server.close()
        assert result.success is ok, result.error
        if not ok:
            assert result.error_kind == "size-limit"


async def test_a_content_length_over_the_budget_is_refused_before_the_body_is_read(
    tmp_path: pathlib.Path,
) -> None:
    import asyncio

    from aiogit import SizeLimitError, fetch_bundle

    state = {"sent": 0, "client_gone": False}
    handled = asyncio.Event()

    async def big(request: web.Request) -> web.StreamResponse:
        resp = web.StreamResponse(headers={"Content-Length": str(3_000_000)})
        await resp.prepare(request)  # the headers go out; the body is held back
        try:
            for _ in range(40):  # give the client up to two seconds to hang up
                transport = request.transport
                if transport is None or transport.is_closing():
                    state["client_gone"] = True
                    break
                await asyncio.sleep(0.05)
            else:
                state["sent"] += 1
                await resp.write(b"x" * 1000)
        except asyncio.CancelledError:  # aiohttp cancels the handler when the client hangs up
            state["client_gone"] = True
            raise
        finally:
            handled.set()
        return resp

    app = web.Application()
    app.router.add_get("/big", big)
    server = TestServer(app)
    await server.start_server()
    url = f"http://{server.host}:{server.port}/big"
    try:
        with pytest.raises(SizeLimitError, match="before any of it was read"):
            await fetch_bundle(url, max_bytes=1_000_000)
        await asyncio.wait_for(handled.wait(), 5)
        assert state["client_gone"] and state["sent"] == 0
        with pytest.raises(SizeLimitError, match="before any of it was read"):
            await fetch_bundle(url, max_bundle_bytes=1_000_000)
    finally:
        await server.close()


async def test_max_bundle_bytes_refuses_one_big_bundle_in_a_clone(tmp_path: pathlib.Path) -> None:
    h = _Three()
    files = h.files()
    files["list"] = _list_file({"full.bundle": 1, "inc1.bundle": 2})
    biggest = max(len(files["full.bundle"]), len(files["inc1.bundle"]))
    site = _ListServer(h, files, {"all": "list"})
    server = await _serve_lists(site)
    try:
        url = f"http://{server.host}:{server.port}/r"
        refused = await clone_with_bundle(
            url, tmp_path / "a", auto_resolve_token=False, max_bundle_bytes=biggest - 1
        )
        allowed = await clone_with_bundle(
            url, tmp_path / "b", auto_resolve_token=False, max_bundle_bytes=biggest
        )
    finally:
        await server.close()
    assert not refused.success and refused.error_kind == "size-limit"
    assert allowed.success, allowed.error


class _BranchServer(_ListServer):
    """main is at c2 and dev at c3 on the server; ``ls-refs`` is advertised and its requests are recorded."""

    def __init__(self, h: _Three, files: dict[str, bytes], entries: dict[str, str]) -> None:
        super().__init__(h, files, entries)
        self.three = h
        self.ls_refs_requests: list[bytes] = []

    async def info_refs(self, request: web.Request) -> web.Response:
        if request.headers.get("Git-Protocol") == "version=2":
            reply = await super().info_refs(request)
            body = reply.body
            assert isinstance(body, bytes)
            return web.Response(body=body[:-4] + encode_pkt(b"ls-refs=unborn\n") + FLUSH_PKT)
        h = self.three
        body = encode_pkt(b"# service=git-upload-pack\n") + FLUSH_PKT
        body += encode_pkt(f"{h.c2_oid} HEAD\0symref=HEAD:refs/heads/main\n".encode())
        body += encode_pkt(f"{h.c3_oid} refs/heads/dev\n".encode())
        body += encode_pkt(f"{h.c2_oid} refs/heads/main\n".encode())
        return web.Response(body=body + FLUSH_PKT)

    async def upload_pack(self, request: web.Request) -> web.Response:
        data = await request.read()
        h = self.three
        if b"command=ls-refs" in data:
            self.ls_refs_requests.append(data)
            body = encode_pkt(f"{h.c3_oid} refs/heads/dev\n".encode())
            body += encode_pkt(f"{h.c2_oid} refs/heads/main\n".encode())
            return web.Response(body=body + FLUSH_PKT)
        if b"command=fetch" in data:
            self.fetches.append(data)
            from test_bundle_apply import _full, _pack

            pack = _pack([_full(b"commit", h.c2), _full(b"commit", h.c3)])
            body = encode_pkt(b"packfile\n") + encode_pkt(b"\x01" + pack) + FLUSH_PKT
            return web.Response(body=body)
        return await super().upload_pack(request)


async def test_every_server_branch_gets_its_current_tip_after_a_bundle_clone(
    tmp_path: pathlib.Path,
) -> None:
    h = _Three()
    files = h.files()
    # the bundle was built earlier: main and dev both at c1, and a branch the server has since deleted
    files["full.bundle"] = _bundle(
        {"refs/heads/main": h.c1_oid, "refs/heads/dev": h.c1_oid, "refs/heads/gone": h.c1_oid},
        h.first_pack(),
    )
    site = _BranchServer(h, files, {"full": "full.bundle"})
    result = await _clone(site, tmp_path / "w")
    assert result.success, result.error
    # one request carries both wants, and the ls-refs request asked for branches only
    assert len(site.fetches) == 1
    assert f"want {h.c2_oid}".encode() in site.fetches[0]
    assert f"want {h.c3_oid}".encode() in site.fetches[0]
    assert b"ref-prefix refs/heads/" in site.ls_refs_requests[0]
    git_dir = tmp_path / "w" / ".git"
    remote = git_dir / "refs" / "remotes" / "origin"
    assert (remote / "main").read_bytes() == h.c2_oid.encode() + b"\n"
    assert (remote / "dev").read_bytes() == h.c3_oid.encode() + b"\n"
    assert not (remote / "gone").exists()
    assert (git_dir / "refs" / "heads" / "main").read_bytes() == h.c2_oid.encode() + b"\n"
    assert not (git_dir / "refs" / "heads" / "dev").exists()
    _fsck(git_dir)
