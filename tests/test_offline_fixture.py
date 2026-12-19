"""The offline guard and the loopback git server are themselves tested here.

The server's packs are written by hand in ``conftest.py``, so a bug there would make every ported test
pass against a remote no real git would accept. The cross-check below clones from it with the real git
binary (skipped when there is none); the rest pin what the guard promises.
"""

from __future__ import annotations

import asyncio
import os
import shutil
import socket
import subprocess

import aiohttp
import pytest

from aiogit import ConnectionError_, clone, ls_remote_or_raise

needs_git = pytest.mark.skipif(shutil.which("git") is None, reason="git binary not available")


def _git(*args: str, cwd=None) -> subprocess.CompletedProcess[str]:
    # git honours HTTP(S)_PROXY even for loopback; the fixture is reached directly.
    env = {
        k: v
        for k, v in os.environ.items()
        if k.lower() not in ("http_proxy", "https_proxy", "all_proxy")
    }
    env["NO_PROXY"] = "127.0.0.1,localhost"
    return subprocess.run(["git", *args], capture_output=True, text=True, cwd=cwd, env=env)


# --------------------------------------------------------------------------
# The guard
# --------------------------------------------------------------------------


def test_the_guard_refuses_to_resolve_a_real_name():
    with pytest.raises(socket.gaierror):
        socket.getaddrinfo("github.com", 443)


@pytest.mark.asyncio
async def test_the_guard_refuses_a_connection_to_a_public_address():
    async with aiohttp.ClientSession() as session:
        with pytest.raises(aiohttp.ClientConnectionError):
            await session.get("http://192.0.2.1/", timeout=aiohttp.ClientTimeout(total=5))


@pytest.mark.asyncio
async def test_a_refused_loopback_connection_is_a_connection_error(unused_loopback_url):
    with pytest.raises(ConnectionError_) as info:
        await ls_remote_or_raise(unused_loopback_url, timeout=10)
    assert info.value.kind == "connection"


# --------------------------------------------------------------------------
# The fixture against the real git binary
# --------------------------------------------------------------------------


@needs_git
@pytest.mark.asyncio
async def test_real_git_clones_and_fscks_the_fixture(git_server, tmp_path):
    """Full history: includes the delta-encoded blob, so fsck proves the OFS_DELTA is well formed."""
    dest = tmp_path / "full"
    cloned = await asyncio.to_thread(
        _git, "-c", "protocol.version=2", "clone", git_server.url("octocat/Hello-World"), str(dest)
    )
    assert cloned.returncode == 0, cloned.stderr
    fsck = await asyncio.to_thread(_git, "fsck", "--full", "--strict", cwd=dest)
    assert fsck.returncode == 0, fsck.stdout + fsck.stderr
    log = await asyncio.to_thread(_git, "log", "--format=%s", cwd=dest)
    assert log.stdout.split("\n")[:2] == ["Add files", "Initial commit"]
    mode = await asyncio.to_thread(_git, "ls-files", "-s", "bin/run.sh", cwd=dest)
    assert mode.stdout.startswith("100755")
    assert git_server.requests_for("ls-refs"), "git never used protocol v2 ls-refs"


@needs_git
@pytest.mark.asyncio
async def test_real_git_shallow_and_blobless_clones_of_the_fixture(git_server, tmp_path):
    url = git_server.url("octocat/Hello-World")
    shallow = await asyncio.to_thread(
        _git, "-c", "protocol.version=2", "clone", "--depth", "1", url, str(tmp_path / "s")
    )
    assert shallow.returncode == 0, shallow.stderr
    count = await asyncio.to_thread(_git, "rev-list", "--count", "HEAD", cwd=tmp_path / "s")
    assert count.stdout.strip() == "1"

    blobless = await asyncio.to_thread(
        _git,
        "-c",
        "protocol.version=2",
        "clone",
        "--filter=blob:none",
        "--no-checkout",
        url,
        str(tmp_path / "b"),
    )
    assert blobless.returncode == 0, blobless.stderr


@needs_git
@pytest.mark.asyncio
async def test_an_aiogit_clone_of_every_fixture_repo_passes_fsck(git_server, tmp_path):
    for name in ("octocat/Hello-World", "octocat/Spoon-Knife", "git/git"):
        dest = tmp_path / name.replace("/", "_")
        result = await clone(git_server.url(name), dest, timeout=60)
        assert result.success, result.error
        fsck = await asyncio.to_thread(_git, "fsck", "--full", cwd=dest)
        assert fsck.returncode == 0, fsck.stdout + fsck.stderr


# --------------------------------------------------------------------------
# Behaviour only the fixture can stage
# --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_blobs_a_shallow_pack_omits_are_fetched_by_oid(git_server, tmp_path):
    """The fill rounds: the server leaves two blobs out of the commit-rooted pack and returns them on request."""
    dest = tmp_path / "fill"
    result = await clone(git_server.url("withheld/blobs"), dest, depth=1, timeout=60)
    assert result.success, result.error
    assert (dest / "a.txt").read_bytes() == b"withheld one\n"
    assert (dest / "sub" / "b.txt").read_bytes() == b"withheld two\n"
    assert len(git_server.requests_for("fetch")) >= 2, "no follow-up fetch for the omitted blobs"
    if shutil.which("git"):
        fsck = await asyncio.to_thread(_git, "fsck", "--full", cwd=dest)
        assert fsck.returncode == 0, fsck.stdout + fsck.stderr


@pytest.mark.asyncio
async def test_a_blobless_clone_receives_no_blob_objects(git_server, tmp_path):
    from aiogit import blobless_clone

    result = await blobless_clone(git_server.url("octocat/Hello-World"), tmp_path / "b", timeout=60)
    assert result.success, result.error
    assert any(
        line.startswith("filter blob:none") for line in git_server.requests_for("fetch")[0].lines
    )
    assert not (tmp_path / "b" / "README").exists()


# --------------------------------------------------------------------------
# Real hosts: the only tests that need --network
# --------------------------------------------------------------------------


@pytest.mark.network
@pytest.mark.asyncio
async def test_a_real_github_shallow_clone(tmp_path):
    """What the fixture cannot vouch for: GitHub's own server, its thin packs and its omitted blobs."""
    result = await clone(
        "https://github.com/octocat/Hello-World.git", tmp_path / "c", depth=1, timeout=120
    )
    assert result.success, result.error
    assert len(result.commit_oid) == 40
    assert any(p.is_file() for p in (tmp_path / "c").iterdir() if p.name != ".git")
