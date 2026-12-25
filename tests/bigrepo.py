"""A repository of hundreds of megabytes that never exists in memory, and a loopback server that serves it.

``write_full`` streams a pack to a file: incompressible blobs of ``object_size`` (every third one an ``OFS_DELTA`` of the one
before it), then their tree, then a commit. ``write_increment`` streams the pack of a second commit, thin: new blobs plus
``REF_DELTA`` entries whose bases are blobs of the first commit and are not in the pack. Blob contents are a function of
``(seed, index)``, so a server can rebuild any blob it is asked for. Nothing here holds more than a couple of blobs.

``BigServer`` answers the protocol-v2 commands a clone, a fetch, a blobless clone with its blob fill, and a bundle clone
make, streaming files from disk; the client being measured runs in another process.
"""

from __future__ import annotations

import asyncio
import hashlib
import os
import struct
import zlib
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import BinaryIO

from aiohttp import web
from aiohttp.test_utils import TestServer
from conftest import FLUSH, _parse_pkts, _pkt
from packstream import _copy_delta, _ofs_encode, entry_header

BLOB, TREE, COMMIT, OFS_DELTA, REF_DELTA = 3, 2, 1, 6, 7
SIDEBAND_CHUNK = 65515


def blob_of(seed: int, index: int, size: int, delta_every: int = 3) -> bytes:
    """The content of blob ``index``: random bytes, or, for every ``delta_every``-th, the one before it and a line."""
    if delta_every and index % delta_every == delta_every - 1:
        return blob_of(seed, index - 1, size, delta_every) + b"delta %d\n" % index
    return hashlib.shake_256(b"%d:%d" % (seed, index)).digest(size)


def oid_of(kind: bytes, body: bytes) -> str:
    return hashlib.sha1(kind + b" %d\0" % len(body) + body).hexdigest()


class _Out:
    """A pack being written: every byte counts for the trailer, and the position says where the next entry starts."""

    def __init__(self, handle: BinaryIO, count: int) -> None:
        self.handle = handle
        self.digest = hashlib.sha1()
        self.pos = 0
        self.put(b"PACK" + struct.pack(">II", 2, count))

    def put(self, data: bytes) -> None:
        self.handle.write(data)
        self.digest.update(data)
        self.pos += len(data)

    def whole(self, kind: int, body: bytes) -> int:
        """A whole object; returns where it starts. Stored, not compressed: the blobs do not compress anyway."""
        here = self.pos
        self.put(entry_header(kind, len(body)) + zlib.compress(body, 0))
        return here

    def finish(self) -> None:
        self.handle.write(self.digest.digest())


def _tree(entries: dict[str, str]) -> bytes:
    return b"".join(
        b"100644 " + name.encode() + b"\0" + bytes.fromhex(oid)
        for name, oid in sorted(entries.items())
    )


def _commit(tree: str, parent: str | None, message: str) -> bytes:
    who = "T <t@example.com> 1300000000 +0000"
    lines = [f"tree {tree}"] + ([f"parent {parent}"] if parent else [])
    lines += [f"author {who}", f"committer {who}", "", message]
    return ("\n".join(lines) + "\n").encode()


@dataclass
class BigRepo:
    """What ``write_full`` made: its commit and tree, every file's blob, and how a blob is rebuilt."""

    seed: int
    object_size: int
    delta_every: int
    files: dict[str, str] = field(default_factory=dict)  # path -> blob oid
    indexes: dict[str, int] = field(default_factory=dict)  # blob oid -> index
    commit: str = ""
    tree: str = ""
    pack_bytes: int = 0
    objects: int = 0

    def content(self, oid: str) -> bytes:
        return blob_of(self.seed, self.indexes[oid], self.object_size, self.delta_every)


def write_full(
    path: Path | None,
    total_bytes: int,
    *,
    seed: int = 1,
    object_size: int = 1 << 18,
    delta_every: int = 3,
    prefix: bytes = b"",
    bundle_header: Callable[[BigRepo], bytes] | None = None,
) -> BigRepo:
    """Stream the pack of one commit with a tree of about ``total_bytes`` of blobs to ``path`` (``None``: write nothing).

    ``prefix`` is written first and is not part of the pack (a bundle's header); ``bundle_header`` is called with the
    finished repository's ids to make it, when the header has to name them: the file is then written in two passes.
    """
    ratio = (delta_every + 1) / delta_every if delta_every else 1
    count = max(3, int(total_bytes * ratio) // object_size)
    repo = BigRepo(seed, object_size, delta_every)
    for i in range(count):
        # a blob's id needs its body, so ids are made in a first pass over the same function the pack uses
        body = blob_of(seed, i, object_size, delta_every)
        oid = oid_of(b"blob", body)
        repo.files[f"f{i:05d}"] = oid
        repo.indexes[oid] = i
    tree = _tree(repo.files)
    repo.tree = oid_of(b"tree", tree)
    commit = _commit(repo.tree, None, "big")
    repo.commit = oid_of(b"commit", commit)
    repo.objects = count + 2
    if path is None:
        return repo  # only what the repository is: for a server that never sends this pack whole
    if bundle_header is not None:
        prefix = bundle_header(repo)
    with open(path, "wb") as handle:
        handle.write(prefix)
        out = _Out(handle, count + 2)
        starts: list[int] = []
        for i in range(count):
            if delta_every and i % delta_every == delta_every - 1:
                delta = _copy_delta(object_size, b"delta %d\n" % i)
                here = out.pos
                out.put(
                    entry_header(OFS_DELTA, len(delta))
                    + _ofs_encode(here - starts[i - 1])
                    + zlib.compress(delta, 0)
                )
                starts.append(here)
            else:
                starts.append(out.whole(BLOB, blob_of(seed, i, object_size, delta_every)))
        out.whole(TREE, tree)
        out.whole(COMMIT, commit)
        out.finish()
        repo.pack_bytes = out.pos + 20
    return repo


def write_meta(path: Path, repo: BigRepo, *, with_parent: str | None = None) -> None:
    """The pack a blobless clone gets: the tree and the commit, none of the blobs."""
    tree = _tree(repo.files)
    commit = _commit(repo.tree, with_parent, "big")
    with open(path, "wb") as handle:
        out = _Out(handle, 2)
        out.whole(TREE, tree)
        out.whole(COMMIT, commit)
        out.finish()


def write_blobs(path: Path, repo: BigRepo, oids: list[str]) -> None:
    """The pack of the blobs ``oids`` of ``repo`` (what a fetch by id returns)."""
    with open(path, "wb") as handle:
        out = _Out(handle, len(oids))
        for oid in oids:
            out.whole(BLOB, repo.content(oid))
        out.finish()


def write_increment(
    path: Path, parent: BigRepo, total_bytes: int, *, thin: int = 8, seed: int = 2
) -> BigRepo:
    """Stream the pack of a second commit on top of ``parent``: new blobs of about ``total_bytes``, and ``thin``
    ``REF_DELTA`` entries against blobs of ``parent`` that are not in the pack. Returns the new commit's description:
    ``files`` is every file of its tree and ``indexes`` only the blobs of the new pack."""
    size = parent.object_size
    count = max(1, total_bytes // size)
    repo = BigRepo(seed, size, 0, files=dict(parent.files))
    every = parent.delta_every
    by_index = {index: oid for oid, index in parent.indexes.items()}
    plain = [i for i in range(len(parent.files)) if not (every and i % every == every - 1)]
    bases = [(by_index[i], i) for i in plain[:thin]]
    for i in range(count):
        body = blob_of(seed, i, size, 0)
        oid = oid_of(b"blob", body)
        repo.files[f"g{i:05d}"] = oid
        repo.indexes[oid] = i
    thin_entries: list[tuple[str, str, bytes, bytes]] = []
    for n, (base_oid, base_index) in enumerate(bases):
        base = blob_of(parent.seed, base_index, size, parent.delta_every)
        tail = b"thin %d\n" % n
        body = base + tail
        oid = oid_of(b"blob", body)
        repo.files[f"h{n:05d}"] = oid
        thin_entries.append((oid, base_oid, base, tail))
    tree = _tree(repo.files)
    repo.tree = oid_of(b"tree", tree)
    commit = _commit(repo.tree, parent.commit, "increment")
    repo.commit = oid_of(b"commit", commit)
    repo.objects = count + len(thin_entries) + 2
    with open(path, "wb") as handle:
        out = _Out(handle, repo.objects)
        for i in range(count):
            out.whole(BLOB, blob_of(seed, i, size, 0))
        for _oid, base_oid, base, tail in thin_entries:
            delta = _copy_delta(len(base), tail)
            out.put(
                entry_header(REF_DELTA, len(delta))
                + bytes.fromhex(base_oid)
                + zlib.compress(delta, 0)
            )
        out.whole(TREE, tree)
        out.whole(COMMIT, commit)
        out.finish()
        repo.pack_bytes = out.pos + 20
    return repo


def bundle_header(repo: BigRepo, ref: str = "refs/heads/main") -> bytes:
    return b"# v2 git bundle\n" + f"{repo.commit} {ref}\n\n".encode()


# ----------------------------------------------------------------------------------------------------------------
# the server
# ----------------------------------------------------------------------------------------------------------------


@dataclass
class BigServer:
    """Serves one branch ``main`` whose tip is ``tip``; the packs are files.

    * a fetch that wants only blobs is answered with a pack built on the spot from ``blobs`` (a ``BigRepo``);
    * a fetch with filter ``blob:none`` gets ``meta``;
    * a fetch with ``have`` lines gets ``increment``;
    * any other fetch gets ``full``.
    ``bundle`` is served at ``/bundles/base`` and listed by ``bundle-uri`` when it is set.
    """

    tip: str
    full: Path
    meta: Path | None = None
    increment: Path | None = None
    blobs: BigRepo | None = None
    bundle: Path | None = None
    scratch: Path | None = None
    host: str = ""
    port: int = 0
    log: list[str] = field(default_factory=list)
    served: dict[str, int] = field(default_factory=dict)

    def url(self) -> str:
        return f"http://{self.host}:{self.port}/r.git"

    async def handle(self, request: web.Request) -> web.StreamResponse:
        if request.path == "/bundles/base" and self.bundle is not None:
            return await self._file(request, self.bundle, raw=True)
        body = await request.read()
        ctype = "application/x-git-upload-pack-advertisement"
        if request.path.endswith("/info/refs") and "version=2" not in request.headers.get(
            "Git-Protocol", ""
        ):
            caps = "symref=HEAD:refs/heads/main object-format=sha1 agent=git/big"
            out = _pkt(b"# service=git-upload-pack\n") + FLUSH
            out += _pkt(f"{self.tip} HEAD\0{caps}\n".encode())
            out += _pkt(f"{self.tip} refs/heads/main\n".encode())
            return web.Response(body=out + FLUSH, content_type=ctype)
        if request.path.endswith("/info/refs"):
            caps = _pkt(b"version 2\n") + _pkt(b"agent=git/big\n") + _pkt(b"ls-refs=unborn\n")
            caps += _pkt(b"fetch=shallow filter\n") + _pkt(b"object-format=sha1\n")
            if self.bundle is not None:
                caps += _pkt(b"bundle-uri\n")
            return web.Response(body=caps + FLUSH, content_type=ctype)
        lines = [p.decode(errors="replace").strip() for p in _parse_pkts(body) if p]
        command = next((ln[8:] for ln in lines if ln.startswith("command=")), "")
        self.log.append(command)
        if command == "ls-refs":
            out = _pkt(f"{self.tip} HEAD symref-target:refs/heads/main\n".encode())
            out += _pkt(f"{self.tip} refs/heads/main\n".encode())
            return web.Response(
                body=out + FLUSH, content_type="application/x-git-upload-pack-result"
            )
        if command == "bundle-uri":
            text = f"bundle.version=1\nbundle.mode=all\nbundle.base.uri=http://{self.host}:{self.port}/bundles/base\nbundle.base.creationToken=1\n"
            out = b"".join(_pkt(line.encode() + b"\n") for line in text.splitlines())
            return web.Response(body=out + FLUSH)
        wants = [ln[5:] for ln in lines if ln.startswith("want ")]
        haves = [ln for ln in lines if ln.startswith("have ")]
        blob_only = self.blobs is not None and all(w in self.blobs.indexes for w in wants)
        if blob_only:
            assert self.blobs is not None and self.scratch is not None
            pack = self.scratch / f"fill-{len(self.log)}.pack"
            await asyncio.to_thread(write_blobs, pack, self.blobs, wants)
            self.served["fill"] = self.served.get("fill", 0) + pack.stat().st_size
            try:
                return await self._file(request, pack)
            finally:
                pack.unlink(missing_ok=True)
        if "filter blob:none" in lines and self.meta is not None:
            self.served["meta"] = self.meta.stat().st_size
            return await self._file(request, self.meta)
        if haves and self.increment is not None:
            self.served["increment"] = self.increment.stat().st_size
            return await self._file(request, self.increment)
        self.served["full"] = self.full.stat().st_size
        return await self._file(request, self.full)

    async def _file(
        self, request: web.Request, path: Path, *, raw: bool = False
    ) -> web.StreamResponse:
        """The file as a ``packfile`` section (or, with ``raw``, as it is), streamed a few packets at a time."""
        resp = web.StreamResponse(
            headers={
                "Content-Type": "application/octet-stream"
                if raw
                else "application/x-git-upload-pack-result"
            }
        )
        await resp.prepare(request)
        try:
            if not raw:
                await resp.write(_pkt(b"packfile\n"))
            with open(path, "rb") as handle:  # noqa: ASYNC230 - a test fixture reading its own local file
                while chunk := handle.read(SIDEBAND_CHUNK * 8):
                    if raw:
                        await resp.write(chunk)
                    else:
                        await resp.write(
                            b"".join(
                                _pkt(b"\x01" + chunk[i : i + SIDEBAND_CHUNK])
                                for i in range(0, len(chunk), SIDEBAND_CHUNK)
                            )
                        )
            if not raw:
                await resp.write(FLUSH)
        except ConnectionError:
            pass
        return resp


async def start(server: BigServer) -> TestServer:
    app = web.Application()
    app.router.add_route("*", "/{tail:.*}", server.handle)
    test_server = TestServer(app)
    await test_server.start_server()
    server.host, server.port = str(test_server.host), test_server.port
    return test_server


def drop(path: Path) -> None:
    try:
        os.remove(path)
    except OSError:
        pass
