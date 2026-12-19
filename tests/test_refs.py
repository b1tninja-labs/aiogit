"""Revision resolution, and rev_list over pack-backed repositories."""

from __future__ import annotations

import hashlib
import shutil
import struct
import subprocess
import zlib
from pathlib import Path

import pytest

from aiogit import resolve_rev, rev_list
from aiogit.core.repository.fetch import build_pack_index
from aiogit.errors import CommitNotFoundError

EMPTY_TREE = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"
BASE = 1_700_000_000


def _oid(kind: str, body: bytes) -> str:
    return hashlib.sha1(kind.encode() + f" {len(body)}".encode() + b"\0" + body).hexdigest()


def _loose(git_dir: Path, kind: str, body: bytes) -> str:
    oid = _oid(kind, body)
    path = git_dir / "objects" / oid[:2] / oid[2:]
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(zlib.compress(kind.encode() + f" {len(body)}".encode() + b"\0" + body))
    return oid


def _commit_body(msg: str, when: int, parents: tuple[str, ...] = ()) -> bytes:
    ident = f"T <t@example.com> {BASE + when} +0000"
    lines = [f"tree {EMPTY_TREE}", *[f"parent {p}" for p in parents]]
    lines += [f"author {ident}", f"committer {ident}", "", msg, ""]
    return "\n".join(lines).encode()


def _commit(git_dir: Path, msg: str, when: int, parents: tuple[str, ...] = ()) -> str:
    return _loose(git_dir, "commit", _commit_body(msg, when, parents))


def _tag(git_dir: Path, target: str, kind: str, name: str) -> str:
    body = (
        f"object {target}\ntype {kind}\ntag {name}\n"
        f"tagger T <t@example.com> {BASE} +0000\n\nrelease\n"
    ).encode()
    return _loose(git_dir, "tag", body)


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    git_dir = tmp_path / ".git"
    (git_dir / "objects").mkdir(parents=True)
    (git_dir / "refs" / "heads").mkdir(parents=True)
    (git_dir / "refs" / "tags").mkdir(parents=True)
    (git_dir / "HEAD").write_text("ref: refs/heads/main\n")
    _loose(git_dir, "tree", b"")
    return git_dir


def _set(git_dir: Path, ref: str, oid: str) -> None:
    path = git_dir / ref
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes((oid + "\n").encode())


async def _oids(*args, **kwargs) -> list[str]:
    return [c.oid async for c in rev_list(*args, **kwargs)]


async def test_head_symbolic_and_detached(repo):
    a = _commit(repo, "a", 1)
    b = _commit(repo, "b", 2, (a,))
    _set(repo, "refs/heads/main", b)
    assert await resolve_rev(repo, "HEAD") == b
    (repo / "HEAD").write_text(a + "\n")
    assert await resolve_rev(repo, "HEAD") == a
    assert await _oids(repo, "HEAD") == [a]


async def test_branch_names_in_git_order(repo):
    a = _commit(repo, "a", 1)
    b = _commit(repo, "b", 2)
    c = _commit(repo, "c", 3)
    _set(repo, "refs/heads/x", a)
    _set(repo, "refs/tags/x", b)
    _set(repo, "refs/remotes/origin/main", c)
    assert await resolve_rev(repo, "x") == b  # tags before heads
    assert await resolve_rev(repo, "refs/heads/x") == a
    assert await resolve_rev(repo, "heads/x") == a
    assert await resolve_rev(repo, "origin/main") == c
    _set(repo, "refs/remotes/origin/HEAD", c)
    (repo / "refs" / "remotes" / "origin" / "HEAD").write_text("ref: refs/remotes/origin/main\n")
    assert await resolve_rev(repo, "origin") == c


async def test_packed_refs_and_peeled_tag(repo):
    a = _commit(repo, "a", 1)
    tag = _tag(repo, a, "commit", "v1")
    (repo / "packed-refs").write_text(
        f"# pack-refs with: peeled fully-peeled sorted\n{a} refs/heads/main\n"
        f"{tag} refs/tags/v1\n^{a}\n"
    )
    assert await resolve_rev(repo, "HEAD") == a
    assert await resolve_rev(repo, "v1") == a
    # A loose ref overrides the packed one.
    b = _commit(repo, "b", 2, (a,))
    _set(repo, "refs/heads/main", b)
    assert await resolve_rev(repo, "main") == b


async def test_packed_peeled_line_used_when_tag_object_absent(repo):
    a = _commit(repo, "a", 1)
    ghost = "5" * 40
    (repo / "packed-refs").write_text(f"{ghost} refs/tags/v1\n^{a}\n")
    assert await resolve_rev(repo, "v1") == a


async def test_nested_annotated_tags_are_followed(repo):
    a = _commit(repo, "a", 1)
    inner = _tag(repo, a, "commit", "inner")
    outer = _tag(repo, inner, "tag", "outer")
    _set(repo, "refs/tags/outer", outer)
    assert await resolve_rev(repo, "outer") == a
    assert await resolve_rev(repo, outer) == a
    assert await _oids(repo, "outer") == [a]


async def test_abbreviated_ids(repo):
    a = _commit(repo, "a", 1)
    assert await resolve_rev(repo, a[:7]) == a
    assert await resolve_rev(repo, a[:4]) == a
    with pytest.raises(CommitNotFoundError, match="at least 4"):
        await resolve_rev(repo, a[:3])


async def test_ambiguous_abbreviation(repo):
    # Only the file names matter to the prefix scan.
    for tail in ("1" * 36, "2" * 36):
        path = repo / "objects" / "ab" / ("cd" + tail)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"")
    with pytest.raises(CommitNotFoundError, match=r"ambiguous.*hint"):
        await resolve_rev(repo, "abcd")
    # Enough digits to separate them is no longer ambiguous.
    assert await resolve_rev(repo, "abcd1") == "abcd" + "1" * 36


async def test_unknown_name_has_hint(repo):
    with pytest.raises(CommitNotFoundError, match="hint:"):
        await resolve_rev(repo, "nope")
    with pytest.raises(CommitNotFoundError, match="hint:"):
        await _oids(repo, "nope")
    with pytest.raises(CommitNotFoundError, match="hint:"):
        await _oids(repo, "dead")  # hex-looking but absent
    with pytest.raises(CommitNotFoundError):
        await resolve_rev(repo, "../../etc/passwd")


async def test_stop_at_accepts_names(repo):
    a = _commit(repo, "a", 1)
    b = _commit(repo, "b", 2, (a,))
    _set(repo, "refs/heads/main", b)
    _set(repo, "refs/tags/base", a)
    assert await _oids(repo, "main", stop_at="base") == [b]


# ----------------------------------------------------------------------
# Pack-backed repositories
# ----------------------------------------------------------------------


def _entry_header(obj_type: int, size: int) -> bytes:
    first = (obj_type << 4) | (size & 0x0F)
    size >>= 4
    out = bytearray()
    while size:
        out.append(first | 0x80)
        first = size & 0x7F
        size >>= 7
    out.append(first)
    return bytes(out)


def _varint(n: int) -> bytes:
    out = bytearray()
    while True:
        b = n & 0x7F
        n >>= 7
        if n:
            out.append(b | 0x80)
        else:
            out.append(b)
            return bytes(out)


def _delta(base: bytes, target: bytes) -> bytes:
    """A delta that copies the common prefix from ``base`` and inserts the rest."""
    n = 0
    while n < min(len(base), len(target), 0xFFFF) and base[n] == target[n]:
        n += 1
    out = bytearray(_varint(len(base)) + _varint(len(target)))
    if n:
        out += bytes([0x80 | 0x10 | 0x20]) + struct.pack("<BB", n & 0xFF, n >> 8)
    rest = target[n:]
    for i in range(0, len(rest), 127):
        chunk = rest[i : i + 127]
        out += bytes([len(chunk)]) + chunk
    return bytes(out)


def _write_pack(git_dir: Path, items: list[tuple[str, bytes, int | None]]) -> list[str]:
    """Write one pack. Items are ``(kind, body, delta_base_index)``."""
    types = {"commit": 1, "tree": 2, "blob": 3, "tag": 4}
    data = bytearray(b"PACK" + struct.pack(">II", 2, len(items)))
    offsets: list[int] = []
    oids: list[str] = []
    for kind, body, base in items:
        offsets.append(len(data))
        oids.append(_oid(kind, body))
        if base is None:
            data += _entry_header(types[kind], len(body)) + zlib.compress(body)
        else:
            delta = _delta(items[base][1], body)
            rel = offsets[-1] - offsets[base]
            enc = bytearray([rel & 0x7F])
            rel >>= 7
            while rel:
                rel -= 1
                enc.insert(0, 0x80 | (rel & 0x7F))
                rel >>= 7
            data += _entry_header(6, len(delta)) + bytes(enc) + zlib.compress(delta)
    data += hashlib.sha1(bytes(data)).digest()
    pack_dir = git_dir / "objects" / "pack"
    pack_dir.mkdir(parents=True, exist_ok=True)
    name = hashlib.sha1(bytes(data)).hexdigest()
    (pack_dir / f"pack-{name}.pack").write_bytes(bytes(data))
    (pack_dir / f"pack-{name}.idx").write_bytes(build_pack_index(bytes(data)))
    return oids


@pytest.fixture
def pack_repo(tmp_path: Path) -> tuple[Path, list[str]]:
    git_dir = tmp_path / ".git"
    (git_dir / "refs" / "heads").mkdir(parents=True)
    (git_dir / "refs" / "tags").mkdir(parents=True)
    (git_dir / "HEAD").write_text("ref: refs/heads/main\n")
    bodies: list[bytes] = []
    parent: tuple[str, ...] = ()
    for i in range(4):
        body = _commit_body(f"commit number {i} " + "x" * 40, i + 1, parent)
        bodies.append(body)
        parent = (_oid("commit", body),)
    # Commit 0 is stored whole; 1 and 3 are OFS_DELTAs against their
    # predecessor; 2 is whole; plus the empty tree.
    items: list[tuple[str, bytes, int | None]] = [
        ("commit", bodies[0], None),
        ("commit", bodies[1], 0),
        ("commit", bodies[2], None),
        ("commit", bodies[3], 2),
        ("tree", b"", None),
    ]
    oids = _write_pack(git_dir, items)
    return git_dir, oids[:4]


async def test_rev_list_reads_through_a_pack_with_ofs_deltas(pack_repo):
    git_dir, oids = pack_repo
    assert not list((git_dir / "objects").glob("??"))  # nothing loose
    _set(git_dir, "refs/heads/main", oids[3])
    got = [c async for c in rev_list(git_dir, "HEAD")]
    assert [c.oid for c in got] == list(reversed(oids))
    assert got[0].message.startswith("commit number 3")
    assert got[1].parents == (oids[1],)


async def test_pack_refs_and_abbreviations(pack_repo):
    git_dir, oids = pack_repo
    tag = _tag(git_dir, oids[2], "commit", "v1")
    _set(git_dir, "refs/tags/v1", tag)
    assert await resolve_rev(git_dir, "v1") == oids[2]
    assert await resolve_rev(git_dir, oids[1][:8]) == oids[1]
    assert await _oids(git_dir, "v1") == [oids[2], oids[1], oids[0]]


# ----------------------------------------------------------------------
# Cross-check against the git binary
# ----------------------------------------------------------------------


def _git(git_dir: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", f"--git-dir={git_dir}", *args], capture_output=True, text=True, check=False
    )


@pytest.mark.skipif(shutil.which("git") is None, reason="git binary not available")
async def test_resolve_rev_matches_git_rev_parse(repo):
    a = _commit(repo, "a", 1)
    b = _commit(repo, "b", 2, (a,))
    _set(repo, "refs/heads/main", b)
    _set(repo, "refs/heads/topic", a)
    _set(repo, "refs/remotes/origin/main", a)
    _set(repo, "refs/tags/light", a)
    _set(repo, "refs/tags/ann", _tag(repo, b, "commit", "ann"))
    (repo / "packed-refs").write_bytes(f"{a} refs/heads/packed\n".encode())
    names = ["HEAD", "main", "topic", "origin/main", "light", "ann", "packed", b[:7], "heads/main"]
    for name in names:
        out = _git(repo, "rev-parse", "--verify", "-q", f"{name}^{{commit}}")
        if out.returncode != 0:
            pytest.skip(f"git could not read the hand-built repository: {out.stderr}")
        assert await resolve_rev(repo, name) == out.stdout.strip(), name


@pytest.mark.skipif(shutil.which("git") is None, reason="git binary not available")
async def test_pack_rev_list_matches_git(pack_repo):
    git_dir, oids = pack_repo
    _set(git_dir, "refs/heads/main", oids[3])
    out = _git(git_dir, "rev-list", "HEAD")
    if out.returncode != 0:
        pytest.skip(f"git could not read the hand-built pack: {out.stderr}")
    assert await _oids(git_dir, "HEAD") == out.stdout.split()
