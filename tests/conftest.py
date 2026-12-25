"""Shared test setup: no real host by default, and a loopback git server for the tests that need a remote.

* ``@pytest.mark.network`` marks a test that needs a real host. ``pytest`` skips those unless ``--network``
  is given, and every other test runs with non-loopback name resolution and connections refused, so a test
  that reaches for the Internet by mistake fails loudly instead of passing on whatever the network says.
* ``git_server`` serves a few tiny, real git repositories over the smart HTTP protocol (v2 advertisement,
  ``ls-refs``, ``fetch`` with ``shallow`` and ``filter``, plus the v1 advertisement ``ls_remote`` reads).
  Objects are built here with ``hashlib`` and ``zlib`` and packed by a minimal pack writer, so the fixture
  needs neither git nor the aiogit code it is testing. ``tests/test_offline_fixture.py`` cross-checks the
  packs against the real git binary when there is one.
"""

from __future__ import annotations

import asyncio
import hashlib
import re
import socket
import struct
import zlib
from collections.abc import AsyncIterator, Iterable
from dataclasses import dataclass, field

import pytest
import pytest_asyncio
from aiohttp import web
from aiohttp.test_utils import TestServer

# --------------------------------------------------------------------------
# --network and the offline guard
# --------------------------------------------------------------------------


def pytest_addoption(parser: pytest.Parser) -> None:
    parser.addoption(
        "--network",
        action="store_true",
        default=False,
        help="also run tests marked 'network', which contact real hosts",
    )


def pytest_configure(config: pytest.Config) -> None:
    config.addinivalue_line(
        "markers", "network: needs a real host; skipped unless --network is given"
    )


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    if config.getoption("--network"):
        return
    skip = pytest.mark.skip(reason="contacts a real host; pass --network to run it")
    for item in items:
        if "network" in item.keywords:
            item.add_marker(skip)


_LOOPBACK_NAMES = {"localhost", "127.0.0.1", "::1", ""}


def _is_loopback(host: object) -> bool:
    if host is None:
        return True
    if isinstance(host, bytes):
        host = host.decode(errors="replace")
    if not isinstance(host, str):
        return False
    return host in _LOOPBACK_NAMES or host.startswith("127.") or host.endswith(".localhost")


def _loop_classes() -> list[type]:
    from asyncio import proactor_events, selector_events

    return [selector_events.BaseSelectorEventLoop, proactor_events.BaseProactorEventLoop]


def _guarded_sock_connect(real):  # type: ignore[no-untyped-def]
    async def sock_connect(self, sock, address):  # type: ignore[no-untyped-def]
        host = address[0] if isinstance(address, tuple) else address
        if not _is_loopback(host):
            raise OSError(f"offline test run: refusing to connect to {host!r}")
        return await real(self, sock, address)

    return sock_connect


@pytest.fixture(autouse=True)
def _offline_guard(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    """Refuse non-loopback resolution and connections unless the test is marked ``network``.

    A name that is not loopback fails to resolve, exactly as it would with no DNS at all, which is also
    what lets the tests that need "an unresolvable host" run without asking a real resolver.
    """
    if request.node.get_closest_marker("network") is not None:
        return

    real_getaddrinfo = socket.getaddrinfo

    def getaddrinfo(host, *args, **kwargs):  # type: ignore[no-untyped-def]
        if _is_loopback(host):
            return real_getaddrinfo(host, *args, **kwargs)
        raise socket.gaierror(getattr(socket, "EAI_NONAME", -2), f"offline test run: {host!r}")

    real_create_connection = asyncio.BaseEventLoop.create_connection

    async def create_connection(self, protocol_factory, host=None, port=None, **kwargs):  # type: ignore[no-untyped-def]
        if not _is_loopback(host):
            raise OSError(f"offline test run: refusing to connect to {host!r}")
        return await real_create_connection(self, protocol_factory, host, port, **kwargs)

    monkeypatch.setattr(socket, "getaddrinfo", getaddrinfo)
    monkeypatch.setattr(asyncio.BaseEventLoop, "create_connection", create_connection)

    # aiohttp's happy-eyeballs connector dials with loop.sock_connect, which each loop class implements.
    for cls in (asyncio.BaseEventLoop, *_loop_classes()):
        real_sock_connect = cls.__dict__.get("sock_connect")
        if real_sock_connect is not None:
            monkeypatch.setattr(cls, "sock_connect", _guarded_sock_connect(real_sock_connect))


# --------------------------------------------------------------------------
# Objects and packs
# --------------------------------------------------------------------------

COMMIT, TREE, BLOB, TAG = 1, 2, 3, 4
OFS_DELTA, REF_DELTA = 6, 7
_KIND_NAME = {COMMIT: b"commit", TREE: b"tree", BLOB: b"blob", TAG: b"tag"}


def _varint(value: int) -> bytes:
    out = bytearray()
    while True:
        byte = value & 0x7F
        value >>= 7
        out.append(byte | 0x80 if value else byte)
        if not value:
            return bytes(out)


def _make_delta(base: bytes, target: bytes) -> bytes:
    """A delta from ``base`` to ``target``: copy the common prefix, insert the rest."""
    prefix = 0
    limit = min(len(base), len(target), 0xFFFF)
    while prefix < limit and base[prefix] == target[prefix]:
        prefix += 1
    out = bytearray(_varint(len(base)) + _varint(len(target)))
    if prefix:
        # copy from offset 0 (no offset operands); a size operand byte is present only when non-zero
        flags, operands = 0x80, b""
        if prefix & 0xFF:
            flags |= 0x10
            operands += bytes([prefix & 0xFF])
        if prefix >> 8:
            flags |= 0x20
            operands += bytes([prefix >> 8])
        out.append(flags)
        out += operands
    tail = target[prefix:]
    for start in range(0, len(tail), 127):
        piece = tail[start : start + 127]
        out.append(len(piece))
        out += piece
    return bytes(out)


def _ofs_encode(distance: int) -> bytes:
    buf = [distance & 0x7F]
    distance >>= 7
    while distance:
        distance -= 1
        buf.insert(0, 0x80 | (distance & 0x7F))
        distance >>= 7
    return bytes(buf)


def _entry_header(kind: int, size: int) -> bytes:
    first = (kind << 4) | (size & 0x0F)
    size >>= 4
    out = bytearray()
    while size:
        out.append(first | 0x80)
        first = size & 0x7F
        size >>= 7
    out.append(first)
    return bytes(out)


class FakeRepo:
    """A small object database plus refs, built the way git builds one."""

    def __init__(self, algo: str = "sha1") -> None:
        self.algo = algo
        self.objects: dict[str, tuple[int, bytes]] = {}
        self.refs: dict[str, str] = {}
        self.head_ref = "refs/heads/master"
        # blob oid -> the blob it is stored as a delta against, when both are in the pack
        self.delta_base: dict[str, str] = {}
        # blobs a commit-rooted fetch leaves out (but a fetch that wants them by oid returns),
        # the behaviour of a shallow fetch that omits blobs its trees still name
        self.withheld: set[str] = set()
        # a server that honours thin-pack: a blob whose delta base the client holds goes out as a REF_DELTA
        # and the base is left out of the pack
        self.thin = False
        # emit REF_DELTA, rather than OFS_DELTA, for a base that is in the pack
        self.ref_deltas = False
        self._parents: dict[str, list[str]] = {}

    @property
    def oid_len(self) -> int:
        return hashlib.new(self.algo).digest_size

    def _put(self, kind: int, body: bytes) -> str:
        data = _KIND_NAME[kind] + b" " + str(len(body)).encode() + b"\0" + body
        oid = hashlib.new(self.algo, data).hexdigest()
        self.objects[oid] = (kind, body)
        return oid

    def blob(self, data: bytes, *, delta_against: str | None = None) -> str:
        oid = self._put(BLOB, data)
        if delta_against is not None:
            self.delta_base[oid] = delta_against
        return oid

    def tree(self, entries: Iterable[tuple[str, str, str]]) -> str:
        """``entries`` are ``(mode, name, oid)``; git's sort order treats a directory as ``name/``."""
        ordered = sorted(entries, key=lambda e: e[1].encode() + (b"/" if e[0] == "40000" else b""))
        body = b"".join(
            mode.encode() + b" " + name.encode() + b"\0" + bytes.fromhex(oid)
            for mode, name, oid in ordered
        )
        return self._put(TREE, body)

    def snapshot(self, files: dict[str, bytes | tuple[bytes, str] | str]) -> str:
        """Build nested trees from ``{path: content}``; a ``(content, mode)`` pair sets the mode, and a
        bare ``str`` is the oid of a blob already stored."""
        tree: dict[str, object] = {}
        for path, spec in files.items():
            node = tree
            *dirs, leaf = path.split("/")
            for d in dirs:
                node = node.setdefault(d, {})  # type: ignore[assignment]
            node[leaf] = spec

        def build(node: dict[str, object]) -> str:
            entries = []
            for name, value in node.items():
                if isinstance(value, dict):
                    entries.append(("40000", name, build(value)))
                elif isinstance(value, str):
                    entries.append(("100644", name, value))
                else:
                    content, mode = value if isinstance(value, tuple) else (value, "100644")
                    entries.append((mode, name, self.blob(content)))
            return self.tree(entries)

        return build(tree)

    def commit(self, tree: str, parents: list[str], message: str, when: int) -> str:
        lines = [f"tree {tree}"] + [f"parent {p}" for p in parents]
        who = f"A U Thor <author@example.com> {when} +0000"
        lines += [f"author {who}", f"committer {who}", "", message]
        oid = self._put(COMMIT, ("\n".join(lines) + "\n").encode())
        self._parents[oid] = list(parents)
        return oid

    def set_branch(self, name: str, oid: str) -> None:
        self.refs[f"refs/heads/{name}"] = oid
        self.head_ref = f"refs/heads/{name}"

    def add_branch(self, name: str, oid: str) -> None:
        """A branch that is not ``HEAD``: ``set_branch`` also moves ``HEAD`` to what it names."""
        self.refs[f"refs/heads/{name}"] = oid

    def tag(
        self, name: str, target: str, *, annotated: bool = False, when: int = 1_300_001_000
    ) -> str:
        """``refs/tags/<name>`` at ``target`` (lightweight), or at a new tag object that points at it."""
        oid = target
        if annotated:
            kind = _KIND_NAME[self.objects[target][0]].decode()
            who = f"A U Thor <author@example.com> {when} +0000"
            body = f"object {target}\ntype {kind}\ntag {name}\ntagger {who}\n\nRelease {name}\n"
            oid = self._put(TAG, body.encode())
        self.refs[f"refs/tags/{name}"] = oid
        return oid

    def peeled(self, oid: str) -> str | None:
        """The object an annotated tag finally points at, or ``None`` when ``oid`` is not a tag."""
        if self.objects[oid][0] != TAG:
            return None
        while self.objects[oid][0] == TAG:
            oid = self.objects[oid][1].split(b"\n", 1)[0].split()[1].decode()
        return oid

    @property
    def head(self) -> str:
        return self.refs[self.head_ref]

    # ---- selecting what a fetch sends

    def _tree_entries(self, tree: str) -> list[tuple[str, str]]:
        body = self.objects[tree][1]
        pos, out = 0, []
        while pos < len(body):
            space = body.index(b" ", pos)
            nul = body.index(b"\0", space)
            mode = body[pos:space].decode()
            oid = body[nul + 1 : nul + 1 + self.oid_len].hex()
            out.append((mode, oid))
            pos = nul + 1 + self.oid_len
        return out

    def held(self, have: set[str], client_shallow: set[str] = frozenset()) -> set[str]:  # type: ignore[assignment]
        """Every oid a client that lists ``have`` already holds (see :meth:`select`)."""
        seen: set[str] = set(have)
        pending = [h for h in have if h in self.objects and self.objects[h][0] == COMMIT]
        while pending:
            oid = pending.pop()
            tree = self.objects[oid][1].decode().split("\n", 1)[0].split()[1]
            stack = [tree]
            while stack:
                node = stack.pop()
                if node in seen and node != tree:
                    continue
                seen.add(node)
                for mode, child in self._tree_entries(node):
                    if mode == "40000":
                        stack.append(child)
                    elif mode != "160000":
                        seen.add(child)
            if oid not in client_shallow:
                for parent in self._parents[oid]:
                    if parent not in seen:
                        seen.add(parent)
                        pending.append(parent)
        return seen

    def select(
        self,
        wants: list[str],
        *,
        depth: int | None = None,
        blobless: bool = False,
        have: set[str] = frozenset(),  # type: ignore[assignment]
        client_shallow: set[str] = frozenset(),  # type: ignore[assignment]
    ) -> tuple[list[str], list[str]]:
        """The oids a fetch sends, commits then trees then blobs, and the shallow boundary commits.

        A ``have`` commit means the client holds everything it reaches (its ancestors, trees and blobs), except
        beyond the commits the client listed as shallow, whose parents it lacks.
        """
        commits: list[str] = []
        trees: list[str] = []
        blobs: list[str] = []
        shallow: list[str] = []
        seen = self.held(have, client_shallow)
        rooted_in_commit = any(self.objects[w][0] == COMMIT for w in wants)

        def add_tree(oid: str) -> None:
            if oid in seen:
                return
            seen.add(oid)
            trees.append(oid)
            for mode, child in self._tree_entries(oid):
                if mode == "40000":
                    add_tree(child)
                elif mode != "160000":
                    add_blob(child)

        def add_blob(oid: str) -> None:
            if oid in seen or blobless or (rooted_in_commit and oid in self.withheld):
                return
            seen.add(oid)
            blobs.append(oid)

        tag_objects: list[str] = []
        resolved: list[str] = []
        for w in wants:
            while self.objects[w][0] == TAG and w not in seen:
                seen.add(w)
                tag_objects.append(w)
                w = self.objects[w][1].split(b"\n", 1)[0].split()[1].decode()
            resolved.append(w)
        wants = resolved
        rooted_in_commit = any(self.objects[w][0] == COMMIT for w in wants)
        frontier = [(w, 1) for w in wants if self.objects[w][0] == COMMIT]
        while frontier:
            oid, level = frontier.pop(0)
            if oid in seen:
                continue
            seen.add(oid)
            commits.append(oid)
            body = self.objects[oid][1].decode()
            add_tree(body.split("\n", 1)[0].split()[1])
            if self._parents[oid]:
                if depth is not None and level >= depth:
                    shallow.append(oid)
                else:
                    frontier += [(p, level + 1) for p in self._parents[oid]]
        for w in wants:
            kind = self.objects[w][0]
            if kind == TREE:
                add_tree(w)
            elif kind == BLOB and w not in blobs:
                seen.add(w)
                blobs.append(w)
        return tag_objects + commits + trees + blobs, shallow

    def pack(self, oids: list[str], *, held: set[str] = frozenset()) -> bytes:  # type: ignore[assignment]
        """A version-2 pack of ``oids``; a blob with a recorded delta base goes out as an OFS_DELTA (a
        REF_DELTA when ``ref_deltas``) when its base is in the pack too. With ``thin`` set, a blob whose base
        is in ``held`` (what the client has) goes out as a REF_DELTA and the base is not sent."""
        chosen = set(oids)
        ordered = [o for o in oids if self.delta_base.get(o) not in chosen]
        ordered += [o for o in oids if self.delta_base.get(o) in chosen]
        entries: list[tuple[str, str | None]] = []  # (oid, delta base or None)
        position = {o: i for i, o in enumerate(ordered)}
        for oid in ordered:
            base = self.delta_base.get(oid)
            if (
                base in chosen
                and position[base] < position[oid]
                or self.thin
                and base is not None
                and base in held
                and base not in chosen
            ):
                entries.append((oid, base))
            else:
                entries.append((oid, None))
        return assemble_pack([self._entry(oid, base, ordered) for oid, base in entries], self.algo)

    def _entry(self, oid: str, base: str | None, ordered: list[str]) -> PackEntry:
        kind, body = self.objects[oid]
        if base is None:
            return PackEntry(kind, body, oid)
        delta = _make_delta(self.objects[base][1], body)
        in_pack = base in ordered
        if in_pack and not self.ref_deltas:
            return PackEntry(OFS_DELTA, delta, oid, base=base)
        return PackEntry(REF_DELTA, delta, oid, base=base)


@dataclass
class PackEntry:
    """One entry for :func:`assemble_pack`: a whole object, or a delta (``kind`` OFS_DELTA or REF_DELTA)
    against the object ``base`` names, which is the oid, or for an OFS_DELTA the oid of an earlier entry."""

    kind: int
    payload: bytes
    oid: str = ""
    base: str | None = None


def assemble_pack(entries: list[PackEntry], algo: str = "sha1") -> bytes:
    """A version-2 pack of ``entries`` in order. An OFS_DELTA's ``base`` must name an earlier entry's ``oid``;
    a REF_DELTA's is written as the oid, whether or not the pack holds it."""
    out = bytearray(b"PACK" + struct.pack(">II", 2, len(entries)))
    offsets: dict[str, int] = {}
    for entry in entries:
        offsets[entry.oid] = len(out)
        out += _entry_header(entry.kind, len(entry.payload))
        if entry.kind == OFS_DELTA:
            assert entry.base is not None
            out += _ofs_encode(offsets[entry.oid] - offsets[entry.base])
        elif entry.kind == REF_DELTA:
            assert entry.base is not None
            out += bytes.fromhex(entry.base)
        out += zlib.compress(entry.payload)
    out += hashlib.new(algo, bytes(out)).digest()
    return bytes(out)


def build_hello_world() -> FakeRepo:
    """Two commits, nested directories, a modified file stored as a delta, an executable, a binary
    file and an empty file."""
    repo = FakeRepo()
    prose = b"".join(
        f"line {i:03d}: the quick brown fox jumps over the lazy dog\n".encode() for i in range(40)
    )
    first_prose = repo.blob(prose)
    first = repo.snapshot(
        {
            "README": b"Hello World!\n",
            "docs/prose.txt": first_prose,
        }
    )
    c1 = repo.commit(first, [], "Initial commit", 1_300_000_000)
    second = repo.snapshot(
        {
            "README": b"Hello World!\nSecond line.\n",
            "docs/prose.txt": repo.blob(prose + b"one more line\n", delta_against=first_prose),
            "bin/data.bin": bytes(range(256)),
            "bin/run.sh": (b"#!/bin/sh\necho hello\n", "100755"),
            "empty": b"",
        }
    )
    c2 = repo.commit(second, [c1], "Add files", 1_300_000_100)
    repo.set_branch("master", c2)
    return repo


def build_single_commit(content: bytes) -> FakeRepo:
    repo = FakeRepo()
    repo.set_branch(
        "main", repo.commit(repo.snapshot({"README.md": content}), [], "Only commit", 1_300_000_200)
    )
    return repo


def build_sha256() -> FakeRepo:
    repo = FakeRepo("sha256")
    repo.set_branch(
        "main", repo.commit(repo.snapshot({"list.json": b"[]\n"}), [], "Only commit", 1_300_000_300)
    )
    return repo


def build_with_withheld_blobs() -> FakeRepo:
    """A repository whose shallow fetch omits two blobs its trees name, so a clone has to ask for them."""
    repo = FakeRepo()
    a = repo.blob(b"withheld one\n")
    b = repo.blob(b"withheld two\n")
    tree = repo.snapshot({"kept.txt": b"kept\n", "a.txt": a, "sub/b.txt": b})
    repo.set_branch("main", repo.commit(tree, [], "Only commit", 1_300_000_400))
    repo.withheld = {a, b}
    return repo


def build_multi_ref() -> FakeRepo:
    """Several branches and two tags: ``master`` (two commits, ``HEAD``), ``dev`` and ``feature/x`` one commit
    ahead of the first commit, a lightweight tag ``v0.1`` on the first commit and an annotated tag ``v1.0`` on
    ``master``."""
    repo = FakeRepo()
    first = repo.commit(repo.snapshot({"README": b"multi\n"}), [], "First", 1_300_002_000)
    second = repo.commit(
        repo.snapshot({"README": b"multi\n", "master.txt": b"master\n"}),
        [first],
        "Second",
        1_300_002_100,
    )
    dev = repo.commit(
        repo.snapshot({"README": b"multi\n", "dev.txt": b"dev only\n"}),
        [first],
        "On dev",
        1_300_002_200,
    )
    feature = repo.commit(
        repo.snapshot({"README": b"multi\n", "x.txt": b"feature\n"}),
        [first],
        "On feature",
        1_300_002_300,
    )
    repo.set_branch("master", second)
    repo.add_branch("dev", dev)
    repo.add_branch("feature/x", feature)
    repo.tag("v0.1", first)
    repo.tag("v1.0", second, annotated=True)
    return repo


# --------------------------------------------------------------------------
# The HTTP side
# --------------------------------------------------------------------------

FLUSH = b"0000"
DELIM = b"0001"


def _pkt(data: bytes) -> bytes:
    return f"{len(data) + 4:04x}".encode() + data


def _parse_pkts(body: bytes) -> list[bytes | None]:
    """Payloads, with ``None`` for a flush or delimiter packet."""
    out: list[bytes | None] = []
    pos = 0
    while pos < len(body):
        length = int(body[pos : pos + 4], 16)
        if length < 4:
            out.append(None if length == 0 else b"\x00delim")
            pos += 4
            continue
        out.append(body[pos + 4 : pos + length])
        pos += length
    return out


@dataclass
class SeenRequest:
    method: str
    path: str
    git_protocol: str
    authorization: str
    body: bytes = b""

    @property
    def command(self) -> str:
        for pkt in _parse_pkts(self.body):
            if pkt and pkt.startswith(b"command="):
                return pkt[8:].decode().strip()
        return ""

    @property
    def lines(self) -> list[str]:
        return [p.decode(errors="replace").strip() for p in _parse_pkts(self.body) if p]


@dataclass
class FakeGitServer:
    """A loopback git server; ``repos`` maps ``owner/name`` to a :class:`FakeRepo`."""

    repos: dict[str, FakeRepo]
    host: str = ""
    port: int = 0
    requests: list[SeenRequest] = field(default_factory=list)

    def url(self, name: str) -> str:
        return f"http://{self.host}:{self.port}/{name}.git"

    def requests_for(self, command: str) -> list[SeenRequest]:
        return [r for r in self.requests if r.command == command]

    # ---- handlers

    async def handle(self, request: web.Request) -> web.StreamResponse:
        match = re.fullmatch(r"/(.+)\.git/(info/refs|git-upload-pack)", request.path)
        body = await request.read()
        self.requests.append(
            SeenRequest(
                request.method,
                request.path,
                request.headers.get("Git-Protocol", ""),
                request.headers.get("Authorization", ""),
                body,
            )
        )
        if match is None or match.group(1) not in self.repos:
            # GitHub answers a repository that is missing, or private, with 401 rather than 404.
            return web.Response(status=401, text="Repository not found.")
        repo = self.repos[match.group(1)]
        if match.group(2) == "info/refs":
            return self._advertise(request, repo)
        return self._upload_pack(repo, body)

    def _advertise(self, request: web.Request, repo: FakeRepo) -> web.Response:
        ctype = "application/x-git-upload-pack-advertisement"
        if "version=2" in request.headers.get("Git-Protocol", ""):
            body = _pkt(b"version 2\n") + _pkt(b"agent=git/fake\n") + _pkt(b"ls-refs=unborn\n")
            body += _pkt(b"fetch=shallow filter\n") + _pkt(f"object-format={repo.algo}\n".encode())
            return web.Response(body=body + FLUSH, content_type=ctype)
        head = repo.head
        caps = f"symref=HEAD:{repo.head_ref} object-format={repo.algo} agent=git/fake"
        refs = [("HEAD", head)]
        for name, oid in sorted(repo.refs.items()):
            refs.append((name, oid))
            peeled = repo.peeled(oid)
            if peeled is not None:
                refs.append((f"{name}^{{}}", peeled))
        body = _pkt(b"# service=git-upload-pack\n") + FLUSH
        for i, (name, oid) in enumerate(refs):
            line = f"{oid} {name}" + (f"\0{caps}" if i == 0 else "") + "\n"
            body += _pkt(line.encode())
        return web.Response(body=body + FLUSH, content_type=ctype)

    def _upload_pack(self, repo: FakeRepo, body: bytes) -> web.Response:
        ctype = "application/x-git-upload-pack-result"
        pkts = [p for p in _parse_pkts(body) if p is not None]
        lines = [p.decode(errors="replace").strip() for p in pkts]
        command = next((ln[8:] for ln in lines if ln.startswith("command=")), "")
        if command == "ls-refs":
            symrefs = "symrefs" in lines
            peel = "peel" in lines
            prefixes = [ln[len("ref-prefix ") :] for ln in lines if ln.startswith("ref-prefix ")]

            def wanted(name: str) -> bool:
                return not prefixes or any(name.startswith(pre) for pre in prefixes)

            out = b""
            if wanted("HEAD"):
                head_line = f"{repo.head} HEAD" + (
                    f" symref-target:{repo.head_ref}" if symrefs else ""
                )
                out += _pkt((head_line + "\n").encode())
            for name, oid in sorted(repo.refs.items()):
                if not wanted(name):
                    continue
                peeled = repo.peeled(oid) if peel else None
                out += _pkt(f"{oid} {name}{f' peeled:{peeled}' if peeled else ''}\n".encode())
            return web.Response(body=out + FLUSH, content_type=ctype)
        if command != "fetch":
            return web.Response(status=400, text=f"unknown command {command!r}")

        # A SHA-256 repository answers 200 with nothing to a fetch that does not name its format,
        # as GitHub does.
        if repo.algo != "sha1" and f"object-format={repo.algo}" not in lines:
            return web.Response(body=b"", content_type=ctype)

        wants = [ln[5:] for ln in lines if ln.startswith("want ")]
        have = {ln[5:] for ln in lines if ln.startswith("have ")}
        client_shallow = {ln[8:] for ln in lines if ln.startswith("shallow ")}
        deepen = next((int(ln.split()[1]) for ln in lines if ln.startswith("deepen ")), None)
        spec = next((ln.split(" ", 1)[1] for ln in lines if ln.startswith("filter ")), None)
        for want in wants:
            if want not in repo.objects:
                return web.Response(
                    body=_pkt(f"ERR upload-pack: not our ref {want}\n".encode()), content_type=ctype
                )
        oids, shallow = repo.select(
            wants,
            depth=deepen,
            blobless=spec == "blob:none",
            have=have,
            client_shallow=client_shallow,
        )
        out = b""
        if deepen is not None:
            out += (
                _pkt(b"shallow-info\n")
                + b"".join(_pkt(f"shallow {o}\n".encode()) for o in shallow)
                + DELIM
            )
        out += _pkt(b"packfile\n")
        pack = repo.pack(oids, held=repo.held(have, client_shallow) if have else set())
        for start in range(0, len(pack), 8000):
            out += _pkt(b"\x01" + pack[start : start + 8000])
        return web.Response(body=out + FLUSH, content_type=ctype)


@pytest_asyncio.fixture
async def git_server() -> AsyncIterator[FakeGitServer]:
    """Serves ``octocat/Hello-World`` (two commits, ``master``), ``octocat/Spoon-Knife`` (one commit),
    ``git/git`` (a small repository to list), ``sha256/server_list`` (SHA-256 object format) and
    ``withheld/blobs`` (a shallow fetch omits two blobs) and ``multi/refs`` (branches ``master``, ``dev`` and
    ``feature/x``, a lightweight tag and an annotated one). Anything else is a 401, as on GitHub."""
    fake = FakeGitServer(
        repos={
            "octocat/Hello-World": build_hello_world(),
            "octocat/Spoon-Knife": build_single_commit(b"Spoon-Knife\n"),
            "git/git": build_single_commit(b"git\n"),
            "sha256/server_list": build_sha256(),
            "withheld/blobs": build_with_withheld_blobs(),
            "multi/refs": build_multi_ref(),
        }
    )
    app = web.Application()
    app.router.add_route("*", "/{tail:.*}", fake.handle)
    server = TestServer(app)
    await server.start_server()
    fake.host, fake.port = str(server.host), server.port
    try:
        yield fake
    finally:
        await server.close()


@pytest.fixture
def hello_url(git_server: FakeGitServer) -> str:
    return git_server.url("octocat/Hello-World")


@pytest.fixture
def spoon_url(git_server: FakeGitServer) -> str:
    return git_server.url("octocat/Spoon-Knife")


@pytest.fixture
def unused_loopback_url() -> str:
    """A loopback URL nothing is listening on, so a connection is refused at once."""
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    return f"http://127.0.0.1:{port}/r.git"
