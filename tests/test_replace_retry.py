"""Windows refuses a rename over a file another process holds open: retried briefly, then named. POSIX syncs the directory."""

from __future__ import annotations

import errno
import os
import pathlib
import time
from types import SimpleNamespace
from typing import Any

import pytest

from aiogit import AiogitError, LocalRepositoryError
from aiogit.core.repository import atomic
from aiogit.core.repository.atomic import atomic_write_bytes, locked_write_bytes


class _Os:
    """``os`` as ``atomic`` sees it, with ``replace`` scripted and ``open``/``fsync`` recorded."""

    def __init__(self, replace_errors: list[BaseException]) -> None:
        self.errors = list(replace_errors)
        self.replaces = 0
        self.opened_dirs: list[str] = []
        self.synced: list[int] = []
        self.dir_fds: set[int] = set()

    def __getattr__(self, name: str) -> Any:
        return getattr(os, name)

    def replace(self, src: Any, dst: Any) -> None:
        self.replaces += 1
        if self.errors:
            raise self.errors.pop(0)
        os.replace(src, dst)

    def open(self, path: Any, flags: int, *args: Any) -> int:
        if os.path.isdir(path):
            self.opened_dirs.append(str(path))
            fd = os.open(os.devnull, os.O_RDONLY)  # a directory cannot be opened on every platform
            self.dir_fds.add(fd)
            return fd
        return os.open(path, flags, *args)

    def fsync(self, fd: int) -> None:
        self.synced.append(fd)


def _install(monkeypatch: pytest.MonkeyPatch, fake: _Os, *, windows: bool) -> list[float]:
    sleeps: list[float] = []
    monkeypatch.setattr(atomic, "os", fake)
    monkeypatch.setattr(atomic, "_WINDOWS", windows)
    monkeypatch.setattr(atomic, "time", SimpleNamespace(sleep=sleeps.append, time=time.time))
    return sleeps


@pytest.mark.parametrize("write", [atomic_write_bytes, locked_write_bytes])
def test_windows_retries_a_refused_rename_with_backoff_and_then_succeeds(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, write: Any
) -> None:
    target = tmp_path / "pack.idx"
    target.write_bytes(b"old")
    fake = _Os([PermissionError(errno.EACCES, "in use")] * 3)
    sleeps = _install(monkeypatch, fake, windows=True)
    write(target, b"new")
    assert target.read_bytes() == b"new"
    assert fake.replaces == 4
    assert sleeps == list(atomic.REPLACE_BACKOFF_SECONDS[:3])
    assert sorted(p.name for p in tmp_path.iterdir()) == ["pack.idx"]


@pytest.mark.parametrize("write", [atomic_write_bytes, locked_write_bytes])
def test_windows_gives_up_with_an_error_naming_the_file_and_keeps_the_old_content(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, write: Any
) -> None:
    target = tmp_path / "pack.idx"
    target.write_bytes(b"old")
    fake = _Os([PermissionError(errno.EACCES, "in use")] * 50)
    sleeps = _install(monkeypatch, fake, windows=True)
    with pytest.raises(LocalRepositoryError) as caught:
        write(target, b"new")
    assert isinstance(caught.value, AiogitError) and caught.value.kind == "local-repository"
    assert str(target) in str(caught.value) and "another process" in str(caught.value)
    assert fake.replaces == len(atomic.REPLACE_BACKOFF_SECONDS) + 1
    assert len(sleeps) == len(atomic.REPLACE_BACKOFF_SECONDS)
    assert target.read_bytes() == b"old"
    assert sorted(p.name for p in tmp_path.iterdir()) == ["pack.idx"]  # no temp, no lock


def test_only_a_permission_error_on_windows_is_retried(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "f"
    fake = _Os([OSError(errno.EIO, "disk")])
    sleeps = _install(monkeypatch, fake, windows=True)
    with pytest.raises(OSError, match="disk"):
        atomic_write_bytes(target, b"x")
    assert fake.replaces == 1 and sleeps == []

    fake = _Os([PermissionError(errno.EACCES, "denied")])
    sleeps = _install(monkeypatch, fake, windows=False)
    with pytest.raises(PermissionError):
        atomic_write_bytes(target, b"x")
    assert (
        fake.replaces == 1 and sleeps == []
    )  # POSIX: a permission error is final, and is not rewrapped


def test_posix_syncs_the_parent_directory_after_the_rename(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = _Os([])
    _install(monkeypatch, fake, windows=False)
    atomic_write_bytes(tmp_path / "sub" / "f", b"x")
    assert fake.opened_dirs == [str(tmp_path / "sub")]
    assert fake.synced[-1] in fake.dir_fds  # the last fsync is the directory's, after the file's

    fake.opened_dirs.clear()
    locked_write_bytes(tmp_path / "sub" / "g", b"y")
    assert fake.opened_dirs == [str(tmp_path / "sub")]

    fake.opened_dirs.clear()
    atomic_write_bytes(
        tmp_path / "sub" / "h", b"z", fsync=False
    )  # the working tree: no flush of any kind
    assert fake.opened_dirs == []


def test_windows_does_not_open_the_directory(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = _Os([])
    _install(monkeypatch, fake, windows=True)
    atomic_write_bytes(tmp_path / "f", b"x")
    assert fake.opened_dirs == []


def test_a_directory_that_cannot_be_opened_is_no_failure(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = _Os([])
    monkeypatch.setattr(atomic, "_WINDOWS", False)
    monkeypatch.setattr(atomic, "os", fake)

    def refuse(path: Any, flags: int, *args: Any) -> int:
        if os.path.isdir(path):
            raise PermissionError(errno.EACCES, "no")
        return os.open(path, flags, *args)

    fake.open = refuse  # type: ignore[method-assign]
    atomic_write_bytes(tmp_path / "f", b"x")
    assert (tmp_path / "f").read_bytes() == b"x"
