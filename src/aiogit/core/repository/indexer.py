"""Index a pack the way ``git index-pack`` does: in one pass, with the bodies thrown away.

:class:`~aiogit.core.repository.fetch.ObjectSet` resolves every entry of a pack and keeps every inflated body, which
costs the pack twice over in memory and about 0.9 KB of bookkeeping per object, so a pack of several gigabytes cannot go
through it. :func:`index_pack` keeps what an index needs (per object: offset, type, size, CRC-32, name) and nothing
else.

* **Pass 1** walks the entries in order. A whole object is inflated a chunk at a time into its hash and no further,
  so its body is never held. A delta is inflated only to find where it ends, its base is recorded (an ``OFS_DELTA``
  names an earlier entry, a ``REF_DELTA`` a name), and the CRC-32 of every entry and the checksum of the whole pack
  are accumulated on the way. The pack's trailing checksum is checked at the end of the pass.
* **Pass 2** resolves the deltas depth first from every whole object that has some. The base of the delta being
  resolved comes from a cache bounded by total bytes (``base_cache_bytes``, 256 MiB by default); a base that was
  evicted is rebuilt by walking its chain of deltas up from the nearest whole object, re-inflating each entry from the
  pack. The body of a resolved delta is hashed, kept only while something still hangs from it, and then dropped.
  The cache always holds the object last used, even one larger than the bound: a single object is never inflated
  more than once per delta that needs it.
* A **thin** pack (``REF_DELTA`` entries whose base the pack does not hold) is completed from ``repository`` when one
  is given: those bases are read from it, the deltas that hang from them are resolved like any others, and the index
  lists only the entries of the pack itself, exactly what indexing the pack together with the repository's own objects
  gives. Without a repository, a base that is missing is :class:`~aiogit.errors.ThinPackError`.

Memory is about 60 bytes per object plus the cache and the largest single object, whatever the size of the pack. The
pack may be bytes, a path (mapped, never read whole), or a seekable binary file; it is never unpacked to disk.

Every damaged input is an :class:`~aiogit.errors.AiogitError`: :class:`~aiogit.errors.CorruptDataError` for a pack that
does not parse, is cut short, fails its checksum, declares a size its stream does not have or whose deltas do not fit
their bases, :class:`~aiogit.errors.SizeLimitError` past ``max_inflated_bytes`` (the declared sizes of all entries, and
separately the bytes the deltas reconstruct, as in :class:`~aiogit.core.repository.fetch.ObjectSet`).

Unlike the whole-pack reader, an entry whose stream inflates to other than the size its header declares is refused,
as ``git index-pack`` refuses it, rather than let through.
"""

from __future__ import annotations

import bisect
import hashlib
import mmap
import os
import struct
import sys
import zlib
from array import array
from collections import OrderedDict
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import IO, Any

from ...errors import ConfigurationError, CorruptDataError, SizeLimitError, ThinPackError
from ..objects.format import DEFAULT_FORMAT, check_format, hash_object, raw_len, read_object_format
from .atomic import atomic_write_chunks
from .fetch import DEFAULT_MAX_INFLATED_BYTES, _apply_delta

__all__ = [
    "DEFAULT_BASE_CACHE_BYTES",
    "STREAMING_THRESHOLD_BYTES",
    "PackIndexResult",
    "index_pack",
]

#: The base cache of :func:`index_pack`: bodies of objects that deltas still hang from are kept until they total this
#: many bytes (the one used last is kept even if it alone is larger), then the least recently used is dropped and
#: rebuilt from the pack if it is needed again.
DEFAULT_BASE_CACHE_BYTES = 256 * 1024**2

#: A pack larger than this many bytes is indexed by :func:`index_pack` instead of by
#: :class:`~aiogit.core.repository.fetch.ObjectSet` when :meth:`NativePackStore.save` and
#: :func:`~aiogit.core.repository.fetch.build_pack_index` are not told which to use.
STREAMING_THRESHOLD_BYTES = 64 * 1024**2

_NONE = 0xFFFFFFFF  # "no entry" in the tables of entry numbers
_CHUNK = 1 << 16  # how much of a pack one inflate call is handed
_HEAD_WINDOW = 128  # more than any entry header (type and size, then a 32-byte name or an offset)
_MIN_ENTRY = 9  # a type byte and the shortest zlib stream
_HELD_COMMITS = (
    5000  # the commits a ThinPackError names as held: enough for a request to say what is here
)
_MAX_INFLATE_RATIO = 1100  # deflate cannot expand more than about 1032:1
_WHOLE = {1: b"commit", 2: b"tree", 3: b"blob", 4: b"tag"}
_NAMES = {1: "commit", 2: "tree", 3: "blob", 4: "tag"}
_OFS, _REF = 6, 7
_LITTLE = sys.byteorder == "little"

Reader = Callable[[str], "tuple[int, bytes] | None"]


# ----------------------------------------------------------------------------------------------------------------
# where the bytes come from
# ----------------------------------------------------------------------------------------------------------------


class _Source:
    """Random access to the bytes of one pack: ``read(offset, n)`` returns up to ``n`` bytes."""

    size = 0

    def read(self, offset: int, n: int) -> bytes:
        raise NotImplementedError

    def close(self) -> None:
        pass


class _Buffer(_Source):
    def __init__(
        self, data: Any, base: int = 0, size: int | None = None, owns: list[Any] | None = None
    ) -> None:
        self.data = data
        self.base = base
        self.size = (len(data) - base) if size is None else size
        self._owns = list(owns or ())

    def read(self, offset: int, n: int) -> bytes:
        start = self.base + offset
        return bytes(self.data[start : start + max(n, 0)])

    def close(self) -> None:
        owned, self._owns = self._owns, []
        self.data = b""
        for item in owned:
            try:
                item.close()
            except (BufferError, OSError, ValueError):
                pass


class _Stream(_Source):
    def __init__(
        self, handle: IO[bytes], base: int, size: int, owns: list[Any] | None = None
    ) -> None:
        self.handle = handle
        self.base = base
        self.size = size
        self._owns = list(owns or ())

    def read(self, offset: int, n: int) -> bytes:
        self.handle.seek(self.base + offset)
        return self.handle.read(max(n, 0))

    def close(self) -> None:
        owned, self._owns = self._owns, []
        for item in owned:
            try:
                item.close()
            except OSError:
                pass


def _map(handle: IO[bytes]) -> mmap.mmap | None:
    try:
        return mmap.mmap(handle.fileno(), 0, access=mmap.ACCESS_READ)
    except (OSError, ValueError, AttributeError):
        return None


def _open_source(source: Any) -> _Source:
    if isinstance(source, (bytes, bytearray, memoryview, mmap.mmap)):
        return _Buffer(source)
    if isinstance(source, (str, os.PathLike)):
        try:
            handle = open(source, "rb")  # noqa: SIM115 - closed with the source
        except OSError as exc:
            raise CorruptDataError(f"cannot open the pack {source}: {exc}") from exc
        try:
            size = os.fstat(handle.fileno()).st_size
        except OSError as exc:
            handle.close()
            raise CorruptDataError(f"cannot read the pack {source}: {exc}") from exc
        mapped = _map(handle) if size else None
        if mapped is not None:
            return _Buffer(mapped, 0, size, owns=[mapped, handle])
        return _Stream(handle, 0, size, owns=[handle])
    if hasattr(source, "read") and hasattr(source, "seek"):
        try:
            base = source.tell()
            end = source.seek(0, os.SEEK_END)
            source.seek(base)
        except (OSError, ValueError) as exc:
            raise ConfigurationError(
                f"the pack stream cannot seek ({exc}). hint: index_pack reads each entry twice; "
                "pass bytes or a path, or copy the stream to a file first"
            ) from exc
        size = int(end) - int(base)
        mapped = _map(source) if size > 0 else None
        if mapped is not None:
            return _Buffer(mapped, int(base), size, owns=[mapped])
        return _Stream(source, int(base), size)
    raise ConfigurationError(
        f"cannot index a pack from a {type(source).__name__}. hint: pass bytes, a path or a binary file object"
    )


def _make_reader(
    repository: Any, algo: str, cap: int | None
) -> tuple[Reader | None, Callable[[], None]]:
    """A function giving ``(type, body)`` for a hex name out of the repository's own objects, and what closes it."""
    if repository is None or repository is False:
        return None, lambda: None
    from .packstore import PackStore, StoreFallback

    def from_store(store: PackStore) -> Reader:
        def read(oid: str) -> tuple[int, bytes] | None:
            try:
                return store.read(oid)
            except StoreFallback as exc:
                raise CorruptDataError(f"a base cannot be read from the repository: {exc}") from exc

        return read

    if isinstance(repository, PackStore):
        return from_store(repository), lambda: None
    if isinstance(repository, (str, os.PathLike)):
        from .bundle_apply import _read_loose

        git_dir = Path(repository)
        store = PackStore(git_dir / "objects" / "pack", algo, max_inflated_bytes=cap)
        packed = from_store(store)

        def read_any(oid: str) -> tuple[int, bytes] | None:
            found = packed(oid)
            if found is None:
                found = _read_loose(git_dir / "objects", oid, max_inflated_bytes=cap)
            return found

        return read_any, store.close
    if callable(repository):
        return repository, lambda: None
    raise ConfigurationError(
        "repository must be a git directory, a PackStore or a function from a hex name to (type, body) or None"
    )


# ----------------------------------------------------------------------------------------------------------------
# inflating one entry
# ----------------------------------------------------------------------------------------------------------------


class _Tap:
    """What an entry's stored bytes are fed to as they are consumed: its CRC-32 and the pack's checksum."""

    __slots__ = ("crc", "digest")

    def __init__(self, digest: Any) -> None:
        self.crc = 0
        self.digest = digest

    def update(self, piece: bytes | memoryview) -> None:
        self.crc = zlib.crc32(piece, self.crc)
        self.digest.update(piece)


def _encode_header(kind: int, size: int) -> bytes:
    first = (kind << 4) | (size & 0x0F)
    size >>= 4
    out = bytearray()
    while size:
        out.append(first | 0x80)
        first = size & 0x7F
        size >>= 7
    out.append(first)
    return bytes(out)


def _discard(_: bytes) -> None:
    return None


def _inflate(
    src: _Source,
    pos: int,
    end: int,
    size: int,
    feed: Callable[[bytes], Any],
    tap: _Tap | None,
    at_entry: int,
) -> int:
    """Inflate the zlib stream at ``pos`` (it must hold exactly ``size`` bytes), handing the output to ``feed``.

    Returns the position just past the stream. The stream is read a chunk at a time and never inflated past
    ``size + 1`` bytes, so a stream that lies about its size stops there.
    """
    decompressor = zlib.decompressobj()
    got = 0
    at = pos
    # the first chunk is sized to the entry, so a stream that ends inside it leaves little behind as unused_data
    step = min(_CHUNK, size + (size >> 3) + 64)
    while True:
        chunk = src.read(at, min(step, end - at)) if end > at else b""
        if not chunk:
            raise CorruptDataError(f"truncated pack: the entry at offset {at_entry} is cut short")
        try:
            out = decompressor.decompress(chunk, size + 1 - got)
        except zlib.error as exc:
            raise CorruptDataError(f"corrupt deflate stream at offset {at_entry}: {exc}") from None
        got += len(out)
        if got > size:
            raise CorruptDataError(
                f"the entry at offset {at_entry} inflates to more than the {size} bytes it declares"
            )
        if out:
            feed(out)
        if decompressor.eof:
            used = len(chunk) - len(decompressor.unused_data)
            if tap is not None:
                tap.update(memoryview(chunk)[:used])
            at += used
            break
        if tap is not None:
            tap.update(chunk)
        at += len(chunk)
        step = _CHUNK
    if got != size:
        raise CorruptDataError(
            f"the entry at offset {at_entry} inflates to {got} bytes but declares {size}"
        )
    return at


@dataclass(slots=True)
class _Header:
    kind: int
    size: int
    length: int  # bytes of header, including a delta's base reference
    back: int  # OFS_DELTA: how far back the base entry starts
    base_name: bytes | None  # REF_DELTA: the raw name of the base


def _parse_header(window: bytes, offset: int, width: int) -> _Header:
    try:
        pos = 0
        byte = window[pos]
        pos += 1
        kind = (byte >> 4) & 0x07
        size = byte & 0x0F
        shift = 4
        while byte & 0x80:
            byte = window[pos]
            pos += 1
            size |= (byte & 0x7F) << shift
            shift += 7
        back = 0
        base_name: bytes | None = None
        if kind == _REF:
            base_name = window[pos : pos + width]
            if len(base_name) != width:
                raise IndexError
            pos += width
        elif kind == _OFS:
            byte = window[pos]
            pos += 1
            back = byte & 0x7F
            while byte & 0x80:
                byte = window[pos]
                pos += 1
                back = ((back + 1) << 7) | (byte & 0x7F)
    except IndexError:
        raise CorruptDataError(
            f"truncated pack: the entry at offset {offset} is cut short"
        ) from None
    return _Header(kind, size, pos, back, base_name)


# ----------------------------------------------------------------------------------------------------------------
# the result
# ----------------------------------------------------------------------------------------------------------------


class _SortedNames(Sequence[bytes]):
    """The raw names of the objects in index order, read out of the one buffer they were collected in."""

    def __init__(self, buffer: bytearray, order: array[int], width: int) -> None:
        self._buffer = buffer
        self._order = order
        self._width = width

    def __len__(self) -> int:
        return len(self._order)

    def __getitem__(self, key: Any) -> Any:
        if isinstance(key, slice):
            return [self[i] for i in range(*key.indices(len(self)))]
        at = self._order[key] * self._width
        return bytes(self._buffer[at : at + self._width])

    def __iter__(self) -> Iterator[bytes]:
        for entry in self._order:
            at = entry * self._width
            yield bytes(self._buffer[at : at + self._width])

    def __eq__(self, other: object) -> bool:
        return (
            isinstance(other, Sequence)
            and len(self) == len(other)
            and all(a == b for a, b in zip(self, other))
        )

    __hash__ = None  # type: ignore[assignment]


@dataclass
class PackIndexResult:
    """What :func:`index_pack` learned about a pack.

    ``names``, ``offsets``, ``crc32s``, ``types`` and ``sizes`` are parallel and in index order: ``names`` is
    sorted (raw names, as the ``.idx`` stores them), an offset is where the entry starts in the pack, a CRC-32 covers
    the entry as stored, a type is the object's (1 commit, 2 tree, 3 blob, 4 tag: a delta has its base's) and a size
    is the object's inflated size. ``checksum`` is the pack's trailing hash, which also names it:
    ``pack-<checksum hex>.pack``.
    """

    algo: str
    pack_size: int
    checksum: bytes
    names: Sequence[bytes]
    offsets: Sequence[int]
    crc32s: Sequence[int]
    types: Sequence[int]
    sizes: Sequence[int]
    object_counts: dict[str, int]
    ofs_deltas: int
    ref_deltas: int
    thin_bases: int  # distinct objects outside the pack that its deltas were resolved against
    idx_path: Path | None = field(default=None)
    #: where the thin pack was written with its outside bases appended (``complete_to``), else ``None``
    pack_path: Path | None = field(default=None)

    def __len__(self) -> int:
        return len(self.names)

    @property
    def count(self) -> int:
        return len(self.names)

    @property
    def deltas(self) -> int:
        return self.ofs_deltas + self.ref_deltas

    @property
    def pack_name(self) -> str:
        return f"pack-{self.checksum.hex()}"

    def idx_chunks(self) -> Iterator[bytes]:
        """The v2 ``.idx`` in pieces, the last being the index's own checksum: nothing is built whole."""
        digest = hashlib.new(self.algo)
        n = len(self.names)

        def out(piece: bytes) -> bytes:
            digest.update(piece)
            return piece

        yield out(b"\377tOc" + struct.pack(">I", 2))
        # fan-out: cumulative count per first byte (names are sorted, so the buckets are runs)
        counts = [0] * 256
        for name in self.names:
            counts[name[0]] += 1
        running = 0
        cumulative = []
        for count in counts:
            running += count
            cumulative.append(running)
        yield out(struct.pack(">256I", *cumulative))
        step = 1 << 16
        for first in range(0, n, step):
            yield out(b"".join(self.names[first : first + step]))
        for first in range(0, n, step):
            block = array("I", self.crc32s[first : first + step])
            if _LITTLE:
                block.byteswap()
            yield out(block.tobytes())
        large: list[int] = []
        for first in range(0, n, step):
            offsets = self.offsets[first : first + step]
            if not offsets or max(offsets) < 0x80000000:
                block = array("I", offsets)
            else:
                words = []
                for offset in offsets:
                    if offset >= 0x80000000:
                        words.append(0x80000000 | len(large))
                        large.append(offset)
                    else:
                        words.append(offset)
                block = array("I", words)
            if _LITTLE:
                block.byteswap()
            yield out(block.tobytes())
        for first in range(0, len(large), step):
            yield out(
                struct.pack(f">{len(large[first : first + step])}Q", *large[first : first + step])
            )
        yield out(self.checksum)
        yield digest.digest()

    def idx_bytes(self) -> bytes:
        """The ``.idx`` whole (28 or 44 bytes an object: for a pack small enough that the index fits in memory)."""
        return b"".join(self.idx_chunks())

    def write_idx(self, path: Path | str) -> Path:
        """Write the ``.idx`` to ``path`` atomically, a piece at a time, and remember where."""
        atomic_write_chunks(path, self.idx_chunks())
        self.idx_path = Path(path)
        return self.idx_path


# ----------------------------------------------------------------------------------------------------------------
# the indexer
# ----------------------------------------------------------------------------------------------------------------


class _Indexer:
    def __init__(
        self,
        src: _Source,
        algo: str,
        cache_bytes: int,
        cap: int | None,
        reader: Reader | None,
    ) -> None:
        self.src = src
        self.algo = algo
        self.width = raw_len(algo)
        self.cache_budget = cache_bytes
        self.cap = cap
        self.reader = reader
        # one slot per entry, in pack order
        self.offsets = array("Q")
        self.crcs = array("I")
        self.stored = bytearray()  # the type as stored: 1-4, 6 or 7
        self.kinds = bytearray()  # the object's type once known, else 0
        self.sizes = array("Q")  # the object's size once known
        self.names = bytearray()  # width bytes each, zeros until known
        self.parent = array("I")
        self.first_child = array("I")
        self.next_sibling = array("I")
        self.waiting: dict[
            bytes, list[int]
        ] = {}  # REF_DELTA entries by the name of the base they wait for
        self.external: dict[
            int, bytes
        ] = {}  # entries whose base is outside the pack: that base's name
        self.cache: OrderedDict[int, tuple[int, bytes]] = OrderedDict()
        self.cached_bytes = 0
        self.delta_out = 0
        self.checksum = b""
        self.thin_bases = 0
        self.thin_order: list[
            bytes
        ] = []  # the names of the outside bases that were used, in the order found
        self.version = 2
        self.pack_size = src.size
        self.completed_path: Path | None = None

    # -- pass 1 --------------------------------------------------------------------------------------------------

    def scan(self) -> None:
        src, width = self.src, self.width
        size = src.size
        if size < 12:
            raise CorruptDataError("truncated pack: the header is cut short")
        head = src.read(0, 12)
        if head[:4] != b"PACK":
            raise CorruptDataError("not a pack file")
        version, count = struct.unpack(">II", head[4:12])
        self.version = version
        if version not in (2, 3):
            raise CorruptDataError(f"unsupported pack version {version}")
        if size < 12 + width:
            raise CorruptDataError(
                f"truncated pack: {size} bytes cannot hold a header and a {width}-byte {self.algo} trailer"
            )
        end = size - width
        if count > (end - 12) // _MIN_ENTRY:
            raise CorruptDataError(
                f"the pack header claims {count} objects but only {end - 12} bytes follow it"
            )
        digest = hashlib.new(self.algo)
        digest.update(head)
        tap = _Tap(digest)
        pos = 12
        inflated = 0
        cap = self.cap
        for i in range(count):
            window = src.read(pos, min(_HEAD_WINDOW, end - pos))
            header = _parse_header(window, pos, width)
            kind = header.kind
            if kind not in _WHOLE and kind not in (_OFS, _REF):
                raise CorruptDataError(f"unknown pack object type {kind} at offset {pos}")
            body_at = pos + header.length
            if header.size > (end - body_at) * _MAX_INFLATE_RATIO:
                raise CorruptDataError(
                    f"a pack entry declares {header.size} bytes but only {end - body_at} compressed bytes remain"
                )
            inflated += header.size
            if cap is not None and inflated > cap:
                raise SizeLimitError(
                    f"the pack inflates to more than the {cap} bytes allowed "
                    f"(the entry at offset {pos} would make it {inflated}); it was refused. "
                    "hint: pass a larger max_inflated_bytes, or None, to accept a pack this large"
                )
            tap.crc = zlib.crc32(window[: header.length])
            digest.update(window[: header.length])
            parent = _NONE
            if kind in _WHOLE:
                object_digest = hashlib.new(
                    self.algo, _WHOLE[kind] + b" " + str(header.size).encode() + b"\0"
                )
                after = _inflate(src, body_at, end, header.size, object_digest.update, tap, pos)
                self.names += object_digest.digest()
                self.kinds.append(kind)
                self.sizes.append(header.size)
            else:
                after = _inflate(src, body_at, end, header.size, _discard, tap, pos)
                self.names += bytes(width)
                self.kinds.append(0)
                self.sizes.append(0)
                if kind == _OFS:
                    base = pos - header.back
                    if header.back <= 0 or base < 12:
                        raise CorruptDataError(
                            f"the delta at offset {pos} names a base that is not before it"
                        )
                    parent = bisect.bisect_left(self.offsets, base)
                    if parent >= len(self.offsets) or self.offsets[parent] != base:
                        raise CorruptDataError(
                            f"the delta at offset {pos} names a base that is not an entry"
                        )
                else:
                    assert header.base_name is not None
                    self.waiting.setdefault(header.base_name, []).append(i)
            self.offsets.append(pos)
            self.crcs.append(tap.crc & 0xFFFFFFFF)
            self.stored.append(kind)
            self.parent.append(_NONE)
            self.first_child.append(_NONE)
            self.next_sibling.append(_NONE)
            if parent != _NONE:
                self._link(i, parent)
            pos = after
        if pos != end:
            raise CorruptDataError(
                f"{end - pos} unexpected bytes lie between the last entry and the trailer"
            )
        trailer = src.read(end, width)
        if digest.digest() != trailer:
            raise CorruptDataError(
                f"the pack fails its trailing {self.algo} checksum; it is corrupt or truncated. "
                "hint: fetch it again"
            )
        self.checksum = trailer
        if self.waiting:  # a REF_DELTA may name a whole object that comes later in the pack
            self._attach_waiting_to_whole_objects()

    def _link(self, child: int, parent: int) -> None:
        self.parent[child] = parent
        self.next_sibling[child] = self.first_child[parent]
        self.first_child[parent] = child

    def _name(self, entry: int) -> bytes:
        at = entry * self.width
        return bytes(self.names[at : at + self.width])

    def _attach_waiting_to_whole_objects(self) -> None:
        for i in range(len(self.offsets)):
            if self.stored[i] in _WHOLE:
                kids = self.waiting.pop(self._name(i), None)
                if kids:
                    for kid in kids:
                        self._link(kid, i)
                    if not self.waiting:
                        return

    # -- pass 2 --------------------------------------------------------------------------------------------------

    def resolve(self) -> None:
        for i in range(len(self.offsets)):
            if self.stored[i] in _WHOLE and self.first_child[i] != _NONE:
                self._expand(i)
        self._complete_thin()
        if self.kinds.count(0):
            raise self._thin(
                f"pack is thin: {self.kinds.count(0)} delta entries have a base that could not be reconstructed"
            )

    def _thin(self, message: str) -> ThinPackError:
        """The error for a pack whose bases are not all here, naming what is missing and the commits that are."""
        width = self.width
        commits = [
            bytes(self.names[i * width : (i + 1) * width]).hex()
            for i in range(len(self.kinds))
            if self.kinds[i] == 1
        ]
        return ThinPackError(
            message,
            missing=[name.hex() for name in self.waiting],
            held_commits=commits[-_HELD_COMMITS:],
        )

    def _complete_thin(self) -> None:
        if not self.waiting:
            return
        if self.reader is None:
            missing = next(iter(self.waiting)).hex()
            raise self._thin(
                f"pack is thin: {sum(map(len, self.waiting.values()))} delta entries have a base the pack does "
                f"not hold (such as {missing}). hint: fetch the bases, or pass repository= to complete it "
                "from the objects already in the repository"
            )
        # A name may be that of a delta of this pack, which resolves (and takes its waiting entries) as the bases
        # that the repository does hold are worked through: so a name the repository lacks is left, not refused yet.
        for name in list(self.waiting):
            if name not in self.waiting:
                continue
            found = self.reader(name.hex())
            if found is None:
                continue
            if found[0] not in _WHOLE:
                raise ThinPackError(
                    f"pack is thin: its base {name.hex()} is not a commit, tree, blob or tag"
                )
            kids = self.waiting.pop(name)
            self.thin_bases += 1
            self.thin_order.append(name)
            base_kind, base_body = found
            for kid in kids:
                self.external[kid] = name
                body = self._resolve_delta(kid, base_kind, base_body)
                if self.first_child[kid] != _NONE:
                    self._keep(kid, base_kind, body)
                    self._expand(kid)
                del body
            del base_body
        if self.waiting:
            raise self._thin(
                f"pack is thin: its base {next(iter(self.waiting)).hex()} is neither in the pack nor in the repository"
            )

    def _expand(self, root: int) -> None:
        """Resolve everything that hangs from ``root`` (whose body is obtainable), depth first."""
        stack = [(root, self._children(root))]
        while stack:
            node, kids = stack[-1]
            if not kids:
                stack.pop()
                self._drop(node)
                continue
            kid = kids.pop()
            base_kind, base_body = self._body(node)
            body = self._resolve_delta(kid, base_kind, base_body)
            del base_body
            if self.first_child[kid] != _NONE:
                self._keep(kid, base_kind, body)
                stack.append((kid, self._children(kid)))
            del body

    def _children(self, node: int) -> list[int]:
        kids = []
        child = self.first_child[node]
        while child != _NONE:
            kids.append(child)
            child = self.next_sibling[child]
        self.first_child[node] = _NONE  # consumed: each entry is resolved once
        # the list is popped from the end: entries with nothing hanging from them go first, so that a base is not
        # rebuilt for them after the deeper chains have pushed it out of the cache
        kids.sort(key=lambda entry: self.first_child[entry] != _NONE, reverse=True)
        return kids

    def _resolve_delta(self, entry: int, base_kind: int, base_body: bytes) -> bytes:
        """Resolve the delta at ``entry`` against its base: name it and record it. Returns the body."""
        delta = self._payload(entry)
        room = None if self.cap is None else self.cap - self.delta_out
        body = _apply_delta(base_body, delta, max_output=room)
        self.delta_out += len(body)
        name = hash_object(self.algo, _WHOLE[base_kind], body)
        at = entry * self.width
        self.names[at : at + self.width] = name
        self.kinds[entry] = base_kind
        self.sizes[entry] = len(body)
        kids = self.waiting.pop(name, None)
        if kids:
            for kid in kids:
                self._link(kid, entry)
        return body

    def _keep(self, entry: int, kind: int, body: bytes) -> None:
        old = self.cache.pop(entry, None)
        if old is not None:
            self.cached_bytes -= len(old[1])
        self.cache[entry] = (kind, body)
        self.cached_bytes += len(body)
        while self.cached_bytes > self.cache_budget and len(self.cache) > 1:
            _, (_, evicted) = self.cache.popitem(last=False)
            self.cached_bytes -= len(evicted)

    def _drop(self, entry: int) -> None:
        old = self.cache.pop(entry, None)
        if old is not None:
            self.cached_bytes -= len(old[1])

    def _body(self, entry: int) -> tuple[int, bytes]:
        """The object at ``entry``: from the cache, else rebuilt from the nearest whole object or cached ancestor."""
        hit = self.cache.get(entry)
        if hit is not None:
            self.cache.move_to_end(entry)
            return hit
        chain: list[int] = []
        at = entry
        while True:
            hit = self.cache.get(at)
            if hit is not None:
                self.cache.move_to_end(at)
                kind, body = hit
                break
            if self.stored[at] in _WHOLE:
                kind, body = self._whole(at)
                self._keep(at, kind, body)
                break
            chain.append(at)
            parent = self.parent[at]
            if parent == _NONE:
                base = self.external.get(at)
                found = (
                    self.reader(base.hex())
                    if base is not None and self.reader is not None
                    else None
                )
                if found is None:
                    raise CorruptDataError(
                        f"the base of the delta at offset {self.offsets[at]} cannot be read again"
                    )
                kind, body = found
                break
            at = parent
        for link in reversed(chain):
            body = _apply_delta(body, self._payload(link))
            self._keep(link, kind, body)
        return kind, body

    def _entry(self, entry: int) -> _Header:
        offset = self.offsets[entry]
        window = self.src.read(offset, min(_HEAD_WINDOW, self.src.size - offset))
        return _parse_header(window, offset, self.width)

    def _payload(self, entry: int) -> bytes:
        header = self._entry(entry)
        out = bytearray()
        offset = self.offsets[entry]
        _inflate(
            self.src,
            offset + header.length,
            self.src.size - self.width,
            header.size,
            out.extend,
            None,
            offset,
        )
        return bytes(out)

    def _whole(self, entry: int) -> tuple[int, bytes]:
        header = self._entry(entry)
        out = bytearray()
        offset = self.offsets[entry]
        _inflate(
            self.src,
            offset + header.length,
            self.src.size - self.width,
            header.size,
            out.extend,
            None,
            offset,
        )
        return header.kind, bytes(out)

    # -- completing a thin pack -----------------------------------------------------------------------------------

    def complete(self, dest: Path | str) -> None:
        """Write the pack to ``dest`` with every outside base it used appended as a whole object, as
        ``git index-pack --fix-thin`` does: the object count in the header and the trailing checksum change, the
        entries already there do not move, so the offsets and CRCs recorded stay true."""
        if not self.thin_order:
            return
        if self.reader is None:
            raise ConfigurationError(
                "completing a thin pack needs a repository to take the bases from"
            )
        digest = hashlib.new(self.algo)
        appended: list[tuple[bytes, int, int, int, int]] = []  # name, type, size, crc, offset

        def pieces() -> Iterator[bytes]:
            head = b"PACK" + struct.pack(
                ">II", self.version, len(self.offsets) + len(self.thin_order)
            )
            digest.update(head)
            yield head
            pos, end = 12, self.src.size - self.width
            while pos < end:
                chunk = self.src.read(pos, min(1 << 20, end - pos))
                if not chunk:
                    raise CorruptDataError(
                        "truncated pack: the file is shorter than when it was read"
                    )
                digest.update(chunk)
                yield chunk
                pos += len(chunk)
            for name in self.thin_order:
                assert self.reader is not None
                found = self.reader(name.hex())
                if found is None or found[0] not in _WHOLE:
                    raise ThinPackError(
                        f"the base {name.hex()} can no longer be read from the repository"
                    )
                kind, body = found
                entry = _encode_header(kind, len(body)) + zlib.compress(body)
                appended.append((name, kind, len(body), zlib.crc32(entry) & 0xFFFFFFFF, pos))
                digest.update(entry)
                yield entry
                pos += len(entry)
            self.checksum = digest.digest()
            self.pack_size = pos + self.width
            yield self.checksum

        atomic_write_chunks(dest, pieces())
        for name, kind, size, crc, offset in appended:
            self.offsets.append(offset)
            self.crcs.append(crc)
            self.stored.append(kind)
            self.kinds.append(kind)
            self.sizes.append(size)
            self.names += name
        self.completed_path = Path(dest)

    # -- the result ----------------------------------------------------------------------------------------------

    def result(self) -> PackIndexResult:
        n = len(self.offsets)
        width = self.width
        buckets: list[array[int]] = [array("I") for _ in range(256)]
        for i, first in enumerate(self.names[::width]):
            buckets[first].append(i)
        order = array("I")
        names = self.names
        for bucket in buckets:
            if len(bucket) > 1:
                ordered = sorted(bucket, key=lambda i: bytes(names[i * width : (i + 1) * width]))
                order.extend(ordered)
            else:
                order.extend(bucket)
        buckets.clear()
        offsets = array("Q", (self.offsets[i] for i in order))
        crcs = array("I", (self.crcs[i] for i in order))
        types = bytes(self.kinds[i] for i in order)
        sizes = array("Q", (self.sizes[i] for i in order))
        counts = {_NAMES[k]: self.kinds.count(k) for k in _NAMES}
        ofs = self.stored.count(_OFS)
        ref = self.stored.count(_REF)
        assert n == len(order)
        return PackIndexResult(
            algo=self.algo,
            pack_size=self.pack_size,
            checksum=self.checksum,
            names=_SortedNames(self.names, order, width),
            offsets=offsets,
            crc32s=crcs,
            types=types,
            sizes=sizes,
            object_counts=counts,
            ofs_deltas=ofs,
            ref_deltas=ref,
            thin_bases=self.thin_bases,
            pack_path=self.completed_path,
        )


def index_pack(
    source: bytes | bytearray | memoryview | mmap.mmap | str | os.PathLike[str] | IO[bytes],
    *,
    algo: str | None = None,
    base_cache_bytes: int = DEFAULT_BASE_CACHE_BYTES,
    max_inflated_bytes: int | None = DEFAULT_MAX_INFLATED_BYTES,
    repository: Any = None,
    idx_path: Path | str | None = None,
    complete_to: Path | str | None = None,
) -> PackIndexResult:
    """Index one pack in a bounded amount of memory; see the module docstring for how.

    ``source`` is the pack's bytes, a path to it (mapped, not read), or a seekable binary file object (read from its
    current position to its end). ``algo`` is the object format, ``sha1`` or ``sha256``; by default the one the
    ``repository`` is in, else ``sha1``. ``base_cache_bytes`` bounds the bodies kept for deltas to hang from.
    ``max_inflated_bytes`` caps the declared sizes of all the entries and, separately, the bytes the deltas
    reconstruct (:class:`SizeLimitError`); ``None`` lifts it.

    ``repository`` completes a thin pack: a git directory (its packs and loose objects), a
    :class:`~aiogit.core.repository.packstore.PackStore`, or a function from a hex name to ``(type, body)`` or
    ``None``. The index still lists only the entries of this pack. Without it a missing base is
    :class:`~aiogit.errors.ThinPackError`.

    ``idx_path``, when given, has the v2 ``.idx`` written there atomically (see :meth:`PackIndexResult.write_idx`);
    without it nothing is written and :meth:`PackIndexResult.idx_bytes` or :meth:`~PackIndexResult.write_idx`
    produce the index.

    ``complete_to``, for a thin pack that needed outside bases (a ``repository`` is required for those), writes a
    copy of the pack there with each base it used appended as a whole object, as ``git index-pack --fix-thin`` does,
    so that git can read it on its own: the result then describes that pack (``pack_path``, ``checksum``,
    ``pack_size``, and the appended objects among the names), and the source is not touched. A pack that is not
    thin is not copied (``pack_path`` stays ``None``).
    """
    if base_cache_bytes < 0:
        raise ConfigurationError(f"base_cache_bytes must not be negative, not {base_cache_bytes}")
    if algo is None:
        algo = (
            read_object_format(Path(repository))
            if isinstance(repository, (str, os.PathLike))
            else DEFAULT_FORMAT
        )
    check_format(algo)
    reader, close_reader = _make_reader(repository, algo, max_inflated_bytes)
    src = _open_source(source)
    try:
        run = _Indexer(src, algo, base_cache_bytes, max_inflated_bytes, reader)
        run.scan()
        run.resolve()
        if complete_to is not None:
            run.complete(complete_to)
        result = run.result()
        del run
    finally:
        src.close()
        close_reader()
    if idx_path is not None:
        result.write_idx(idx_path)
    return result
