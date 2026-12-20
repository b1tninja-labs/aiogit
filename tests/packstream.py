"""Synthetic packs of many shapes for the streaming indexer's tests, built without git and without the network.

:class:`PackBuilder` makes a pack in memory (plain objects, ``OFS_DELTA`` and ``REF_DELTA`` entries, thin entries
whose base is left out, duplicates, either hash). :func:`write_big_pack` streams a pack of hundreds of megabytes to a
file without ever holding it, for the memory test.
"""

from __future__ import annotations

import hashlib
import os
import struct
import zlib
from pathlib import Path

from conftest import BLOB, COMMIT, OFS_DELTA, REF_DELTA, TAG, TREE, _make_delta, _ofs_encode

KIND_NAMES = {COMMIT: b"commit", TREE: b"tree", BLOB: b"blob", TAG: b"tag"}


def entry_header(kind: int, size: int) -> bytes:
    first = (kind << 4) | (size & 0x0F)
    size >>= 4
    out = bytearray()
    while size:
        out.append(first | 0x80)
        first = size & 0x7F
        size >>= 7
    out.append(first)
    return bytes(out)


def oid_of(kind: int, body: bytes, algo: str = "sha1") -> str:
    return hashlib.new(algo, KIND_NAMES[kind] + b" %d\0" % len(body) + body).hexdigest()


class PackBuilder:
    """Appends entries and seals them into a pack; every ``add`` returns the hex name of the object it stores."""

    def __init__(self, algo: str = "sha1", level: int = 6) -> None:
        self.algo = algo
        self.level = level
        self.body = bytearray()
        self.count = 0
        self.offsets: dict[str, int] = {}
        self.kinds: dict[str, int] = {}
        self.data: dict[str, bytes] = {}

    def _put(self, header: bytes, payload: bytes, oid: str, kind: int, data: bytes) -> str:
        self.offsets[oid] = 12 + len(self.body)
        self.body += header + zlib.compress(payload, self.level)
        self.kinds[oid] = kind
        self.data[oid] = data
        self.count += 1
        return oid

    def add(self, data: bytes, kind: int = BLOB) -> str:
        return self._put(
            entry_header(kind, len(data)), data, oid_of(kind, data, self.algo), kind, data
        )

    def ofs(self, base: str, target: bytes) -> str:
        """An ``OFS_DELTA`` of ``target`` against the earlier entry ``base``."""
        delta = _make_delta(self.data[base], target)
        kind = self.kinds[base]
        here = 12 + len(self.body)
        header = entry_header(OFS_DELTA, len(delta)) + _ofs_encode(here - self.offsets[base])
        return self._put(header, delta, oid_of(kind, target, self.algo), kind, target)

    def ref(
        self, base: str, target: bytes, *, base_data: bytes | None = None, kind: int = BLOB
    ) -> str:
        """A ``REF_DELTA`` of ``target`` against ``base``: in the pack (earlier or later), or outside it
        when ``base_data`` gives the base's bytes (a thin pack)."""
        known = base_data if base_data is not None else self.data[base]
        delta = _make_delta(known, target)
        kind = self.kinds.get(base, kind)
        header = entry_header(REF_DELTA, len(delta)) + bytes.fromhex(base)
        return self._put(header, delta, oid_of(kind, target, self.algo), kind, target)

    def seal(self) -> bytes:
        out = b"PACK" + struct.pack(">II", 2, self.count) + bytes(self.body)
        return out + hashlib.new(self.algo, out).digest()


def seal(entries: list[bytes], algo: str = "sha1", count: int | None = None) -> bytes:
    """A pack of already-encoded entries with a correct trailer."""
    head = b"PACK" + struct.pack(">II", 2, len(entries) if count is None else count)
    out = head + b"".join(entries)
    return out + hashlib.new(algo, out).digest()


def reseal(pack: bytes, algo: str = "sha1") -> bytes:
    """``pack`` with its trailer recomputed over whatever it now holds."""
    width = hashlib.new(algo).digest_size
    body = pack[:-width] if len(pack) > width else b""
    return body + hashlib.new(algo, body).digest()


# ----------------------------------------------------------------------------------------------------------------
# shapes
# ----------------------------------------------------------------------------------------------------------------


def _text(i: int, n: int = 400) -> bytes:
    return b"".join(b"object %d line %d of some repeated text\n" % (i, j) for j in range(n))


def plain(algo: str = "sha1") -> bytes:
    b = PackBuilder(algo)
    b.add(b"hello\n")
    b.add(b"tree-ish body", TREE)
    b.add(b"commit-ish body", COMMIT)
    b.add(b"tag-ish body", TAG)
    for i in range(30):
        b.add(_text(i, 20 + i))
    return b.seal()


def ofs_chain(algo: str = "sha1", depth: int = 60) -> bytes:
    b = PackBuilder(algo)
    last = b.add(_text(0))
    text = _text(0)
    for i in range(depth):
        text = text + b"edit %d\n" % i
        last = b.ofs(last, text)
    return b.seal()


def ofs_tree(algo: str = "sha1", width: int = 40, depth: int = 5) -> bytes:
    """A base with ``width`` children, each with a chain below it: a wide and deep tree of deltas."""
    b = PackBuilder(algo)
    root = b.add(_text(1))
    for w in range(width):
        text = _text(1) + b"branch %d\n" % w
        node = b.ofs(root, text)
        for d in range(depth):
            text += b"depth %d\n" % d
            node = b.ofs(node, text)
    return b.seal()


def ref_deltas(algo: str = "sha1") -> bytes:
    """REF_DELTA entries whose base comes before them, after them, and is itself a REF_DELTA."""
    b = PackBuilder(algo)
    base_text = _text(2)
    late = oid_of(BLOB, base_text + b"later\n", algo)
    first = b.add(base_text)
    # a delta against an object stored further down the pack
    b.data[late] = base_text + b"later\n"
    b.kinds[late] = BLOB
    b.ref(late, base_text + b"later\nandmore\n")
    b.ref(first, base_text + b"x\n")
    assert b.add(base_text + b"later\n") == late
    chained = b.ref(first, base_text + b"y\n")
    b.ref(chained, base_text + b"y\nz\n")
    return b.seal()


def mixed(algo: str = "sha1") -> bytes:
    b = PackBuilder(algo)
    a = b.add(_text(3))
    other = b.add(_text(4), TREE)
    b.add(b"small\n")
    x = b.ofs(a, _text(3) + b"1\n")
    b.ref(x, _text(3) + b"1\n2\n")
    y = b.ref(other, _text(4) + b"t\n")
    b.ofs(y, _text(4) + b"t\nu\n")
    b.add(_text(5), COMMIT)
    return b.seal()


def duplicates(algo: str = "sha1") -> bytes:
    """The same object stored twice, and a delta against each copy."""
    b = PackBuilder(algo)
    one = b.add(_text(6))
    b.ofs(one, _text(6) + b"a\n")
    two = b.add(_text(6))
    assert one == two
    b.ofs(two, _text(6) + b"b\n")
    return b.seal()


def many_small(count: int, algo: str = "sha1") -> bytes:
    b = PackBuilder(algo, level=1)
    for i in range(count):
        b.add(b"blob number %d\n" % i)
    return b.seal()


def thin(algo: str = "sha1") -> tuple[bytes, bytes]:
    """``(base pack, thin pack)``: the second holds a REF_DELTA whose base is only in the first, a chain from it,
    and a delta of a delta."""
    base = PackBuilder(algo)
    base_text = _text(7, 200)
    base_oid = base.add(base_text)
    base.add(b"unrelated\n")
    other_text = _text(8, 100)
    other_oid = base.add(other_text)
    t = PackBuilder(algo)
    d1 = t.ref(base_oid, base_text + b"new 1\n", base_data=base_text)
    t.ofs(d1, base_text + b"new 1\nnew 2\n")
    t.ref(d1, base_text + b"new 1\nnew 3\n")
    t.ref(other_oid, other_text + b"other\n", base_data=other_text)
    t.add(b"whole object in the thin pack\n")
    return base.seal(), t.seal()


# ----------------------------------------------------------------------------------------------------------------
# a pack too big to hold
# ----------------------------------------------------------------------------------------------------------------


def _copy_delta(base_len: int, tail: bytes) -> bytes:
    """A delta that copies all of a base (up to 16 MiB) and appends ``tail`` (up to 127 bytes)."""

    def varint(value: int) -> bytes:
        out = bytearray()
        while True:
            byte = value & 0x7F
            value >>= 7
            out.append(byte | 0x80 if value else byte)
            if not value:
                return bytes(out)

    flags, operands = 0x80, bytearray()
    for bit, shift in ((0x10, 0), (0x20, 8), (0x40, 16)):
        part = (base_len >> shift) & 0xFF
        if part:
            flags |= bit
            operands.append(part)
    return (
        varint(base_len)
        + varint(base_len + len(tail))
        + bytes([flags])
        + bytes(operands)
        + bytes([len(tail)])
        + tail
    )


def write_big_pack(path: Path, total_bytes: int, object_size: int = 1 << 18) -> int:
    """Stream a pack of about ``total_bytes`` to ``path``: random (incompressible) blobs of ``object_size``, every
    third one an ``OFS_DELTA`` that copies the one before it and adds a line. Returns the number of objects.
    Memory use is a few object sizes, whatever ``total_bytes`` is."""
    count = max(3, total_bytes * 3 // 2 // object_size)  # a third of the entries are small deltas
    digest = hashlib.sha1()
    pos = 0
    with path.open("wb") as out:

        def put(data: bytes) -> None:
            nonlocal pos
            out.write(data)
            digest.update(data)
            pos += len(data)

        put(b"PACK" + struct.pack(">II", 2, count))
        last_plain = -1
        last_size = 0
        for i in range(count):
            here = pos
            if i % 3 == 2 and last_plain >= 0:
                tail = b"delta %d\n" % i
                delta = _copy_delta(last_size, tail)
                put(
                    entry_header(OFS_DELTA, len(delta))
                    + _ofs_encode(here - last_plain)
                    + zlib.compress(delta, 1)
                )
            else:
                blob = os.urandom(object_size)
                put(entry_header(BLOB, len(blob)) + zlib.compress(blob, 1))
                last_plain, last_size = here, len(blob)
        out.write(digest.digest())
    return count
