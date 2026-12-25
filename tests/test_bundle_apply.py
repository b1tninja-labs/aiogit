"""Applying a bundle to a repository, and cloning through a server's bundles, against loopback servers only."""

from __future__ import annotations

import hashlib
import pathlib
import shutil
import struct
import subprocess
import zlib

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from aiogit import (
    BundlePrerequisiteError,
    CorruptDataError,
    NotARepositoryError,
    apply_bundle,
    clone_with_bundle,
    parse_bundle,
)
from aiogit.core.protocol.pkt_line import FLUSH_PKT, encode_pkt


def _oid(kind: bytes, body: bytes) -> str:
    return hashlib.sha1(kind + b" " + str(len(body)).encode() + b"\0" + body).hexdigest()


def _entry(obj_type: int, size: int, payload: bytes, prefix: bytes = b"") -> bytes:
    first = (obj_type << 4) | (size & 0x0F)
    size >>= 4
    head = bytearray()
    while size:
        head.append(first | 0x80)
        first = size & 0x7F
        size >>= 7
    head.append(first)
    return bytes(head) + prefix + zlib.compress(payload)


def _pack(entries: list[bytes]) -> bytes:
    body = b"PACK" + struct.pack(">II", 2, len(entries)) + b"".join(entries)
    return body + hashlib.sha1(body).digest()


_NUM = {b"commit": 1, b"tree": 2, b"blob": 3}


def _full(kind: bytes, body: bytes) -> bytes:
    return _entry(_NUM[kind], len(body), body)


def _tree(name: bytes, blob_oid: str) -> bytes:
    return b"100644 " + name + b"\0" + bytes.fromhex(blob_oid)


def _commit(tree: str, parent: str | None, msg: str) -> bytes:
    who = b"A <a@example.invalid> 1700000000 +0000"
    lines = [b"tree " + tree.encode()]
    if parent:
        lines.append(b"parent " + parent.encode())
    lines += [b"author " + who, b"committer " + who, b"", msg.encode()]
    return b"\n".join(lines) + b"\n"


def _bundle(refs: dict[str, str], pack: bytes, prereqs: list[str] = ()) -> bytes:
    head = b"# v2 git bundle\n" + b"".join(f"-{p} base\n".encode() for p in prereqs)
    head += b"".join(f"{o} {n}\n".encode() for n, o in refs.items()) + b"\n"
    return head + pack


class _History:
    """Two commits over one blob and one tree: ``c1`` in the first pack, ``c2`` on top of it."""

    def __init__(self) -> None:
        self.blob = b"hello\n"
        self.blob_oid = _oid(b"blob", self.blob)
        self.tree = _tree(b"a.txt", self.blob_oid)
        self.tree_oid = _oid(b"tree", self.tree)
        self.c1 = _commit(self.tree_oid, None, "one")
        self.c1_oid = _oid(b"commit", self.c1)
        self.c2 = _commit(self.tree_oid, self.c1_oid, "two")
        self.c2_oid = _oid(b"commit", self.c2)

    def first_pack(self) -> bytes:
        return _pack(
            [_full(b"blob", self.blob), _full(b"tree", self.tree), _full(b"commit", self.c1)]
        )

    def second_pack(self) -> bytes:
        return _pack([_full(b"commit", self.c2)])


def _git_dir(tmp_path: pathlib.Path) -> pathlib.Path:
    git_dir = tmp_path / ".git"
    (git_dir / "objects" / "pack").mkdir(parents=True)
    (git_dir / "refs" / "heads").mkdir(parents=True)
    (git_dir / "HEAD").write_bytes(b"ref: refs/heads/main\n")
    return git_dir


def _fsck(git_dir: pathlib.Path) -> None:
    if shutil.which("git") is None:
        pytest.skip("git is not installed")
    out = subprocess.run(
        ["git", f"--git-dir={git_dir}", "fsck", "--strict"], capture_output=True, text=True
    )
    assert out.returncode == 0, out.stderr + out.stdout


def _write_loose(git_dir: pathlib.Path, kind: bytes, body: bytes) -> str:
    raw = kind + b" " + str(len(body)).encode() + b"\0" + body
    oid = hashlib.sha1(raw).hexdigest()
    path = git_dir / "objects" / oid[:2] / oid[2:]
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(zlib.compress(raw))
    return oid


def test_a_bundle_is_installed_with_its_pack_index_and_refs(tmp_path: pathlib.Path) -> None:
    h = _History()
    git_dir = _git_dir(tmp_path)
    bundle = parse_bundle(
        _bundle({"refs/heads/main": h.c1_oid, "refs/tags/v1": h.c1_oid}, h.first_pack())
    )
    written = apply_bundle(git_dir, bundle)
    assert written == {"refs/heads/main": h.c1_oid, "refs/tags/v1": h.c1_oid}
    assert (git_dir / "refs" / "heads" / "main").read_bytes() == h.c1_oid.encode() + b"\n"
    assert len(list((git_dir / "objects" / "pack").glob("pack-*.idx"))) == 1
    _fsck(git_dir)


def test_with_a_remote_name_branches_land_under_remotes_and_tags_stay(
    tmp_path: pathlib.Path,
) -> None:
    h = _History()
    git_dir = _git_dir(tmp_path)
    refs = {"refs/heads/feat/x": h.c1_oid, "refs/tags/v1": h.c1_oid, "HEAD": h.c1_oid}
    written = apply_bundle(
        git_dir, parse_bundle(_bundle(refs, h.first_pack())), remote_name="origin"
    )
    assert written == {"refs/remotes/origin/feat/x": h.c1_oid, "refs/tags/v1": h.c1_oid}
    assert not (git_dir / "refs" / "heads" / "feat").exists()


def test_a_missing_prerequisite_is_refused_naming_the_ids_and_nothing_is_written(
    tmp_path: pathlib.Path,
) -> None:
    h = _History()
    git_dir = _git_dir(tmp_path)
    bundle = parse_bundle(_bundle({"refs/heads/main": h.c2_oid}, h.second_pack(), [h.c1_oid]))
    with pytest.raises(BundlePrerequisiteError) as info:
        apply_bundle(git_dir, bundle)
    assert info.value.missing == [h.c1_oid] and h.c1_oid in str(info.value)
    assert list((git_dir / "objects" / "pack").iterdir()) == []
    assert not (git_dir / "refs" / "heads" / "main").exists()


def test_a_prerequisite_held_loose_or_in_an_earlier_pack_is_satisfied(
    tmp_path: pathlib.Path,
) -> None:
    h = _History()
    git_dir = _git_dir(tmp_path)
    apply_bundle(git_dir, parse_bundle(_bundle({"refs/heads/a": h.c1_oid}, h.first_pack())))
    apply_bundle(
        git_dir, parse_bundle(_bundle({"refs/heads/main": h.c2_oid}, h.second_pack(), [h.c1_oid]))
    )
    assert (git_dir / "refs" / "heads" / "main").exists()
    _fsck(git_dir)

    loose = _git_dir(tmp_path / "loose")
    c1 = _write_loose(loose, b"commit", h.c1)
    apply_bundle(loose, parse_bundle(_bundle({"refs/heads/main": h.c2_oid}, h.second_pack(), [c1])))
    assert (loose / "refs" / "heads" / "main").exists()


def test_a_thin_bundle_is_completed_from_the_repositorys_loose_base(tmp_path: pathlib.Path) -> None:
    git_dir = _git_dir(tmp_path)
    base = b"0123456789" * 3
    base_oid = _write_loose(git_dir, b"blob", base)
    new = base + b"more"
    delta = bytes([len(base), len(new), 0x90, len(base), 4]) + b"more"
    tree = _tree(b"f", _oid(b"blob", new))
    commit = _commit(_oid(b"tree", tree), None, "thin")
    pack = _pack(
        [
            _entry(7, len(delta), delta, prefix=bytes.fromhex(base_oid)),
            _full(b"tree", tree),
            _full(b"commit", commit),
        ]
    )
    oid = _oid(b"commit", commit)
    apply_bundle(git_dir, parse_bundle(_bundle({"refs/heads/main": oid}, pack, [base_oid])))
    _fsck(git_dir)


def test_a_corrupt_pack_and_a_ref_without_its_object_are_refused(tmp_path: pathlib.Path) -> None:
    h = _History()
    git_dir = _git_dir(tmp_path)
    pack = bytearray(h.first_pack())
    pack[20] ^= 0xFF
    with pytest.raises(CorruptDataError, match="checksum"):
        apply_bundle(git_dir, parse_bundle(_bundle({"refs/heads/main": h.c1_oid}, bytes(pack))))
    with pytest.raises(CorruptDataError, match="does not contain"):
        apply_bundle(git_dir, parse_bundle(_bundle({"refs/heads/main": "c" * 40}, h.first_pack())))
    assert list((git_dir / "objects" / "pack").iterdir()) == []
    assert not (git_dir / "refs" / "heads" / "main").exists()


def test_a_ref_name_that_climbs_out_of_refs_and_a_non_repository_are_refused(
    tmp_path: pathlib.Path,
) -> None:
    h = _History()
    git_dir = _git_dir(tmp_path)
    with pytest.raises(CorruptDataError, match="valid ref name"):
        apply_bundle(
            git_dir, parse_bundle(_bundle({"refs/heads/../../x": h.c1_oid}, h.first_pack()))
        )
    with pytest.raises(NotARepositoryError):
        apply_bundle(tmp_path / "nothing", parse_bundle(_bundle({}, h.first_pack())))


# ---------------------------------------------------------------------- clone


class _Server:
    def __init__(
        self,
        h: _History,
        bundles: dict[str, bytes],
        list_bundles: bool = True,
        creation: dict[str, int] | None = None,
    ) -> None:
        self.h, self.bundles, self.list_bundles = h, bundles, list_bundles
        self.creation = creation or {}
        self.fetches: list[bytes] = []
        self.downloads: list[str] = []
        self.base = ""

    async def info_refs(self, request: web.Request) -> web.Response:
        if request.headers.get("Git-Protocol") == "version=2":
            body = encode_pkt(b"version 2\n") + encode_pkt(b"object-format=sha1\n")
            body += encode_pkt(b"fetch=shallow\n")
            if self.list_bundles:
                body += encode_pkt(b"bundle-uri\n")
            return web.Response(body=body + FLUSH_PKT)
        body = encode_pkt(b"# service=git-upload-pack\n") + FLUSH_PKT
        body += encode_pkt(f"{self.h.c2_oid} HEAD\0symref=HEAD:refs/heads/main\n".encode())
        body += encode_pkt(f"{self.h.c2_oid} refs/heads/main\n".encode())
        return web.Response(body=body + FLUSH_PKT)

    async def upload_pack(self, request: web.Request) -> web.Response:
        return await self.upload_pack_from(await request.read())

    async def upload_pack_from(self, data: bytes) -> web.Response:
        if b"command=bundle-uri" in data:
            body = encode_pkt(b"bundle.version=1\n") + encode_pkt(b"bundle.mode=all\n")
            for name in self.bundles:
                body += encode_pkt(f"bundle.{name}.uri={self.base}/bundles/{name}\n".encode())
                if name in self.creation:
                    body += encode_pkt(
                        f"bundle.{name}.creationToken={self.creation[name]}\n".encode()
                    )
            return web.Response(body=body + FLUSH_PKT)
        self.fetches.append(data)
        pack = self.h.second_pack()
        body = encode_pkt(b"packfile\n") + encode_pkt(b"\x01" + pack) + FLUSH_PKT
        return web.Response(body=body)

    async def bundle(self, request: web.Request) -> web.Response:
        name = request.match_info["name"]
        self.downloads.append(name)
        return web.Response(body=self.bundles[name])


async def _serve(site: _Server) -> TestServer:
    app = web.Application()
    app.router.add_get("/r.git/info/refs", site.info_refs)
    app.router.add_post("/r.git/git-upload-pack", site.upload_pack)
    app.router.add_get("/bundles/{name}", site.bundle)
    server = TestServer(app)
    await server.start_server()
    site.base = f"http://{server.host}:{server.port}"
    return server


async def test_clone_with_bundle_downloads_applies_and_fetches_only_the_rest(
    tmp_path: pathlib.Path,
) -> None:
    h = _History()
    bundle = _bundle({"refs/heads/main": h.c1_oid}, h.first_pack())
    site = _Server(h, {"base": bundle})
    server = await _serve(site)
    try:
        dest = tmp_path / "work"
        result = await clone_with_bundle(
            f"http://{server.host}:{server.port}/r", dest, auto_resolve_token=False
        )
    finally:
        await server.close()
    assert result.success, result.error
    assert result.commit_oid == h.c2_oid
    assert site.downloads == ["base"]
    assert len(site.fetches) == 1 and f"have {h.c1_oid}".encode() in site.fetches[0]
    assert (dest / "a.txt").read_bytes() == h.blob
    assert (dest / ".git" / "HEAD").read_bytes() == b"ref: refs/heads/main\n"
    assert (dest / ".git" / "refs" / "heads" / "main").read_bytes() == h.c2_oid.encode() + b"\n"
    _fsck(dest / ".git")


async def test_bundles_are_applied_in_creation_order_and_a_bundle_covering_head_needs_no_fetch(
    tmp_path: pathlib.Path,
) -> None:
    h = _History()
    first = _bundle({"refs/heads/main": h.c1_oid}, h.first_pack())
    second = _bundle({"refs/heads/main": h.c2_oid}, h.second_pack(), [h.c1_oid])
    # listed newest first; the creation token says which one must go first
    site = _Server(h, {"b": second, "a": first}, creation={"a": 1, "b": 2})
    server = await _serve(site)
    try:
        result = await clone_with_bundle(
            f"http://{server.host}:{server.port}/r", tmp_path / "w", auto_resolve_token=False
        )
    finally:
        await server.close()
    assert result.success, result.error
    assert site.downloads == ["a", "b"] and site.fetches == []
    _fsck(tmp_path / "w" / ".git")


async def test_clone_with_bundle_stops_at_max_bytes(tmp_path: pathlib.Path) -> None:
    h = _History()
    bundle = _bundle({"refs/heads/main": h.c1_oid}, h.first_pack())
    site = _Server(h, {"base": bundle + b"\0" * 300_000})
    server = await _serve(site)
    try:
        result = await clone_with_bundle(
            f"http://{server.host}:{server.port}/r",
            tmp_path / "w",
            auto_resolve_token=False,
            max_bytes=100_000,
        )
    finally:
        await server.close()
    assert not result.success and result.error_kind == "size-limit"
    with pytest.raises(Exception, match="larger than"):
        result.raise_for_error()


async def test_a_server_that_lists_no_bundle_gets_a_plain_clone(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from aiogit import ops

    seen: list[str] = []

    async def fake_clone(repo_url: str, dest: pathlib.Path, **kw: object) -> ops.NativeGitResult:
        seen.append(repo_url)
        return ops.NativeGitResult(True, "plain", "", 0)

    monkeypatch.setattr(ops, "clone", fake_clone)
    h = _History()
    for advertise in (False, True):
        site = _Server(h, {}, list_bundles=advertise)
        server = await _serve(site)
        try:
            result = await clone_with_bundle(
                f"http://{server.host}:{server.port}/r", tmp_path / "w", auto_resolve_token=False
            )
        finally:
            await server.close()
        assert result.output == "plain"
    assert len(seen) == 2


def _v3(refs: dict[str, str], pack: bytes, caps: str) -> bytes:
    head = b"# v3 git bundle\n" + caps.encode()
    head += b"".join(f"{o} {n}\n".encode() for n, o in refs.items()) + b"\n"
    return head + pack


def test_a_bundle_of_another_object_format_is_refused_and_nothing_is_written(
    tmp_path: pathlib.Path,
) -> None:
    from aiogit import ProtocolError

    h = _History()
    git_dir = _git_dir(tmp_path)
    bundle = parse_bundle(
        _v3({"refs/heads/main": h.c1_oid}, h.first_pack(), "@object-format=sha256\n")
    )
    with pytest.raises(ProtocolError, match="sha256 but the repository uses sha1"):
        apply_bundle(git_dir, bundle)
    assert list((git_dir / "objects" / "pack").iterdir()) == []
    assert not (git_dir / "refs" / "heads" / "main").exists()
    # the repository's own format may come from its config, or from the caller
    (git_dir / "config").write_text("[extensions]\n\tobjectformat = sha256\n")
    with pytest.raises(ProtocolError, match="sha1 but the repository uses sha256"):
        apply_bundle(git_dir, parse_bundle(_bundle({"refs/heads/main": h.c1_oid}, h.first_pack())))
    sha1 = parse_bundle(_v3({"refs/heads/main": h.c1_oid}, h.first_pack(), "@object-format=sha1\n"))
    assert apply_bundle(git_dir, sha1, object_format="sha1")


async def test_a_blob_none_bundle_clone_checks_out_through_the_fill_rounds(
    tmp_path: pathlib.Path,
) -> None:
    from aiogit.core.protocol.pkt_line import FLUSH_PKT, encode_pkt

    h = _History()
    # commits and trees only: the bundle was made with a blob:none filter
    pack = _pack([_full(b"tree", h.tree), _full(b"commit", h.c1), _full(b"commit", h.c2)])
    bundle = _v3({"refs/heads/main": h.c2_oid}, pack, "@object-format=sha1\n@filter=blob:none\n")

    class _Blobless(_Server):
        async def upload_pack(self, request: web.Request) -> web.Response:
            data = await request.read()
            if b"command=bundle-uri" in data:
                return await super().upload_pack_from(data)
            self.fetches.append(data)
            assert f"want {h.blob_oid}".encode() in data
            payload = _pack([_full(b"blob", h.blob)])
            body = encode_pkt(b"packfile\n") + encode_pkt(b"\x01" + payload) + FLUSH_PKT
            return web.Response(body=body)

    site = _Blobless(h, {"base": bundle})
    server = await _serve(site)
    try:
        result = await clone_with_bundle(
            f"http://{server.host}:{server.port}/r", tmp_path / "w", auto_resolve_token=False
        )
    finally:
        await server.close()
    assert result.success, result.error
    assert (tmp_path / "w" / "a.txt").read_bytes() == h.blob
    assert "filter blob:none" in result.output and "fetched from the server" in result.output
    assert len(site.fetches) == 1  # only the fill round asked for anything


async def _clone_after_a_bad_second_bundle(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    bad: bytes | None = None,
    precreate: bool = False,
    **kw: object,
) -> tuple[object, list[bool], _Server, pathlib.Path]:
    from aiogit import ops

    h = _History()
    first = _bundle({"refs/heads/main": h.c1_oid}, h.first_pack())
    if bad is None:  # a bundle whose pack fails its checksum
        corrupt = bytearray(h.second_pack())
        corrupt[20] ^= 0xFF
        bad = _bundle({"refs/heads/main": h.c2_oid}, bytes(corrupt), [h.c1_oid])
    site = _Server(h, {"a": first, "b": bad}, creation={"a": 1, "b": 2})
    dest = tmp_path / "w"
    if precreate:
        dest.mkdir()
        (dest / "keep.txt").write_text("mine")
    seen: list[bool] = []

    async def fake_clone(repo_url: str, d: pathlib.Path, **_kw: object) -> ops.NativeGitResult:
        seen.append(d.exists())
        return ops.NativeGitResult(True, "plain", "", 0)

    monkeypatch.setattr(ops, "clone", fake_clone)
    server = await _serve(site)
    try:
        result = await clone_with_bundle(
            f"http://{server.host}:{server.port}/r", dest, auto_resolve_token=False, **kw
        )
    finally:
        await server.close()
    return result, seen, site, dest


async def test_a_failed_bundle_fails_the_clone_unless_fallback_to_fetch_is_asked(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    result, seen, site, _dest = await _clone_after_a_bad_second_bundle(tmp_path, monkeypatch)
    assert not result.success and "checksum" in result.error  # type: ignore[attr-defined]
    assert seen == [] and site.downloads == ["a", "b"]


async def test_fallback_to_fetch_discards_the_applied_bundles_and_clones_plainly(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    result, seen, site, dest = await _clone_after_a_bad_second_bundle(
        tmp_path, monkeypatch, fallback_to_fetch=True
    )
    assert result.success and result.output == "plain"  # type: ignore[attr-defined]
    assert site.downloads == ["a", "b"]
    # the first bundle had been applied; it was gone before the plain clone began
    assert seen == [False] and not dest.exists()


async def test_fallback_to_fetch_leaves_an_existing_destination_alone(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    result, seen, _site, dest = await _clone_after_a_bad_second_bundle(
        tmp_path, monkeypatch, fallback_to_fetch=True, precreate=True
    )
    assert not result.success and "checksum" in result.error  # type: ignore[attr-defined]
    assert seen == [] and (dest / "keep.txt").read_text() == "mine"


async def test_fallback_to_fetch_does_not_hide_a_size_limit_the_caller_asked_for(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    result, seen, _site, _dest = await _clone_after_a_bad_second_bundle(
        tmp_path,
        monkeypatch,
        bad=_bundle({"refs/heads/main": _History().c2_oid}, b"PACK" + b"\0" * 300_000),
        fallback_to_fetch=True,
        max_bundle_bytes=100_000,
    )
    assert not result.success and result.error_kind == "size-limit"  # type: ignore[attr-defined]
    assert seen == []


async def test_fallback_to_fetch_does_not_hide_a_bundle_of_another_hash_format(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    h = _History()
    other = _v3({"refs/heads/main": h.c1_oid}, h.first_pack(), "@object-format=sha256\n")
    result, seen, _site, _dest = await _clone_after_a_bad_second_bundle(
        tmp_path, monkeypatch, bad=other, fallback_to_fetch=True
    )
    assert not result.success and "sha256 but the repository uses sha1" in result.error  # type: ignore[attr-defined]
    assert seen == []


async def _clone_with_a_write_that_fails(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    precreate: bool = False,
    **kw: object,
) -> tuple[object, list[bool], pathlib.Path]:
    import errno

    from aiogit import ops
    from aiogit.core.repository import bundle_apply

    h = _History()
    site = _Server(
        h, {"a": _bundle({"refs/heads/main": h.c1_oid}, h.first_pack())}, creation={"a": 1}
    )
    dest = tmp_path / "w"
    if precreate:
        dest.mkdir(parents=True)
    seen: list[bool] = []

    async def fake_clone(repo_url: str, d: pathlib.Path, **_kw: object) -> ops.NativeGitResult:
        seen.append(d.exists())
        return ops.NativeGitResult(True, "plain", "", 0)

    def disk_full(*_a: object, **_k: object) -> dict[str, str]:
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(ops, "clone", fake_clone)
    monkeypatch.setattr(bundle_apply, "apply_bundle", disk_full)
    server = await _serve(site)
    try:
        result = await clone_with_bundle(
            f"http://{server.host}:{server.port}/r", dest, auto_resolve_token=False, **kw
        )
    finally:
        await server.close()
    return result, seen, dest


async def test_an_os_error_writing_a_bundle_falls_back_to_a_plain_clone_when_asked(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    result, seen, dest = await _clone_with_a_write_that_fails(
        tmp_path, monkeypatch, fallback_to_fetch=True
    )
    assert result.success and result.output == "plain"  # type: ignore[attr-defined]
    assert seen == [False] and not dest.exists()


async def test_an_os_error_writing_a_bundle_fails_the_clone_as_a_local_repository_error(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    result, seen, _dest = await _clone_with_a_write_that_fails(tmp_path, monkeypatch)
    assert not result.success and result.error_kind == "local-repository"  # type: ignore[attr-defined]
    assert "No space left" in result.error and seen == []  # type: ignore[attr-defined]
    result, seen, _dest = await _clone_with_a_write_that_fails(
        tmp_path / "other", monkeypatch, fallback_to_fetch=True, precreate=True
    )
    assert not result.success and result.error_kind == "local-repository" and seen == []  # type: ignore[attr-defined]
