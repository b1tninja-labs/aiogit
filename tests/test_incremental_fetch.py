"""Fetching into an existing repository asks only for what it lacks.

The loopback ``git_server`` plays the remote; a test advances the server's repository by a commit after cloning
it, then fetches, and reads the request the server saw to prove the ``have`` lines were sent and only the new
objects came back.
"""

from __future__ import annotations

import asyncio
import hashlib
import os
import pathlib
import shutil
import struct
import subprocess
import zlib

import pytest

from aiogit import (
    FilterNotSupportedError,
    SizeLimitError,
    clone,
    fetch,
    fetch_or_raise,
)
from aiogit.core.protocol.upload_pack import FetchFileResult, GitProtocolV2Client
from aiogit.core.repository.incremental import collect_haves, pack_object_count
from aiogit.errors import FetchError, ObjectNotFoundError

NAME = "octocat/Hello-World"


def _git(*args: str, cwd: pathlib.Path) -> subprocess.CompletedProcess[str]:
    env = {
        k: v
        for k, v in os.environ.items()
        if k.lower() not in ("http_proxy", "https_proxy", "all_proxy")
    }
    return subprocess.run(["git", *args], capture_output=True, text=True, cwd=cwd, env=env)


async def _fsck(dest: pathlib.Path) -> None:
    if shutil.which("git") is None:
        return
    out = await asyncio.to_thread(_git, "fsck", "--full", "--strict", cwd=dest)
    assert out.returncode == 0, out.stdout + out.stderr


def _advance(repo) -> str:  # noqa: ANN001
    """One commit on top of the branch: README changed, one file added, everything else shared."""
    old = repo.head
    prose = b"".join(
        f"line {i:03d}: the quick brown fox jumps over the lazy dog\n".encode() for i in range(40)
    )
    files = {
        "README": b"Hello World!\nSecond line.\nThird line.\n",
        "new.txt": b"brand new\n",
        "docs/prose.txt": prose + b"one more line\n",
        "bin/data.bin": bytes(range(256)),
        "bin/run.sh": (b"#!/bin/sh\necho hello\n", "100755"),
        "empty": b"",
    }
    new = repo.commit(repo.snapshot(files), [old], "Third", 1_300_000_200)
    repo.set_branch("master", new)
    return new


def _packs(dest: pathlib.Path) -> set[pathlib.Path]:
    return set((dest / ".git" / "objects" / "pack").glob("*.pack"))


def _ref(dest: pathlib.Path, name: str) -> str:
    return (dest / ".git" / name).read_text().strip()


def _fetch_requests(server, since: int = 0):  # noqa: ANN001, ANN202
    return server.requests_for("fetch")[since:]


async def test_only_the_new_objects_are_requested_and_received(git_server, tmp_path) -> None:
    repo = git_server.repos[NAME]
    dest = tmp_path / "w"
    first = await clone(git_server.url(NAME), dest, timeout=60)
    assert first.success, first.error
    c2 = repo.head
    before_packs, fetches, v2_adverts = (
        _packs(dest),
        len(git_server.requests_for("fetch")),
        sum("version=2" in r.git_protocol and r.method == "GET" for r in git_server.requests),
    )
    c3 = _advance(repo)

    result = await fetch_or_raise(git_server.url(NAME), dest, timeout=60)

    assert result.success and not result.up_to_date and result.commit_oid == c3
    sent = _fetch_requests(git_server, fetches)
    assert len(sent) == 1, "one pack request, no follow-up rounds"
    assert f"want {c3}" in sent[0].lines and f"have {c2}" in sent[0].lines
    assert sum(
        "version=2" in r.git_protocol and r.method == "GET" for r in git_server.requests
    ) == (v2_adverts + 1), "one capability advertisement for the whole fetch"

    # a commit, the root tree, the changed README and the new file: nothing that was already here
    (new_pack,) = _packs(dest) - before_packs
    assert pack_object_count(new_pack.read_bytes()) == 4
    assert result.object_count == 4
    assert 0 < result.pack_size < len(first.error or "") + 1000

    assert _ref(dest, "refs/remotes/origin/master") == c3
    assert _ref(dest, "refs/heads/master") == c3
    fetch_head = (dest / ".git" / "FETCH_HEAD").read_text()
    assert fetch_head.startswith(f"{c3}\t\tbranch 'master' of ")
    assert (dest / "README").read_bytes() == b"Hello World!\nSecond line.\nThird line.\n"
    assert (dest / "new.txt").read_bytes() == b"brand new\n"
    await _fsck(dest)


async def test_nothing_new_is_an_up_to_date_result_and_asks_the_server_for_nothing(
    git_server, tmp_path
) -> None:
    dest = tmp_path / "w"
    assert (await clone(git_server.url(NAME), dest, timeout=60)).success
    fetches = len(git_server.requests_for("fetch"))
    packs = _packs(dest)

    again = await fetch(git_server.url(NAME), dest, timeout=60)

    assert again.success, again.error
    assert again.up_to_date and again.pack_size == 0 and again.object_count == 0
    assert "up to date" in again.output
    assert len(git_server.requests_for("fetch")) == fetches
    assert _packs(dest) == packs
    await _fsck(dest)


async def test_a_stale_remote_tracking_ref_is_repaired_without_a_request(
    git_server, tmp_path
) -> None:
    repo = git_server.repos[NAME]
    dest = tmp_path / "w"
    assert (await clone(git_server.url(NAME), dest, timeout=60)).success
    head = repo.head
    parent = repo._parents[head][0]
    (dest / ".git" / "refs" / "remotes" / "origin" / "master").write_bytes(parent.encode() + b"\n")
    fetches = len(git_server.requests_for("fetch"))

    result = await fetch_or_raise(git_server.url(NAME), dest, timeout=60)

    assert result.up_to_date
    assert _ref(dest, "refs/remotes/origin/master") == head
    assert len(git_server.requests_for("fetch")) == fetches


async def test_a_shallow_repository_sends_its_boundary_and_stays_shallow(
    git_server, tmp_path
) -> None:
    repo = git_server.repos[NAME]
    dest = tmp_path / "s"
    first = await clone(git_server.url(NAME), dest, depth=1, timeout=60)
    assert first.success, first.error
    c2 = repo.head
    assert (dest / ".git" / "shallow").read_text().split() == [c2]
    before = _packs(dest)
    fetches = len(git_server.requests_for("fetch"))
    c3 = _advance(repo)

    result = await fetch_or_raise(git_server.url(NAME), dest, timeout=60)

    assert result.success and result.commit_oid == c3
    sent = _fetch_requests(git_server, fetches)
    assert len(sent) == 1
    assert f"shallow {c2}" in sent[0].lines and f"have {c2}" in sent[0].lines
    (new_pack,) = _packs(dest) - before
    assert pack_object_count(new_pack.read_bytes()) == 4
    # the boundary did not move: c2 is still where history stops
    assert (dest / ".git" / "shallow").read_text().split() == [c2]
    assert _ref(dest, "refs/heads/master") == c3
    await _fsck(dest)
    if shutil.which("git"):
        count = await asyncio.to_thread(_git, "rev-list", "--count", "HEAD", cwd=dest)
        assert count.stdout.strip() == "2"


async def test_a_diverged_local_branch_keeps_its_ref_and_its_files(git_server, tmp_path) -> None:
    repo = git_server.repos[NAME]
    dest = tmp_path / "w"
    assert (await clone(git_server.url(NAME), dest, timeout=60)).success
    # a local commit the remote does not have, written as loose objects
    local = type(repo)()
    local_commit = local.commit(
        local.snapshot({"mine": b"local work\n"}), [], "Local", 1_300_000_500
    )
    for oid, (kind, body) in local.objects.items():
        name = {1: b"commit", 2: b"tree", 3: b"blob"}[kind]
        raw = name + b" " + str(len(body)).encode() + b"\0" + body
        path = dest / ".git" / "objects" / oid[:2] / oid[2:]
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(zlib.compress(raw))
    (dest / ".git" / "refs" / "heads" / "master").write_bytes(local_commit.encode() + b"\n")
    readme = (dest / "README").read_bytes()
    c3 = _advance(repo)

    result = await fetch_or_raise(git_server.url(NAME), dest, timeout=60)

    assert result.success
    assert _ref(dest, "refs/remotes/origin/master") == c3
    assert _ref(dest, "refs/heads/master") == local_commit
    assert (dest / "README").read_bytes() == readme and not (dest / "new.txt").exists()


async def test_a_spent_byte_cap_leaves_every_ref_where_it_was(git_server, tmp_path) -> None:
    repo = git_server.repos[NAME]
    dest = tmp_path / "w"
    assert (await clone(git_server.url(NAME), dest, timeout=60)).success
    c2 = repo.head
    _advance(repo)

    result = await fetch(git_server.url(NAME), dest, timeout=60, max_bytes=10)

    assert not result.success and result.error_kind == "size-limit"
    with pytest.raises(SizeLimitError):
        await fetch_or_raise(git_server.url(NAME), dest, timeout=60, max_bytes=10)
    assert _ref(dest, "refs/remotes/origin/master") == c2
    assert _ref(dest, "refs/heads/master") == c2
    assert not (dest / "new.txt").exists()


async def test_an_unadvertised_filter_is_refused_unless_require_filter_is_off(
    git_server, tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = git_server.repos[NAME]
    dest = tmp_path / "w"
    assert (await clone(git_server.url(NAME), dest, timeout=60)).success
    _advance(repo)
    real = GitProtocolV2Client.discover_capabilities

    async def without_filter(self: GitProtocolV2Client) -> dict[str, str]:
        caps = await real(self)
        caps["fetch"] = "shallow"
        return caps

    monkeypatch.setattr(GitProtocolV2Client, "discover_capabilities", without_filter)
    fetches = len(git_server.requests_for("fetch"))
    with pytest.raises(FilterNotSupportedError):
        await fetch_or_raise(git_server.url(NAME), dest, timeout=60, filter_spec="blob:none")
    assert len(git_server.requests_for("fetch")) == fetches

    ok = await fetch_or_raise(
        git_server.url(NAME), dest, timeout=60, filter_spec="blob:none", require_filter=False
    )
    assert ok.success and not any(
        line.startswith("filter ") for line in git_server.requests_for("fetch")[-1].lines
    )


async def test_the_token_is_on_every_request_of_a_fetch(git_server, tmp_path) -> None:
    repo = git_server.repos[NAME]
    dest = tmp_path / "w"
    assert (await clone(git_server.url(NAME), dest, timeout=60, auto_resolve_token=False)).success
    _advance(repo)
    mark = len(git_server.requests)

    result = await fetch_or_raise(
        git_server.url(NAME), dest, timeout=60, token="tok", auto_resolve_token=False
    )

    assert result.success
    assert len(git_server.requests) - mark >= 3
    assert {r.authorization for r in git_server.requests[mark:]} == {"Bearer tok"}


async def test_a_thin_pack_that_cannot_be_completed_falls_back_to_the_whole_history(
    git_server, tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from aiogit import ops

    repo = git_server.repos[NAME]
    dest = tmp_path / "w"
    assert (await clone(git_server.url(NAME), dest, timeout=60)).success
    c3 = _advance(repo)

    def cannot(git_dir: pathlib.Path, pack: bytes) -> bytes:
        raise ObjectNotFoundError("a base is not here")

    monkeypatch.setattr(ops, "_complete_thin_pack", cannot)
    result = await fetch_or_raise(git_server.url(NAME), dest, timeout=60)

    assert result.success and _ref(dest, "refs/remotes/origin/master") == c3
    assert (dest / "new.txt").read_bytes() == b"brand new\n"
    await _fsck(dest)


async def test_a_pack_without_the_new_tip_changes_no_ref(
    git_server, tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = git_server.repos[NAME]
    dest = tmp_path / "w"
    assert (await clone(git_server.url(NAME), dest, timeout=60)).success
    c2 = repo.head
    _advance(repo)
    empty = b"PACK" + struct.pack(">II", 2, 0)
    empty += hashlib.sha1(empty).digest()

    async def nothing(self: GitProtocolV2Client, *a: object, **kw: object) -> FetchFileResult:
        return FetchFileResult(pack_size=len(empty), _memory=empty)

    monkeypatch.setattr(GitProtocolV2Client, "fetch_to_file", nothing)
    with pytest.raises(FetchError, match="no ref was changed"):
        await fetch_or_raise(git_server.url(NAME), dest, timeout=60)
    assert _ref(dest, "refs/remotes/origin/master") == c2
    assert not (dest / ".git" / "FETCH_HEAD").exists()


async def test_haves_are_bounded_and_newest_first(git_server, tmp_path) -> None:
    from conftest import FakeRepo

    repo = FakeRepo()
    tip = ""
    for i in range(300):
        tree = repo.snapshot({"f": f"{i}\n".encode()})
        tip = repo.commit(tree, [tip] if tip else [], f"c{i}", 1_300_000_000 + i)
    repo.set_branch("master", tip)
    git_server.repos["long/chain"] = repo
    dest = tmp_path / "w"
    assert (await clone(git_server.url("long/chain"), dest, timeout=120)).success

    haves = await collect_haves(dest / ".git")
    assert len(haves) == 256 and len(set(haves)) == 256
    assert haves[0] == tip

    # one more commit on the server: the request carries the bounded list, and the pack is one commit's worth
    new_tree = repo.snapshot({"f": b"new\n"})
    new = repo.commit(new_tree, [tip], "next", 1_300_001_000)
    repo.set_branch("master", new)
    fetches = len(git_server.requests_for("fetch"))
    result = await fetch_or_raise(git_server.url("long/chain"), dest, timeout=120)
    assert result.success and result.object_count == 3
    (sent,) = _fetch_requests(git_server, fetches)
    assert sum(line.startswith("have ") for line in sent.lines) == 256
