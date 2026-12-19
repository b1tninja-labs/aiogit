"""A checkout makes the working tree and the index match the target commit, deletions included.

The loopback ``git_server`` plays the remote: a test clones, advances the server's repository to a commit that
removes a file and a whole directory, and fetches. Where there is a git binary, ``git status`` and ``git fsck``
are the cross-check.
"""

from __future__ import annotations

import os
import pathlib
import shutil
import subprocess

import pytest

from aiogit import WorktreeConflictError, clone, fetch_or_raise
from aiogit.core.repository.checkout import read_index

NAME = "octocat/Hello-World"
PROSE = b"".join(
    f"line {i:03d}: the quick brown fox jumps over the lazy dog\n".encode() for i in range(40)
)


def _git(dest: pathlib.Path, *args: str) -> subprocess.CompletedProcess[str]:
    env = {
        k: v
        for k, v in os.environ.items()
        if k.lower() not in ("http_proxy", "https_proxy", "all_proxy")
    }
    return subprocess.run(["git", *args], capture_output=True, text=True, cwd=dest, env=env)


def _assert_git_agrees(dest: pathlib.Path) -> None:
    if shutil.which("git") is None:
        return
    status = _git(dest, "status", "--porcelain")
    assert status.returncode == 0, status.stderr
    assert status.stdout.strip() == "", f"git status is not clean:\n{status.stdout}"
    fsck = _git(dest, "fsck", "--full", "--strict")
    assert fsck.returncode == 0, fsck.stdout + fsck.stderr


def _commit(repo, files, message: str) -> str:  # noqa: ANN001
    old = repo.head
    new = repo.commit(repo.snapshot(files), [old], message, 1_300_000_500 + len(repo.objects))
    repo.set_branch("master", new)
    return new


def _tree(repo) -> dict[str, bytes | tuple[bytes, str]]:  # noqa: ANN001
    """The Hello-World second snapshot, as the fixture builds it."""
    return {
        "README": b"Hello World!\nSecond line.\n",
        "docs/prose.txt": PROSE + b"one more line\n",
        "bin/data.bin": bytes(range(256)),
        "bin/run.sh": (b"#!/bin/sh\necho hello\n", "100755"),
        "empty": b"",
    }


def _tracked(dest: pathlib.Path) -> set[str]:
    entries = read_index(dest / ".git")
    assert entries is not None
    return set(entries)


async def test_a_fast_forward_that_deletes_a_file_and_a_directory_removes_them(
    git_server, tmp_path
) -> None:
    repo = git_server.repos[NAME]
    dest = tmp_path / "w"
    assert (await clone(git_server.url(NAME), dest, timeout=60)).success
    assert (dest / "bin" / "run.sh").is_file() and (dest / "empty").is_file()
    files = _tree(repo)
    del files["empty"], files["bin/data.bin"], files["bin/run.sh"]
    files["README"] = b"Hello World!\nAfter the purge.\n"
    c3 = _commit(repo, files, "Remove a file and a directory")

    result = await fetch_or_raise(git_server.url(NAME), dest, timeout=60)

    assert result.commit_oid == c3
    assert not (dest / "empty").exists()
    assert not (dest / "bin").exists(), "the directory the deletions emptied is gone"
    assert (dest / "docs" / "prose.txt").is_file()
    assert (dest / "README").read_bytes() == b"Hello World!\nAfter the purge.\n"
    assert _tracked(dest) == {"README", "docs/prose.txt"}
    assert (dest / ".git" / "refs" / "heads" / "master").read_text().strip() == c3
    _assert_git_agrees(dest)


async def test_nested_directories_empty_up_to_the_first_one_that_is_still_needed(
    git_server, tmp_path
) -> None:
    repo = git_server.repos[NAME]
    dest = tmp_path / "w"
    assert (await clone(git_server.url(NAME), dest, timeout=60)).success
    files = _tree(repo)
    files["docs/a/b/c/deep.txt"] = b"deep\n"
    files["docs/a/b/side.txt"] = b"side\n"
    _commit(repo, files, "Add a nested tree")
    assert (await fetch_or_raise(git_server.url(NAME), dest, timeout=60)).success
    assert (dest / "docs" / "a" / "b" / "c" / "deep.txt").is_file()
    del files["docs/a/b/c/deep.txt"]
    _commit(repo, files, "Drop the deepest file")

    await fetch_or_raise(git_server.url(NAME), dest, timeout=60)

    assert not (dest / "docs" / "a" / "b" / "c").exists()
    assert (dest / "docs" / "a" / "b" / "side.txt").is_file()
    _assert_git_agrees(dest)


async def test_an_untracked_file_inside_a_removed_directory_survives_with_its_directory(
    git_server, tmp_path
) -> None:
    repo = git_server.repos[NAME]
    dest = tmp_path / "w"
    assert (await clone(git_server.url(NAME), dest, timeout=60)).success
    (dest / "bin" / "notes.txt").write_bytes(b"mine\n")
    files = _tree(repo)
    del files["bin/data.bin"], files["bin/run.sh"]
    _commit(repo, files, "Remove the tracked part of bin")

    await fetch_or_raise(git_server.url(NAME), dest, timeout=60)

    assert (dest / "bin" / "notes.txt").read_bytes() == b"mine\n"
    assert not (dest / "bin" / "data.bin").exists() and not (dest / "bin" / "run.sh").exists()
    assert _tracked(dest) == {"README", "docs/prose.txt", "empty"}
    if shutil.which("git"):
        assert _git(dest, "status", "--porcelain").stdout.split() == ["??", "bin/"]


async def test_a_locally_modified_file_the_commit_deletes_is_refused_and_nothing_changes(
    git_server, tmp_path
) -> None:
    repo = git_server.repos[NAME]
    dest = tmp_path / "w"
    first = await clone(git_server.url(NAME), dest, timeout=60)
    assert first.success
    (dest / "bin" / "data.bin").write_bytes(b"my edit\n")
    files = _tree(repo)
    del files["bin/data.bin"], files["bin/run.sh"], files["empty"]
    files["README"] = b"changed upstream\n"
    _commit(repo, files, "Remove bin and empty")

    with pytest.raises(WorktreeConflictError) as raised:
        await fetch_or_raise(git_server.url(NAME), dest, timeout=60)

    assert "bin/data.bin" in str(raised.value) and "local modifications" in str(raised.value)
    assert (dest / "bin" / "data.bin").read_bytes() == b"my edit\n"
    assert (dest / "bin" / "run.sh").is_file() and (dest / "empty").is_file()
    assert (dest / "README").read_bytes() == b"Hello World!\nSecond line.\n"
    assert (dest / ".git" / "refs" / "heads" / "master").read_text().strip() == first.commit_oid
    assert "bin/run.sh" in _tracked(dest)


async def test_an_untracked_file_in_the_way_of_a_new_path_is_refused(git_server, tmp_path) -> None:
    repo = git_server.repos[NAME]
    dest = tmp_path / "w"
    assert (await clone(git_server.url(NAME), dest, timeout=60)).success
    (dest / "new.txt").write_bytes(b"already here\n")
    files = _tree(repo)
    files["new.txt"] = b"from upstream\n"
    _commit(repo, files, "Add new.txt")

    with pytest.raises(WorktreeConflictError) as raised:
        await fetch_or_raise(git_server.url(NAME), dest, timeout=60)

    assert "'new.txt'" in str(raised.value) and "untracked" in str(raised.value)
    assert (dest / "new.txt").read_bytes() == b"already here\n"


async def test_local_edits_to_a_file_the_commit_leaves_alone_are_kept(git_server, tmp_path) -> None:
    repo = git_server.repos[NAME]
    dest = tmp_path / "w"
    assert (await clone(git_server.url(NAME), dest, timeout=60)).success
    (dest / "README").write_bytes(b"my local readme\n")
    files = _tree(repo)
    files["added.txt"] = b"added\n"
    del files["empty"]
    _commit(repo, files, "Add one, delete one")

    await fetch_or_raise(git_server.url(NAME), dest, timeout=60)

    assert (dest / "README").read_bytes() == b"my local readme\n"
    assert (dest / "added.txt").is_file() and not (dest / "empty").exists()


async def test_a_file_that_becomes_a_directory_and_back_follows_the_commit(
    git_server, tmp_path
) -> None:
    repo = git_server.repos[NAME]
    dest = tmp_path / "w"
    assert (await clone(git_server.url(NAME), dest, timeout=60)).success
    files = _tree(repo)
    del files["empty"]
    files["empty/inside.txt"] = b"now a directory\n"
    _commit(repo, files, "empty becomes a directory")
    await fetch_or_raise(git_server.url(NAME), dest, timeout=60)
    assert (dest / "empty" / "inside.txt").is_file()
    _assert_git_agrees(dest)

    del files["empty/inside.txt"]
    files["empty"] = b""
    _commit(repo, files, "and a file again")
    await fetch_or_raise(git_server.url(NAME), dest, timeout=60)

    assert (dest / "empty").is_file()
    _assert_git_agrees(dest)


@pytest.mark.skipif(os.name == "nt", reason="needs real symlinks and an executable bit")
async def test_symlinks_and_the_executable_bit_follow_the_commit(git_server, tmp_path) -> None:
    repo = git_server.repos[NAME]
    dest = tmp_path / "w"
    assert (await clone(git_server.url(NAME), dest, timeout=60)).success
    files = _tree(repo)
    files["bin/run.sh"] = (b"#!/bin/sh\necho hello\n", "100644")
    files["link"] = (b"README", "120000")
    _commit(repo, files, "Drop the exec bit, add a link")
    await fetch_or_raise(git_server.url(NAME), dest, timeout=60)
    assert not os.access(dest / "bin" / "run.sh", os.X_OK)
    assert (dest / "link").is_symlink() and os.readlink(dest / "link") == "README"
    del files["link"]
    _commit(repo, files, "Drop the link")

    await fetch_or_raise(git_server.url(NAME), dest, timeout=60)

    assert not (dest / "link").is_symlink() and not (dest / "link").exists()
    assert "link" not in _tracked(dest)
    _assert_git_agrees(dest)


async def test_checking_out_an_older_commit_removes_what_it_lacks(git_server, tmp_path) -> None:
    from aiogit import checkout_or_raise

    repo = git_server.repos[NAME]
    dest = tmp_path / "w"
    first = await clone(git_server.url(NAME), dest, timeout=60)
    assert first.success
    older = repo._parents[first.commit_oid][0]

    await checkout_or_raise(dest / ".git", older, dest)

    assert sorted(p.name for p in dest.iterdir()) == [".git", "README", "docs"]
    assert _tracked(dest) == {"README", "docs/prose.txt"}
