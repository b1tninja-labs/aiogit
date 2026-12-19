"""The tag record is read, changed and written back under ``<record>.lock``, so two processes cannot lose each other's tags."""

from __future__ import annotations

import pathlib

import pytest

from aiogit import ops
from aiogit.core.repository.atomic import LockHeldError

OID_A = "a" * 40
OID_B = "b" * 40


def _git(tmp_path: pathlib.Path) -> pathlib.Path:
    git_dir = tmp_path / ".git"
    git_dir.mkdir()
    return git_dir


def test_recording_tags_stops_at_a_held_lock_and_changes_nothing(tmp_path: pathlib.Path) -> None:
    git_dir = _git(tmp_path)
    ops._record_tags(git_dir, "origin", {"refs/tags/one": OID_A}, {})
    record = ops._tag_record_path(git_dir, "origin")
    lock = record.with_name(record.name + ".lock")
    lock.write_bytes(b"")
    with pytest.raises(LockHeldError, match="origin.lock"):
        ops._record_tags(git_dir, "origin", {"refs/tags/two": OID_B}, {})
    assert ops._read_tag_record(git_dir, "origin") == {"refs/tags/one": OID_A}
    assert lock.exists()  # never deleted on a guess


def test_the_lock_is_released_after_the_update(tmp_path: pathlib.Path) -> None:
    git_dir = _git(tmp_path)
    ops._record_tags(git_dir, "origin", {"refs/tags/one": OID_A}, {})
    ops._record_tags(git_dir, "origin", {"refs/tags/two": OID_B}, {})
    assert ops._read_tag_record(git_dir, "origin") == {
        "refs/tags/one": OID_A,
        "refs/tags/two": OID_B,
    }
    assert not list(ops._tag_record_path(git_dir, "origin").parent.glob("*.lock"))


def test_a_writer_that_starts_between_the_read_and_the_write_is_refused(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The second process arrives while the first holds the record: it must stop, not overwrite."""
    git_dir = _git(tmp_path)
    original = ops._read_tag_record
    seen: list[str] = []

    def read_then_let_another_in(g: pathlib.Path, remote: str) -> dict[str, str]:
        out = original(g, remote)
        if not seen:
            seen.append("x")
            with pytest.raises(LockHeldError):
                ops._record_tags(g, remote, {"refs/tags/other": OID_B}, {})
        return out

    monkeypatch.setattr(ops, "_read_tag_record", read_then_let_another_in)
    ops._record_tags(git_dir, "origin", {"refs/tags/one": OID_A}, {})
    assert ops._read_tag_record(git_dir, "origin") == {"refs/tags/one": OID_A}


def test_pruning_the_record_takes_the_same_lock(tmp_path: pathlib.Path) -> None:
    git_dir = _git(tmp_path)
    (git_dir / "refs" / "tags").mkdir(parents=True)
    ops._record_tags(git_dir, "origin", {"refs/tags/one": OID_A}, {})
    record = ops._tag_record_path(git_dir, "origin")
    record.with_name(record.name + ".lock").write_bytes(b"")
    with pytest.raises(LockHeldError):
        ops._prune_remote_refs(git_dir, "origin", {}, True)
    assert ops._read_tag_record(git_dir, "origin") == {"refs/tags/one": OID_A}
