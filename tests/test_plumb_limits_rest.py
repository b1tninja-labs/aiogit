"""The limits that were still missing: thin-pack completion, shallow_clone, ls-remote and the two CLI commands."""

from __future__ import annotations

import io
import pathlib
from typing import Any

import pytest
from test_bundle_apply import (
    _Server,
    _serve,
    _bundle,
    _commit,
    _entry,
    _full,
    _git_dir,
    _History,
    _oid,
    _pack,
    _tree,
    _write_loose,
)

from aiogit import (
    ObjectNotFoundError,
    SizeLimitError,
    apply_bundle,
    cli,
    clone_with_bundle,
    ls_remote,
    ls_remote_or_raise,
    ops,
    parse_bundle,
    shallow_clone,
)
from aiogit.core.repository import bundle_apply
from aiogit.core.transport.guarded import HttpPolicy

NAME = "octocat/Hello-World"


async def _run(*argv: str) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    return await cli.run(list(argv), out, err), out.getvalue(), err.getvalue()


def _thin(git_dir: pathlib.Path) -> tuple[bytes, str]:
    base = b"0123456789" * 30
    base_oid = _write_loose(git_dir, b"blob", base)
    new = base + b"more"
    delta = _delta_copy_then_insert(len(base), b"more")
    tree = _tree(b"f", _oid(b"blob", new))
    commit = _commit(_oid(b"tree", tree), None, "thin")
    pack = _pack(
        [
            _entry(7, len(delta), delta, prefix=bytes.fromhex(base_oid)),
            _full(b"tree", tree),
            _full(b"commit", commit),
        ]
    )
    return _bundle({"refs/heads/main": _oid(b"commit", commit)}, pack, [base_oid]), base_oid


def _varint(n: int) -> bytes:
    out = bytearray()
    while True:
        byte = n & 0x7F
        n >>= 7
        out.append(byte | (0x80 if n else 0))
        if not n:
            return bytes(out)


def _delta_copy_then_insert(base_len: int, tail: bytes) -> bytes:
    # copy offset 0, size base_len (size bytes little endian, flags 0x10 and 0x20 for two size bytes)
    copy = bytes([0x80 | 0x10 | 0x20]) + base_len.to_bytes(2, "little")
    return _varint(base_len) + _varint(base_len + len(tail)) + copy + bytes([len(tail)]) + tail


def test_a_thin_bundle_is_refused_past_max_inflated_bytes_and_applies_without_it(
    tmp_path: pathlib.Path,
) -> None:
    git_dir = _git_dir(tmp_path)
    raw, _ = _thin(git_dir)
    with pytest.raises(SizeLimitError):
        apply_bundle(git_dir, parse_bundle(raw), max_inflated_bytes=50)
    assert not list((git_dir / "objects" / "pack").iterdir()), "nothing is written past the limit"
    apply_bundle(git_dir, parse_bundle(raw))
    assert (git_dir / "refs" / "heads" / "main").exists()


def test_the_repositorys_own_packs_are_capped_when_a_thin_pack_is_completed(
    tmp_path: pathlib.Path,
) -> None:
    git_dir = _git_dir(tmp_path)
    h = _History()
    apply_bundle(git_dir, parse_bundle(_bundle({"refs/heads/a": h.c1_oid}, h.first_pack())))
    big = b"x" * 5000
    base_oid = _oid(b"blob", big)
    # a thin pack whose base lives in no loose object: it must be found by reading the repository's packs
    delta = _delta_copy_then_insert(len(big), b"y")
    pack = _pack([_entry(7, len(delta), delta, prefix=bytes.fromhex(base_oid))])
    with pytest.raises(
        ObjectNotFoundError
    ):  # uncapped: the repository is read and has no such base
        bundle_apply._complete_thin_pack(git_dir, pack, "sha1")
    with pytest.raises(
        SizeLimitError
    ):  # the thin pack passes the cap, the repository's own pack does not
        bundle_apply._complete_thin_pack(git_dir, pack, "sha1", max_inflated_bytes=50)


async def test_clone_with_bundle_takes_the_cap(tmp_path: pathlib.Path) -> None:
    h = _History()
    site = _Server(h, {"base": _bundle({"refs/heads/main": h.c1_oid}, h.first_pack())})
    server = await _serve(site)
    try:
        url = f"http://{server.host}:{server.port}/r"
        capped = await clone_with_bundle(
            url, tmp_path / "a", auto_resolve_token=False, max_inflated_bytes=5
        )
        assert not capped.success and capped.error_kind == "size-limit", capped
        free = await clone_with_bundle(
            url, tmp_path / "b", auto_resolve_token=False, max_inflated_bytes=None
        )
        assert free.success, free.error
    finally:
        await server.close()


async def test_shallow_clone_takes_the_clone_limits(
    git_server,  # noqa: ANN001
    tmp_path: pathlib.Path,
) -> None:
    result = await shallow_clone(
        git_server.url(NAME), tmp_path / "a", timeout=60, max_inflated_bytes=10
    )
    assert not result.success and result.error_kind == "size-limit", result
    result = await shallow_clone(
        git_server.url(NAME), tmp_path / "b", timeout=60, max_pack_bytes=10
    )
    assert not result.success and result.error_kind == "size-limit", result
    assert (await shallow_clone(git_server.url(NAME), tmp_path / "c", timeout=60)).success


async def test_shallow_clone_hands_the_policy_to_clone(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: dict[str, Any] = {}

    async def spy(*args: Any, **kwargs: Any) -> None:
        seen.update(kwargs)

    monkeypatch.setattr(ops, "clone", spy)
    policy = HttpPolicy(max_redirects=1)
    await shallow_clone("http://x/r", tmp_path, policy=policy)
    assert seen["policy"] is policy


async def test_ls_remote_bounds_the_advertisement(git_server) -> None:  # noqa: ANN001
    url = git_server.url(NAME)
    with pytest.raises(SizeLimitError):
        await ls_remote_or_raise(url, max_refs=0, token="t")
    with pytest.raises(SizeLimitError):
        await ls_remote_or_raise(url, max_response_bytes=10, token="t")
    with pytest.raises(SizeLimitError):
        await ls_remote_or_raise(url, max_line_bytes=10, token="t")
    assert await ls_remote(url, max_refs=0) == {}, "ls_remote still never raises"
    assert "HEAD" in await ls_remote_or_raise(url, token="t")
    assert "HEAD" in await ls_remote_or_raise(url, token="t", max_refs=None)


async def test_cli_ls_remote_takes_the_limit_flags(
    git_server,  # noqa: ANN001
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    url = git_server.url(NAME)
    code, _, err = await _run("ls-remote", url, "--no-auto-token", "--max-refs", "0")
    assert code != 0 and "limit" in err.lower() or "more than" in err.lower(), err
    assert (await _run("ls-remote", url, "--no-auto-token"))[0] == 0

    seen: dict[str, Any] = {}

    async def spy(url: str, timeout: int, **kwargs: Any) -> dict[str, str]:
        seen.update(kwargs)
        return {}

    monkeypatch.setattr(ops, "ls_remote_or_raise", spy)
    await _run(
        "ls-remote",
        "http://x/r",
        "--max-bytes",
        "7",
        "--max-line-bytes",
        "8",
        "--max-redirects",
        "2",
        "--allow-cross-host-redirects",
        "--read-timeout",
        "3",
    )
    assert (seen["max_response_bytes"], seen["max_line_bytes"]) == (7, 8)
    assert "max_refs" not in seen
    assert seen["policy"] == HttpPolicy(
        max_redirects=2, allow_cross_host_redirects=True, read_timeout=3.0
    )
    seen.clear()
    await _run("ls-remote", "http://x/r")
    assert set(seen) == {"token", "auto_resolve_token"}


async def test_cli_clone_many_takes_the_same_flags_as_clone(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: dict[str, Any] = {}

    async def spy(repos: list[str], dest_dir: object, **kwargs: Any) -> dict[str, Any]:
        seen.update(kwargs)
        return {r: ops.NativeGitResult(True, "", "", 0, commit_oid="a" * 40) for r in repos}

    monkeypatch.setattr(ops, "parallel_clone", spy)
    urls = tmp_path / "u.txt"
    urls.write_text("http://x/a.git\n", encoding="utf-8")
    code, _, _ = await _run(
        "clone-many",
        str(urls),
        "--dest",
        str(tmp_path / "d"),
        "--max-bytes",
        "5",
        "--max-inflated-bytes",
        "6",
        "--max-redirects",
        "1",
        "--allow-cross-host-redirects",
        "--read-timeout",
        "2",
    )
    assert code == 0
    assert (seen["max_bytes"], seen["max_inflated_bytes"]) == (5, 6)
    assert seen["policy"] == HttpPolicy(
        max_redirects=1, allow_cross_host_redirects=True, read_timeout=2.0
    )
