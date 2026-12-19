"""A clone with an ``on_progress`` callback completes and reports its phases.

A loopback aiohttp server plays the remote with canned responses (a real, tiny pack), so nothing here touches
a real host.
"""

from __future__ import annotations

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer
from packfab import Repo

from aiogit import ops
from aiogit.core.protocol.pkt_line import FLUSH_PKT, encode_pkt
from aiogit.progress import (
    PHASE_CHECKOUT,
    PHASE_DONE,
    PHASE_FETCH,
    PHASE_FILL,
    Progress,
    ProgressTracker,
)


def _split(pack: bytes, size: int = 60) -> list[bytes]:
    return [pack[i : i + size] for i in range(0, len(pack), size)]


class Remote:
    """Answers the first upload-pack POST with ``packs[0]``, each later one with the next, and counts GETs."""

    def __init__(self, packs: list[bytes]) -> None:
        self.packs = packs
        self.info_gets = 0
        self.posts = 0

    async def info_refs(self, request: web.Request) -> web.Response:
        self.info_gets += 1
        body = encode_pkt(b"version 2\n") + encode_pkt(b"agent=test\n")
        body += encode_pkt(b"fetch=shallow filter\n") + encode_pkt(b"object-format=sha1\n")
        return web.Response(
            body=body + FLUSH_PKT, content_type="application/x-git-upload-pack-advertisement"
        )

    async def upload_pack(self, request: web.Request) -> web.Response:
        await request.read()
        pack = self.packs[min(self.posts, len(self.packs) - 1)]
        self.posts += 1
        body = encode_pkt(b"packfile\n")
        for chunk in _split(pack):
            body += encode_pkt(b"\x01" + chunk)
        return web.Response(
            body=body + FLUSH_PKT, content_type="application/x-git-upload-pack-result"
        )


async def serve(remote: Remote) -> TestServer:
    app = web.Application()
    app.router.add_get("/r.git/info/refs", remote.info_refs)
    app.router.add_post("/r.git/git-upload-pack", remote.upload_pack)
    server = TestServer(app)
    await server.start_server()
    return server


def url(server: TestServer) -> str:
    return f"http://{server.host}:{server.port}/r"


def patch_refs(monkeypatch: pytest.MonkeyPatch, oid: str) -> None:
    async def refs(*args: object, **kwargs: object) -> dict[str, str]:
        return {"HEAD": oid, "refs/heads/main": oid}

    monkeypatch.setattr(ops, "ls_remote_or_raise", refs)


async def test_a_clone_with_a_callback_completes_and_reports_every_phase(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = Repo()
    patch_refs(monkeypatch, repo.commit_oid)
    remote = Remote([repo.pack_without_second_blob(), repo.pack_of_second_blob()])
    server = await serve(remote)
    events: list[Progress] = []
    try:
        result = await ops.clone(url(server), tmp_path / "c", on_progress=events.append)
    finally:
        await server.close()
    assert result.success, result.error
    assert (tmp_path / "c" / "b.txt").read_bytes() == repo.second
    phases = [e.phase for e in events]
    for wanted in (PHASE_FETCH, PHASE_FILL, PHASE_CHECKOUT, PHASE_DONE):
        assert wanted in phases
    assert phases[-1] == PHASE_DONE
    assert phases.index(PHASE_FETCH) < phases.index(PHASE_CHECKOUT) < phases.index(PHASE_DONE)
    totals = [e.bytes_downloaded for e in events]
    assert totals == sorted(totals) and totals[-1] > 0
    assert any(e.extras.get("pack_bytes") for e in events if e.phase == PHASE_FILL)
    assert events[-1].extras["objects"] > 0


async def test_a_callback_that_raises_does_not_fail_the_clone(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = Repo()
    patch_refs(monkeypatch, repo.commit_oid)
    remote = Remote([repo.pack_without_second_blob(), repo.pack_of_second_blob()])
    server = await serve(remote)
    calls: list[Progress] = []

    def broken(event: Progress) -> None:
        calls.append(event)
        raise RuntimeError("handler bug")

    try:
        result = await ops.clone(url(server), tmp_path / "c", on_progress=broken)
    finally:
        await server.close()
    assert result.success, result.error
    assert calls


def test_counts_without_a_field_of_their_own_go_to_extras() -> None:
    events: list[Progress] = []
    tracker = ProgressTracker(events.append)
    tracker.discovered(3)
    tracker.fetch_started(2)
    tracker.fill_started(5)
    tracker.done(9)
    assert events[0].extras == {"refs": 3}
    assert events[1].rounds == 1
    assert events[2].extras == {"missing": 5}
    assert events[3].extras == {"objects": 9}
