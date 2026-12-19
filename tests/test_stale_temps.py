"""A killed process leaves ``.tmp`` files; the next clone, fetch or bundle application sweeps the stale ones, only them."""

from __future__ import annotations

import os
import pathlib
import time

import pytest
from conftest import FakeRepo
from test_bundle_e2e import linear, make_bundle
from test_incremental_fetch import _advance

from aiogit import apply_bundle, clone, fetch, parse_bundle
from aiogit.core.repository.atomic import (
    STALE_TEMP_SECONDS,
    LockHeldError,
    locked_write_bytes,
    sweep_stale_temps,
)

NAME = "octocat/Hello-World"
OLD = time.time() - STALE_TEMP_SECONDS - 3600


def _old(path: pathlib.Path, when: float = OLD) -> pathlib.Path:
    path.write_bytes(b"x")
    os.utime(path, (when, when))
    return path


def test_only_old_files_of_the_exact_temp_name_are_removed(tmp_path: pathlib.Path) -> None:
    stale = _old(tmp_path / ".pack-abc.pack.4242.0a1b2c3d.tmp")
    fresh = tmp_path / ".HEAD.1.0a1b2c3d.tmp"
    fresh.write_bytes(b"x")
    lock = _old(tmp_path / "HEAD.lock")
    dot_lock = _old(tmp_path / ".HEAD.1.0a1b2c3d.lock")
    others = [
        _old(tmp_path / "notes.tmp"),
        _old(tmp_path / ".hidden.tmp"),
        _old(tmp_path / ".x.pid.0a1b2c3d.tmp"),  # pid is not a number
        _old(tmp_path / ".x.1.0A1B2C3D.tmp"),  # not lower-case hex
        _old(tmp_path / ".x.1.0a1b2c3.tmp"),  # seven digits
        _old(tmp_path / "x.1.0a1b2c3d.tmp"),  # no leading dot
    ]
    nested = tmp_path / "objects" / "ab"
    nested.mkdir(parents=True)
    nested_stale = _old(nested / ".cdef.7.deadbeef.tmp")
    a_dir = tmp_path / ".d.1.0a1b2c3d.tmp"
    a_dir.mkdir()
    os.utime(a_dir, (OLD, OLD))

    removed = sweep_stale_temps(tmp_path)

    assert sorted(removed) == sorted([stale, nested_stale])
    assert not stale.exists() and not nested_stale.exists()
    assert fresh.exists() and lock.exists() and dot_lock.exists() and a_dir.is_dir()
    assert all(p.exists() for p in others)


def test_the_age_is_a_parameter_and_a_missing_root_is_not_an_error(tmp_path: pathlib.Path) -> None:
    young = tmp_path / ".a.1.0a1b2c3d.tmp"
    young.write_bytes(b"x")
    assert sweep_stale_temps(tmp_path) == []
    assert sweep_stale_temps(tmp_path, max_age=0, now=time.time() + 5) == [young]
    assert sweep_stale_temps(tmp_path / "absent") == []


async def test_clone_fetch_and_apply_bundle_sweep_their_repository(git_server, tmp_path) -> None:  # noqa: ANN001
    url = git_server.url(NAME)
    dest = tmp_path / "w"
    git_dir = dest / ".git"
    assert (await clone(url, dest, timeout=60)).success

    stale = _old(git_dir / "objects" / "pack" / ".pack-x.pack.99.0a1b2c3d.tmp")
    assert (await fetch(url, dest, timeout=60)).success
    assert not stale.exists()

    stale = _old(git_dir / "refs" / "heads" / ".master.99.0a1b2c3d.tmp")
    lock = _old(git_dir / "refs" / "heads" / "other.lock")
    _advance(git_server.repos[NAME])
    assert (await fetch(url, dest, timeout=60)).success
    assert not stale.exists() and lock.exists()

    stale = _old(git_dir / ".shallow.99.0a1b2c3d.tmp")
    other = FakeRepo()
    tip = linear(other, 2)[-1]
    apply_bundle(git_dir, parse_bundle(make_bundle(other, {"refs/heads/b": tip})))
    assert not stale.exists()

    # a clone into a directory that already holds a repository
    stale = _old(git_dir / "objects" / ".o.99.0a1b2c3d.tmp")
    await clone(url, dest, timeout=60)  # the outcome of re-cloning is not under test, the sweep is
    assert not stale.exists()


def test_a_held_lock_message_gives_the_age_of_the_lock(tmp_path: pathlib.Path) -> None:
    target = tmp_path / "refs" / "heads" / "main"
    locked_write_bytes(target, b"one\n")
    lock = target.with_name("main.lock")
    _old(lock, time.time() - 3 * 3600 - 60)
    with pytest.raises(LockHeldError, match=r"last modified 3 hours ago"):
        locked_write_bytes(target, b"two\n")
    fresh = target.with_name("other.lock")
    fresh.write_bytes(b"")
    with pytest.raises(LockHeldError, match=r"last modified \d+ seconds ago"):
        locked_write_bytes(target.with_name("other"), b"x")
