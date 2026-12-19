"""SHA-256 repositories end to end: clone, advance, fetch, check out, walk, and never mix with SHA-1.

The loopback ``git_server`` serves ``sha256/server_list`` in the SHA-256 object format. Where the real ``git``
binary exists and supports ``--object-format=sha256``, it reads what was written (``fsck``, ``status``,
``rev-list``); without it those checks are skipped.
"""

from __future__ import annotations

import hashlib
import os
import pathlib
import shutil
import subprocess

import pytest

from aiogit import ProtocolError, clone, clone_or_raise, fetch_or_raise, rev_list
from aiogit.core.objects.format import (
    check_format,
    empty_blob_oid,
    format_of_hex,
    hash_object,
    read_object_format,
)
from aiogit.core.objects.pack import PackIndex
from aiogit.core.repository.checkout import (
    ObjectExtractor,
    TreeEntry,
    read_index,
    write_index,
)
from aiogit.core.repository.fetch import NativePackStore, ObjectSet, pack_checksum
from aiogit.core.repository.refs import list_refs
from aiogit.errors import AiogitError, ConfigurationError

from conftest import BLOB, FakeGitServer, FakeRepo, PackEntry, assemble_pack

NAME = "sha256/server_list"
HELLO = "octocat/Hello-World"


def _git(cwd: pathlib.Path, *args: str) -> subprocess.CompletedProcess[str]:
    env = {
        k: v
        for k, v in os.environ.items()
        if k.lower() not in ("http_proxy", "https_proxy", "all_proxy")
    }
    return subprocess.run(["git", *args], capture_output=True, text=True, cwd=cwd, env=env)


def _fsck(dest: pathlib.Path) -> None:
    """``git fsck`` over a SHA-256 repository, skipped cleanly when git cannot read the format."""
    if shutil.which("git") is None:
        return
    config = _git(dest, "config", "extensions.objectformat")
    if config.returncode != 0 or config.stdout.strip() != "sha256":
        pytest.skip("git on this machine does not read extensions.objectformat")
    out = _git(dest, "fsck", "--full", "--strict")
    if "unknown repository extension" in out.stderr or "unknown repository format" in out.stderr:
        pytest.skip("git on this machine does not support SHA-256 repositories")
    assert out.returncode == 0, out.stdout + out.stderr


def _advance(repo: FakeRepo, files: dict[str, bytes], message: str, when: int) -> str:
    """A new commit on the repository's HEAD branch, on top of the old tip."""
    old = repo.head
    commit = repo.commit(repo.snapshot(files), [old], message, when)
    repo.set_branch(repo.head_ref.rsplit("/", 1)[-1], commit)
    return commit


# ---------------------------------------------------------------- the format helpers


def test_the_format_is_read_from_the_config_and_defaults_to_sha1(tmp_path: pathlib.Path) -> None:
    assert read_object_format(tmp_path) == "sha1"
    (tmp_path / "config").write_text("[core]\n\trepositoryformatversion = 0\n")
    assert read_object_format(tmp_path) == "sha1"
    (tmp_path / "config").write_text(
        "[core]\n\trepositoryformatversion = 1\n[extensions]\n\tobjectformat = SHA256\n"
    )
    assert read_object_format(tmp_path) == "sha256"
    (tmp_path / "config").write_text("[extensions]\n\tobjectformat = md5\n")
    with pytest.raises(ConfigurationError, match="md5"):
        read_object_format(tmp_path)
    with pytest.raises(ConfigurationError):
        check_format("sha512")


def test_hashing_and_id_lengths_follow_the_format() -> None:
    assert hash_object("sha1", b"blob", b"").hex() == empty_blob_oid("sha1")
    assert hash_object("sha256", b"blob", b"").hex() == empty_blob_oid("sha256")
    assert len(empty_blob_oid("sha256")) == 64 and len(empty_blob_oid("sha1")) == 40
    assert format_of_hex("a" * 64) == "sha256" and format_of_hex("a" * 40) == "sha1"
    with pytest.raises(ProtocolError):
        format_of_hex("abcd")


def test_a_sha256_pack_is_indexed_with_32_byte_names_and_checksums(tmp_path: pathlib.Path) -> None:
    body = b"hello sha256\n"
    oid = hash_object("sha256", b"blob", body).hex()
    pack = assemble_pack([PackEntry(BLOB, body, oid)], "sha256")
    assert pack_checksum(pack, "sha256") == pack[-32:]
    pack_dir = tmp_path / "repo" / ".git" / "objects" / "pack"
    pack_path, idx_path = NativePackStore(pack_dir, "sha256").save(pack)
    assert pack_path.name == f"pack-{pack[-32:].hex()}.pack"
    index = PackIndex(idx_path, "sha256")
    assert index.oids == [oid]
    idx = idx_path.read_bytes()
    assert idx[-64:-32] == pack[-32:]
    assert hashlib.sha256(idx[:-32]).digest() == idx[-32:]
    assert ObjectSet.from_packs([pack], "sha256").objects[bytes.fromhex(oid)] == (BLOB, body)


def test_a_sha256_index_round_trips_and_is_not_read_as_sha1(tmp_path: pathlib.Path) -> None:
    git_dir = tmp_path / ".git"
    git_dir.mkdir()
    entry = TreeEntry("dir/file.txt", 0o100644, hash_object("sha256", b"blob", b"x").hex())
    other = TreeEntry("a", 0o100755, hash_object("sha256", b"blob", b"y").hex())
    write_index(git_dir, [entry, other], "sha256")
    assert read_index(git_dir, "sha256") == {"a": other, "dir/file.txt": entry}
    assert read_index(git_dir, "sha1") is None
    # a repository whose config says sha256 needs no argument
    (git_dir / "config").write_text("[extensions]\n\tobjectformat = sha256\n")
    assert read_index(git_dir) == {"a": other, "dir/file.txt": entry}
    sha1_entry = TreeEntry("f", 0o100644, "ab" * 20)
    with pytest.raises(AiogitError, match="20-byte object id"):
        write_index(git_dir, [sha1_entry])


# ---------------------------------------------------------------- clone, advance, fetch, check out


async def test_clone_records_the_object_format_and_checks_out(
    git_server: FakeGitServer, tmp_path: pathlib.Path
) -> None:
    dest = tmp_path / "c"
    result = await clone(git_server.url(NAME), dest, timeout=60)
    assert result.success, result.error
    config = (dest / ".git" / "config").read_text()
    assert "repositoryformatversion = 1" in config
    assert "[extensions]\n\tobjectformat = sha256" in config
    assert read_object_format(dest / ".git") == "sha256"
    assert (dest / "list.json").read_bytes() == b"[]\n"
    repo = git_server.repos[NAME]
    assert result.commit_oid == repo.head and len(result.commit_oid) == 64
    assert list_refs(dest / ".git", ("refs/heads/",)) == {"refs/heads/main": repo.head}
    index = read_index(dest / ".git")
    assert index is not None and list(index) == ["list.json"] and len(index["list.json"].oid) == 64
    assert all(
        len(oid) == 64 for oid in PackIndex(next((dest / ".git/objects/pack").glob("*.idx"))).oids
    )
    _fsck(dest)


async def test_a_sha1_clone_still_has_no_extension(
    git_server: FakeGitServer, tmp_path: pathlib.Path
) -> None:
    dest = tmp_path / "c"
    assert (await clone(git_server.url(HELLO), dest, timeout=60)).success
    config = (dest / ".git" / "config").read_text()
    assert "repositoryformatversion = 0" in config and "objectformat" not in config


async def test_clone_or_raise_and_a_depth_one_clone_work_in_sha256(
    git_server: FakeGitServer, tmp_path: pathlib.Path
) -> None:
    deep = await clone_or_raise(git_server.url(NAME), tmp_path / "a", timeout=60)
    assert len(deep.commit_oid) == 64
    assert read_object_format(tmp_path / "a" / ".git") == "sha256"
    shallow = await clone_or_raise(git_server.url(NAME), tmp_path / "b", timeout=60, depth=1)
    assert shallow.commit_oid == deep.commit_oid
    assert (tmp_path / "b" / "list.json").exists()


async def test_the_server_advances_and_an_incremental_fetch_fast_forwards(
    git_server: FakeGitServer, tmp_path: pathlib.Path
) -> None:
    repo = git_server.repos[NAME]
    dest = tmp_path / "c"
    first = await clone(git_server.url(NAME), dest, timeout=60)
    assert first.success, first.error
    old = repo.head
    # a second commit that changes a file the first one had, plus a new one
    new = _advance(
        repo, {"list.json": b'["a"]\n', "more/new.txt": b"new\n"}, "Second", 1_300_000_900
    )
    fetches = len(git_server.requests_for("fetch"))
    result = await fetch_or_raise(git_server.url(NAME), dest, timeout=60)
    assert not result.up_to_date and result.commit_oid == new
    haves = [
        ln
        for r in git_server.requests_for("fetch")[fetches:]
        for ln in r.lines
        if ln.startswith("have ")
    ]
    assert f"have {old}" in haves and all(len(h) == 5 + 64 for h in haves)
    assert (dest / "list.json").read_bytes() == b'["a"]\n'
    assert (dest / "more" / "new.txt").read_bytes() == b"new\n"
    assert list_refs(dest / ".git", ("refs/heads/", "refs/remotes/")) == {
        "refs/heads/main": new,
        "refs/remotes/origin/main": new,
    }
    assert set(read_index(dest / ".git") or {}) == {"list.json", "more/new.txt"}
    # nothing new: no pack request
    again = await fetch_or_raise(git_server.url(NAME), dest, timeout=60)
    assert again.up_to_date
    _fsck(dest)
    if (
        shutil.which("git")
        and _git(dest, "config", "extensions.objectformat").stdout.strip() == "sha256"
    ):
        status = _git(dest, "status", "--porcelain")
        if status.returncode == 0:
            assert status.stdout == ""


async def test_a_thin_ref_delta_fetch_completes_from_local_sha256_objects(
    git_server: FakeGitServer, tmp_path: pathlib.Path
) -> None:
    repo = git_server.repos[NAME]
    repo.thin = True
    big = b"".join(b"line %d of a file that will change a little\n" % i for i in range(200))
    base = repo.blob(big)
    repo.set_branch(
        "main",
        repo.commit(repo.snapshot({"big.txt": base}), [repo.head], "Big", 1_300_000_800),
    )
    dest = tmp_path / "c"
    assert (await clone(git_server.url(NAME), dest, timeout=60)).success
    changed = repo.blob(big + b"one more line\n", delta_against=base)
    tip = repo.commit(repo.snapshot({"big.txt": changed}), [repo.head], "Edit", 1_300_000_950)
    repo.set_branch("main", tip)
    result = await fetch_or_raise(git_server.url(NAME), dest, timeout=60)
    assert result.commit_oid == tip
    assert (dest / "big.txt").read_bytes() == big + b"one more line\n"
    _fsck(dest)


async def test_rev_list_and_checkout_walk_a_sha256_history(
    git_server: FakeGitServer, tmp_path: pathlib.Path
) -> None:
    repo = git_server.repos[NAME]
    first = repo.head
    second = _advance(repo, {"list.json": b'["a"]\n'}, "Second", 1_300_000_900)
    third = _advance(repo, {"list.json": b'["a","b"]\n'}, "Third", 1_300_001_000)
    dest = tmp_path / "c"
    assert (await clone(git_server.url(NAME), dest, timeout=60)).success
    git_dir = dest / ".git"
    walked = [c.oid async for c in rev_list(git_dir, "HEAD")]
    assert walked == [third, second, first]
    assert [c.oid async for c in rev_list(git_dir, "main", limit=1)] == [third]
    assert [c.oid async for c in rev_list(git_dir, third[:12], stop_at=first)] == [third, second]
    # check an earlier commit out over the newer tree, then back
    extractor = ObjectExtractor(git_dir)
    await extractor.checkout_commit(first, dest)
    assert (dest / "list.json").read_bytes() == b"[]\n"
    await extractor.checkout_commit(third, dest)
    assert (dest / "list.json").read_bytes() == b'["a","b"]\n'
    if (
        shutil.which("git")
        and _git(dest, "config", "extensions.objectformat").stdout.strip() == "sha256"
    ):
        listed = _git(dest, "rev-list", "HEAD")
        if listed.returncode == 0:
            assert listed.stdout.split() == [third, second, first]


async def test_an_empty_blob_and_an_executable_check_out_in_sha256(
    git_server: FakeGitServer, tmp_path: pathlib.Path
) -> None:
    repo = git_server.repos[NAME]
    tree = repo.snapshot({"empty": b"", "run.sh": (b"#!/bin/sh\n", "100755"), "d/e.txt": b"e\n"})
    repo.set_branch("main", repo.commit(tree, [repo.head], "Files", 1_300_000_850))
    dest = tmp_path / "c"
    assert (await clone(git_server.url(NAME), dest, timeout=60)).success
    assert (dest / "empty").read_bytes() == b""
    assert (dest / "d" / "e.txt").read_bytes() == b"e\n"
    index = read_index(dest / ".git") or {}
    assert index["empty"].oid == empty_blob_oid("sha256")
    _fsck(dest)


# ---------------------------------------------------------------- never mix the two


async def test_a_sha1_repository_refuses_to_fetch_from_a_sha256_server(
    git_server: FakeGitServer, tmp_path: pathlib.Path
) -> None:
    dest = tmp_path / "c"
    assert (await clone(git_server.url(HELLO), dest, timeout=60)).success
    before = list_refs(dest / ".git")
    with pytest.raises(ProtocolError, match="sha256 object ids but the repository uses sha1"):
        await fetch_or_raise(git_server.url(NAME), dest, timeout=60)
    assert list_refs(dest / ".git") == before
    assert not (dest / "list.json").exists()


async def test_a_sha256_repository_refuses_to_fetch_from_a_sha1_server(
    git_server: FakeGitServer, tmp_path: pathlib.Path
) -> None:
    dest = tmp_path / "c"
    assert (await clone(git_server.url(NAME), dest, timeout=60)).success
    before = list_refs(dest / ".git")
    fetches = len(git_server.requests_for("fetch"))
    with pytest.raises(ProtocolError, match="sha1 object ids but the repository uses sha256"):
        await fetch_or_raise(git_server.url(HELLO), dest, timeout=60)
    assert list_refs(dest / ".git") == before
    assert len(git_server.requests_for("fetch")) == fetches


async def test_the_result_style_fetch_reports_the_mix_instead_of_raising(
    git_server: FakeGitServer, tmp_path: pathlib.Path
) -> None:
    from aiogit import fetch

    dest = tmp_path / "c"
    assert (await clone(git_server.url(NAME), dest, timeout=60)).success
    result = await fetch(git_server.url(HELLO), dest, timeout=60)
    assert not result.success and result.error_kind == "protocol"
    assert "sha256" in result.error and "hint:" in result.error


async def test_checking_out_a_sha1_id_in_a_sha256_repository_is_refused(
    git_server: FakeGitServer, tmp_path: pathlib.Path
) -> None:
    dest = tmp_path / "c"
    assert (await clone(git_server.url(NAME), dest, timeout=60)).success
    with pytest.raises(ProtocolError, match="sha1 object ids but the repository uses sha256"):
        await ObjectExtractor(dest / ".git").checkout_commit("ab" * 20, dest)


# ---------------------------------------------------------------- bundles


def test_a_sha256_bundle_is_applied_to_a_sha256_repository(tmp_path: pathlib.Path) -> None:
    from aiogit import apply_bundle, parse_bundle

    repo = FakeRepo("sha256")
    first = repo.commit(repo.snapshot({"a.txt": b"one\n"}), [], "One", 1_300_000_000)
    tip = repo.commit(
        repo.snapshot({"a.txt": b"one\n", "b.txt": b"two\n"}), [first], "Two", 1_300_000_100
    )
    pack = repo.pack(repo.select([tip])[0])
    head = b"# v3 git bundle\n@object-format=sha256\n" + f"{tip} refs/heads/main\n\n".encode()
    git_dir = tmp_path / "r" / ".git"
    (git_dir / "objects" / "pack").mkdir(parents=True)
    (git_dir / "refs" / "heads").mkdir(parents=True)
    (git_dir / "HEAD").write_bytes(b"ref: refs/heads/main\n")
    (git_dir / "config").write_text(
        "[core]\n\trepositoryformatversion = 1\n\tbare = false\n[extensions]\n\tobjectformat = sha256\n"
    )
    written = apply_bundle(git_dir, parse_bundle(head + pack))
    assert written == {"refs/heads/main": tip}
    (index,) = (git_dir / "objects" / "pack").glob("*.idx")
    assert tip in PackIndex(index).oids and len(PackIndex(index).oids) == len(repo.objects)
    assert index.name == f"pack-{pack[-32:].hex()}.idx"
    _fsck(git_dir.parent)
