"""The high-level operations take packs that are files as well as packs that are in memory.

A pack up to ``indexer.STREAMING_THRESHOLD_BYTES`` (64 MiB) is received in memory and stored as it always was; a larger
one is written to a file as it arrives and indexed and installed from that file. These tests lower the threshold to 0
so that every pack of the small fixtures is a file, and require the repository that comes out to hold the same refs,
objects and working tree as the one the in-memory path makes. The measured end-to-end runs are in
``test_stream_ops_scale.py``.
"""

from __future__ import annotations

import pathlib
from collections.abc import Iterator
from typing import Any

import pytest
import repodump

from aiogit import clone_or_raise
from aiogit.core.repository import indexer


@pytest.fixture
def small_threshold(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Every pack is a file: the threshold below which a pack is held in memory is 0."""
    monkeypatch.setattr(indexer, "STREAMING_THRESHOLD_BYTES", 0)
    yield


def _loose(dest: pathlib.Path) -> list[str]:
    return [
        d.name + p.name
        for d in (dest / ".git" / "objects").iterdir()
        if len(d.name) == 2
        for p in d.iterdir()
    ]


CASES = {
    "withheld": ("withheld/blobs", {"depth": 1}),
    "blobless": ("octocat/Hello-World", {"filter_spec": "blob:none"}),
}


@pytest.mark.parametrize("case", CASES)
async def test_a_blob_fill_of_file_packs_makes_the_repository_the_loose_path_makes(
    git_server: Any, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    name, options = CASES[case]
    url = git_server.url(name)
    small = tmp_path / "small"
    assert (await clone_or_raise(url, small, timeout=60, **options)).success
    assert _loose(small), "the in-memory fill stores what it fetched as loose objects"

    with monkeypatch.context() as m:
        m.setattr(indexer, "STREAMING_THRESHOLD_BYTES", 0)
        big = tmp_path / "big"
        result = await clone_or_raise(url, big, timeout=60, **options)
    assert result.success
    # fetched in files, the blobs are in packs of their own, not written one by one
    assert not _loose(big)
    assert not repodump.pack_leftovers(big / ".git")
    assert repodump.dump(big) == repodump.dump(small)
    if case == "withheld":  # a blobless clone lacks the blobs of history on purpose
        repodump.fsck(big / ".git")
