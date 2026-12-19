"""Builds tiny real packs in memory, so a loopback test can clone something git-shaped."""

from __future__ import annotations

import hashlib
import struct
import zlib

_TYPES = {"commit": 1, "tree": 2, "blob": 3}


def oid_of(kind: str, data: bytes) -> str:
    return hashlib.sha1(f"{kind} {len(data)}".encode() + b"\0" + data).hexdigest()


def pack_of(objects: list[tuple[str, bytes]]) -> bytes:
    body = b"PACK" + struct.pack(">II", 2, len(objects))
    for kind, data in objects:
        size = len(data)
        first = (_TYPES[kind] << 4) | (size & 0x0F)
        size >>= 4
        header = bytearray()
        while size:
            header.append(first | 0x80)
            first = size & 0x7F
            size >>= 7
        header.append(first)
        body += bytes(header) + zlib.compress(data)
    return body + hashlib.sha1(body).digest()


class Repo:
    """One commit whose tree names two files; ``first`` and ``second`` are the blob contents."""

    def __init__(self, first: bytes = b"hello\n" * 40, second: bytes = b"world\n" * 40) -> None:
        self.first, self.second = first, second
        self.first_oid = oid_of("blob", first)
        self.second_oid = oid_of("blob", second)
        entries = [("a.txt", self.first_oid), ("b.txt", self.second_oid)]
        tree = b"".join(f"100644 {n}".encode() + b"\0" + bytes.fromhex(o) for n, o in entries)
        self.tree_oid = oid_of("tree", tree)
        commit = (
            f"tree {self.tree_oid}\nauthor t <t@example.invalid> 0 +0000\n"
            f"committer t <t@example.invalid> 0 +0000\n\nm\n"
        ).encode()
        self.commit_oid = oid_of("commit", commit)
        self._objects = {
            "commit": commit,
            "tree": tree,
        }

    def pack_without_second_blob(self) -> bytes:
        return pack_of(
            [
                ("commit", self._objects["commit"]),
                ("tree", self._objects["tree"]),
                ("blob", self.first),
            ]
        )

    def pack_of_second_blob(self) -> bytes:
        return pack_of([("blob", self.second)])
