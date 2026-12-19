"""``fetch --prune``: a remote-tracking branch the server no longer has is removed, local branches never are.

The loopback ``git_server`` serves ``multi/refs`` (``master`` with ``HEAD``, ``dev``, ``feature/x``, a lightweight tag
``v0.1`` and an annotated tag ``v1.0``); a test deletes refs on the served repository between fetches.
"""

from __future__ import annotations

import io
import pathlib

import pytest

from aiogit import NativeGitResult, cli, clone, clone_or_raise, fetch, fetch_or_raise
from aiogit.core.repository.refs import list_refs

NAME = "multi/refs"


def _remote_refs(dest: pathlib.Path, remote: str = "origin") -> dict[str, str]:
    return list_refs(dest / ".git", (f"refs/remotes/{remote}/",))


async def _cloned(git_server, dest: pathlib.Path, **kw) -> NativeGitResult:  # noqa: ANN001
    result = await clone_or_raise(git_server.url(NAME), dest, timeout=60, branches="*", **kw)
    assert result.success
    return result


async def test_a_branch_the_server_deleted_is_pruned_and_reported(git_server, tmp_path) -> None:  # noqa: ANN001
    repo = git_server.repos[NAME]
    dest = tmp_path / "c"
    await _cloned(git_server, dest)
    assert set(_remote_refs(dest)) == {
        "refs/remotes/origin/master",
        "refs/remotes/origin/dev",
        "refs/remotes/origin/feature/x",
    }
    del repo.refs["refs/heads/dev"]
    del repo.refs["refs/heads/feature/x"]

    plain = await fetch_or_raise(git_server.url(NAME), dest, timeout=60, branches="*")
    assert plain.pruned == []
    assert "refs/remotes/origin/dev" in _remote_refs(dest)

    result = await fetch_or_raise(git_server.url(NAME), dest, timeout=60, branches="*", prune=True)
    assert result.pruned == ["refs/remotes/origin/dev", "refs/remotes/origin/feature/x"]
    assert set(_remote_refs(dest)) == {"refs/remotes/origin/master"}
    # the directory of a pruned nested branch is gone too
    assert not (dest / ".git" / "refs" / "remotes" / "origin" / "feature").exists()
    assert (dest / ".git" / "refs" / "remotes" / "origin").is_dir()


async def test_prune_applies_when_only_the_remote_head_is_fetched(git_server, tmp_path) -> None:  # noqa: ANN001
    repo = git_server.repos[NAME]
    dest = tmp_path / "c"
    await _cloned(git_server, dest)
    del repo.refs["refs/heads/dev"]
    result = await fetch_or_raise(git_server.url(NAME), dest, timeout=60, prune=True)
    assert result.up_to_date and result.pruned == ["refs/remotes/origin/dev"]
    assert set(_remote_refs(dest)) == {
        "refs/remotes/origin/master",
        "refs/remotes/origin/feature/x",
    }


async def test_local_branches_and_other_remotes_are_never_touched(git_server, tmp_path) -> None:  # noqa: ANN001
    repo = git_server.repos[NAME]
    dest = tmp_path / "c"
    await _cloned(git_server, dest)
    tip = repo.refs["refs/heads/master"]
    # a local branch named like the one the server deletes, a branch of another remote with the same name
    (dest / ".git" / "refs" / "heads" / "dev").write_bytes(tip.encode() + b"\n")
    other = dest / ".git" / "refs" / "remotes" / "upstream"
    other.mkdir(parents=True)
    (other / "dev").write_bytes(tip.encode() + b"\n")
    del repo.refs["refs/heads/dev"]
    result = await fetch_or_raise(git_server.url(NAME), dest, timeout=60, prune=True)
    assert result.pruned == ["refs/remotes/origin/dev"]
    assert list_refs(dest / ".git", ("refs/heads/",))["refs/heads/dev"] == tip
    assert (other / "dev").read_bytes() == tip.encode() + b"\n"


async def test_prune_follows_the_remote_name(git_server, tmp_path) -> None:  # noqa: ANN001
    repo = git_server.repos[NAME]
    dest = tmp_path / "c"
    await _cloned(git_server, dest)
    await fetch_or_raise(git_server.url(NAME), dest, timeout=60, branches="*", remote_name="up")
    assert "refs/remotes/up/dev" in _remote_refs(dest, "up")
    del repo.refs["refs/heads/dev"]
    result = await fetch_or_raise(
        git_server.url(NAME), dest, timeout=60, branches="*", remote_name="up", prune=True
    )
    assert result.pruned == ["refs/remotes/up/dev"]
    assert "refs/remotes/origin/dev" in _remote_refs(dest, "origin")


async def test_a_tag_that_came_from_the_remote_is_pruned_with_tags_but_a_local_tag_is_not(
    git_server,  # noqa: ANN001
    tmp_path,  # noqa: ANN001
) -> None:
    repo = git_server.repos[NAME]
    dest = tmp_path / "c"
    await _cloned(git_server, dest, tags=True)
    tags = list_refs(dest / ".git", ("refs/tags/",))
    assert set(tags) == {"refs/tags/v0.1", "refs/tags/v1.0"}
    local = repo.refs["refs/heads/master"]
    (dest / ".git" / "refs" / "tags" / "mine").write_bytes(local.encode() + b"\n")
    del repo.refs["refs/tags/v0.1"]

    # without tags=True only branches are pruned
    kept = await fetch_or_raise(git_server.url(NAME), dest, timeout=60, prune=True)
    assert kept.pruned == []
    assert "refs/tags/v0.1" in list_refs(dest / ".git", ("refs/tags/",))

    result = await fetch_or_raise(git_server.url(NAME), dest, timeout=60, tags=True, prune=True)
    assert result.pruned == ["refs/tags/v0.1"]
    assert set(list_refs(dest / ".git", ("refs/tags/",))) == {"refs/tags/v1.0", "refs/tags/mine"}


async def test_a_recorded_tag_a_person_moved_is_left_alone(git_server, tmp_path) -> None:  # noqa: ANN001
    repo = git_server.repos[NAME]
    dest = tmp_path / "c"
    await _cloned(git_server, dest, tags=True)
    moved = repo.refs["refs/heads/dev"]
    (dest / ".git" / "refs" / "tags" / "v0.1").write_bytes(moved.encode() + b"\n")
    del repo.refs["refs/tags/v0.1"]
    result = await fetch_or_raise(git_server.url(NAME), dest, timeout=60, tags=True, prune=True)
    assert result.pruned == []
    assert list_refs(dest / ".git", ("refs/tags/",))["refs/tags/v0.1"] == moved


async def test_a_pruned_branch_does_not_block_a_new_branch_under_its_name(
    git_server,  # noqa: ANN001
    tmp_path,  # noqa: ANN001
) -> None:
    repo = git_server.repos[NAME]
    dest = tmp_path / "c"
    await _cloned(git_server, dest)
    # "dev" becomes a directory: refs/heads/dev/one
    repo.add_branch("dev/one", repo.refs.pop("refs/heads/dev"))
    result = await fetch_or_raise(git_server.url(NAME), dest, timeout=60, branches="*", prune=True)
    assert result.pruned == ["refs/remotes/origin/dev"]
    assert "refs/remotes/origin/dev/one" in _remote_refs(dest)


async def test_the_result_style_fetch_and_the_cli_take_prune(git_server, tmp_path, capsys) -> None:  # noqa: ANN001
    repo = git_server.repos[NAME]
    dest = tmp_path / "c"
    await _cloned(git_server, dest)
    del repo.refs["refs/heads/dev"]
    result = await fetch(git_server.url(NAME), dest, timeout=60, prune=True)
    assert result.success and result.pruned == ["refs/remotes/origin/dev"]

    del repo.refs["refs/heads/feature/x"]
    out, err = io.StringIO(), io.StringIO()
    code = await cli.run(["fetch", git_server.url(NAME), str(dest), "--prune", "-q"], out, err)
    assert code == 0, err.getvalue()
    assert "pruned refs/remotes/origin/feature/x" in out.getvalue()
    assert set(_remote_refs(dest)) == {"refs/remotes/origin/master"}


async def test_clone_into_a_directory_with_stale_tracking_refs_can_prune_them(
    git_server,  # noqa: ANN001
    tmp_path,  # noqa: ANN001
) -> None:
    dest = tmp_path / "c"
    await _cloned(git_server, dest)
    stale = dest / ".git" / "refs" / "remotes" / "origin" / "gone"
    stale.write_bytes(git_server.repos[NAME].refs["refs/heads/master"].encode() + b"\n")
    again = await clone(git_server.url(NAME), dest, timeout=60, prune=True)
    assert again.success and again.pruned == ["refs/remotes/origin/gone"]
    assert not stale.exists()


async def test_nothing_is_pruned_when_the_fetch_fails(git_server, tmp_path) -> None:  # noqa: ANN001
    repo = git_server.repos[NAME]
    dest = tmp_path / "c"
    await _cloned(git_server, dest)
    del repo.refs["refs/heads/dev"]
    with pytest.raises(Exception, match="no branch"):
        await fetch_or_raise(
            git_server.url(NAME), dest, timeout=60, branches=["nonesuch"], prune=True
        )
    assert "refs/remotes/origin/dev" in _remote_refs(dest)


def test_delete_ref_removes_the_loose_file_the_packed_line_and_its_peel_line(
    tmp_path: pathlib.Path,
) -> None:
    from aiogit.core.repository.refs import delete_ref

    git_dir = tmp_path / ".git"
    a, b = "a" * 40, "b" * 40
    (git_dir / "refs" / "remotes" / "origin" / "x").mkdir(parents=True)
    (git_dir / "refs" / "remotes" / "origin" / "x" / "y").write_bytes(a.encode() + b"\n")
    (git_dir / "packed-refs").write_bytes(
        f"# pack-refs with: peeled\n{a} refs/remotes/origin/x/y\n{b} refs/tags/t\n^{a}\n"
        f"{a} refs/tags/u\n".encode()
    )
    assert delete_ref(git_dir, "refs/remotes/origin/x/y", keep_dir="refs/remotes/origin")
    assert not (git_dir / "refs" / "remotes" / "origin" / "x").exists()
    assert (git_dir / "refs" / "remotes" / "origin").is_dir()
    assert delete_ref(git_dir, "refs/tags/t")
    assert (git_dir / "packed-refs").read_text() == f"# pack-refs with: peeled\n{a} refs/tags/u\n"
    assert not delete_ref(git_dir, "refs/tags/missing")
    with pytest.raises(ValueError):
        delete_ref(git_dir, "HEAD")
    with pytest.raises(ValueError):
        delete_ref(git_dir, "refs/../config")


# ---- a server that advertises nothing


async def _empty_server():  # noqa: ANN202
    """A loopback server whose advertisement and ``ls-refs`` answer hold no refs at all."""
    from aiohttp import web
    from aiohttp.test_utils import TestServer

    def pkt(data: bytes) -> bytes:
        return f"{len(data) + 4:04x}".encode() + data

    async def handler(request: web.Request) -> web.Response:
        if request.method == "POST":
            return web.Response(body=b"0000")
        if "version=2" in request.headers.get("Git-Protocol", ""):
            body = pkt(b"version 2\n") + pkt(b"ls-refs\n") + pkt(b"fetch=shallow\n") + b"0000"
        else:
            body = pkt(b"# service=git-upload-pack\n") + b"0000" + b"0000"
        return web.Response(body=body)

    app = web.Application()
    app.router.add_route("*", "/{tail:.*}", handler)
    server = TestServer(app)
    await server.start_server()
    return server


async def test_prune_refuses_an_empty_advertisement_and_deletes_nothing(
    git_server, tmp_path
) -> None:  # noqa: ANN001
    from aiogit.errors import AiogitError

    dest = tmp_path / "c"
    await _cloned(git_server, dest)
    before = _remote_refs(dest)
    assert len(before) == 3
    server = await _empty_server()
    try:
        url = f"http://{server.host}:{server.port}/r.git"
        with pytest.raises(AiogitError, match="prune_empty=True"):
            await fetch_or_raise(url, dest, timeout=60, branches="*", prune=True)
        result = await fetch(url, dest, timeout=60, branches="*", prune=True)
        assert not result.success and "prune_empty=True" in (result.error or "")
        assert _remote_refs(dest) == before
        # without prune the same server changes nothing and is not an error of this kind
        plain = await fetch_or_raise(url, dest, timeout=60, branches="nomatch*")
        assert plain.pruned == [] and _remote_refs(dest) == before
    finally:
        await server.close()


async def test_prune_empty_true_allows_pruning_everything(git_server, tmp_path) -> None:  # noqa: ANN001
    dest = tmp_path / "c"
    await _cloned(git_server, dest)
    server = await _empty_server()
    try:
        url = f"http://{server.host}:{server.port}/r.git"
        result = await fetch_or_raise(
            url, dest, timeout=60, branches="nomatch*", prune=True, prune_empty=True
        )
        assert len(result.pruned) == 3
        assert _remote_refs(dest) == {}
    finally:
        await server.close()


async def test_prune_with_no_remote_tracking_branches_is_not_refused_for_an_empty_server(
    git_server,  # noqa: ANN001
    tmp_path,  # noqa: ANN001
) -> None:
    dest = tmp_path / "c"
    await _cloned(git_server, dest)
    for ref in list(_remote_refs(dest)):
        (dest / ".git" / ref).unlink()
    server = await _empty_server()
    try:
        url = f"http://{server.host}:{server.port}/r.git"
        result = await fetch_or_raise(url, dest, timeout=60, branches="nomatch*", prune=True)
        assert result.pruned == []
    finally:
        await server.close()


async def _tags_only_clone(git_server, dest: pathlib.Path) -> None:  # noqa: ANN001
    """A clone with fetched tags on record and no remote-tracking branch, so only the tag record is at risk."""
    await _cloned(git_server, dest, tags=True)
    for ref in list(_remote_refs(dest)):
        (dest / ".git" / ref).unlink()
    assert list_refs(dest / ".git", ("refs/tags/",))


async def test_prune_with_tags_refuses_an_advertisement_with_no_branches_and_no_tags(
    git_server,  # noqa: ANN001
    tmp_path,  # noqa: ANN001
) -> None:
    from aiogit.errors import AiogitError

    dest = tmp_path / "c"
    await _tags_only_clone(git_server, dest)
    tags = list_refs(dest / ".git", ("refs/tags/",))
    server = await _empty_server()
    try:
        url = f"http://{server.host}:{server.port}/r.git"
        with pytest.raises(AiogitError, match="no branches and no tags.*prune_empty=True"):
            await fetch_or_raise(url, dest, timeout=60, branches="nomatch*", tags=True, prune=True)
        assert list_refs(dest / ".git", ("refs/tags/",)) == tags
        # without tags the tags are not pruned, so there is nothing to protect
        plain = await fetch_or_raise(url, dest, timeout=60, branches="nomatch*", prune=True)
        assert plain.pruned == []
        # prune_empty is the same remedy
        result = await fetch_or_raise(
            url, dest, timeout=60, branches="nomatch*", tags=True, prune=True, prune_empty=True
        )
        assert sorted(result.pruned) == sorted(tags)
        assert list_refs(dest / ".git", ("refs/tags/",)) == {}
    finally:
        await server.close()


async def test_prune_with_tags_still_drops_every_tag_of_a_server_that_has_branches(
    git_server,  # noqa: ANN001
    tmp_path,  # noqa: ANN001
) -> None:
    repo = git_server.repos[NAME]
    dest = tmp_path / "c"
    await _cloned(git_server, dest, tags=True)
    for ref in [r for r in repo.refs if r.startswith("refs/tags/")]:
        del repo.refs[ref]
    result = await fetch_or_raise(
        git_server.url(NAME), dest, timeout=60, branches="*", tags=True, prune=True
    )
    assert sorted(result.pruned) == ["refs/tags/v0.1", "refs/tags/v1.0"]


async def test_clone_with_prune_refuses_an_empty_advertisement_like_fetch(
    git_server, tmp_path
) -> None:  # noqa: ANN001
    """A clone into a directory that already holds remote-tracking refs can prune, so it needs the same guard."""
    from aiogit.errors import AiogitError

    dest = tmp_path / "c"
    await _cloned(git_server, dest, tags=True)
    branches = _remote_refs(dest)
    tags = list_refs(dest / ".git", ("refs/tags/",))
    server = await _empty_server()
    try:
        url = f"http://{server.host}:{server.port}/r.git"
        with pytest.raises(AiogitError, match="prune_empty=True"):
            await clone_or_raise(url, dest, timeout=60, branches="*", prune=True)
        result = await clone(url, dest, timeout=60, branches="*", prune=True)
        assert not result.success and "prune_empty=True" in (result.error or "")
        assert _remote_refs(dest) == branches
        # tags only: no branch left, the recorded tags are what is at risk
        for ref in branches:
            (dest / ".git" / ref).unlink()
        with pytest.raises(AiogitError, match="no branches and no tags.*prune_empty=True"):
            await clone_or_raise(url, dest, timeout=60, branches="*", tags=True, prune=True)
        assert list_refs(dest / ".git", ("refs/tags/",)) == tags
    finally:
        await server.close()
