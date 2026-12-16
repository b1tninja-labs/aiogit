"""Benchmark _walk_pack_entries / ObjectSet.from_packs on a large pack.

Builds a synthetic pack with many entries (each a small zlib-compressed
blob) and times the walk plus a full from_packs resolution pass. Used to
check the O(n^2) decompression behaviour in _read_deflated.
"""

from __future__ import annotations

import hashlib
import struct
import sys
import time
import zlib

sys.path.insert(0, "src")

from aiogit.core.repository.fetch import (  # noqa: E402
    ObjectSet,
    _walk_pack_entries,
)


def _varint(value: int) -> bytes:
    """Encode a git pack size varint (base-128, high bit = more)."""
    out = bytearray()
    while True:
        b = value & 0x7F
        value >>= 7
        if value:
            b |= 0x80
        out.append(b)
        if not value:
            return bytes(out)


def build_pack(num_entries: int, payload_size: int = 200) -> bytes:
    """Build a v2 pack of num_entries blob entries, each payload_size bytes."""
    body_parts = []
    for i in range(num_entries):
        # Varying payloads so the compressions are not identical.
        body_parts.append(
            b"blob " + str(payload_size).encode() + b"\x00" +
            bytes((i * 7 + j) & 0xFF for j in range(payload_size))
        )

    entries = []
    for i, body in enumerate(body_parts):
        # Blob type = 3; the size varint starts in the header byte's low
        # 4 bits with the high continuation bit set (size > 15).
        size = payload_size
        low = size & 0x0F
        size >>= 4
        header = bytes([(3 << 4) | low | 0x80])
        entries.append(header + _varint(size) + zlib.compress(body))

    data = b"".join(entries)
    out = b"PACK" + struct.pack(">II", 2, num_entries) + data
    checksum = hashlib.sha1(out).digest()
    return out + checksum


def main() -> None:
    for num in (500, 2000, 8000):
        pack = build_pack(num)
        size_mb = len(pack) / 1e6

        t0 = time.perf_counter()
        entries = _walk_pack_entries(pack)
        t1 = time.perf_counter()

        set_ = ObjectSet.from_packs([pack])
        t2 = time.perf_counter()

        print(
            f"entries={num:5d} pack={size_mb:6.2f} MB  "
            f"walk={t1 - t0:7.3f}s  from_packs={t2 - t1:7.3f}s  "
            f"resolved={len(set_.resolved)}"
        )


if __name__ == "__main__":
    main()