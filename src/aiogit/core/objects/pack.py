"""Git pack file parser.

Implements parsing of git pack files (.pack) and pack indexes (.idx).
"""

from __future__ import annotations

import struct
import zlib
from dataclasses import dataclass
from pathlib import Path

from ...errors import CorruptDataError
from ..repository.boundedread import read_bounded_bytes
from .format import hash_object, raw_len, read_object_format

# The most a pack index (``.idx``) file may hold before it is refused unread: 2 GiB is about 70 million objects of a
# SHA-1 repository, several times the largest repositories in use. Pack files themselves are not capped by default,
# because a pack of tens of gigabytes is legitimate; pass ``max_pack_bytes`` to :class:`PackFile` to bound one.
MAX_IDX_BYTES = 2 * 1024**3


@dataclass
class PackObject:
    """A single object in a pack file."""

    oid: str  # Object ID (hex: the repository's hash, SHA-1 or SHA-256)
    type: int  # Object type (1=commit, 2=tree, 3=blob, 4=tag, 6=ofs-delta, 7=ref-delta)
    size: int  # Uncompressed size
    offset: int  # Offset in pack file
    data: bytes | None = None  # Raw data (if parsed)


class PackIndex:
    """Parse and query a git pack index file (.idx).

    ``algo`` is the repository's object format (names are 20 bytes for ``sha1``, 32 for ``sha256``); by default
    it is read from the config of the repository the index sits in (``<git dir>/objects/pack/``), else ``sha1``.

    A file over ``max_bytes`` (:data:`MAX_IDX_BYTES`, 2 GiB; ``None`` lifts it) is :class:`CorruptDataError` and is
    not read.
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
        self._parse()

    def _parse(self):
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

        self.oids = [
            data[names_offset + i * self._width : names_offset + (i + 1) * self._width].hex()
            for i in range(self.num_objects)
        ]
        self.crc32s = list(struct.unpack_from(f">{self.num_objects}I", data, crc_offset))
        raw_offsets = struct.unpack_from(f">{self.num_objects}I", data, offset_offset)

        # An offset with the high bit set is an index into the table of 8-byte offsets after it.
        large_count = (len(data) - 2 * self._width - large_start) // 8
        self.large_offsets = list(struct.unpack_from(f">{large_count}Q", data, large_start))
        self.offsets = []
        for value in raw_offsets:
            if value & 0x80000000:
                slot = value & 0x7FFFFFFF
                if slot >= large_count:
                    raise CorruptDataError(
                        "corrupt pack index: a large offset names a missing slot"
                    )
                self.offsets.append(self.large_offsets[slot])
            else:
                self.offsets.append(value)

    def get_oid(self, index: int) -> str:
        """Get object ID by index."""
        return self.oids[index]

    def get_offset(self, oid: str) -> int | None:
        """Get pack file offset for an object ID."""
        try:
            return self.offsets[self.oids.index(oid)]
        except ValueError:
            return None

    def __len__(self):
        return self.num_objects


class PackFile:
    """Parse a git pack file (.pack).

    The pack is read whole and is not capped unless ``max_pack_bytes`` is given (:class:`CorruptDataError` for a
    larger file, which is then not read); the index beside it is capped by ``max_idx_bytes`` as in :class:`PackIndex`.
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
        self._data = (
            pack_path.read_bytes()
            if max_pack_bytes is None
            else read_bounded_bytes(pack_path, max_pack_bytes, what=pack_path.name)
        )

        # Parse header
        self._parse_header()

        # Parse index if available
        self.index = (
            PackIndex(self.idx_path, self.algo, max_bytes=max_idx_bytes)
            if self.idx_path.exists()
            else None
        )

    def _parse_header(self):
        """Parse pack file header."""
        if self._data[:4] != b"PACK":
            raise CorruptDataError("not a valid pack file")

        if len(self._data) < 12:
            raise CorruptDataError("truncated pack: the header is cut short")
        self.version = struct.unpack(">I", self._data[4:8])[0]
        self.num_objects = struct.unpack(">I", self._data[8:12])[0]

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
        if offset < 0 or offset >= len(self._data):
            return None

        try:
            pos = offset

            # Read type and size
            byte = self._data[pos]
            pos += 1

            obj_type = (byte >> 4) & 0x07
            size = byte & 0x0F
            shift = 4

            # Continue reading size if MSB is set (least significant group first)
            while byte & 0x80:
                byte = self._data[pos]
                pos += 1
                size |= (byte & 0x7F) << shift
                shift += 7

            # For delta objects, read base object reference
            if obj_type == self.OBJ_REF_DELTA:
                # Skip the base OID - we don't use it yet
                pos += raw_len(self.algo)
            elif obj_type == self.OBJ_OFS_DELTA:
                # Read negative offset
                byte = self._data[pos]
                pos += 1
                base_offset = byte & 0x7F
                while byte & 0x80:
                    byte = self._data[pos]
                    pos += 1
                    base_offset = ((base_offset + 1) << 7) | (byte & 0x7F)
                base_offset = offset - base_offset
        except IndexError:
            raise CorruptDataError(
                f"truncated pack: the entry at offset {offset} is cut short"
            ) from None

        # Read compressed data, never more than the entry's header says it holds
        decompressor = zlib.decompressobj()
        compressed_data = self._data[pos:]
        if size > len(compressed_data) * 1100:
            raise CorruptDataError(
                f"the entry at offset {offset} declares {size} bytes but only "
                f"{len(compressed_data)} compressed bytes remain"
            )
        try:
            data = decompressor.decompress(compressed_data, size + 1)
        except zlib.error as exc:
            raise CorruptDataError(f"corrupt deflate stream at offset {offset}: {exc}") from None
        if len(data) > size:
            raise CorruptDataError(
                f"the entry at offset {offset} inflates to more than the {size} bytes it declares"
            )
        if not decompressor.eof:
            raise CorruptDataError(f"truncated pack: the entry at offset {offset} is cut short")
        consumed = len(compressed_data) - len(decompressor.unused_data)
        pos += consumed

        # Compute OID
        type_names = {
            self.OBJ_COMMIT: b"commit",
            self.OBJ_TREE: b"tree",
            self.OBJ_BLOB: b"blob",
            self.OBJ_TAG: b"tag",
        }

        if obj_type in type_names:
            type_name = type_names[obj_type]
            oid = hash_object(self.algo, type_name, data).hex()
        else:
            # Delta objects - we'd need to reconstruct to get OID
            oid = ""

        return PackObject(
            oid=oid,
            type=obj_type,
            size=size,
            offset=offset,
            data=data,
        )

    def get_object(self, oid: str) -> PackObject | None:
        """Get object by OID using index."""
        if not self.index:
            return None

        offset = self.index.get_offset(oid)
        if offset is None:
            return None

        return self.read_object(offset)
