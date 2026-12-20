"""A thin pack: a REF_DELTA whose base the client holds and the server left out of the pack.

``conftest.FakeRepo`` with ``thin = True`` plays a server that honours ``thin-pack``: when the request carries
``have`` lines it deltas a changed blob against the blob in the client's commit and does not send that blob.
"""

from __future__ import annotations

import asyncio
import hashlib
import os
import pathlib
import shutil
import subprocess

import pytest
from conftest import BLOB, OFS_DELTA, REF_DELTA, FakeRepo, PackEntry, _make_delta, assemble_pack

from aiogit import clone, fetch_or_raise
from aiogit.core.protocol.upload_pack import FetchFileResult, GitProtocolV2Client
from aiogit.core.repository.fetch import (
    NativePackStore,
    ObjectSet,
    _apply_delta,
    build_pack_index,
    missing_delta_bases,
)
from aiogit.errors import CorruptDataError

NAME = "thin/blob"
BIG = b"".join(
    f"row {i:04d}: some moderately long line of repeated text\n".encode() for i in range(120)
)
BIG2 = BIG + b"appended in the second commit\n"


def _oid(data: bytes) -> str:
    return hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()


def _build(*, thin: bool = True, ref_deltas: bool = False) -> tuple[FakeRepo, str, str]:
    repo = FakeRepo()
    repo.thin, repo.ref_deltas = thin, ref_deltas
    big = repo.blob(BIG)
    c1 = repo.commit(repo.snapshot({"big.txt": big, "small": b"s\n"}), [], "one", 1_300_000_000)
    repo.set_branch("main", c1)
    c2 = repo.commit(
        repo.snapshot({"big.txt": repo.blob(BIG2, delta_against=big), "small": b"s\n"}),
        [c1],
        "two",
        1_300_000_100,
    )
    return repo, c1, c2


def _git(*args: str, cwd: pathlib.Path) -> subprocess.CompletedProcess[str]:
    env = {
        k: v
        for k, v in os.environ.items()
        if k.lower() not in ("http_proxy", "https_proxy", "all_proxy")
    }
    return subprocess.run(["git", *args], capture_output=True, text=True, cwd=cwd, env=env)


async def _fsck(dest: pathlib.Path) -> None:
    if shutil.which("git") is None:
        return
    out = await asyncio.to_thread(_git, "fsck", "--full", "--strict", cwd=dest)
    assert out.returncode == 0, out.stdout + out.stderr


def _record_packs(monkeypatch: pytest.MonkeyPatch) -> list[bytes]:
    real = GitProtocolV2Client.fetch_to_file
    seen: list[bytes] = []

    async def recording(self: GitProtocolV2Client, *a: object, **kw: object) -> FetchFileResult:
        result = await real(self, *a, **kw)  # type: ignore[arg-type]
        with result.open() as handle:
            seen.append(handle.read())
        return result

    monkeypatch.setattr(GitProtocolV2Client, "fetch_to_file", recording)
    return seen


# --------------------------------------------------------------------------
# The fixture's thin pack, end to end
# --------------------------------------------------------------------------


async def test_a_thin_pack_is_completed_from_local_objects(
    git_server, tmp_path, monkeypatch
) -> None:
    repo, c1, c2 = _build()
    git_server.repos[NAME] = repo
    dest = tmp_path / "w"
    repo.refs["refs/heads/main"] = c1
    assert (await clone(git_server.url(NAME), dest, timeout=60)).success
    repo.set_branch("main", c2)
    fetches = len(git_server.requests_for("fetch"))
    packs = _record_packs(monkeypatch)

    result = await fetch_or_raise(git_server.url(NAME), dest, timeout=60)

    assert result.success and result.commit_oid == c2
    assert len(git_server.requests_for("fetch")) == fetches + 1, "no follow-up round for the base"
    (sent,) = packs
    assert missing_delta_bases(sent) == [bytes.fromhex(_oid(BIG))], "the pack is genuinely thin"
    assert (dest / "big.txt").read_bytes() == BIG2
    assert (dest / ".git" / "refs" / "remotes" / "origin" / "main").read_text().strip() == c2
    await _fsck(dest)


async def test_the_completed_pack_holds_the_new_blob_in_the_object_database(
    git_server, tmp_path
) -> None:
    from aiogit.core.repository.checkout import ObjectExtractor

    repo, c1, c2 = _build()
    git_server.repos[NAME] = repo
    repo.refs["refs/heads/main"] = c1
    dest = tmp_path / "w"
    assert (await clone(git_server.url(NAME), dest, timeout=60)).success
    repo.set_branch("main", c2)
    await fetch_or_raise(git_server.url(NAME), dest, timeout=60)

    assert await ObjectExtractor(dest / ".git").extract_object(_oid(BIG2)) is not None


async def test_a_server_that_does_not_thin_sends_the_base_as_well(git_server, tmp_path) -> None:
    repo, c1, c2 = _build(thin=False)
    git_server.repos[NAME] = repo
    repo.refs["refs/heads/main"] = c1
    dest = tmp_path / "w"
    assert (await clone(git_server.url(NAME), dest, timeout=60)).success
    repo.set_branch("main", c2)

    assert (await fetch_or_raise(git_server.url(NAME), dest, timeout=60)).success
    assert (dest / "big.txt").read_bytes() == BIG2
    await _fsck(dest)


async def test_a_clone_from_a_ref_delta_server_is_complete(git_server, tmp_path) -> None:
    repo, _c1, c2 = _build(ref_deltas=True)
    git_server.repos[NAME] = repo
    repo.set_branch("main", c2)
    dest = tmp_path / "w"

    assert (await clone(git_server.url(NAME), dest, timeout=60)).success
    assert (dest / "big.txt").read_bytes() == BIG2
    await _fsck(dest)


async def test_a_base_missing_locally_falls_back_to_a_full_fetch(git_server, tmp_path) -> None:
    repo, c1, c2 = _build()
    git_server.repos[NAME] = repo
    repo.refs["refs/heads/main"] = c1
    dest = tmp_path / "w"
    assert (await clone(git_server.url(NAME), dest, timeout=60)).success
    # replace the clone's pack with one that has everything but the big blob: the server still believes we have it
    pack_dir = dest / ".git" / "objects" / "pack"
    for old in pack_dir.iterdir():
        old.unlink()
    big = _oid(BIG)
    NativePackStore(pack_dir).save(repo.pack([o for o in repo.select([c1])[0] if o != big]))
    repo.set_branch("main", c2)

    result = await fetch_or_raise(git_server.url(NAME), dest, timeout=60)

    assert result.success and result.commit_oid == c2
    assert (dest / "big.txt").read_bytes() == BIG2
    assert (dest / ".git" / "refs" / "remotes" / "origin" / "main").read_text().strip() == c2


# --------------------------------------------------------------------------
# Packs written by hand
# --------------------------------------------------------------------------


def _chain() -> tuple[list[PackEntry], dict[str, bytes]]:
    """``a`` whole, ``b`` a REF_DELTA on ``a``, ``c`` a REF_DELTA on ``b``."""
    a, b, c = b"alpha " * 50, b"alpha " * 50 + b"beta\n", b"alpha " * 50 + b"beta\ngamma\n"
    oids = {_oid(x): x for x in (a, b, c)}
    ia, ib, ic = _oid(a), _oid(b), _oid(c)
    return [
        PackEntry(BLOB, a, ia),
        PackEntry(REF_DELTA, _make_delta(a, b), ib, base=ia),
        PackEntry(REF_DELTA, _make_delta(b, c), ic, base=ib),
    ], oids


def test_a_ref_delta_whose_base_is_later_in_the_pack_resolves() -> None:
    entries, oids = _chain()
    pack = assemble_pack([entries[1], entries[0]])  # delta first, its base after it

    assert missing_delta_bases(pack) == []
    built = ObjectSet.from_packs([pack]).objects
    assert {
        bytes.fromhex(o): (3, body)
        for o, body in oids.items()
        if o in {entries[0].oid, entries[1].oid}
    } == built
    assert build_pack_index(pack)[:4] == b"\xfftOc"


def test_a_ref_delta_chain_resolves_in_any_order() -> None:
    entries, oids = _chain()
    for order in ([0, 1, 2], [2, 1, 0], [1, 2, 0]):
        pack = assemble_pack([entries[i] for i in order])
        got = ObjectSet.from_packs([pack]).objects
        assert {oid.hex(): body for oid, (_k, body) in got.items()} == oids, order
        assert missing_delta_bases(pack) == [], order
        assert build_pack_index(pack)


def test_only_a_base_the_pack_cannot_supply_is_missing() -> None:
    entries, _ = _chain()
    absent = b"somewhere else " * 20
    target = absent + b"edited\n"
    thin = PackEntry(REF_DELTA, _make_delta(absent, target), _oid(target), base=_oid(absent))
    pack = assemble_pack([*entries, thin])

    assert missing_delta_bases(pack) == [bytes.fromhex(_oid(absent))]


def test_a_delta_against_an_ofs_delta_in_the_pack_is_not_thin() -> None:
    a = b"alpha " * 50
    b_ = a + b"beta\n"
    c = b_ + b"gamma\n"
    pack = assemble_pack(
        [
            PackEntry(BLOB, a, _oid(a)),
            PackEntry(OFS_DELTA, _make_delta(a, b_), _oid(b_), base=_oid(a)),
            PackEntry(REF_DELTA, _make_delta(b_, c), _oid(c), base=_oid(b_)),
        ]
    )

    assert missing_delta_bases(pack) == []


@pytest.mark.parametrize("what", ["short", "long", "source"])
def test_a_delta_with_the_wrong_size_is_refused(what: str) -> None:
    base = b"0123456789" * 10
    target = base + b"tail\n"
    good = _make_delta(base, target)
    assert _apply_delta(base, good) == target
    if what == "short":  # promises more than the instructions produce
        bad = _varint_swap(good, len(base), len(target), len(base), len(target) + 7)
    elif what == "long":  # promises less than the instructions produce
        bad = _varint_swap(good, len(base), len(target), len(base), len(target) - 3)
    else:  # built against a base of another size
        bad = _varint_swap(good, len(base), len(target), len(base) + 1, len(target))
    with pytest.raises(CorruptDataError):
        _apply_delta(base, bad)


def _varint_swap(delta: bytes, src: int, tgt: int, new_src: int, new_tgt: int) -> bytes:
    from conftest import _varint

    head = len(_varint(src)) + len(_varint(tgt))
    return _varint(new_src) + _varint(new_tgt) + delta[head:]


def test_a_pack_with_a_wrong_size_delta_is_not_indexed() -> None:
    base = b"0123456789" * 10
    target = base + b"tail\n"
    bad = _varint_swap(
        _make_delta(base, target), len(base), len(target), len(base), len(target) - 3
    )
    pack = assemble_pack(
        [
            PackEntry(BLOB, base, _oid(base)),
            PackEntry(REF_DELTA, bad, "00" * 20, base=_oid(base)),
        ]
    )

    with pytest.raises(CorruptDataError):
        build_pack_index(pack)
