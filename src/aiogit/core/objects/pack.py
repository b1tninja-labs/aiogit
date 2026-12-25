"""Git pack file parser.

Implements parsing of git pack files (.pack) and pack indexes (.idx).
"""

from __future__ import annotations

import mmap
import struct
import sys
import zlib
from array import array
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Self

from ...errors import CorruptDataError, SizeLimitError
from ..repository.boundedread import check_size, read_bounded_bytes
from .format import hash_object, raw_len, read_object_format

# The most a pack index (``.idx``) file may hold before it is refused unread: 2 GiB is about 70 million objects of a
# SHA-1 repository, several times the largest repositories in use. Pack files themselves are not capped by default,
# because a pack of tens of gigabytes is legitimate; pass ``max_pack_bytes`` to :class:`PackFile` to bound one.
MAX_IDX_BYTES = 2 * 1024**3


# How much of a pack one inflate call is handed: a stream is read a chunk at a time, never from the entry to the end.
_CHUNK = 1 << 16

_OBJ_COMMIT = 1
_OBJ_TREE = 2
_OBJ_BLOB = 3
_OBJ_TAG = 4
_OBJ_OFS_DELTA = 6
_OBJ_REF_DELTA = 7
_TYPE_NAMES = {_OBJ_COMMIT: b"commit", _OBJ_TREE: b"tree", _OBJ_BLOB: b"blob", _OBJ_TAG: b"tag"}


def open_pack_bytes(path: Path, max_bytes: int | None = None) -> mmap.mmap | bytes:
    """The bytes of a pack file, mapped read-only (an empty file, or one that cannot be mapped, is read instead).

    A file over ``max_bytes`` is :class:`CorruptDataError` and is not mapped. The caller owns the map and closes it:
    on Windows a mapped file cannot be deleted, replaced or rewritten while it is mapped. See :class:`MappedPack`.
    """
    size = path.stat().st_size if max_bytes is None else check_size(path, max_bytes, what=path.name)
    if size == 0:
        return b""
    try:
        with path.open("rb") as handle:
            return mmap.mmap(handle.fileno(), 0, access=mmap.ACCESS_READ)
    except (OSError, ValueError):
        return path.read_bytes() if max_bytes is None else read_bounded_bytes(path, max_bytes)


class MappedPack:
    """A pack file mapped for as long as somebody holds it, and not a moment longer.

    ``with mapped as data:`` yields the pack's bytes (an ``mmap``; slicing it copies only the slice). The mapping
    is made when the first holder enters and closed when the last one leaves, so nested uses share one map and a
    method that returns leaves no map behind. A caller that reads many entries holds the pack around the loop;
    one that reads one entry does not bother, and pays about 40 microseconds to open and close it. :meth:`close`
    drops every hold at once.
    """

    def __init__(self, path: Path, max_bytes: int | None = None) -> None:
        self.path = path
        self.max_bytes = max_bytes
        self._data: mmap.mmap | bytes | None = None
        self._holds = 0

    def __enter__(self) -> mmap.mmap | bytes:
        if self._data is None:
            self._data = open_pack_bytes(self.path, self.max_bytes)
        self._holds += 1
        return self._data

    def __exit__(self, *exc: object) -> None:
        self._holds -= 1
        if self._holds <= 0:
            self.close()

    @property
    def held(self) -> bool:
        return self._holds > 0

    def close(self) -> None:
        data, self._data, self._holds = self._data, None, 0
        if isinstance(data, mmap.mmap):
            try:
                data.close()
            except BufferError:  # a slice of the map is still alive; it goes with the map
                pass

    def __del__(self) -> None:
        try:
            self.close()
        except Exception:
            pass


@dataclass
class RawEntry:
    """One entry of a pack as stored: for a delta, ``data`` is the delta and one of the base fields is set."""

    obj_type: int
    size: int
    offset: int
    data: bytes
    base_offset: int | None = None  # OBJ_OFS_DELTA: the absolute offset of the base entry
    base_oid: bytes | None = None  # OBJ_REF_DELTA: the raw name of the base object


def read_entry(
    data: Any, offset: int, algo: str, *, max_size: int | None = None, end: int | None = None
) -> RawEntry:
    """Read the entry at ``offset`` of the pack bytes ``data`` (an ``mmap`` or ``bytes``), inflating its payload.

    Nothing beyond the entry is copied. :class:`CorruptDataError` for an entry that is cut short, whose stream is
    corrupt, that inflates to other than the size it declares, or that declares more than its compressed bytes
    could hold; :class:`SizeLimitError` for one that declares more than ``max_size``. ``end`` bounds the bytes that
    may be read (default: all of ``data``).
    """
    limit = len(data) if end is None else end
    try:
        pos = offset
        byte = data[pos]
        pos += 1
        obj_type = (byte >> 4) & 0x07
        size = byte & 0x0F
        shift = 4
        while byte & 0x80:
            byte = data[pos]
            pos += 1
            size |= (byte & 0x7F) << shift
            shift += 7
        base_offset: int | None = None
        base_oid: bytes | None = None
        if obj_type == _OBJ_REF_DELTA:
            width = raw_len(algo)
            base_oid = bytes(data[pos : pos + width])
            if len(base_oid) != width:
                raise IndexError
            pos += width
        elif obj_type == _OBJ_OFS_DELTA:
            byte = data[pos]
            pos += 1
            back = byte & 0x7F
            while byte & 0x80:
                byte = data[pos]
                pos += 1
                back = ((back + 1) << 7) | (byte & 0x7F)
            base_offset = offset - back
    except IndexError:
        raise CorruptDataError(
            f"truncated pack: the entry at offset {offset} is cut short"
        ) from None
    remaining = limit - pos
    if size > remaining * 1100:
        raise CorruptDataError(
            f"the entry at offset {offset} declares {size} bytes but only "
            f"{remaining} compressed bytes remain"
        )
    if max_size is not None and size > max_size:
        raise SizeLimitError(
            f"the entry at offset {offset} declares {size} bytes, over the {max_size} allowed. "
            "hint: pass a larger max_inflated_bytes, or None"
        )
    decompressor = zlib.decompressobj()
    out = bytearray()
    at = pos
    # the first chunk is sized to the entry, so a stream that ends inside it leaves little behind as unused_data
    step = min(_CHUNK, size + (size >> 3) + 64)
    while True:
        chunk = data[at : min(at + step, limit)]
        if not chunk:
            raise CorruptDataError(f"truncated pack: the entry at offset {offset} is cut short")
        try:
            out += decompressor.decompress(chunk, size + 1 - len(out))
        except zlib.error as exc:
            raise CorruptDataError(f"corrupt deflate stream at offset {offset}: {exc}") from None
        if len(out) > size:
            raise CorruptDataError(
                f"the entry at offset {offset} inflates to more than the {size} bytes it declares"
            )
        if decompressor.eof:
            break
        at += len(chunk)
        step = _CHUNK
    return RawEntry(obj_type, size, offset, bytes(out), base_offset, base_oid)


@dataclass
class PackObject:
    """A single object in a pack file."""

    oid: str  # Object ID (hex: the repository's hash, SHA-1 or SHA-256)
    type: int  # Object type (1=commit, 2=tree, 3=blob, 4=tag, 6=ofs-delta, 7=ref-delta)
    size: int  # Uncompressed size
    offset: int  # Offset in pack file
    data: bytes | None = None  # Raw data (if parsed)


class _LazySeq(Sequence[Any]):
    """A read-only sequence computed from the index bytes on demand; equal to a list of the same items."""

    __slots__ = ("_count",)
    __hash__ = None  # type: ignore[assignment]

    def __init__(self, count: int) -> None:
        self._count = count

    def __len__(self) -> int:
        return self._count

    def _at(self, i: int) -> Any:
        raise NotImplementedError

    def __getitem__(self, key: Any) -> Any:
        if isinstance(key, slice):
            return [self._at(i) for i in range(*key.indices(self._count))]
        if key < 0:
            key += self._count
        if not 0 <= key < self._count:
            raise IndexError("pack index position out of range")
        return self._at(key)

    def __iter__(self) -> Iterator[Any]:
        for i in range(self._count):
            yield self._at(i)

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, (list, tuple, _LazySeq)):
            return NotImplemented
        return len(self) == len(other) and all(a == b for a, b in zip(self, other, strict=True))

    def __repr__(self) -> str:
        head = ", ".join(repr(self._at(i)) for i in range(min(3, self._count)))
        return f"<{type(self).__name__} of {self._count}: [{head}{', ...' if self._count > 3 else ''}]>"


class _Names(_LazySeq):
    """The object names of an index, as hex strings, read from the name table when asked for."""

    __slots__ = ("_index",)

    def __init__(self, index: PackIndex) -> None:
        super().__init__(index.num_objects)
        self._index = index

    def _at(self, i: int) -> str:
        return self._index._raw_name(i).hex()

    def __contains__(self, value: object) -> bool:
        return isinstance(value, str) and self._index.find(value) is not None

    def index(self, value: Any, start: int = 0, stop: int | None = None) -> int:
        found = self._index.find(value) if isinstance(value, str) else None
        end = self._count if stop is None else min(stop, self._count)
        if found is None or not start <= found < end:
            raise ValueError(f"{value!r} is not in the index")
        return found


class _Ints(_LazySeq):
    """Big-endian unsigned integers of one width laid end to end in the index."""

    __slots__ = ("_data", "_start", "_struct")

    def __init__(self, data: bytes, start: int, count: int, fmt: str) -> None:
        super().__init__(count)
        self._data = data
        self._start = start
        self._struct = struct.Struct(fmt)

    def _at(self, i: int) -> int:
        return int(self._struct.unpack_from(self._data, self._start + i * self._struct.size)[0])

    def __iter__(self) -> Iterator[int]:
        size = self._struct.size
        step = 1 << 16
        for first in range(0, self._count, step):
            take = min(step, self._count - first)
            begin = self._start + first * size
            for (value,) in self._struct.iter_unpack(self._data[begin : begin + take * size]):
                yield int(value)


class _Offsets(_Ints):
    """The pack offsets, with an entry whose top bit is set resolved through the table of 8-byte offsets."""

    __slots__ = ("_large",)

    def __init__(self, data: bytes, start: int, count: int, large: _Ints) -> None:
        super().__init__(data, start, count, ">I")
        self._large = large

    def _at(self, i: int) -> int:
        value = super()._at(i)
        return int(self._large._at(value & 0x7FFFFFFF)) if value & 0x80000000 else value

    def __iter__(self) -> Iterator[int]:
        for value in super().__iter__():
            yield int(self._large._at(value & 0x7FFFFFFF)) if value & 0x80000000 else value


class PackIndex:
    """Parse and query a git pack index file (.idx).

    ``algo`` is the repository's object format (names are 20 bytes for ``sha1``, 32 for ``sha256``); by default
    it is read from the config of the repository the index sits in (``<git dir>/objects/pack/``), else ``sha1``.

    A file over ``max_bytes`` (:data:`MAX_IDX_BYTES`, 2 GiB; ``None`` lifts it) is :class:`CorruptDataError` and is
    not read.

    Nothing is expanded when the index is loaded: a lookup goes through the fan-out table and a binary search of
    the name table, and :attr:`oids`, :attr:`crc32s`, :attr:`offsets` and :attr:`large_offsets` are read-only
    sequences that decode an item when it is asked for (they compare equal to a list of the same items, and
    ``oid in index.oids`` is a lookup, not a scan). Names are expected to be sorted, as git writes them; an index
    whose names do not agree with its fan-out table is searched by a table built from them instead.
    """

    def __init__(
        self, idx_path: Path, algo: str | None = None, *, max_bytes: int | None = MAX_IDX_BYTES
    ):
        self.idx_path = idx_path
        self.algo = algo or read_object_format(idx_path.parent.parent.parent)
        self._width = raw_len(self.algo)
        self._data = (
            idx_path.read_bytes()
            if max_bytes is None
            else read_bounded_bytes(idx_path, max_bytes, what=idx_path.name)
        )
        self._by_name: dict[bytes, int] | None = None
        self._parse()

    def _parse(self) -> None:
        """Parse the pack index file."""
        data = self._data
        # Check magic number: \377tOc
        if data[:4] != b"\377tOc":
            raise CorruptDataError("not a valid pack index file")
        if len(data) < 8 + 256 * 4 + 40:
            raise CorruptDataError(
                "truncated pack index: the header and fan-out table are cut short"
            )

        # Version (should be 2)
        version = struct.unpack(">I", data[4:8])[0]
        if version != 2:
            raise CorruptDataError(f"unsupported pack index version: {version}")

        # Fan-out table (256 entries, 4 bytes each), cumulative so it can only grow
        self.fanout = list(struct.unpack(">256I", data[8 : 8 + 256 * 4]))
        if any(a > b for a, b in zip(self.fanout, self.fanout[1:])):
            raise CorruptDataError("corrupt pack index: the fan-out table decreases")

        self.num_objects = self.fanout[255]

        # Names (one hash wide), CRC32s (4) and 4-byte offsets (4) per object, then the 8-byte large offsets and
        # a trailer of two hashes. A count the file is too short for is refused before anything is allocated for it.
        names_offset = 8 + 256 * 4
        crc_offset = names_offset + self.num_objects * self._width
        offset_offset = crc_offset + self.num_objects * 4
        large_start = offset_offset + self.num_objects * 4
        if large_start + 2 * self._width > len(data):
            raise CorruptDataError(
                f"truncated pack index: it claims {self.num_objects} objects but holds {len(data)} bytes"
            )
        self._names_offset = names_offset

        # An offset with the high bit set is an index into the table of 8-byte offsets after it.
        large_count = (len(data) - 2 * self._width - large_start) // 8
        self.large_offsets = _Ints(data, large_start, large_count, ">Q")
        self._check_large_slots(offset_offset, large_count)

        self.oids = _Names(self)
        self.crc32s = _Ints(data, crc_offset, self.num_objects, ">I")
        self.offsets = _Offsets(data, offset_offset, self.num_objects, self.large_offsets)
        self._ordered = self._agrees_with_fanout()

    def _check_large_slots(self, offset_offset: int, large_count: int) -> None:
        """Refuse an index whose offsets name a slot of the 8-byte table that is not there."""
        top = 0
        step = 1 << 20
        for first in range(0, self.num_objects, step):
            take = min(step, self.num_objects - first)
            begin = offset_offset + first * 4
            words = array("I")
            words.frombytes(self._data[begin : begin + take * 4])
            if sys.byteorder == "little":
                words.byteswap()
            top = max(top, max(words))
        if top >= 0x80000000 and top - 0x80000000 >= large_count:
            raise CorruptDataError("corrupt pack index: a large offset names a missing slot")

    def _agrees_with_fanout(self) -> bool:
        """Whether the first and last name of every fan-out bucket start with that bucket's byte."""
        low = 0
        for bucket, high in enumerate(self.fanout):
            if high > low and (
                self._raw_name(low)[0] != bucket or self._raw_name(high - 1)[0] != bucket
            ):
                return False
            low = high
        return True

    def _raw_name(self, position: int) -> bytes:
        start = self._names_offset + position * self._width
        return self._data[start : start + self._width]

    def find(self, oid: str) -> int | None:
        """The position of ``oid`` (a lowercase hex name) in the sorted name table, or ``None``."""
        width = self._width
        if len(oid) != 2 * width:
            return None
        try:
            raw = bytes.fromhex(oid)
        except ValueError:
            return None
        if raw.hex() != oid:
            return None
        if not self._ordered:
            if self._by_name is None:
                self._by_name = {self._raw_name(i): i for i in reversed(range(self.num_objects))}
            return self._by_name.get(raw)
        first = raw[0]
        low = self.fanout[first - 1] if first else 0
        high = self.fanout[first]
        data = self._data
        base = self._names_offset
        while low < high:
            mid = (low + high) >> 1
            start = base + mid * width
            name = data[start : start + width]
            if name < raw:
                low = mid + 1
            elif name > raw:
                high = mid
            else:
                return mid
        return None

    def __contains__(self, oid: object) -> bool:
        return isinstance(oid, str) and self.find(oid) is not None

    def get_oid(self, index: int) -> str:
        """Get object ID by index."""
        return self.oids[index]

    def get_offset(self, oid: str) -> int | None:
        """Get pack file offset for an object ID."""
        position = self.find(oid)
        return None if position is None else self.offsets[position]

    def get_crc32(self, oid: str) -> int | None:
        """The CRC-32 the index records for ``oid``'s entry, or ``None`` when ``oid`` is not in the index."""
        position = self.find(oid)
        return None if position is None else self.crc32s[position]

    def __len__(self) -> int:
        return self.num_objects


class PackFile:
    """Parse a git pack file (.pack).

    The pack is mapped while an object is read, not read whole: only the pages an entry sits in come into memory,
    so a pack of tens of gigabytes is opened at once and one object costs that object. It is not capped unless
    ``max_pack_bytes`` is given (:class:`CorruptDataError` for a larger file, which is then not mapped); the index
    beside it is capped by ``max_idx_bytes`` as in :class:`PackIndex`.

    Between calls nothing is mapped, so the file can be deleted or replaced at any time (a mapped file cannot be on
    Windows). To read many objects without mapping the pack for each, hold it: ``with PackFile(path) as pack:``
    keeps one map until the block ends, and :meth:`close` releases it early.
    """

    # Object types
    OBJ_COMMIT = 1
    OBJ_TREE = 2
    OBJ_BLOB = 3
    OBJ_TAG = 4
    OBJ_OFS_DELTA = 6
    OBJ_REF_DELTA = 7

    def __init__(
        self,
        pack_path: Path,
        idx_path: Path | None = None,
        algo: str | None = None,
        *,
        max_pack_bytes: int | None = None,
        max_idx_bytes: int | None = MAX_IDX_BYTES,
    ):
        self.pack_path = pack_path
        self.algo = algo or read_object_format(pack_path.parent.parent.parent)
        self.idx_path = idx_path or pack_path.with_suffix(".idx")
        self._mapped = MappedPack(pack_path, max_pack_bytes)

        # Parse header
        with self._mapped as data:
            self._parse_header(data)

        # Parse index if available
        self.index = (
            PackIndex(self.idx_path, self.algo, max_bytes=max_idx_bytes)
            if self.idx_path.exists()
            else None
        )

    def __enter__(self) -> Self:
        self._mapped.__enter__()
        return self

    def __exit__(self, *exc: object) -> None:
        self._mapped.__exit__(*exc)

    def close(self) -> None:
        """Release the map a ``with`` block or an earlier hold keeps. There is nothing else to close."""
        self._mapped.close()

    def _parse_header(self, data: Any) -> None:
        """Parse pack file header."""
        if data[:4] != b"PACK":
            raise CorruptDataError("not a valid pack file")

        if len(data) < 12:
            raise CorruptDataError("truncated pack: the header is cut short")
        self.version = struct.unpack(">I", data[4:8])[0]
        self.num_objects = struct.unpack(">I", data[8:12])[0]

    def _read_size(self, data: bytes, offset: int) -> tuple[int, int]:
        """Read variable-length size encoding.

        Returns (size, new_offset).
        """
        size = 0
        shift = 0
        while True:
            byte = data[offset]
            offset += 1
            size |= (byte & 0x7F) << shift
            if not (byte & 0x80):
                break
            shift += 7
        return size, offset

    def _inflate(self, data: bytes) -> bytes:
        """Decompress deflated data."""
        return zlib.decompress(data)

    def read_object(self, offset: int) -> PackObject | None:
        """Read a single object at the given offset."""
        with self._mapped as data:
            if offset < 0 or offset >= len(data):
                return None
            entry = read_entry(data, offset, self.algo)

        if entry.obj_type in _TYPE_NAMES:
            oid = hash_object(self.algo, _TYPE_NAMES[entry.obj_type], entry.data).hex()
        else:
            # Delta objects - we'd need to reconstruct to get OID
            oid = ""

        return PackObject(
            oid=oid,
            type=entry.obj_type,
            size=entry.size,
            offset=offset,
            data=entry.data,
        )

    def get_object(self, oid: str) -> PackObject | None:
        """Get object by OID using index."""
        if not self.index:
            return None

        offset = self.index.get_offset(oid)
        if offset is None:
            return None

        return self.read_object(offset)
