"""``WorkingDirectoryChecker.get_current_commit`` on HEAD and ref files a repository could be crafted to hold."""

from __future__ import annotations

import pathlib

import pytest

from aiogit.core.repository.checkout import WorkingDirectoryChecker
from aiogit.errors import CorruptDataError

OID = "a" * 40


def _git(tmp_path: pathlib.Path, head: bytes, ref: bytes | None = None) -> pathlib.Path:
    git_dir = tmp_path / ".git"
    (git_dir / "refs" / "heads").mkdir(parents=True)
    (git_dir / "HEAD").write_bytes(head)
    if ref is not None:
        (git_dir / "refs" / "heads" / "main").write_bytes(ref)
    return git_dir


async def _commit(git_dir: pathlib.Path) -> str | None:
    return await WorkingDirectoryChecker(git_dir).get_current_commit()


async def test_symbolic_head_resolves(tmp_path: pathlib.Path) -> None:
    git_dir = _git(tmp_path, b"ref: refs/heads/main\n", OID.encode() + b"\n")
    assert await _commit(git_dir) == OID


async def test_non_ascii_branch_name_is_read_as_utf_8(tmp_path: pathlib.Path) -> None:
    git_dir = _git(tmp_path, "ref: refs/heads/caf\u00e9\n".encode())
    (git_dir / "refs" / "heads" / "caf\u00e9").write_bytes(OID.encode())
    assert await _commit(git_dir) == OID


async def test_crlf_line_endings_are_tolerated(tmp_path: pathlib.Path) -> None:
    git_dir = _git(tmp_path, b"ref: refs/heads/main\r\n", OID.encode() + b"\r\n")
    assert await _commit(git_dir) == OID


@pytest.mark.parametrize("head", [b"", b"\n"])
async def test_empty_head_is_none(tmp_path: pathlib.Path, head: bytes) -> None:
    assert await _commit(_git(tmp_path, head)) is None


async def test_missing_head_or_ref_is_none(tmp_path: pathlib.Path) -> None:
    assert await _commit(tmp_path / ".git") is None
    assert await _commit(_git(tmp_path, b"ref: refs/heads/absent\n")) is None


async def test_ref_that_is_a_directory_is_none(tmp_path: pathlib.Path) -> None:
    git_dir = _git(tmp_path, b"ref: refs/heads/dir\n")
    (git_dir / "refs" / "heads" / "dir").mkdir()
    assert await _commit(git_dir) is None


@pytest.mark.parametrize(
    "target",
    [
        "/etc/passwd",
        "refs/../../outside",
        "refs/heads/../../../outside",
        "../outside",
        "heads/main",
        "objects/pack/x",
        "refs//heads/main",
        "refs/heads/./main",
        "refs\\heads\\main",
        "",
    ],
)
async def test_symbolic_target_outside_refs_is_refused(tmp_path: pathlib.Path, target: str) -> None:
    (tmp_path / "outside").write_text(OID)
    git_dir = _git(tmp_path, f"ref: {target}\n".encode())
    with pytest.raises(CorruptDataError):
        await _commit(git_dir)


async def test_nul_in_head_or_target_is_refused(tmp_path: pathlib.Path) -> None:
    with pytest.raises(CorruptDataError):
        await _commit(_git(tmp_path, b"ref: refs/heads/main\0x\n"))
    with pytest.raises(CorruptDataError):
        await _commit(_git(tmp_path / "b", b"ref: refs/heads/main\n", b"abc\0def"))


async def test_non_utf8_head_or_ref_is_corrupt_not_a_unicode_error(tmp_path: pathlib.Path) -> None:
    with pytest.raises(CorruptDataError, match="UTF-8"):
        await _commit(_git(tmp_path, b"\xff\xfe\xfd"))
    with pytest.raises(CorruptDataError, match="UTF-8"):
        await _commit(_git(tmp_path / "b", b"ref: refs/heads/main\n", b"\xc3\x28"))


async def test_oversized_head_or_ref_is_refused_without_reading_it_all(
    tmp_path: pathlib.Path,
) -> None:
    with pytest.raises(CorruptDataError, match="larger than"):
        await _commit(_git(tmp_path, b"a" * 10_000_000))
    with pytest.raises(CorruptDataError, match="larger than"):
        await _commit(_git(tmp_path / "b", b"ref: refs/heads/main\n", b"b" * 10_000_000))


async def test_symref_cycle_ends_in_an_error(tmp_path: pathlib.Path) -> None:
    git_dir = _git(tmp_path, b"ref: refs/heads/main\n", b"ref: refs/heads/main\n")
    with pytest.raises(CorruptDataError, match="nest"):
        await _commit(git_dir)


async def test_symlinked_ref_pointing_outside_the_git_dir_is_refused(
    tmp_path: pathlib.Path,
) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret").write_text(OID)
    git_dir = _git(tmp_path / "r", b"ref: refs/heads/link/secret\n")
    try:
        (git_dir / "refs" / "heads" / "link").symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip("cannot create symlinks here")
    with pytest.raises(CorruptDataError, match="outside"):
        await _commit(git_dir)
