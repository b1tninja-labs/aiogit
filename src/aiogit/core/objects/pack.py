"""Git pack file parser.

Implements parsing of git pack files (.pack) and pack indexes (.idx).
"""

from __future__ import annotations

import struct
import zlib
from dataclasses import dataclass
from pathlib import Path

from ...errors import CorruptDataError
from .format import hash_object, raw_len, read_object_format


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
    """

    def __init__(self, idx_path: Path, algo: str | None = None):
        self.idx_path = idx_path
        self.algo = algo or read_object_format(idx_path.parent.parent.parent)
        self._width = raw_len(self.algo)
        self._data = idx_path.read_bytes()
        self._parse()

    def _parse(self):
        """Parse the pack index file."""
        # Check magic number: \377tOc
        if self._data[:4] != b"\377tOc":
            raise CorruptDataError("not a valid pack index file")

        # Version (should be 2)
        version = struct.unpack(">I", self._data[4:8])[0]
        if version != 2:
            raise CorruptDataError(f"unsupported pack index version: {version}")

        # Fan-out table (256 entries, 4 bytes each)
        self.fanout = []
        for i in range(256):
            offset = 8 + i * 4
            count = struct.unpack(">I", self._data[offset : offset + 4])[0]
            self.fanout.append(count)

        self.num_objects = self.fanout[255]

        # Object names (raw object ids)
        self.oids = []
        names_offset = 8 + 256 * 4
        for i in range(self.num_objects):
            offset = names_offset + i * self._width
            oid_bytes = self._data[offset : offset + self._width]
            self.oids.append(oid_bytes.hex())

        # CRC32 table
        self.crc32s = []
        crc_offset = names_offset + self.num_objects * self._width
        for i in range(self.num_objects):
            offset = crc_offset + i * 4
            crc = struct.unpack(">I", self._data[offset : offset + 4])[0]
            self.crc32s.append(crc)

        # Offset table (4-byte offsets)
        self.offsets = []
        offset_offset = crc_offset + self.num_objects * 4

        for i in range(self.num_objects):
            offset = offset_offset + i * 4
            offset_val = struct.unpack(">I", self._data[offset : offset + 4])[0]

            # Check if this is a large offset (MSB set)
            if offset_val & 0x80000000:
                # Large offset - index into large offset table
                pass  # Will be read from large_offsets table below
            else:
                self.offsets.append(offset_val)

        # Large offset table (8-byte offsets)
        self.large_offsets = []
        if self.num_objects > 0 and (
            self.offsets and max(self.offsets) & 0x80000000 or self.offsets[-1] & 0x80000000
        ):
            large_offset_start = offset_offset + self.num_objects * 4
            # Read until we run out or hit the trailer
            for i in range(self.num_objects - len(self.offsets)):
                offset = large_offset_start + i * 8
                if offset + 8 > len(self._data) - 2 * self._width:  # Leave room for trailer
                    break
                large_offset = struct.unpack(">Q", self._data[offset : offset + 8])[0]
                self.large_offsets.append(large_offset)

    def get_oid(self, index: int) -> str:
        """Get object ID by index."""
        return self.oids[index]

    def get_offset(self, oid: str) -> int | None:
        """Get pack file offset for an object ID."""
        try:
            idx = self.oids.index(oid)
            if idx < len(self.offsets):
                return self.offsets[idx]
            elif self.large_offsets:
                return self.large_offsets[idx - len(self.offsets)]
        except ValueError:
            pass
        return None

    def __len__(self):
        return self.num_objects


class PackFile:
    """Parse a git pack file (.pack)."""

    # Object types
    OBJ_COMMIT = 1
    OBJ_TREE = 2
    OBJ_BLOB = 3
    OBJ_TAG = 4
    OBJ_OFS_DELTA = 6
    OBJ_REF_DELTA = 7

    def __init__(self, pack_path: Path, idx_path: Path | None = None, algo: str | None = None):
        self.pack_path = pack_path
        self.algo = algo or read_object_format(pack_path.parent.parent.parent)
        self.idx_path = idx_path or pack_path.with_suffix(".idx")
        self._data = pack_path.read_bytes()

        # Parse header
        self._parse_header()

        # Parse index if available
        self.index = PackIndex(self.idx_path, self.algo) if self.idx_path.exists() else None

    def _parse_header(self):
        """Parse pack file header."""
        if self._data[:4] != b"PACK":
            raise CorruptDataError("not a valid pack file")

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
        if offset >= len(self._data):
            return None

        pos = offset

        # Read type and size
        byte = self._data[pos]
        pos += 1

        obj_type = (byte >> 4) & 0x07
        size = byte & 0x0F

        # Continue reading size if MSB is set
        while byte & 0x80:
            byte = self._data[pos]
            pos += 1
            size = (size << 7) | (byte & 0x7F)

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

        # Read compressed data
        decompressor = zlib.decompressobj()
        compressed_data = self._data[pos:]
        data = decompressor.decompress(compressed_data)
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
