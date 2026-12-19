"""Fetching and cloning more than the remote HEAD: other branches, tags, and a remote under another name.

The loopback ``git_server`` serves ``multi/refs``: ``master`` (``HEAD``), ``dev`` and ``feature/x``, a lightweight
tag ``v0.1`` and an annotated tag ``v1.0``. Each test reads the requests the server saw to prove how the tips
were learnt and asked for, and uses the real git binary, when there is one, to read what was written.
"""

from __future__ import annotations

import io
import os
import pathlib
import shutil
import subprocess

import pytest

from aiogit import (
    ConfigurationError,
    FetchError,
    clone,
    clone_or_raise,
    cli,
    fetch,
    fetch_or_raise,
)
from aiogit.core.repository.checkout import ObjectExtractor
from aiogit.core.repository.refs import list_refs, resolve_rev

NAME = "multi/refs"


def _git(dest: pathlib.Path, *args: str) -> subprocess.CompletedProcess[str]:
    env = {
        k: v
        for k, v in os.environ.items()
        if k.lower() not in ("http_proxy", "https_proxy", "all_proxy")
    }
    return subprocess.run(["git", *args], capture_output=True, text=True, cwd=dest, env=env)


def _fsck(dest: pathlib.Path) -> None:
    if shutil.which("git") is None:
        return
    out = _git(dest, "fsck", "--full", "--strict")
    assert out.returncode == 0, out.stdout + out.stderr


def _refs(dest: pathlib.Path, prefix: str) -> dict[str, str]:
    return list_refs(dest / ".git", (prefix,))


def _wants(request) -> set[str]:  # noqa: ANN001
    return {ln[5:] for ln in request.lines if ln.startswith("want ")}


def _ls_refs_prefixes(server) -> list[list[str]]:  # noqa: ANN001
    return [
        [ln[len("ref-prefix ") :] for ln in r.lines if ln.startswith("ref-prefix ")]
        for r in server.requests_for("ls-refs")
    ]


@pytest.fixture
def repo(git_server):  # noqa: ANN001, ANN201
    return git_server.repos[NAME]


async def test_a_default_fetch_still_asks_only_for_the_remote_head(
    git_server, tmp_path, repo
) -> None:
    dest = tmp_path / "c"
    assert (await clone(git_server.url(NAME), dest, timeout=60)).success
    assert git_server.requests_for("ls-refs") == [], "a default clone needs no ls-refs request"

    result = await fetch_or_raise(git_server.url(NAME), dest, timeout=60)

    assert result.up_to_date
    assert git_server.requests_for("ls-refs") == []
    assert set(_refs(dest, "refs/remotes/")) == {"refs/remotes/origin/master"}
    assert _refs(dest, "refs/tags/") == {}


async def test_clone_of_every_branch_and_tag_in_one_request(git_server, tmp_path, repo) -> None:
    dest = tmp_path / "c"

    result = await clone_or_raise(git_server.url(NAME), dest, timeout=60, branches="*", tags=True)

    assert result.commit_oid == repo.refs["refs/heads/master"]
    (request,) = git_server.requests_for("fetch")
    assert _wants(request) == set(repo.refs.values()), "every branch tip and both tags, together"
    assert _ls_refs_prefixes(git_server) == [["refs/heads/", "refs/tags/"]]
    assert _refs(dest, "refs/remotes/origin/") == {
        "refs/remotes/origin/master": repo.refs["refs/heads/master"],
        "refs/remotes/origin/dev": repo.refs["refs/heads/dev"],
        "refs/remotes/origin/feature/x": repo.refs["refs/heads/feature/x"],
    }
    assert _refs(dest, "refs/tags/") == {
        "refs/tags/v0.1": repo.refs["refs/tags/v0.1"],
        "refs/tags/v1.0": repo.refs["refs/tags/v1.0"],
    }
    assert repo.refs["refs/tags/v1.0"] != repo.refs["refs/heads/master"], (
        "the annotated tag has its own object"
    )
    assert set(result.refs_updated) >= {
        "refs/heads/master",
        "refs/tags/v1.0",
        "refs/remotes/origin/dev",
    }
    assert (dest / "master.txt").is_file() and not (dest / "dev.txt").exists()
    assert await resolve_rev(dest / ".git", "v1.0") == repo.refs["refs/heads/master"], (
        "tag peels to its commit"
    )
    assert await resolve_rev(dest / ".git", "origin/feature/x") == repo.refs["refs/heads/feature/x"]
    assert (
        await ObjectExtractor(dest / ".git").extract_object(repo.refs["refs/tags/v1.0"]) is not None
    )
    _fsck(dest)
    if shutil.which("git"):
        assert _git(dest, "status", "--porcelain").stdout == ""
        assert sorted(_git(dest, "tag", "-l").stdout.split()) == ["v0.1", "v1.0"]
        assert _git(dest, "cat-file", "-t", "v1.0").stdout.strip() == "tag"
        assert sorted(_git(dest, "branch", "-r").stdout.split()) == [
            "origin/dev",
            "origin/feature/x",
            "origin/master",
        ]


async def test_clone_under_another_remote_name_writes_nothing_under_origin(
    git_server, tmp_path, repo
) -> None:
    dest = tmp_path / "c"

    result = await clone(git_server.url(NAME), dest, timeout=60, remote_name="upstream")

    assert result.success, result.error
    assert set(_refs(dest, "refs/remotes/")) == {"refs/remotes/upstream/master"}
    assert not (dest / ".git" / "refs" / "remotes" / "origin").exists()
    config = (dest / ".git" / "config").read_text()
    assert '[remote "upstream"]' in config and "refs/remotes/upstream/*" in config
    again = await fetch_or_raise(git_server.url(NAME), dest, timeout=60, remote_name="upstream")
    assert again.up_to_date


async def test_a_clone_of_chosen_branches_checks_out_the_head_branch_when_it_is_one(
    git_server, tmp_path, repo
) -> None:
    dest = tmp_path / "c"

    result = await clone_or_raise(
        git_server.url(NAME), dest, timeout=60, branches=["dev", "master"]
    )

    assert result.commit_oid == repo.refs["refs/heads/master"]
    assert set(_refs(dest, "refs/remotes/")) == {
        "refs/remotes/origin/dev",
        "refs/remotes/origin/master",
    }
    assert (dest / ".git" / "HEAD").read_text().strip() == "ref: refs/heads/master"

    only_dev = tmp_path / "d"
    result = await clone_or_raise(git_server.url(NAME), only_dev, timeout=60, branches="dev")
    assert result.commit_oid == repo.refs["refs/heads/dev"]
    assert (only_dev / ".git" / "HEAD").read_text().strip() == "ref: refs/heads/dev"
    assert (only_dev / "dev.txt").is_file()
    assert set(_refs(only_dev, "refs/remotes/")) == {"refs/remotes/origin/dev"}
    _fsck(only_dev)


async def test_fetching_other_branches_into_a_head_only_clone(git_server, tmp_path, repo) -> None:
    dest = tmp_path / "c"
    assert (await clone(git_server.url(NAME), dest, timeout=60)).success
    master = repo.refs["refs/heads/master"]
    fetches = len(git_server.requests_for("fetch"))

    result = await fetch_or_raise(
        git_server.url(NAME), dest, timeout=60, branches=["dev", "feature/*"], tags=True
    )

    assert result.success and not result.up_to_date
    assert _ls_refs_prefixes(git_server)[-1] == [
        "refs/heads/dev",
        "refs/heads/feature/",
        "refs/tags/",
    ]
    sent = git_server.requests_for("fetch")[fetches:]
    assert len(sent) == 1, "all the tips in one fetch request"
    # v0.1 points at a commit the clone holds, so only the new tips (and the tag object) are asked for
    assert _wants(sent[0]) == {
        repo.refs["refs/heads/dev"],
        repo.refs["refs/heads/feature/x"],
        repo.refs["refs/tags/v1.0"],
    }
    assert f"have {master}" in sent[0].lines
    assert _refs(dest, "refs/remotes/origin/") == {
        "refs/remotes/origin/master": master,
        "refs/remotes/origin/dev": repo.refs["refs/heads/dev"],
        "refs/remotes/origin/feature/x": repo.refs["refs/heads/feature/x"],
    }
    assert set(_refs(dest, "refs/tags/")) == {"refs/tags/v0.1", "refs/tags/v1.0"}
    assert _refs(dest, "refs/heads/") == {"refs/heads/master": master}, (
        "the local branch did not move"
    )
    fetch_head = (dest / ".git" / "FETCH_HEAD").read_text().splitlines()
    assert fetch_head[0].startswith(f"{repo.refs['refs/heads/dev']}\t\tbranch 'dev' of ")
    assert any("not-for-merge\tbranch 'feature/x'" in ln for ln in fetch_head)
    assert any("not-for-merge\ttag 'v1.0'" in ln for ln in fetch_head)
    _fsck(dest)


async def test_a_second_fetch_sends_only_what_changed_as_wants_with_the_old_tips_as_haves(
    git_server, tmp_path, repo
) -> None:
    dest = tmp_path / "c"
    assert (await clone(git_server.url(NAME), dest, timeout=60, branches="*", tags=True)).success
    old_dev = repo.refs["refs/heads/dev"]
    new_dev = repo.commit(
        repo.snapshot({"README": b"multi\n", "dev.txt": b"dev only\n", "more.txt": b"more\n"}),
        [old_dev],
        "More on dev",
        1_300_002_500,
    )
    repo.add_branch("dev", new_dev)
    fetches = len(git_server.requests_for("fetch"))

    result = await fetch_or_raise(git_server.url(NAME), dest, timeout=60, branches="*", tags=True)

    (sent,) = git_server.requests_for("fetch")[fetches:]
    assert _wants(sent) == {new_dev}
    assert f"have {old_dev}" in sent.lines
    assert result.object_count == 3, "a commit, its tree and the one new blob"
    assert _refs(dest, "refs/remotes/origin/")["refs/remotes/origin/dev"] == new_dev
    unchanged = await fetch_or_raise(
        git_server.url(NAME), dest, timeout=60, branches="*", tags=True
    )
    assert unchanged.up_to_date
    assert len(git_server.requests_for("fetch")) == fetches + 1
    _fsck(dest)


async def test_head_and_tags_without_other_branches(git_server, tmp_path, repo) -> None:
    dest = tmp_path / "c"
    assert (await clone(git_server.url(NAME), dest, timeout=60)).success

    result = await fetch(git_server.url(NAME), dest, timeout=60, tags=True)

    assert result.success, result.error
    assert set(_refs(dest, "refs/tags/")) == {"refs/tags/v0.1", "refs/tags/v1.0"}
    assert set(_refs(dest, "refs/remotes/")) == {"refs/remotes/origin/master"}
    assert _ls_refs_prefixes(git_server) == [["refs/tags/"]]


async def test_an_existing_tag_at_another_object_is_not_overwritten(
    git_server, tmp_path, repo
) -> None:
    dest = tmp_path / "c"
    assert (await clone(git_server.url(NAME), dest, timeout=60)).success
    (dest / ".git" / "refs" / "tags" / "v0.1").write_bytes(
        repo.refs["refs/heads/dev"].encode() + b"\n"
    )

    result = await fetch_or_raise(git_server.url(NAME), dest, timeout=60, tags=True)

    assert _refs(dest, "refs/tags/")["refs/tags/v0.1"] == repo.refs["refs/heads/dev"]
    assert result.refs_rejected == {"refs/tags/v0.1": repo.refs["refs/tags/v0.1"]}
    assert "refs/tags/v1.0" in result.refs_updated


async def test_a_branch_the_remote_lacks_is_an_error_and_changes_nothing(
    git_server, tmp_path, repo
) -> None:
    dest = tmp_path / "c"
    assert (await clone(git_server.url(NAME), dest, timeout=60)).success
    before = _refs(dest, "refs/")

    with pytest.raises(FetchError, match="no branch 'nope'"):
        await fetch_or_raise(git_server.url(NAME), dest, timeout=60, branches=["dev", "nope"])

    assert _refs(dest, "refs/") == before
    nothing = await fetch_or_raise(git_server.url(NAME), dest, timeout=60, branches="nomatch/*")
    assert nothing.up_to_date and nothing.commit_oid == "" and _refs(dest, "refs/") == before


async def test_a_remote_name_that_cannot_be_a_ref_component_is_refused_before_any_request(
    git_server, tmp_path
) -> None:
    for bad in ("", "a b", "..", "x:y", "-dash"):
        with pytest.raises(ConfigurationError):
            await fetch_or_raise(git_server.url(NAME), tmp_path, remote_name=bad)
        with pytest.raises(ConfigurationError):
            await clone_or_raise(git_server.url(NAME), tmp_path / "c", remote_name=bad)
    assert git_server.requests == []


async def test_the_cli_passes_remote_name_branch_and_tags_through(
    git_server, tmp_path, repo
) -> None:
    dest = tmp_path / "c"
    out, err = io.StringIO(), io.StringIO()

    code = await cli.run(
        [
            "clone",
            git_server.url(NAME),
            str(dest),
            "-q",
            "--remote-name",
            "up",
            "--branch",
            "dev",
            "--tags",
        ],
        out,
        err,
    )

    assert code == cli.EXIT_OK, err.getvalue()
    assert set(_refs(dest, "refs/remotes/")) == {"refs/remotes/up/dev"}
    assert set(_refs(dest, "refs/tags/")) == {"refs/tags/v0.1", "refs/tags/v1.0"}

    code = await cli.run(
        [
            "fetch",
            git_server.url(NAME),
            str(dest),
            "-q",
            "--remote-name",
            "up",
            "--branch",
            "*",
            "--branch",
            "x",
        ],
        io.StringIO(),
        err,
    )
    assert code == cli.EXIT_PROTOCOL, "the plain name 'x' is not a branch the remote has"
    code = await cli.run(
        ["fetch", git_server.url(NAME), str(dest), "-q", "--remote-name", "up", "--branch", "*"],
        io.StringIO(),
        err,
    )
    assert code == cli.EXIT_OK, err.getvalue()
    assert set(_refs(dest, "refs/remotes/up/")) == {
        "refs/remotes/up/master",
        "refs/remotes/up/dev",
        "refs/remotes/up/feature/x",
    }


async def test_ls_refs_filters_by_prefix_and_reports_peeled_tags_and_symrefs(
    git_server, repo
) -> None:
    from aiogit import GitProtocolV2Client

    client = GitProtocolV2Client(git_server.url(NAME), timeout=30)

    tags = {r.name: r for r in await client.ls_refs(["refs/tags/"])}
    assert set(tags) == {"refs/tags/v0.1", "refs/tags/v1.0"}
    assert tags["refs/tags/v1.0"].peeled == repo.refs["refs/heads/master"]
    assert tags["refs/tags/v0.1"].peeled is None

    head_and_dev = {r.name: r for r in await client.ls_refs(["HEAD", "refs/heads/dev"])}
    assert set(head_and_dev) == {"HEAD", "refs/heads/dev"}
    assert head_and_dev["HEAD"].symref_target == "refs/heads/master"
    assert len(await client.ls_refs()) == 1 + len(repo.refs)
