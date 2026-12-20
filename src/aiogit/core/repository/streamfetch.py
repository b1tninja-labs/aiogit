"""Receive packs into a repository without holding one in memory: what :mod:`aiogit.ops` fetches with.

The whole-pack functions of :mod:`aiogit.core.repository.fetch` (:func:`fetch_pack_set`, :func:`fetch_missing_blobs`)
return every pack as ``bytes``, which a pack of several gigabytes cannot be. The functions here make the same requests
through :meth:`~aiogit.core.protocol.upload_pack.GitProtocolV2Client.fetch_to_file` and put what comes back in the
repository the way :meth:`~aiogit.core.repository.fetch.NativePackStore.save_file` does: indexed in one pass over the
file, then renamed into ``objects/pack`` (the temporary file is made there, so the rename is on one volume).

What a request returns is chosen by its size, never by a setting: a pack that stayed under the streaming threshold
(:data:`~aiogit.core.repository.indexer.STREAMING_THRESHOLD_BYTES`, 64 MiB) is in memory and is stored by the code
that has always stored such packs, a larger one is a file. The threshold is read when a request is made, so a test can
lower it to send a small fixture down the large-pack path.
"""

from __future__ import annotations

import struct
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from pathlib import Path

from ...errors import FetchError, ThinPackError
from ...progress import PHASE_FETCH, PHASE_FILL, ProgressTracker
from ..protocol.upload_pack import FetchFileResult, GitProtocolV2Client
from . import indexer
from .fetch import DEFAULT_MAX_INFLATED_BYTES, NativePackStore, missing_delta_bases

__all__ = [
    "Landed",
    "fetch_and_save_pack_set",
    "header_count",
    "install",
    "iter_blob_packs",
    "request_pack",
    "spool_threshold",
]

_FOLLOW_UP_BATCH = (
    16  # as in fetch_pack_set: a large want list makes the server cover only part of it
)


def spool_threshold() -> int:
    """The size up to which a received pack is kept in memory: 64 MiB, read each time so a test can lower it."""
    return indexer.STREAMING_THRESHOLD_BYTES


async def request_pack(
    client: GitProtocolV2Client,
    want_oids: list[str],
    *,
    pack_dir: Path,
    have_oids: list[str] | None = None,
    deepen: int | None = None,
    filter_spec: str | None = None,
    shallow_oids: list[str] | None = None,
) -> FetchFileResult:
    """One ``fetch`` request whose pack is in memory when it is small and in a temporary file in ``pack_dir`` (swept
    if a killed run leaves it) when it is not. The caller closes the result."""
    return await client.fetch_to_file(
        want_oids,
        have_oids,
        deepen=deepen,
        filter_spec=filter_spec,
        shallow_oids=shallow_oids,
        spool_threshold=spool_threshold(),
        temp_dir=pack_dir,
    )


def header_count(got: FetchFileResult) -> int:
    """The object count in the pack's header (what :func:`~aiogit.core.repository.incremental.pack_object_count`
    reads), without reading the pack."""
    with got.open() as handle:
        head = handle.read(12)
    if len(head) < 12 or head[:4] != b"PACK":
        return 0
    return int(struct.unpack(">I", head[8:12])[0])


def install(store: NativePackStore, got: FetchFileResult) -> tuple[Path, Path]:
    """Index and store a received pack, completing a thin one from the repository's own objects.

    A file is moved into the pack directory; a pack that is in memory is indexed from its bytes. Either way the index
    is the one-pass, bounded-memory indexer's. :class:`~aiogit.errors.ThinPackError` (with ``missing`` set) when a base
    is neither in the pack nor in the repository; the pack is left where it was.
    """
    if got.pack_path is not None:
        return store.save_file(got.pack_path, move=True, fix_thin=True)
    with got.open() as handle:
        return store.save(handle.read(), streaming=True, fix_thin=True)


@dataclass
class Landed:
    """What :func:`fetch_and_save_pack_set` received and stored.

    ``result`` is the first response (its shallow, unshallow and wanted-ref fields; its pack is gone), ``pack_size``
    the bytes of that first pack and ``object_count`` the object counts in the headers of all the packs received.
    ``paths`` is every ``(pack, idx)`` written. ``packs`` is the packs themselves when they were all small enough to be
    held (and stored as such packs always were), and ``None`` when any was a file: a caller that needs the bytes of a
    repository's packs has none to ask for.
    """

    result: FetchFileResult
    pack_size: int
    object_count: int
    paths: list[tuple[Path, Path]] = field(default_factory=list)
    packs: list[bytes] | None = None


async def fetch_and_save_pack_set(
    client: GitProtocolV2Client,
    git_dir: Path,
    want_oids: list[str],
    *,
    depth: int | None = None,
    filter_spec: str | None = None,
    max_rounds: int = 8,
    progress: ProgressTracker | None = None,
    max_inflated_bytes: int | None = DEFAULT_MAX_INFLATED_BYTES,
) -> Landed:
    """:func:`~aiogit.core.repository.fetch.fetch_pack_set` and the store of its packs, with no pack held whole.

    The first pack is requested and, when it is small and complete, stored exactly as before. Otherwise (it is a
    file, or its deltas name bases it does not hold) every pack is indexed and installed as it arrives, a thin one
    completed from the repository (``git index-pack --fix-thin``), and the bases it still lacks are requested, up to
    ``max_rounds`` times, each batch with the commits the thin pack holds as ``have`` lines. Raises
    :class:`~aiogit.errors.ThinPackError` when a base is still missing after that.
    """
    pack_dir = git_dir / "objects" / "pack"
    store = NativePackStore(pack_dir, max_inflated_bytes=max_inflated_bytes)
    algo = await client.object_format()
    received: list[FetchFileResult] = []
    first = await request_pack(
        client, want_oids, pack_dir=pack_dir, deepen=depth, filter_spec=filter_spec
    )
    received.append(first)
    try:
        counts = header_count(first)
        if first.pack_path is None:
            with first.open() as handle:
                data = handle.read()
            if not missing_delta_bases(data, algo, max_inflated_bytes=max_inflated_bytes):
                return Landed(first, first.pack_size, counts, [store.save(data)], [data])

        pending = [first]
        asked = {oid.lower() for oid in want_oids}
        seen = {first.pack_checksum}
        held_commits: list[str] = []
        paths: list[tuple[Path, Path]] = []
        for round_no in range(max_rounds + 1):
            thin: list[FetchFileResult] = []
            missing: list[str] = []
            error: ThinPackError | None = None
            for got in pending:
                try:
                    paths.append(install(store, got))
                except ThinPackError as exc:
                    if not exc.missing:
                        raise
                    thin.append(got)
                    missing.extend(exc.missing)
                    held_commits.extend(exc.held_commits)
                    error = exc
            if error is None:
                break
            fresh = [oid for oid in dict.fromkeys(missing) if oid not in asked]
            if not fresh or round_no == max_rounds:
                raise error
            if progress is not None:
                progress.emit(
                    PHASE_FETCH,
                    f"resolving {len(fresh)} missing delta bases (pack {len(received)})",
                    rounds=round_no + 1,
                )
            follow_ups: list[FetchFileResult] = []
            have = sorted(set(held_commits)) or None
            for start in range(0, len(fresh), _FOLLOW_UP_BATCH):
                batch = fresh[start : start + _FOLLOW_UP_BATCH]
                asked.update(batch)
                got = await request_pack(
                    client,
                    batch,
                    pack_dir=pack_dir,
                    have_oids=have,
                    deepen=None,  # deliberately not shallow: we want these objects
                    filter_spec=filter_spec,
                )
                received.append(got)
                if got.pack_checksum in seen:
                    continue
                seen.add(got.pack_checksum)
                counts += header_count(got)
                follow_ups.append(got)
            # the bases first: the thin packs are completed from what is stored by then
            pending = follow_ups + thin
        return Landed(first, first.pack_size, counts, paths, None)
    finally:
        for got in received:
            got.close()


async def iter_blob_packs(
    client: GitProtocolV2Client,
    needed: set[str],
    have: Callable[[str], bool],
    *,
    pack_dir: Path,
    filter_spec: str | None = None,
    batch: int = 32,
    progress: ProgressTracker | None = None,
) -> AsyncIterator[FetchFileResult]:
    """:func:`~aiogit.core.repository.fetch.fetch_missing_blobs` one pack at a time: ask for the objects of ``needed``
    that ``have`` does not claim, ``batch`` at a time, and yield each distinct pack as it arrives. The caller closes
    every pack it is given. A batch the server cannot answer is skipped, as there, and the others still come."""
    missing = [oid for oid in needed if not have(oid)]
    if not missing:
        return
    if progress is not None:
        # label this client's byte events as the fill phase rather than the initial fetch
        client.phase = PHASE_FILL
        progress.fill_started(len(missing))
    seen: set[str] = set()
    for start in range(0, len(missing), batch):
        try:
            got = await request_pack(
                client, missing[start : start + batch], pack_dir=pack_dir, filter_spec=filter_spec
            )
        except FetchError:
            # a batch we cannot fetch is reported by the caller through fsck; do not abandon the others
            continue
        if got.pack_checksum in seen:
            got.close()
            continue
        seen.add(got.pack_checksum)
        yield got

