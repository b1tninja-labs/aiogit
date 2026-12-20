"""An interrupted or concurrent run never leaves a repository git calls corrupt or a later run misreads.

Every write goes through ``aiogit.core.repository.atomic``. Each test makes the Nth call of one primitive there
(``os.open``, ``os.write`` or ``os.replace``) fail, for every N the operation makes, and then asserts: no file
under its final name is partial, no ref names an object that is missing, nothing ``.tmp`` or ``.lock`` is left,
and the same operation run again succeeds and leaves a repository ``git fsck`` accepts. The server is the
loopback fixture; nothing leaves the machine.
"""

from __future__ import annotations

import asyncio
import errno
import hashlib
import os
import pathlib
import re
import shutil
import subprocess
import zlib
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Any

import pytest
from test_bundle_e2e import _git_dir, linear, make_bundle
from test_incremental_fetch import _advance

from aiogit import AiogitError, apply_bundle, clone, fetch, parse_bundle, parse_bundle_file
from aiogit.core.repository import atomic, indexer
from aiogit.core.repository.atomic import (
    LockHeldError,
    atomic_write_bytes,
    locked_write_bytes,
)
from aiogit.core.repository.checkout import ObjectExtractor, read_index
from aiogit.core.repository.fetch import verify_pack_trailer
from aiogit.core.repository.incremental import holds_tip
from aiogit.core.repository.refs import delete_ref, list_refs

NAME = "octocat/Hello-World"
POINTS = ("open", "write", "replace")


class _FailingOs:
    """``os`` as ``atomic`` sees it, with the Nth call of one function failing."""

    def __init__(self, point: str, nth: int) -> None:
        self.point, self.nth, self.calls, self.fired = point, nth, 0, False

    def __getattr__(self, name: str) -> Any:
        real = getattr(os, name)
        if name != self.point:
            return real

        def wrapper(*args: Any, **kwargs: Any) -> Any:
            index = self.calls
            self.calls += 1
            if index == self.nth:
                self.fired = True
                raise OSError(errno.EIO, f"injected failure in os.{name} (call {index})")
            return real(*args, **kwargs)

        return wrapper


@pytest.fixture(params=["memory", "file"])
def pack_mode(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> str:
    """Whether packs travel in memory (as under the streaming threshold) or as files (as above it)."""
    if request.param == "file":
        monkeypatch.setattr(indexer, "STREAMING_THRESHOLD_BYTES", 0)
    return str(request.param)


@contextmanager
def failing(monkeypatch: pytest.MonkeyPatch, point: str, nth: int) -> Iterator[_FailingOs]:
    proxy = _FailingOs(point, nth)
    with monkeypatch.context() as m:
        m.setattr(atomic, "os", proxy)
        yield proxy


def _fsck(git_dir: pathlib.Path) -> None:
    if shutil.which("git") is None:
        return
    out = subprocess.run(
        ["git", f"--git-dir={git_dir}", "fsck", "--full", "--strict"],
        capture_output=True,
        text=True,
    )
    assert out.returncode == 0, out.stdout + out.stderr


def _status_clean(dest: pathlib.Path) -> None:
    if shutil.which("git") is None:
        return
    out = subprocess.run(["git", "status", "--porcelain"], capture_output=True, text=True, cwd=dest)
    assert out.returncode == 0 and out.stdout == "", out.stdout + out.stderr


async def _consistent(git_dir: pathlib.Path) -> None:
    """What must hold after any interruption, whether or not the operation finished."""
    if not git_dir.is_dir():
        return
    litter = [p for p in git_dir.parent.rglob("*") if p.name.endswith((".tmp", ".lock"))]
    assert not litter, f"left behind: {litter}"
    config = git_dir / "config"
    algo = "sha256" if config.is_file() and "sha256" in config.read_text() else "sha1"

    pack_dir = git_dir / "objects" / "pack"
    if pack_dir.is_dir():
        for idx in pack_dir.glob("*.idx"):
            assert idx.with_suffix(".pack").is_file(), f"{idx} is advertised without its pack"
        for pack in pack_dir.glob("*.pack"):
            verify_pack_trailer(pack.read_bytes(), algo)  # a partial pack fails its checksum
    for loose in git_dir.glob("objects/??/*"):
        raw = zlib.decompress(loose.read_bytes())
        assert hashlib.new(algo, raw).hexdigest() == loose.parent.name + loose.name
    index = git_dir / "index"
    if index.is_file():
        assert read_index(git_dir) is not None, "the index is not whole"

    for name, oid in list_refs(git_dir).items():
        assert re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", oid), (name, oid)
        assert await holds_tip(git_dir, oid), f"{name} names {oid}, which is not in the repository"
    head = (git_dir / "HEAD").read_text() if (git_dir / "HEAD").is_file() else ""
    if head and not head.startswith("ref: "):
        assert await holds_tip(git_dir, head.strip())
    for path in git_dir.glob("refs/**/*"):
        if path.is_file():
            assert re.fullmatch(rb"[0-9a-f]{40,64}\n", path.read_bytes()), path


async def _every_failure(
    monkeypatch: pytest.MonkeyPatch,
    point: str,
    attempt: Callable[[int], Any],
    after_failure: Callable[[int], Any],
    setup: Callable[[int], Any] | None = None,
) -> int:
    """Run ``attempt(n)`` with its n-th ``point`` call failing, for n = 0, 1, ... until none fails.

    ``setup(n)`` prepares the repository first, outside the injection.
    """
    for nth in range(400):
        if setup is not None:
            await setup(nth)
        with failing(monkeypatch, point, nth) as proxy:
            await attempt(nth)
        if not proxy.fired:
            return nth
        await after_failure(nth)
    raise AssertionError("the operation never stopped writing")


@pytest.mark.parametrize("point", POINTS)
async def test_a_clone_interrupted_at_any_write_leaves_a_consistent_repository_and_retries(
    git_server, tmp_path, monkeypatch, point, pack_mode
) -> None:
    url = git_server.url(NAME)
    expected = {"README": b"Hello World!\nSecond line.\n"}

    async def attempt(n: int) -> Any:
        return await clone(url, tmp_path / f"c{n}", timeout=60)

    async def after_failure(n: int) -> None:
        dest = tmp_path / f"c{n}"
        await _consistent(dest / ".git")
        retry = await clone(url, dest, timeout=60)
        assert retry.success, retry.error
        await _consistent(dest / ".git")
        _fsck(dest / ".git")
        _status_clean(dest)
        for name, data in expected.items():
            assert (dest / name).read_bytes() == data

    tried = await _every_failure(monkeypatch, point, attempt, after_failure)
    assert tried >= 5, "a clone makes several writes; the injection was not reaching them"


@pytest.mark.parametrize("point", POINTS)
async def test_a_fetch_interrupted_at_any_write_leaves_a_consistent_repository_and_retries(
    git_server, tmp_path, monkeypatch, point, pack_mode
) -> None:
    url = git_server.url(NAME)
    repo = git_server.repos[NAME]
    first_head = repo.head
    runs: dict[int, tuple[pathlib.Path, str]] = {}

    async def setup(n: int) -> None:
        dest = tmp_path / f"f{n}"
        assert (await clone(url, dest, timeout=60)).success
        runs[n] = (dest, _advance(repo))

    async def attempt(n: int) -> Any:
        return await fetch(url, runs[n][0], timeout=60, tags=True)

    async def after_failure(n: int) -> None:
        dest, new_head = runs[n]
        git_dir = dest / ".git"
        await _consistent(git_dir)
        retry = await fetch(url, dest, timeout=60, tags=True)
        assert retry.success, retry.error
        assert (git_dir / "refs" / "remotes" / "origin" / "master").read_text().strip() == new_head
        await _consistent(git_dir)
        _fsck(git_dir)
        _status_clean(dest)

    tried = await _every_failure(monkeypatch, point, attempt, after_failure, setup)
    assert tried >= 4 and repo.head != first_head


@pytest.mark.parametrize("point", POINTS)
async def test_a_checkout_interrupted_at_any_write_leaves_whole_files_and_retries(
    git_server, tmp_path, monkeypatch, point
) -> None:
    url = git_server.url(NAME)
    repo = git_server.repos[NAME]
    older = repo.head
    _advance(
        repo
    )  # a clone now lands on the newer commit; the test checks the older one out over it

    async def setup(n: int) -> None:
        assert (await clone(url, tmp_path / f"k{n}", timeout=60)).success

    async def attempt(n: int) -> Any:
        dest = tmp_path / f"k{n}"
        try:
            await ObjectExtractor(dest / ".git").checkout_commit(older, dest)
        except OSError as exc:
            assert "injected" in str(exc)

    async def after_failure(n: int) -> None:
        dest = tmp_path / f"k{n}"
        git_dir = dest / ".git"
        await _consistent(git_dir)
        for path in dest.rglob("*"):
            if ".git" not in path.relative_to(dest).parts and path.is_file():
                # every file is the content it had in some commit, never a prefix of one
                assert path.read_bytes() in _contents(repo, path.relative_to(dest).as_posix())
        await ObjectExtractor(git_dir).checkout_commit(older, dest)
        await _consistent(git_dir)
        _fsck(git_dir)
        assert not (dest / "new.txt").exists()
        assert (dest / "README").read_bytes() == b"Hello World!\nSecond line.\n"

    tried = await _every_failure(monkeypatch, point, attempt, after_failure, setup)
    assert tried >= 2


def _contents(repo, rel: str) -> list[bytes]:  # noqa: ANN001
    """Every content the file ``rel`` has had on the server's branch, from the first commit to the head."""
    out: list[bytes] = []
    oid = repo.head
    width = 20 if repo.algo == "sha1" else 32
    while oid:
        _, commit = repo.objects[oid]
        head, _, _ = commit.partition(b"\n\n")
        lines = head.split(b"\n")
        tree = next(ln.split()[1].decode() for ln in lines if ln.startswith(b"tree "))
        out.extend(_files(repo, repo.objects[tree][1], width).get(rel, []))
        oid = next((ln.split()[1].decode() for ln in lines if ln.startswith(b"parent ")), "")
    return out


def _files(repo, tree: bytes, width: int, prefix: str = "") -> dict[str, list[bytes]]:  # noqa: ANN001
    files: dict[str, list[bytes]] = {}
    i = 0
    while i < len(tree):
        space = tree.index(b" ", i)
        nul = tree.index(b"\0", space)
        mode, name = tree[i:space], tree[space + 1 : nul].decode()
        oid = tree[nul + 1 : nul + 1 + width].hex()
        i = nul + 1 + width
        body = repo.objects[oid][1]
        if mode == b"40000":
            for k, v in _files(repo, body, width, f"{prefix}{name}/").items():
                files.setdefault(k, []).extend(v)
        else:
            files.setdefault(f"{prefix}{name}", []).append(body)
    return files


@pytest.mark.parametrize("point", POINTS)
async def test_a_bundle_applied_with_an_interrupted_write_leaves_nothing_a_ref_names_missing(
    tmp_path, monkeypatch, point, pack_mode
) -> None:
    from conftest import FakeRepo

    repo = FakeRepo()
    c1, c2, c3 = linear(repo, 3)
    first = make_bundle(repo, {"refs/heads/main": c1, "refs/tags/v1": c1})
    second = make_bundle(
        repo, {"refs/heads/main": c3, "refs/tags/v2": c3}, prerequisites=[c1], thin=True
    )

    async def setup(n: int) -> None:
        root = tmp_path / f"b{n}"
        root.mkdir()
        _git_dir(root, "sha1")
        apply_bundle(root / ".git", parse_bundle(first))

    def second_bundle(n: int) -> Any:
        """The second bundle as the mode has it: parsed from bytes, or a file that is consumed by the apply."""
        if pack_mode == "memory":
            return parse_bundle(second)
        source = tmp_path / f"b{n}" / "second.bundle"
        source.write_bytes(second)
        return parse_bundle_file(source, temp_dir=tmp_path / f"b{n}")

    async def attempt(n: int) -> Any:
        git_dir = tmp_path / f"b{n}" / ".git"
        bundle = second_bundle(n)
        try:
            return apply_bundle(git_dir, bundle, consume=pack_mode == "file")
        except OSError as exc:
            assert "injected" in str(exc)
        finally:
            bundle.close()

    async def after_failure(n: int) -> None:
        git_dir = tmp_path / f"b{n}" / ".git"
        await _consistent(git_dir)
        # nothing of the second bundle is advertised without its objects, and the first is intact
        assert list_refs(git_dir, ("refs/heads/",))["refs/heads/main"] in (c1, c3)
        with second_bundle(n) as retry:
            written = apply_bundle(git_dir, retry, consume=pack_mode == "file")
        assert written["refs/heads/main"] == c3
        await _consistent(git_dir)
        _fsck(git_dir)

    tried = await _every_failure(monkeypatch, point, attempt, after_failure, setup)
    assert tried >= 3


async def test_two_fetches_into_one_repository_end_consistent(git_server, tmp_path) -> None:
    url = git_server.url(NAME)
    dest = tmp_path / "w"
    assert (await clone(url, dest, timeout=60)).success
    new_head = _advance(git_server.repos[NAME])

    results = await asyncio.gather(
        fetch(url, dest, timeout=60, tags=True),
        fetch(url, dest, timeout=60, tags=True),
        return_exceptions=True,
    )

    assert any(not isinstance(r, BaseException) and r.success for r in results), results
    for r in results:
        if isinstance(r, BaseException):
            assert isinstance(r, AiogitError), r
        elif not r.success:
            assert "lock" in r.error, r.error
    git_dir = dest / ".git"
    await _consistent(git_dir)
    assert (git_dir / "refs" / "heads" / "master").read_text().strip() == new_head
    _fsck(git_dir)
    _status_clean(dest)


async def test_a_stale_lock_stops_the_update_naming_the_file_and_is_never_deleted(
    git_server, tmp_path
) -> None:
    url = git_server.url(NAME)
    dest = tmp_path / "w"
    assert (await clone(url, dest, timeout=60)).success
    old_head = (dest / ".git" / "refs" / "remotes" / "origin" / "master").read_text().strip()
    new_head = _advance(git_server.repos[NAME])
    lock = dest / ".git" / "refs" / "remotes" / "origin" / "master.lock"
    lock.write_bytes(b"")

    stuck = await fetch(url, dest, timeout=60)

    assert not stuck.success and str(lock) in stuck.error and "delete" in stuck.error
    assert lock.exists(), "a lock that may be another process's is not ours to delete"
    assert (
        dest / ".git" / "refs" / "remotes" / "origin" / "master"
    ).read_text().strip() == old_head

    lock.unlink()
    again = await fetch(url, dest, timeout=60)
    assert again.success, again.error
    assert (dest / ".git" / "refs" / "heads" / "master").read_text().strip() == new_head
    await _consistent(dest / ".git")
    _fsck(dest / ".git")


# ----------------------------------------------------------------------
# the primitives
# ----------------------------------------------------------------------


def test_a_held_lock_is_refused_by_name_and_the_file_is_unchanged(tmp_path) -> None:
    target = tmp_path / "refs" / "heads" / "main"
    locked_write_bytes(target, b"one\n")
    lock = target.with_name("main.lock")
    lock.write_bytes(b"")
    with pytest.raises(LockHeldError) as caught:
        locked_write_bytes(target, b"two\n")
    assert str(lock) in str(caught.value) and caught.value.kind == "lock-held"
    assert target.read_bytes() == b"one\n" and lock.exists()


@pytest.mark.parametrize("point", ["open", "write", "replace"])
def test_a_failed_atomic_write_keeps_the_old_content_and_leaves_no_temp(
    tmp_path, monkeypatch, point
) -> None:
    target = tmp_path / "f"
    for write in (atomic_write_bytes, locked_write_bytes):
        target.write_bytes(b"old")
        with failing(monkeypatch, point, 0):
            with pytest.raises(OSError, match="injected"):
                write(target, b"new content")
        assert target.read_bytes() == b"old"
        assert sorted(p.name for p in tmp_path.iterdir()) == ["f"]
        write(target, b"new content")
        assert target.read_bytes() == b"new content"


def test_deleting_a_ref_removes_the_packed_line_before_the_loose_file(
    tmp_path, monkeypatch
) -> None:
    git_dir = tmp_path
    oid = "a" * 40
    (git_dir / "refs" / "heads").mkdir(parents=True)
    (git_dir / "refs" / "heads" / "x").write_bytes(oid.encode() + b"\n")
    (git_dir / "packed-refs").write_bytes(f"{oid} refs/heads/x\n".encode())

    with failing(monkeypatch, "replace", 0):
        with pytest.raises(OSError, match="injected"):
            delete_ref(git_dir, "refs/heads/x")

    assert (git_dir / "refs" / "heads" / "x").read_bytes() == oid.encode() + b"\n"
    assert not list(git_dir.rglob("*.lock"))
    assert delete_ref(git_dir, "refs/heads/x") is True
    assert list_refs(git_dir) == {}
