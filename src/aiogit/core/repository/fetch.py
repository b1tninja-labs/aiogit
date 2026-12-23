"""Native fetch: download pack files over git protocol v2.

This module turns a :class:`~aiogit.protocol_v2.GitProtocolV2Client` fetch
into something a git repository can actually use: a ``.pack`` file plus a
matching ``.idx`` index in ``objects/pack``.

Earlier versions of this module spoke protocol v1 (``want``/``done``). That
is why they appeared to get nothing back: GitHub answers a v1 upload-pack
request with HTTP 200 and an empty body. Protocol v2 is required.
"""

from __future__ import annotations

import contextlib
import hashlib
import os
import secrets
import struct
import zlib
from array import array
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import asyncio_http

from ...errors import (
    ConfigurationError,
    CorruptDataError,
    EmptyPackError,
    FetchError,
    SizeLimitError,
    ThinPackError,
)
from ...progress import PHASE_FETCH, PHASE_FILL, ProgressTracker
from ..objects.format import DEFAULT_FORMAT, hash_object, raw_len, read_object_format
from ..protocol.upload_pack import DEFAULT_MAX_PACK_BYTES, FetchResult, GitProtocolV2Client
from ..transport.guarded import HttpPolicy
from .atomic import atomic_install_file, atomic_write_bytes

# How many missing delta bases to request per follow-up round. Small on
# purpose: see fetch_pack_set.
_FOLLOW_UP_BATCH = 16

# Pack object types.
OBJ_COMMIT = 1
OBJ_TREE = 2
OBJ_BLOB = 3
OBJ_TAG = 4
OBJ_OFS_DELTA = 6
OBJ_REF_DELTA = 7

__all__ = [
    "DEFAULT_MAX_INFLATED_BYTES",
    "FetchError",
    "NativePackStore",
    "ObjectSet",
    "build_pack_index",
    "fetch_pack",
    "fetch_pack_set",
    "missing_delta_bases",
    "pack_checksum",
    "store_loose_objects",
    "verify_pack_trailer",
]


# What one pack may inflate to, and what the deltas of one pack may produce, before it is refused. A server can
# send a few kilobytes that inflate to gigabytes, or a chain of deltas that each copy the whole of the one before.
# Off by default (``None``), because packs of tens of gigabytes are legitimate; pass ``max_inflated_bytes=`` to
# bound it.
DEFAULT_MAX_INFLATED_BYTES: int | None = None


def _digest(algo: str, data: bytes) -> bytes:
    return hashlib.new(algo, data).digest()


@dataclass(slots=True)
class _PackEntry:
    """One entry of a pack file, with its base reference resolved."""

    offset: int
    obj_type: int
    data: bytes  # decompressed payload (for a delta: the delta itself)
    base_offset: int | None  # set for OBJ_OFS_DELTA
    base_oid: bytes | None  # set for OBJ_REF_DELTA
    end: int  # exclusive end of this entry's compressed data


@dataclass
class ObjectSet:
    """Objects reconstructable from one or more packs.

    A thin fetch arrives as several packs whose deltas interleave: a delta in
    pack 0 may have its base as a delta in pack 1, whose base is in pack 0.
    Resolving each pack against only its siblings therefore stalls badly. The
    fix is one shared table plus repeated passes until nothing new resolves,
    which is what this holds.
    """

    # (pack_index, entry_offset) -> (obj_type, body)
    resolved: dict[tuple[int, int], tuple[int, bytes]]
    # oid -> (obj_type, body), for every object reachable here
    objects: dict[bytes, tuple[int, bytes]]
    # the object format the packs are in: it sets the size of a raw oid and the hash that names an object
    algo: str = DEFAULT_FORMAT
    # the per-pack ceiling on inflated bytes and on delta output; ``None`` lifts it
    max_inflated_bytes: int | None = DEFAULT_MAX_INFLATED_BYTES
    # What :meth:`from_packs` learned about each pack while it walked it, so that indexing the pack, or asking which
    # bases it lacks, need not walk it again: per pack number the ``offset, end`` of every entry (flat, in pack
    # order), and the names its REF_DELTA entries ask for.
    _spans: dict[int, array[int]] = field(default_factory=dict, repr=False, compare=False)
    _ref_bases: dict[int, list[bytes]] = field(default_factory=dict, repr=False, compare=False)

    @classmethod
    def from_packs(
        cls,
        packs: list[bytes],
        algo: str = DEFAULT_FORMAT,
        *,
        max_inflated_bytes: int | None = DEFAULT_MAX_INFLATED_BYTES,
    ) -> ObjectSet:
        """The objects the packs hold, deltas resolved.

        ``max_inflated_bytes`` caps, for each pack on its own, the bytes its entries inflate to and, separately,
        the bytes its deltas reconstruct (a chain of deltas that each copy the whole of the last grows
        geometrically from a few kilobytes). Going over raises :class:`SizeLimitError`; no partial set is
        returned. ``None`` lifts the cap.
        """
        set_ = cls(resolved={}, objects={}, algo=algo, max_inflated_bytes=max_inflated_bytes)

        # Walk each pack once and keep the entries, so repeated passes do not
        # re-decompress the whole pack each time.
        all_entries: list[list[_PackEntry]] = [
            _walk_pack_entries(pack, algo, max_inflated_bytes=max_inflated_bytes) for pack in packs
        ]
        delta_output = [0] * len(packs)
        for pi, entries in enumerate(all_entries):
            spans = array("Q")
            for entry in entries:
                spans.append(entry.offset)
                spans.append(entry.end)
            set_._spans[pi] = spans
            set_._ref_bases[pi] = [
                entry.base_oid
                for entry in entries
                if entry.obj_type == OBJ_REF_DELTA and entry.base_oid is not None
            ]

        # Seed with complete objects: entries that are not deltas.
        for pi, entries in enumerate(all_entries):
            for entry in entries:
                if entry.obj_type in (OBJ_OFS_DELTA, OBJ_REF_DELTA):
                    continue
                set_.add(pi, entry.offset, entry.obj_type, entry.data)

        # Then resolve deltas, each as soon as its base exists.
        #
        # One pass in offset order is not enough. An OFS_DELTA's base is at a
        # lower offset, so a chain resolves in one pass -- but a REF_DELTA's
        # base can sit anywhere, including at a higher offset or in another
        # pack, so a single sweep leaves those entries unresolved and they are
        # simply skipped. That is how 58 objects ended up with a body that
        # hashed to something git did not expect.
        #
        # Sweeping again until nothing changes fixes that but costs one full
        # sweep per link of a chain stored back to front: a hostile pack of n
        # such REF_DELTAs took n*n steps. So an entry whose base is missing waits
        # under the base's name and is released when that base is added.
        ready: list[tuple[int, _PackEntry]] = []
        waiting: dict[tuple[int, int] | bytes, list[tuple[int, _PackEntry]]] = {}
        for pi, entries in enumerate(all_entries):
            for entry in _resolve_order(entries):
                if entry.obj_type not in (OBJ_OFS_DELTA, OBJ_REF_DELTA):
                    continue
                if set_.base_for(pi, entry) is not None:
                    ready.append((pi, entry))
                elif entry.obj_type == OBJ_OFS_DELTA:
                    if entry.base_offset is not None:
                        waiting.setdefault((pi, entry.base_offset), []).append((pi, entry))
                elif entry.base_oid is not None:
                    waiting.setdefault(entry.base_oid, []).append((pi, entry))

        while ready:
            pi, entry = ready.pop()
            if (pi, entry.offset) in set_.resolved:
                continue
            base = set_.base_for(pi, entry)
            if base is None:
                continue
            base_type, base_body = base
            room = None if max_inflated_bytes is None else max_inflated_bytes - delta_output[pi]
            body = _apply_delta(base_body, entry.data, max_output=room)
            delta_output[pi] += len(body)
            oid = set_.add(pi, entry.offset, base_type, body)
            ready.extend(waiting.pop((pi, entry.offset), ()))
            ready.extend(waiting.pop(oid, ()))

        return set_

    def add(self, pi: int, offset: int, obj_type: int, body: bytes) -> bytes:
        """Record a reconstructed entry and return its object id."""
        value = (
            obj_type,
            body,
        )  # one tuple for both tables: a pack of millions of objects holds millions
        self.resolved[(pi, offset)] = value
        # An OID names exactly one object, so whichever reconstruction produced
        # it is authoritative. setdefault keeps the first, which is fine because
        # resolution now happens in dependency order.
        oid = _hash_object(_git_type(obj_type), body, self.algo)
        self.objects.setdefault(oid, value)
        return oid

    def base_for(self, pi: int, entry: _PackEntry) -> tuple[int, bytes] | None:
        """Look up the base object an entry deltas against."""
        if entry.obj_type == OBJ_OFS_DELTA:
            # OFS_DELTA is always relative within its own pack, so
            # base_offset is set; the guard keeps the lookup honest.
            if entry.base_offset is None:
                return None
            return self.resolved.get((pi, entry.base_offset))
        if entry.base_oid is None:
            return None
        return self.objects.get(entry.base_oid)

    def blocked(self, pi: int, pack: bytes) -> list[_PackEntry]:
        """Entries whose base could not be reconstructed."""
        return [
            entry
            for entry in _walk_pack_entries(
                pack, self.algo, max_inflated_bytes=self.max_inflated_bytes
            )
            if (pi, entry.offset) not in self.resolved
        ]


def build_pack_index(
    pack_data: bytes,
    object_set: ObjectSet | None = None,
    pack_index: int = 0,
    *,
    algo: str | None = None,
    max_inflated_bytes: int | None = DEFAULT_MAX_INFLATED_BYTES,
    streaming: bool | None = None,
    stream_threshold: int | None = None,
    base_cache_bytes: int | None = None,
) -> bytes:
    """Build a pack index (``.idx`` v2) for ``pack_data``.

    The index must list every object in the pack. A delta entry is not a
    complete object, so its base must be reconstructed first.

    Pass an ``object_set`` built by :meth:`ObjectSet.from_packs` when the pack
    is one of several that arrived together; a thin fetch spreads deltas across
    packs, and resolving a pack in isolation leaves most of its entries
    unresolvable. Without the set, only this pack's own entries are used.

    ``algo`` is the object format of the pack (``sha1`` or ``sha256``); by default the set's, else ``sha1``.
    ``max_inflated_bytes`` is the per-pack inflation cap (see :meth:`ObjectSet.from_packs`); a given
    ``object_set`` keeps its own for the delta output.

    A pack over ``stream_threshold`` bytes (default :data:`~aiogit.core.repository.indexer.STREAMING_THRESHOLD_BYTES`,
    64 MiB), or any pack when ``streaming=True``, is indexed by :func:`~aiogit.core.repository.indexer.index_pack`
    in one pass that keeps no inflated body (``base_cache_bytes`` bounds the bases it keeps); ``streaming=False``
    keeps the whole-pack path at any size. The streaming path indexes the pack on its own, so combining it
    with an ``object_set`` is a :class:`~aiogit.errors.ConfigurationError`; a given ``object_set`` always takes
    the whole-pack path.
    """
    algo = algo or (object_set.algo if object_set is not None else DEFAULT_FORMAT)
    if streaming and object_set is not None:
        raise ConfigurationError(
            "streaming indexes one pack on its own and cannot use an object_set. "
            "hint: drop object_set, or pass streaming=False"
        )
    if object_set is None and _should_stream(len(pack_data), streaming, stream_threshold):
        from .indexer import DEFAULT_BASE_CACHE_BYTES, index_pack

        result = index_pack(
            pack_data,
            algo=algo,
            base_cache_bytes=DEFAULT_BASE_CACHE_BYTES
            if base_cache_bytes is None
            else base_cache_bytes,
            max_inflated_bytes=max_inflated_bytes,
        )
        if not result.count:
            raise CorruptDataError("pack contains no entries")
        return result.idx_bytes()
    if pack_data[:4] == b"PACK":
        verify_pack_trailer(pack_data, algo)

    if object_set is None:
        object_set = ObjectSet.from_packs([pack_data], algo, max_inflated_bytes=max_inflated_bytes)

    # Where each entry begins and ends. A set made by from_packs has already walked this pack and remembers; one
    # built by hand has not, and the pack is walked here.
    spans = object_set._spans.get(pack_index)
    if spans is None:
        spans = array("Q")
        for entry in _walk_pack_entries(pack_data, algo, max_inflated_bytes=max_inflated_bytes):
            spans.append(entry.offset)
            spans.append(entry.end)

    if not spans:
        raise CorruptDataError("pack contains no entries")

    for position in range(0, len(spans), 2):
        if (pack_index, spans[position]) not in object_set.resolved:
            raise ThinPackError(
                "pack is thin: entry at offset "
                f"{spans[position]} has a base that could not be reconstructed"
            )

    indexed: list[tuple[bytes, int, int]] = []  # (raw oid, crc32, offset)
    with memoryview(pack_data) as view:
        for position in range(0, len(spans), 2):
            offset, end = spans[position], spans[position + 1]
            obj_type, body = object_set.resolved[(pack_index, offset)]
            oid = _hash_object(_git_type(obj_type), body, algo)

            # Git's per-entry CRC covers the entry header through the end of its
            # compressed data -- exactly pack[offset:end].
            crc = zlib.crc32(view[offset:end]) & 0xFFFFFFFF
            indexed.append((oid, crc, offset))

    if not indexed:
        raise CorruptDataError("could not resolve any pack entries")

    indexed.sort(key=lambda row: row[0])

    return _encode_idx(indexed, pack_data, algo)


def _should_stream(size: int, streaming: bool | None, threshold: int | None) -> bool:
    """Whether a pack of ``size`` bytes goes through the streaming indexer (see :func:`build_pack_index`)."""
    if streaming is not None:
        return streaming
    from .indexer import STREAMING_THRESHOLD_BYTES

    return size > (STREAMING_THRESHOLD_BYTES if threshold is None else threshold)


def _resolve_order(entries: list[_PackEntry]) -> list[_PackEntry]:
    """Order entries so that a base is reconstructed before anything that needs it.

    Pack entries are stored with their base at a *lower* offset, so sorting by
    offset already puts every base before its dependants -- for OFS_DELTA at
    least. REF_DELTA bases are found by OID and may live anywhere, so they are
    handled by falling back to the shared object table at lookup time.

    Returns the entries sorted by offset, which is the order git itself writes
    them in.
    """
    return sorted(entries, key=lambda e: e.offset)


def _git_type(obj_type: int) -> bytes:
    try:
        return {
            OBJ_COMMIT: b"commit",
            OBJ_TREE: b"tree",
            OBJ_BLOB: b"blob",
            OBJ_TAG: b"tag",
        }[obj_type]
    except KeyError:
        raise CorruptDataError(f"unknown pack object type {obj_type}") from None


def _hash_object(kind: bytes, body: bytes, algo: str = DEFAULT_FORMAT) -> bytes:
    return hash_object(algo, kind, body)


def _walk_pack_entries(
    pack_data: bytes,
    algo: str = DEFAULT_FORMAT,
    *,
    max_inflated_bytes: int | None = DEFAULT_MAX_INFLATED_BYTES,
) -> list[_PackEntry]:
    """Walk pack entries.

    Returns a list of :class:`_PackEntry` where ``end`` is the exclusive end
    of each entry's compressed data. Git's pack CRC covers exactly
    ``pack[offset:end]``, so recording the bound while we walk is what makes a
    correct index possible -- guessing it from the next entry is not
    equivalent, because deltas and large varints shift the boundary.

    The sizes the entries declare are added up as the walk goes, and the walk stops with
    :class:`SizeLimitError` before inflating the entry that would take the total past ``max_inflated_bytes``.
    """
    if pack_data[:4] != b"PACK":
        raise CorruptDataError("not a pack file")
    if len(pack_data) < 12:
        raise CorruptDataError("truncated pack: the header is cut short")

    version, num_objects = struct.unpack(">II", pack_data[4:12])
    if version not in (2, 3):
        raise CorruptDataError(f"unsupported pack version {version}")
    # An entry is at least a type byte and the 8 bytes of an empty zlib stream.
    if num_objects > (len(pack_data) - 12) // _MIN_ENTRY:
        raise CorruptDataError(
            f"the pack header claims {num_objects} objects but only {len(pack_data)} bytes follow it"
        )

    entries: list[_PackEntry] = []
    pos = 12
    inflated = 0

    for _ in range(num_objects):
        start = pos
        try:
            header = pack_data[pos]
            pos += 1

            obj_type = (header >> 4) & 0x07
            size = header & 0x0F
            shift = 4
            while header & 0x80:
                header = pack_data[pos]
                pos += 1
                size |= (header & 0x7F) << shift
                shift += 7

            base_offset: int | None = None
            base_oid: bytes | None = None
            if obj_type == OBJ_OFS_DELTA:
                # The negative offset is a variable-length integer. Read it and
                # advance past it in one step: reading the value and then skipping
                # the same bytes again leaves the stream misaligned, which corrupts
                # every following entry.
                neg, pos = _read_ofs_delta_offset(pack_data, pos)
                base_offset = start - neg
            elif obj_type == OBJ_REF_DELTA:
                width = raw_len(algo)
                base_oid = pack_data[pos : pos + width]
                pos += width
        except IndexError:
            raise CorruptDataError(
                f"truncated pack: the entry at offset {start} is cut short"
            ) from None

        # A size no stream of the bytes that remain could inflate to is a lie, whatever the cap is.
        if size > (len(pack_data) - pos) * _MAX_INFLATE_RATIO:
            raise CorruptDataError(
                f"a pack entry declares {size} bytes but only {len(pack_data) - pos} compressed bytes remain"
            )
        inflated += size
        if max_inflated_bytes is not None and inflated > max_inflated_bytes:
            raise SizeLimitError(
                f"the pack inflates to more than the {max_inflated_bytes} bytes allowed "
                f"(the entry at offset {start} would make it {inflated}); it was refused. "
                "hint: pass a larger max_inflated_bytes, or None, to accept a pack this large"
            )
        body, pos = _read_deflated(pack_data, pos, size)
        entries.append(
            _PackEntry(
                offset=start,
                obj_type=obj_type,
                data=body,
                base_offset=base_offset,
                base_oid=base_oid,
                end=pos,
            )
        )

    return entries


def _read_ofs_delta_offset(data: bytes, pos: int) -> tuple[int, int]:
    """Read an OFS_DELTA's negative offset, returning it and the new position.

    Git encodes this as a base-128 varint where every byte but the last has
    its high bit set, and the value is accumulated as
    ``value = (value + 1) << 7 | (byte & 0x7F)``.
    """
    byte = data[pos]
    pos += 1
    value = byte & 0x7F
    while byte & 0x80:
        byte = data[pos]
        pos += 1
        value = ((value + 1) << 7) | (byte & 0x7F)
    return value, pos


# How much of the pack to feed the decompressor at once. Feeding the whole
# remainder per entry made walking a pack O(n^2): every entry copied and
# scanned all the bytes after it. Chunked feeding makes the walk linear.
_DEFLATE_CHUNK = 1 << 16

# The smallest pack entry: a type byte and the shortest zlib stream (header, an empty block, Adler-32).
_MIN_ENTRY = 9
# DEFLATE cannot expand more than about 1032:1; a declared size above this multiple of the bytes available is a lie.
_MAX_INFLATE_RATIO = 1100


def _read_deflated(data: bytes, pos: int, expected: int | None = None) -> tuple[bytes, int]:
    """Inflate one entry's payload, returning it and the new position.

    Pack entries are zlib-wrapped DEFLATE, not raw DEFLATE: a git-written pack
    starts an entry's payload with ``78 9c``, a zlib header. So the decompressor
    keeps the default ``wbits=15``.

    The pack is fed in chunks rather than to the end: ``decompress(data[pos:])``
    copies and scans the entire rest of the pack for every entry, which is
    quadratic in the number of entries. Feeding chunks keeps the walk linear,
    at the cost of a loop here.

    ``unused_data`` is what tells us where this entry's compressed bytes stop.
    It is only populated after the stream is complete, so the caller must not
    assume a fixed size -- the boundary has to come from here rather than from
    the next entry's offset, because delta headers and large size varints shift
    that boundary.

    ``expected`` is the size the entry's header declares for the inflated payload. Output is capped there, so a
    deflate bomb stops at the declared size instead of filling memory. A stream that ends short of it is let
    through, as hand-built packs in the wild declare sizes loosely. Without it the payload is unbounded.
    """
    decompressor = zlib.decompressobj()
    out = bytearray()
    consumed = 0
    end = len(data)
    if expected is not None and expected > (end - pos) * _MAX_INFLATE_RATIO:
        raise CorruptDataError(
            f"a pack entry declares {expected} bytes but only {end - pos} compressed bytes remain"
        )
    # The first chunk is sized to the entry, not to the pack: a stream that ends inside a chunk leaves the rest of
    # the chunk behind as ``unused_data`` (a copy), so a 64 KiB first chunk copied 64 KiB for every small entry.
    # deflate expands incompressible bytes by at most an eighth, so this holds a whole stream of the declared size.
    chunk_size = (
        _DEFLATE_CHUNK if expected is None else min(_DEFLATE_CHUNK, expected + (expected >> 3) + 64)
    )
    with memoryview(data) as view:
        while True:
            chunk = view[pos + consumed : min(pos + consumed + chunk_size, end)]
            if not chunk:
                # Ran off the end of the data before the stream completed: a
                # truncated pack.
                raise CorruptDataError("truncated pack entry: deflate stream incomplete")
            room = 0 if expected is None else expected - len(out) + 1  # 0 means no limit
            try:
                out.extend(decompressor.decompress(chunk, room))
            except zlib.error as exc:
                raise CorruptDataError(f"corrupt deflate stream in a pack entry: {exc}") from None
            if expected is not None and len(out) > expected:
                raise CorruptDataError(
                    f"a pack entry inflates to more than the {expected} bytes its header declares"
                )
            if decompressor.eof:
                # The stream ended inside this chunk; unused_data holds the rest.
                return bytes(out), pos + consumed + len(chunk) - len(decompressor.unused_data)
            consumed += len(chunk)
            chunk_size = _DEFLATE_CHUNK
            chunk.release()


def _max_delta_output(instruction_bytes: int, base_len: int) -> int:
    """The most bytes ``instruction_bytes`` bytes of git delta instructions can produce from a ``base_len`` base.

    A copy is a command byte (high bit set) followed by the operand bytes its low bits select: bits 0-3 pick offset
    bytes, bits 4-6 pick the bytes of the size, whose weights are 1, 0x100 and 0x10000, and a size of 0 means
    0x10000. So the cheapest copies are one byte (``0x80``: 0x10000 bytes) and two bytes (``0xC0 0xFF``: size
    0xFF0000, nearly 16 MiB); three selected size bytes make 0xFFFF00 and four 0xFFFFFF, which is less per byte than
    two copies of two. A copy cannot read past the base, so none yields more than ``base_len``. An insert takes at
    most 127 literal bytes with one command byte. The best use of the bytes is all pairs (and one single if odd), all
    singles, or all inserts; the largest of the three bounds every mix.
    """
    one = min(0x10000, base_len)
    two = min(0xFF0000, base_len)
    pairs = (instruction_bytes // 2) * two + (instruction_bytes % 2) * one
    singles = instruction_bytes * one
    inserts = instruction_bytes * 127 // 128
    return max(pairs, singles, inserts)


def _apply_delta(base: bytes, delta: bytes, *, max_output: int | None = None) -> bytes:
    """Apply a git delta to ``base`` and return the reconstructed object.

    ``max_output`` bounds the reconstructed size; a delta that declares more raises :class:`SizeLimitError`
    before any of it is built.
    """
    pos = 0

    # Source size, then target size (both variable-length).
    src_size, pos = _read_varint(delta, pos)
    target_size, pos = _read_varint(delta, pos)
    if src_size != len(base):
        raise CorruptDataError(
            f"delta was made against a {src_size}-byte base but the base is {len(base)} bytes"
        )

    # What the instructions that remain can produce at most: a larger declared target is a lie that would
    # otherwise only be caught after the output was built.
    ceiling = _max_delta_output(len(delta) - pos, len(base))
    if target_size > ceiling:
        raise CorruptDataError(
            f"a {len(delta)}-byte delta cannot produce the {target_size} bytes it declares "
            f"(at most {ceiling} from a {len(base)}-byte base)"
        )

    if max_output is not None and target_size > max_output:
        raise SizeLimitError(
            f"a delta would reconstruct {target_size} bytes, over the {max_output} bytes of delta output the "
            "pack may still produce. hint: pass a larger max_inflated_bytes, or None, to accept it"
        )

    out = bytearray()
    try:
        while pos < len(delta):
            cmd = delta[pos]
            pos += 1

            if cmd & 0x80:
                # Copy from base. The operand bytes are little-endian, and each
                # byte's weight is fixed by the *bit* index that selected it, not by
                # how many bytes were consumed before it. That distinction matters
                # whenever the opcode's bits are not contiguous: 0x95 selects bits
                # 0 and 2, so the second byte is worth 1<<16, not 1<<8.
                #
                # Shifting per byte consumed instead gives a smaller offset and a
                # silently wrong reconstruction -- the output length still matches
                # the delta's target size, so nothing looks obviously broken.
                # Confirmed against the server: for opcode 0x95 the per-bit reading
                # yields an object the repository contains, and the per-byte reading
                # yields one it does not.
                offset = 0
                for i in range(4):
                    if cmd & (1 << i):
                        offset |= delta[pos] << (8 * i)
                        pos += 1
                size = 0
                for i in range(3):
                    if cmd & (1 << (4 + i)):
                        size |= delta[pos] << (8 * i)
                        pos += 1
                if size == 0:
                    size = 0x10000
                if offset + size > len(base):
                    raise CorruptDataError(
                        f"a delta copies bytes {offset}..{offset + size} of a {len(base)}-byte base"
                    )
                out.extend(base[offset : offset + size])
            elif cmd:
                # Insert literal.
                if pos + cmd > len(delta):
                    raise CorruptDataError("a delta inserts more bytes than it holds")
                out.extend(delta[pos : pos + cmd])
                pos += cmd
            else:
                raise CorruptDataError("a delta uses the reserved opcode 0")
            if len(out) > target_size:
                raise CorruptDataError(
                    f"delta produces more than the {target_size} bytes it declares"
                )
    except IndexError:
        raise CorruptDataError("a delta ends in the middle of an instruction") from None

    if len(out) != target_size:
        raise CorruptDataError(
            f"delta produces {len(out)} bytes but declares a target of {target_size}"
        )
    return bytes(out)


def _read_varint(data: bytes, pos: int) -> tuple[int, int]:
    value = 0
    shift = 0
    while True:
        if pos >= len(data):
            raise CorruptDataError("a delta ends in the middle of a size")
        byte = data[pos]
        pos += 1
        value |= (byte & 0x7F) << shift
        if not byte & 0x80:
            return value, pos
        shift += 7


def _encode_idx(
    indexed: list[tuple[bytes, int, int]], pack_data: bytes, algo: str = DEFAULT_FORMAT
) -> bytes:
    """Encode a v2 pack index from sorted ``(oid, crc, offset)`` rows."""
    idx = bytearray()

    idx.extend(b"\377tOc")  # magic
    idx.extend(struct.pack(">I", 2))  # version

    # Fan-out table: cumulative count per leading byte.
    fanout = [0] * 256
    for oid, _crc, _off in indexed:
        fanout[oid[0]] += 1
    for i in range(1, 256):
        fanout[i] += fanout[i - 1]
    for count in fanout:
        idx.extend(struct.pack(">I", count))

    # Object names (sorted).
    for oid, _crc, _off in indexed:
        idx.extend(oid)

    # CRC32 values.
    for _oid, crc, _off in indexed:
        idx.extend(struct.pack(">I", crc & 0xFFFFFFFF))

    # Offsets. 31-bit inline; larger offsets go in the 64-bit table.
    large: list[int] = []
    for _oid, _crc, off in indexed:
        if off >= 0x80000000:
            idx.extend(struct.pack(">I", 0x80000000 | len(large)))
            large.append(off)
        else:
            idx.extend(struct.pack(">I", off))

    for off in large:
        idx.extend(struct.pack(">Q", off))

    # Trailer: the pack's checksum, then the index's own over everything
    # above. Note that a pack's checksum covers everything *except* its own
    # trailing hash -- those bytes are the checksum, so hashing the whole
    # file yields a different value and git rejects the index outright.
    idx.extend(pack_checksum(pack_data, algo))
    idx.extend(_digest(algo, bytes(idx)))

    return bytes(idx)


def pack_checksum(pack_data: bytes, algo: str = DEFAULT_FORMAT) -> bytes:
    """Return the checksum git associates with ``pack_data``.

    This is the hash (SHA-1, or SHA-256 for a ``sha256`` repository) of the pack with its trailing hash
    excluded, which is also the digest that appears in the ``pack-<digest>.pack`` filename.
    """
    return _digest(algo, pack_data[: -raw_len(algo)])


def verify_pack_trailer(pack_data: bytes, algo: str = DEFAULT_FORMAT) -> None:
    """Raise :class:`CorruptDataError` unless the pack's trailing hash matches its content.

    A pack ends with the hash (SHA-1, or SHA-256 for a ``sha256`` repository) of every byte before it, so a
    pack that was cut short, flipped in transit or altered afterwards no longer agrees with its own trailer.
    """
    width = raw_len(algo)
    if len(pack_data) < 12 + width:
        raise CorruptDataError(
            f"truncated pack: {len(pack_data)} bytes cannot hold a header and a {width}-byte {algo} trailer"
        )
    if pack_checksum(pack_data, algo) != pack_data[-width:]:
        raise CorruptDataError(
            f"the pack fails its trailing {algo} checksum; it is corrupt or truncated. "
            "hint: fetch it again"
        )


class NativePackStore:
    """Writes fetched packs and their indexes into a repository."""

    def __init__(
        self,
        pack_dir: Path,
        algo: str | None = None,
        *,
        max_inflated_bytes: int | None = DEFAULT_MAX_INFLATED_BYTES,
    ):
        self.pack_dir = pack_dir
        self.max_inflated_bytes = max_inflated_bytes
        pack_dir.mkdir(parents=True, exist_ok=True)
        # the repository's object format: given, else read from the config of the repository ``pack_dir`` is in
        self.algo = algo or read_object_format(pack_dir.parent.parent)

    def save(
        self,
        pack_data: bytes,
        extra_packs: list[bytes] | None = None,
        *,
        streaming: bool | None = None,
        stream_threshold: int | None = None,
        base_cache_bytes: int | None = None,
        repository: Any = None,
        fix_thin: bool = False,
    ) -> tuple[Path, Path]:
        """Persist a pack and index, returning their paths (see :meth:`save_set`)."""
        return self.save_set(
            pack_data,
            extra_packs,
            streaming=streaming,
            stream_threshold=stream_threshold,
            base_cache_bytes=base_cache_bytes,
            repository=repository,
            fix_thin=fix_thin,
        )[0]

    def save_set(
        self,
        pack_data: bytes,
        extra_packs: list[bytes] | None = None,
        *,
        streaming: bool | None = None,
        stream_threshold: int | None = None,
        base_cache_bytes: int | None = None,
        repository: Any = None,
        fix_thin: bool = False,
    ) -> list[tuple[Path, Path]]:
        """Persist a pack and index, returning the (pack, idx) paths of every pack written.

        ``extra_packs`` are sibling packs the server sent alongside this one.
        A shallow fetch of a large repository arrives thin: deltas spread across
        several packs, some resolvable only against another. So all packs are
        written first, then a single shared object set is built over all of
        them and each index is drawn from it. Indexing a pack in isolation
        would leave most of its entries unresolvable.

        Each file appears under its final name whole or not at all, every ``.pack`` before any ``.idx``.
        The primary pack's pair is first in the result.

        **Large packs.** When the packs together are over ``stream_threshold`` bytes (default 64 MiB,
        :data:`~aiogit.core.repository.indexer.STREAMING_THRESHOLD_BYTES`), or with ``streaming=True``, each pack is
        indexed by :func:`~aiogit.core.repository.indexer.index_pack` in one pass that holds no inflated body, and the
        bases it keeps for deltas are bounded by ``base_cache_bytes`` (default 256 MiB); ``streaming=False`` keeps
        the whole-pack path at any size. That path indexes the packs one after another, each pair (``.pack`` then
        ``.idx``) installed before the next is read, and a delta may name a base in an earlier pack of the set or
        in the repository's own packs, but not in a later one (use ``streaming=False`` for packs whose deltas point
        at each other). ``repository`` completes a thin pack from objects already stored: ``True`` for this
        store's own repository, or anything :func:`~aiogit.core.repository.indexer.index_pack` accepts. A pack
        indexed that way is stored as it arrived, its outside bases unresolved inside it, which git cannot read on
        its own; ``fix_thin=True`` (implies ``repository=True``) appends the bases it used as whole objects first,
        as ``git index-pack --fix-thin`` does, and the stored pack is that one. The small-pack path is unchanged.
        See :meth:`save_file` for a pack that is already a file.
        """
        if not pack_data:
            raise CorruptDataError("refusing to save an empty pack")
        if pack_data[:4] != b"PACK":
            raise CorruptDataError("refusing to save data that is not a pack file")

        all_packs = [pack_data] + [p for p in (extra_packs or ()) if p]

        if _should_stream(sum(map(len, all_packs)), streaming, stream_threshold):
            return self._save_streaming(all_packs, base_cache_bytes, repository, fix_thin)

        # Nothing is written for a pack whose trailing hash does not match its content.
        for pack in all_packs:
            if pack[:4] == b"PACK":
                verify_pack_trailer(pack, self.algo)

        # Index everything in memory first, then publish: every .pack under its final name (git ignores a pack
        # that has no index, so a half-written set is never advertised), the .idx files last.
        object_set = ObjectSet.from_packs(
            all_packs, self.algo, max_inflated_bytes=self.max_inflated_bytes
        )
        indexes = [
            build_pack_index(
                pack,
                object_set=object_set,
                pack_index=pi,
                algo=self.algo,
                max_inflated_bytes=self.max_inflated_bytes,
            )
            for pi, pack in enumerate(all_packs)
        ]
        results: list[tuple[Path, Path]] = []
        for pack in all_packs:
            digest = pack_checksum(pack, self.algo).hex()
            pack_path = self.pack_dir / f"pack-{digest}.pack"
            # a pack is named by its own checksum: one already here with this size is this pack
            if not (pack_path.is_file() and pack_path.stat().st_size == len(pack)):
                atomic_write_bytes(pack_path, pack)
            results.append((pack_path, self.pack_dir / f"pack-{digest}.idx"))
        for (_, idx_path), idx_data in zip(results, indexes, strict=True):
            atomic_write_bytes(idx_path, idx_data)

        return results

    # ------------------------------------------------------------------
    # large packs
    # ------------------------------------------------------------------

    def _own_repository(self) -> Path:
        return self.pack_dir.parent.parent

    def _repository_for(self, repository: Any, siblings: bool, fix_thin: bool = False) -> Any:
        """What thin bases are read from: what was given; else this store's own repository when the pack is
        to be completed or has siblings it may lean on; else nothing."""
        if repository is True or (
            (repository is None or repository is False) and (fix_thin or siblings)
        ):
            return self._own_repository()
        return None if repository is False else repository

    def _completing(self, fix_thin: bool) -> Path | None:
        """A name for the temporary file a completed thin pack is written to (swept if it is left behind)."""
        if not fix_thin:
            return None
        self.pack_dir.mkdir(parents=True, exist_ok=True)
        return self.pack_dir / f".completing.{os.getpid()}.{secrets.token_hex(4)}.tmp"

    def _save_streaming(
        self, all_packs: list[bytes], base_cache_bytes: int | None, repository: Any, fix_thin: bool
    ) -> list[tuple[Path, Path]]:
        from .indexer import DEFAULT_BASE_CACHE_BYTES, index_pack

        results: list[tuple[Path, Path]] = []
        for pack in all_packs:
            completing = self._completing(fix_thin)
            try:
                result = index_pack(
                    pack,
                    algo=self.algo,
                    base_cache_bytes=DEFAULT_BASE_CACHE_BYTES
                    if base_cache_bytes is None
                    else base_cache_bytes,
                    max_inflated_bytes=self.max_inflated_bytes,
                    repository=self._repository_for(repository, len(all_packs) > 1, fix_thin),
                    complete_to=completing,
                )
                if not result.count:
                    raise CorruptDataError("pack contains no entries")
                pack_path = self.pack_dir / f"{result.pack_name}.pack"
                if result.pack_path is not None and completing is not None:
                    atomic_install_file(completing, pack_path, move=True)
                elif not (pack_path.is_file() and pack_path.stat().st_size == len(pack)):
                    atomic_write_bytes(pack_path, pack)
            finally:
                if completing is not None:
                    with contextlib.suppress(OSError):
                        completing.unlink()
            idx_path = pack_path.with_suffix(".idx")
            result.write_idx(idx_path)
            results.append((pack_path, idx_path))
        return results

    def save_file(
        self,
        pack_path: Path | str,
        *,
        move: bool = False,
        base_cache_bytes: int | None = None,
        repository: Any = None,
        fix_thin: bool = False,
    ) -> tuple[Path, Path]:
        """Index and install a pack that is already a file, without reading it into memory.

        The file is indexed in one pass over a map of it (:func:`~aiogit.core.repository.indexer.index_pack`), then
        put in the pack directory as ``pack-<checksum>.pack`` (copied a megabyte at a time, or with ``move=True``
        renamed, falling back to a copy and a delete across volumes; a pack already there with that name and size
        is left alone, and a moved source is removed), and only then is the ``.idx`` written, atomically, so
        nothing sees an index for a pack that is not whole. Returns the ``(pack, idx)`` paths.

        A pack that fails its checksum, does not parse or is over this store's ``max_inflated_bytes`` is refused
        before anything is written. ``repository`` completes a thin pack from stored objects (``True``: this store's
        own repository); the pack is then stored as it arrived unless ``fix_thin=True``, which appends the bases it
        used to a copy of it, as ``git index-pack --fix-thin`` does, and stores that (the source is left as it was,
        or removed with ``move=True``). ``base_cache_bytes`` bounds the bases kept while deltas are resolved.
        """
        from .indexer import DEFAULT_BASE_CACHE_BYTES, index_pack

        source = Path(pack_path)
        completing = self._completing(fix_thin)
        try:
            result = index_pack(
                source,
                algo=self.algo,
                base_cache_bytes=DEFAULT_BASE_CACHE_BYTES
                if base_cache_bytes is None
                else base_cache_bytes,
                max_inflated_bytes=self.max_inflated_bytes,
                repository=self._repository_for(repository, False, fix_thin),
                complete_to=completing,
            )
            if not result.count:
                raise CorruptDataError("pack contains no entries")
            target = self.pack_dir / f"{result.pack_name}.pack"
            if result.pack_path is not None and completing is not None:
                atomic_install_file(completing, target, move=True)
                if move:
                    source.unlink()
            else:
                same_file = target.exists() and os.path.samefile(source, target)
                if not same_file:
                    if target.is_file() and target.stat().st_size == result.pack_size:
                        if move:
                            source.unlink()
                    else:
                        atomic_install_file(source, target, move=move)
        finally:
            if completing is not None:
                with contextlib.suppress(OSError):
                    completing.unlink()
        idx_path = target.with_suffix(".idx")
        result.write_idx(idx_path)
        return target, idx_path


async def fetch_pack(
    repo_url: str,
    want_oids: list[str],
    timeout: int = 300,
    depth: int | None = None,
    filter_spec: str | None = None,
    want_refs: list[str] | None = None,
    *,
    token: str | None = None,
    max_bytes: int | None = None,
    require_filter: bool = True,
    session: asyncio_http.Session | None = None,
    max_pack_bytes: int | None = DEFAULT_MAX_PACK_BYTES,
    policy: HttpPolicy | None = None,
) -> FetchResult:
    """Fetch a pack over protocol v2.

    Args:
        repo_url: Repository URL (https/http).
        want_oids: Object IDs to request.
        timeout: Total timeout in seconds.
        depth: Request a shallow history of this depth.
        filter_spec: Partial-clone filter, e.g. ``"blob:none"``.
        want_refs: Ref names to request (uses ``want-ref``).
        token: Optional GitHub personal access token for private repositories.
        max_bytes: Abort with :class:`SizeLimitError` once more than this many pack bytes have arrived.
        max_pack_bytes: The most one fetch buffers as pack data; off by default.
        policy: The redirect, decompression and read-timeout limits (:class:`HttpPolicy`).

    Returns:
        The :class:`FetchResult`, whose ``pack_data`` is a valid pack file.

    Raises:
        EmptyPackError: If the response contains no pack data.
        AiogitError: If the transport or server failed.
    """
    client = GitProtocolV2Client(
        repo_url,
        timeout=timeout,
        token=token,
        max_bytes=max_bytes,
        require_filter=require_filter,
        session=session,
        max_pack_bytes=max_pack_bytes,
        policy=policy,
    )
    result = await client.fetch(
        want_oids=want_oids,
        deepen=depth,
        filter_spec=filter_spec,
        want_refs=want_refs,
    )

    if not result.pack_data:
        raise EmptyPackError(
            "server returned no pack data; the repository may be empty",
            url=repo_url,
        )

    return result


def missing_delta_bases(
    pack_data: bytes,
    algo: str = DEFAULT_FORMAT,
    *,
    max_inflated_bytes: int | None = DEFAULT_MAX_INFLATED_BYTES,
) -> list[bytes]:
    """Return OIDs of REF_DELTA bases that this pack does not contain.

    A server answering a shallow request may send a *thin* pack: deltas whose
    base objects it assumes the client already has. Those entries cannot be
    turned into index rows without their bases, so the caller needs to know
    which OIDs to ask for.
    """
    # A delta in the pack is a base too, once it resolves: a REF_DELTA chain names each link by oid.
    object_set = ObjectSet.from_packs([pack_data], algo, max_inflated_bytes=max_inflated_bytes)
    return [base for base in object_set._ref_bases[0] if base not in object_set.objects]


def store_loose_objects(
    objects_dir: Path,
    packs: list[bytes],
    only: set[str] | None = None,
    alongside: list[bytes] | None = None,
    algo: str | None = None,
    *,
    max_inflated_bytes: int | None = DEFAULT_MAX_INFLATED_BYTES,
) -> int:
    """Write objects from ``packs`` as loose objects.

    This is how the objects a shallow pack omits are added back. They go in
    loose rather than as another pack on purpose: a second pack would need its
    own index, and two index files whose entries overlap make git report the
    affected objects as corrupt, because one index resolves a delta the other
    does not. Loose objects need no index at all.

    Args:
        objects_dir: The repository's ``objects`` directory.
        packs: Packs to read objects from.
        only: If given, hex OIDs to write and nothing else. A follow-up fetch
            often returns more than was asked for, and anything unreferenced
            shows up in ``git fsck`` as dangling.
        alongside: Packs already on disk. A follow-up pack may delta against
            them, so they must be in scope when it is resolved.
        algo: The repository's object format; by default read from the config next to ``objects_dir``.
        max_inflated_bytes: Per-pack cap on inflated and delta-reconstructed bytes; :class:`SizeLimitError`
            (not swallowed with the other fetch errors) when a pack passes it. ``None`` lifts it.

    Returns:
        The number of objects written.
    """
    wanted = {oid.lower() for oid in only} if only is not None else None
    algo = algo or read_object_format(objects_dir.parent)

    written = 0
    # Resolve the follow-up packs together with everything already held. A
    # follow-up pack can delta against an object in the original pack, and
    # resolving it in isolation produces a body that hashes to something else
    # entirely -- which git then reports as a corrupt object.
    try:
        combined = ObjectSet.from_packs(
            [*(alongside or []), *packs], algo, max_inflated_bytes=max_inflated_bytes
        )
    except FetchError:
        return 0

    # Objects the existing packs already provide must not be rewritten as loose:
    # a loose copy can differ from the packed one if the delta resolved against
    # the wrong base, and git would then see two objects with one name.
    existing = (
        ObjectSet.from_packs(list(alongside), algo, max_inflated_bytes=max_inflated_bytes)
        if alongside
        else None
    )

    for oid, (obj_type, body) in combined.objects.items():
        hexoid = oid.hex()
        if wanted is not None and hexoid not in wanted:
            continue
        if existing is not None and oid in existing.objects:
            continue

        # Loose objects live at <first two hex chars>/<the remaining 38 (64 for sha256)>. Slicing
        # the raw bytes and hexing each half would give 4 characters for the
        # directory, which git never looks in.
        path = objects_dir / hexoid[:2] / hexoid[2:]
        if path.exists():
            continue
        kind = _git_type(obj_type)
        header = kind + b" " + str(len(body)).encode() + b"\x00"
        atomic_write_bytes(path, zlib.compress(header + body))
        written += 1

    return written


async def fetch_missing_blobs(
    repo_url: str,
    needed: set[str],
    have: ObjectSet,
    timeout: int = 300,
    filter_spec: str | None = None,
    batch: int = 32,
    progress: ProgressTracker | None = None,
    *,
    token: str | None = None,
    max_bytes: int | None = None,
    require_filter: bool = True,
    session: asyncio_http.Session | None = None,
    client: GitProtocolV2Client | None = None,
    max_pack_bytes: int | None = DEFAULT_MAX_PACK_BYTES,
    policy: HttpPolicy | None = None,
) -> list[bytes]:
    """Fetch objects that a shallow pack references but does not contain.

    GitHub's answer to ``deepen 1`` omits some blobs that the fetched trees
    still point at -- verified against git/git, where 58 such blobs were absent
    from the pack while a direct fetch by OID returned each one. Rather than
    leave those files missing from the working tree, ask for exactly what we
    could not resolve.

    Args:
        repo_url: Repository URL.
        needed: Hex OIDs the caller needs but cannot resolve.
        have: Objects already reconstructable, used to skip work.
        timeout: Per-request timeout.
        filter_spec: Partial-clone filter, if any.
        batch: How many OIDs to request per round trip.
        progress: Optional :class:`ProgressTracker`; bytes received are reported
            against the ``fill`` phase.
        token: Optional GitHub personal access token for private repositories.
        max_bytes: Abort with :class:`SizeLimitError` once more than this many pack bytes have arrived.
        require_filter: Raise :class:`FilterNotSupportedError` instead of dropping an unadvertised filter.
        client: An existing client to fetch with. It keeps its cached ``info/refs`` advertisement, its session
            and its running byte total, so ``max_bytes``, ``max_pack_bytes`` and ``policy`` here are ignored: the
            client's own are the limits.
        max_pack_bytes: The most one fetch buffers as pack data (off by default); used when no ``client`` is given.
        policy: The redirect, decompression and read-timeout limits (:class:`HttpPolicy`); used when no
            ``client`` is given.

    Returns:
        Any packs the server sent in response, possibly empty. The caller
        normally stores these as loose objects rather than indexing them.
    """
    if client is None:
        client = GitProtocolV2Client(
            repo_url,
            timeout=timeout,
            progress=progress,
            token=token,
            max_bytes=max_bytes,
            require_filter=require_filter,
            session=session,
            max_pack_bytes=max_pack_bytes,
            policy=policy,
        )
    missing = [oid for oid in needed if bytes.fromhex(oid) not in have.objects]
    if not missing:
        return []

    if progress is not None:
        # Label this client's byte events as the fill phase rather than the
        # initial fetch, since it is only fetching what the first pack omitted.
        client.phase = PHASE_FILL
        progress.fill_started(len(missing))

    packs: list[bytes] = []
    seen: set[bytes] = set()
    algo = await client.object_format()

    for start in range(0, len(missing), batch):
        chunk = missing[start : start + batch]
        try:
            result = await client.fetch(
                want_oids=chunk,
                filter_spec=filter_spec,
            )
        except FetchError:
            # A chunk we cannot fetch is reported by the caller through fsck;
            # do not abandon the ones we can still get.
            continue

        if not result.pack_data:
            continue

        digest = pack_checksum(result.pack_data, algo)
        if digest in seen:
            continue
        seen.add(digest)
        packs.append(result.pack_data)

    return packs


async def fetch_pack_set(
    repo_url: str,
    want_oids: list[str],
    timeout: int = 300,
    depth: int | None = None,
    filter_spec: str | None = None,
    max_rounds: int = 8,
    progress: ProgressTracker | None = None,
    *,
    token: str | None = None,
    max_bytes: int | None = None,
    require_filter: bool = True,
    session: asyncio_http.Session | None = None,
    client: GitProtocolV2Client | None = None,
    max_inflated_bytes: int | None = DEFAULT_MAX_INFLATED_BYTES,
    max_pack_bytes: int | None = DEFAULT_MAX_PACK_BYTES,
    policy: HttpPolicy | None = None,
) -> tuple[list[bytes], FetchResult]:
    """Fetch a pack plus any follow-up packs needed to resolve thin deltas.

    Returns ``(packs, first_result)``. ``packs[0]`` is the primary pack; the
    rest are the bases it needed. ``first_result`` carries the shallow OIDs and
    ref information from the original request.

    This is the loop that most needs reporting: up to ``max_rounds`` iterations,
    each batching ``_FOLLOW_UP_BATCH`` wants, each a full round trip. A caller
    that passes ``progress`` sees a round number on every follow-up so it can
    show something during what is otherwise a long silence.

    Args:
        repo_url: Repository URL.
        want_oids: Object IDs to request.
        timeout: Total timeout in seconds.
        depth: Request a shallow history of this depth.
        filter_spec: Partial-clone filter, e.g. ``"blob:none"``.
        max_rounds: Maximum follow-up rounds for thin-pack resolution.
        progress: Optional progress tracker.
        token: Optional GitHub personal access token for private repositories.
        session: A caller-owned session to run every round over; without one the rounds share a session
            opened (and closed) here, so a multi-round fetch is one connection and one ``info/refs`` GET.
        client: An existing client to run every round with, so a later step (the blob fill) can reuse its
            advertisement, session and byte total. ``max_bytes`` and ``require_filter`` are then the client's.
        max_inflated_bytes: Per-pack cap on the bytes a pack inflates to and its deltas reconstruct, applied
            while the follow-up rounds look for missing bases; :class:`SizeLimitError` past it. ``None`` lifts it.
        max_pack_bytes: The most one fetch buffers as pack data (off by default); ignored when ``client`` is given.
        policy: The redirect, decompression and read-timeout limits (:class:`HttpPolicy`); ignored when
            ``client`` is given.
    """
    if session is None and client is None:
        async with asyncio_http.Session() as shared:
            return await fetch_pack_set(
                repo_url,
                want_oids,
                timeout,
                depth,
                filter_spec,
                max_rounds,
                progress,
                token=token,
                max_bytes=max_bytes,
                require_filter=require_filter,
                session=shared,
                max_inflated_bytes=max_inflated_bytes,
                max_pack_bytes=max_pack_bytes,
                policy=policy,
            )
    if client is None:
        client = GitProtocolV2Client(
            repo_url,
            timeout=timeout,
            progress=progress,
            token=token,
            max_bytes=max_bytes,
            require_filter=require_filter,
            session=session,
            max_pack_bytes=max_pack_bytes,
            policy=policy,
        )

    algo = await client.object_format()
    result = await client.fetch(
        want_oids=want_oids,
        deepen=depth,
        filter_spec=filter_spec,
    )
    if not result.pack_data:
        raise EmptyPackError(
            "server returned no pack data; the repository may be empty",
            url=repo_url,
        )

    packs = [result.pack_data]
    asked = {oid.lower() for oid in want_oids}
    seen = {pack_checksum(result.pack_data, algo)}

    for round_no in range(1, max_rounds + 1):
        # Collect bases missing from any pack we hold, deduplicated and minus
        # everything we have already asked for.
        pending: list[str] = []
        queued: set[str] = set()
        for pack in packs:
            for oid in missing_delta_bases(pack, algo, max_inflated_bytes=max_inflated_bytes):
                hexoid = oid.hex()
                if hexoid in asked or hexoid in queued:
                    continue
                queued.add(hexoid)
                pending.append(hexoid)

        if not pending:
            return packs, result

        if progress is not None:
            progress.emit(
                PHASE_FETCH,
                f"resolving {len(pending)} missing delta bases (pack {len(packs)})",
                rounds=round_no,
            )

        # Declare what we already hold as ``have`` lines alongside the wants.
        # Without them the server replies with another thin pack: it has no way
        # to know we are missing the bases, so it keeps withholding them. With
        # them the negotiation can answer "ready" and send a thick pack.
        #
        # Wants are batched, because a large want list makes the server cover
        # only part of it -- verified against GitHub, where a bulk request
        # delivered 43 of 91 objects but a single-object request delivered it.
        owned = sorted(
            oid.hex()
            for oid, (_t, _b) in ObjectSet.from_packs(
                packs, algo, max_inflated_bytes=max_inflated_bytes
            ).objects.items()
        )

        for start in range(0, len(pending), _FOLLOW_UP_BATCH):
            batch = pending[start : start + _FOLLOW_UP_BATCH]
            asked.update(batch)

            follow_up = await client.fetch(
                want_oids=batch,
                have_oids=owned,
                deepen=None,  # deliberately not shallow: we want these objects
                filter_spec=filter_spec,
            )
            if not follow_up.pack_data:
                continue

            digest = pack_checksum(follow_up.pack_data, algo)
            if digest in seen:
                continue
            seen.add(digest)
            packs.append(follow_up.pack_data)

    return packs, result
