"""Tests for commit graph traversal, on hand-built loose-object repositories."""

from __future__ import annotations

import hashlib
import shutil
import subprocess
import zlib
from pathlib import Path

import pytest

from aiogit import rev_list
from aiogit.core.repository.graph import parse_commit_full
from aiogit.errors import CommitNotFoundError, CorruptDataError

EMPTY_TREE = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"
BASE = 1_700_000_000


def _write_object(git_dir: Path, kind: str, body: bytes) -> str:
    raw = f"{kind} {len(body)}".encode() + b"\0" + body
    oid = hashlib.sha1(raw).hexdigest()
    path = git_dir / "objects" / oid[:2] / oid[2:]
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(zlib.compress(raw))
    return oid


def _commit(git_dir: Path, msg: str, when: int, parents: tuple[str, ...] = ()) -> str:
    lines = [f"tree {EMPTY_TREE}"]
    lines += [f"parent {p}" for p in parents]
    ident = f"T <t@example.com> {BASE + when} +0000"
    lines += [f"author {ident}", f"committer {ident}", "", msg, ""]
    return _write_object(git_dir, "commit", "\n".join(lines).encode())


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    git_dir = tmp_path / ".git"
    (git_dir / "objects").mkdir(parents=True)
    (git_dir / "refs" / "heads").mkdir(parents=True)
    (git_dir / "HEAD").write_text("ref: refs/heads/main\n")
    _write_object(git_dir, "tree", b"")
    return git_dir


def _diamond(git_dir: Path) -> dict[str, str]:
    a = _commit(git_dir, "a", 10)
    b = _commit(git_dir, "b", 20, (a,))
    c = _commit(git_dir, "c", 30, (a,))
    d = _commit(git_dir, "d", 40, (b, c))
    e = _commit(git_dir, "e", 50, (d,))
    return {"a": a, "b": b, "c": c, "d": d, "e": e}


async def _oids(*args, **kwargs) -> list[str]:
    return [c.oid async for c in rev_list(*args, **kwargs)]


def test_parse_commit_full_fields():
    data = (
        b"tree "
        + EMPTY_TREE.encode()
        + b"\nparent "
        + b"a" * 40
        + b"\nparent "
        + b"b" * 40
        + b"\nauthor Ann <ann@x.org> 1700000000 -0500\n"
        b"committer Bob B <b@x.org> 1700000100 +0100\n"
        b"gpgsig -----BEGIN\n  continued\n -----END\n\nsubject\n\nbody\n"
    )
    c = parse_commit_full("f" * 40, data)
    assert c.tree == EMPTY_TREE
    assert c.parents == ("a" * 40, "b" * 40)
    assert c.author is not None and c.author.name == "Ann"
    assert c.author.tz == "-0500"
    assert c.committer is not None and c.committer.timestamp == 1700000100
    assert c.message == "subject\n\nbody\n"


def test_parse_commit_without_tree():
    with pytest.raises(CorruptDataError):
        parse_commit_full("f" * 40, b"author x\n\nmsg")


async def test_newest_first(repo):
    ids = _diamond(repo)
    got = await _oids(repo, ids["e"])
    assert got == [ids[k] for k in "edcba"]


async def test_limit(repo):
    ids = _diamond(repo)
    assert await _oids(repo, ids["e"], limit=2) == [ids["e"], ids["d"]]
    assert await _oids(repo, ids["e"], limit=0) == []


async def test_stop_at_excludes_ancestors(repo):
    ids = _diamond(repo)
    got = await _oids(repo, ids["e"], stop_at=ids["b"])
    assert got == [ids[k] for k in "edc"]


async def test_first_parent(repo):
    ids = _diamond(repo)
    got = await _oids(repo, ids["e"], first_parent=True)
    assert got == [ids[k] for k in "edba"]


async def test_multiple_tips_deduplicated(repo):
    ids = _diamond(repo)
    got = await _oids(repo, [ids["b"], ids["c"]])
    assert got == [ids["c"], ids["b"], ids["a"]]


async def test_shallow_boundary(repo):
    ids = _diamond(repo)
    (repo / "shallow").write_text(ids["d"] + "\n")
    got = await _oids(repo, ids["e"])
    assert got == [ids["e"], ids["d"]]
    commits = [c async for c in rev_list(repo, ids["e"])]
    assert commits[-1].shallow and commits[-1].parents == ()


async def test_missing_tip(repo):
    with pytest.raises(CommitNotFoundError):
        await _oids(repo, "0" * 40)


async def test_missing_parent_outside_shallow_is_an_error(repo):
    ghost = "1" * 40
    tip = _commit(repo, "x", 5, (ghost,))
    with pytest.raises(CommitNotFoundError):
        await _oids(repo, tip)


async def test_non_oid_tip_names_remedy(repo):
    with pytest.raises(CommitNotFoundError, match="full object id"):
        await _oids(repo, "HEAD")


@pytest.mark.skipif(shutil.which("git") is None, reason="git binary not available")
async def test_matches_git_rev_list(repo):
    ids = _diamond(repo)
    f = _commit(repo, "f", 60, (ids["e"], ids["c"]))
    cases = [
        ([f], {}, [f]),
        ([f], {"first_parent": True}, ["--first-parent", f]),
        ([f], {"limit": 3}, ["-n", "3", f]),
        ([f], {"stop_at": ids["b"]}, [f, f"^{ids['b']}"]),
        ([ids["b"], ids["c"]], {}, [ids["b"], ids["c"]]),
    ]
    for tips, kwargs, git_args in cases:
        out = subprocess.run(
            ["git", f"--git-dir={repo}", "rev-list", *git_args],
            capture_output=True,
            text=True,
            check=False,
        )
        if out.returncode != 0:
            pytest.skip(f"git could not read the hand-built repository: {out.stderr}")
        assert await _oids(repo, tips, **kwargs) == out.stdout.split()
