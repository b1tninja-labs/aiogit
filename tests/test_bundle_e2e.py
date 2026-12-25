"""Bundle clones end to end against the loopback ``git_server``, in both hash algorithms.

``BundleServer`` is the conftest server plus the protocol-v2 ``bundle-uri`` command and a ``/bundles/<name>``
download path, so a bundle is made from a ``FakeRepo`` and a clone is checked against what the server really holds.
"""

from __future__ import annotations

import pathlib
import shutil
import subprocess
from dataclasses import dataclass, field

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer
from conftest import FLUSH, FakeGitServer, FakeRepo, SeenRequest, _pkt
from test_sha256 import _fsck as _fsck_sha256

from aiogit import (
    BundlePrerequisiteError,
    CorruptDataError,
    ObjectNotFoundError,
    apply_bundle,
    clone_with_bundle,
    fetch_or_raise,
    parse_bundle,
)
from aiogit.core.objects.format import read_object_format
from aiogit.core.objects.pack import PackIndex
from aiogit.core.repository.fetch import missing_delta_bases
from aiogit.core.repository.refs import list_refs


@dataclass
class BundleServer(FakeGitServer):
    """``files`` maps a download name to its bytes; ``entries`` is the ``bundle-uri`` answer as
    ``(id, name, creationToken or None)``. A name in ``broken`` answers 404."""

    files: dict[str, bytes] = field(default_factory=dict)
    entries: list[tuple[str, str, int | None]] = field(default_factory=list)
    mode: str = "all"
    broken: set[str] = field(default_factory=set)
    downloads: list[str] = field(default_factory=list)

    def _advertise(self, request: web.Request, repo: FakeRepo) -> web.Response:
        reply = super()._advertise(request, repo)
        if "version=2" in request.headers.get("Git-Protocol", ""):
            body = reply.body
            assert isinstance(body, bytes)
            reply = web.Response(
                body=body[: -len(FLUSH)] + _pkt(b"bundle-uri\n") + FLUSH,
                content_type=reply.content_type,
            )
        return reply

    async def handle(self, request: web.Request) -> web.StreamResponse:
        if request.path.startswith("/bundles/"):
            name = request.path[len("/bundles/") :]
            self.downloads.append(name)
            if name in self.broken or name not in self.files:
                return web.Response(status=404, text="gone")
            return web.Response(body=self.files[name])
        if request.method == "POST":
            body = await request.read()
            if b"command=bundle-uri" in body:
                self.requests.append(SeenRequest("POST", request.path, "version=2", "", body))
                text = f"bundle.version=1\nbundle.mode={self.mode}\n"
                for ident, name, token in self.entries:
                    text += f"bundle.{ident}.uri=http://{self.host}:{self.port}/bundles/{name}\n"
                    if token is not None:
                        text += f"bundle.{ident}.creationToken={token}\n"
                packets = b"".join(_pkt(line.encode() + b"\n") for line in text.splitlines())
                return web.Response(body=packets + FLUSH)
        return await super().handle(request)


async def serve(repos: dict[str, FakeRepo], **kw: object) -> tuple[BundleServer, TestServer]:
    fake = BundleServer(repos=repos, **kw)  # type: ignore[arg-type]
    app = web.Application()
    app.router.add_route("*", "/{tail:.*}", fake.handle)
    server = TestServer(app)
    await server.start_server()
    fake.host, fake.port = str(server.host), server.port
    return fake, server


def make_bundle(
    repo: FakeRepo,
    tips: dict[str, str],
    *,
    prerequisites: list[str] = (),  # type: ignore[assignment]
    caps: list[str] = (),  # type: ignore[assignment]
    blobless: bool = False,
    thin: bool = False,
) -> bytes:
    """A bundle of what ``tips`` reach beyond ``prerequisites``. ``caps`` are v3 capability lines; with none the
    bundle is v2 (and so SHA-1)."""
    have = set(prerequisites)
    oids, _ = repo.select(list(tips.values()), have=have, blobless=blobless)
    held = repo.held(have) if have else set()
    saved = repo.thin
    repo.thin = thin
    try:
        pack = repo.pack(oids, held=held)
    finally:
        repo.thin = saved
    head = b"# v3 git bundle\n" if caps else b"# v2 git bundle\n"
    head += b"".join(f"@{c}\n".encode() for c in caps)
    head += b"".join(f"-{p} prerequisite\n".encode() for p in prerequisites)
    head += b"".join(f"{oid} {name}\n".encode() for name, oid in tips.items())
    return head + b"\n" + pack


def linear(repo: FakeRepo, count: int, start: int = 0) -> list[str]:
    """``count`` commits on ``main``, each changing ``f.txt`` and adding a file; returns the commit ids."""
    out: list[str] = []
    for n in range(start, start + count):
        files = {f"f{i}.txt": f"file {i}\n".encode() for i in range(n + 1)}
        files["f.txt"] = f"version {n}\n".encode() * 50
        parent = [repo.refs["refs/heads/main"]] if "refs/heads/main" in repo.refs else []
        out.append(repo.commit(repo.snapshot(files), parent, f"c{n}", 1_300_000_000 + n * 100))
        repo.set_branch("main", out[-1])
    return out


def _fsck_sha1(dest: pathlib.Path) -> None:
    if shutil.which("git") is None:
        return
    import subprocess

    out = subprocess.run(
        ["git", f"--git-dir={dest / '.git'}", "fsck", "--full", "--strict"],
        capture_output=True,
        text=True,
    )
    assert out.returncode == 0, out.stdout + out.stderr


# ------------------------------------------------------------------ (1) SHA-256 end to end

NAME = "b/repo"


async def test_a_sha256_v3_bundle_clones_then_fetches_incrementally(tmp_path: pathlib.Path) -> None:
    repo = FakeRepo("sha256")
    first, second = linear(repo, 2)
    # the bundle was cut at the first commit; the server has moved on to the second
    bundle = make_bundle(repo, {"refs/heads/main": first}, caps=["object-format=sha256"])
    repo.refs["refs/heads/main"] = second
    fake, server = await serve({NAME: repo}, files={"base": bundle}, entries=[("base", "base", 1)])
    dest = tmp_path / "w"
    try:
        result = await clone_with_bundle(fake.url(NAME), dest, auto_resolve_token=False)
        assert result.success, result.error
        assert "through 1 bundle(s)" in result.output
        assert result.commit_oid == second and len(second) == 64
        assert fake.downloads == ["base"]
        assert read_object_format(dest / ".git") == "sha256"
        (fetch,) = fake.requests_for("fetch")
        assert f"have {first}" in fetch.lines and f"want {second}" in fetch.lines
        assert "object-format=sha256" in fetch.lines
        assert (dest / "f.txt").read_bytes() == b"version 1\n" * 50
        assert list_refs(dest / ".git", ("refs/heads/", "refs/remotes/")) == {
            "refs/heads/main": second,
            "refs/remotes/origin/main": second,
        }
        _fsck_sha256(dest)

        # the server advances again; an ordinary incremental fetch takes it from there
        (third,) = linear(repo, 1, start=2)
        again = await fetch_or_raise(fake.url(NAME), dest, timeout=60)
        assert again.commit_oid == third and not again.up_to_date
        assert (dest / "f2.txt").read_bytes() == b"file 2\n"
        _fsck_sha256(dest)
    finally:
        await server.close()


async def test_a_sha1_v2_bundle_clones_then_fetches_incrementally(tmp_path: pathlib.Path) -> None:
    repo = FakeRepo()
    first, second = linear(repo, 2)
    bundle = make_bundle(repo, {"refs/heads/main": first})
    fake, server = await serve({NAME: repo}, files={"base": bundle}, entries=[("base", "base", 1)])
    dest = tmp_path / "w"
    try:
        result = await clone_with_bundle(fake.url(NAME), dest, auto_resolve_token=False)
        assert result.success, result.error
        assert result.commit_oid == second
        (third,) = linear(repo, 1, start=2)
        again = await fetch_or_raise(fake.url(NAME), dest, timeout=60)
        assert again.commit_oid == third
        _fsck_sha1(dest)
    finally:
        await server.close()


@pytest.mark.parametrize(
    ("server_algo", "bundle_caps", "bundle_says", "repo_says"),
    [
        ("sha256", [], "sha1", "sha256"),
        ("sha1", ["object-format=sha256"], "sha256", "sha1"),
    ],
)
async def test_a_bundle_of_the_other_hash_is_refused_and_nothing_is_applied(
    tmp_path: pathlib.Path,
    server_algo: str,
    bundle_caps: list[str],
    bundle_says: str,
    repo_says: str,
) -> None:
    server_repo = FakeRepo(server_algo)
    linear(server_repo, 2)
    other = FakeRepo("sha256" if server_algo == "sha1" else "sha1")
    (o1,) = linear(other, 1)
    bundle = make_bundle(other, {"refs/heads/main": o1}, caps=bundle_caps)
    fake, server = await serve(
        {NAME: server_repo}, files={"base": bundle}, entries=[("base", "base", 1)]
    )
    dest = tmp_path / "w"
    try:
        result = await clone_with_bundle(fake.url(NAME), dest, auto_resolve_token=False)
    finally:
        await server.close()
    assert not result.success and result.error_kind == "protocol"
    assert f"{bundle_says} but the repository uses {repo_says}" in result.error
    assert list((dest / ".git" / "objects" / "pack").glob("*")) == []
    assert list_refs(dest / ".git") == {}
    assert fake.requests_for("fetch") == []


# ------------------------------------------------------------------ (2) thin bundles


def _git_dir(root: pathlib.Path, algo: str) -> pathlib.Path:
    git_dir = root / ".git"
    (git_dir / "objects" / "pack").mkdir(parents=True)
    (git_dir / "refs" / "heads").mkdir(parents=True)
    (git_dir / "HEAD").write_bytes(b"ref: refs/heads/main\n")
    config = f"[core]\n\trepositoryformatversion = {int(algo == 'sha256')}\n\tbare = false\n"
    if algo == "sha256":
        config += "[extensions]\n\tobjectformat = sha256\n"
    (git_dir / "config").write_text(config)
    return git_dir


def _fsck_for(algo: str, dest: pathlib.Path) -> None:
    (_fsck_sha256 if algo == "sha256" else _fsck_sha1)(dest)


def _thin_history(algo: str) -> tuple[FakeRepo, str, str, bytes, bytes]:
    """c1 holds ``big.txt``; c2 changes it, stored as a delta against c1's blob. Returns the repository, both
    commits, a full bundle of c1 and a thin bundle of c2 (REF_DELTA against an object the full bundle holds)."""
    repo = FakeRepo(algo)
    big = b"".join(b"line %d of a file that changes a little\n" % i for i in range(300))
    base = repo.blob(big)
    c1 = repo.commit(repo.snapshot({"big.txt": base}), [], "one", 1_300_000_000)
    repo.set_branch("main", c1)
    caps = [f"object-format={algo}"]
    full = make_bundle(repo, {"refs/heads/main": c1}, caps=caps)
    changed = repo.blob(big + b"one more line\n", delta_against=base)
    c2 = repo.commit(repo.snapshot({"big.txt": changed}), [c1], "two", 1_300_000_100)
    repo.set_branch("main", c2)
    thin = make_bundle(repo, {"refs/heads/main": c2}, prerequisites=[c1], caps=caps, thin=True)
    return repo, c1, c2, full, thin


@pytest.mark.parametrize("algo", ["sha1", "sha256"])
def test_a_thin_bundle_applies_into_a_repository_that_holds_its_prerequisites(
    tmp_path: pathlib.Path, algo: str
) -> None:
    repo, c1, c2, full, thin = _thin_history(algo)
    parsed = parse_bundle(thin)
    assert parsed.prerequisites == [c1] and parsed.object_format == algo
    # the pack really is thin: it names a delta base it does not carry
    assert missing_delta_bases(parsed.pack_data, algo)
    git_dir = _git_dir(tmp_path, algo)
    apply_bundle(git_dir, parse_bundle(full))
    written = apply_bundle(git_dir, parsed)
    assert written == {"refs/heads/main": c2}
    held = set()
    for idx in (git_dir / "objects" / "pack").glob("*.idx"):
        held |= set(PackIndex(idx, algo).oids)
    assert set(repo.objects) <= held
    _fsck_for(algo, tmp_path)


@pytest.mark.parametrize("algo", ["sha1", "sha256"])
def test_a_thin_bundle_without_its_prerequisites_is_refused_and_nothing_is_written(
    tmp_path: pathlib.Path, algo: str
) -> None:
    _, c1, _, _, thin = _thin_history(algo)
    git_dir = _git_dir(tmp_path, algo)
    with pytest.raises(BundlePrerequisiteError, match="requires 1 object") as info:
        apply_bundle(git_dir, parse_bundle(thin))
    assert info.value.missing == [c1] and "apply the bundle that contains them first" in str(
        info.value
    )
    assert list((git_dir / "objects" / "pack").iterdir()) == []
    assert not (git_dir / "refs" / "heads" / "main").exists()


@pytest.mark.parametrize("algo", ["sha1", "sha256"])
def test_a_thin_bundle_whose_delta_base_is_absent_is_refused_and_nothing_is_written(
    tmp_path: pathlib.Path, algo: str
) -> None:
    """The prerequisite commit is there but the blob the delta is built on is not (a blobless history)."""
    repo, c1, _, _, thin = _thin_history(algo)
    git_dir = _git_dir(tmp_path, algo)
    blobless = make_bundle(
        repo,
        {"refs/heads/main": c1},
        caps=[f"object-format={algo}", "filter=blob:none"],
        blobless=True,
    )
    apply_bundle(git_dir, parse_bundle(blobless))
    packs = sorted((git_dir / "objects" / "pack").iterdir())
    with pytest.raises(ObjectNotFoundError, match="built on 1 object"):
        apply_bundle(git_dir, parse_bundle(thin))
    assert sorted((git_dir / "objects" / "pack").iterdir()) == packs
    assert (git_dir / "refs" / "heads" / "main").read_bytes() == c1.encode() + b"\n"


@pytest.mark.parametrize("algo", ["sha1", "sha256"])
async def test_a_clone_through_a_full_bundle_and_a_thin_one_completes(
    tmp_path: pathlib.Path, algo: str
) -> None:
    repo, _c1, c2, full, thin = _thin_history(algo)
    fake, server = await serve(
        {NAME: repo},
        files={"full": full, "thin": thin},
        entries=[("thin", "thin", 2), ("full", "full", 1)],
    )
    dest = tmp_path / "w"
    try:
        result = await clone_with_bundle(fake.url(NAME), dest, auto_resolve_token=False)
    finally:
        await server.close()
    assert result.success, result.error
    assert fake.downloads == ["full", "thin"] and fake.requests_for("fetch") == []
    assert result.commit_oid == c2
    assert (dest / "big.txt").read_bytes().endswith(b"one more line\n")
    _fsck_for(algo, dest)


# ------------------------------------------------------------------ (3) mode=any with a filtered bundle


def _history(algo: str = "sha1", count: int = 3) -> tuple[FakeRepo, list[str]]:
    repo = FakeRepo(algo)
    return repo, linear(repo, count)


@pytest.mark.parametrize("checkout", [True, False])
async def test_mode_any_takes_a_blobless_bundle_and_the_blobs_follow(
    tmp_path: pathlib.Path, checkout: bool
) -> None:
    repo, (c1, _c2, c3) = _history()
    old = make_bundle(repo, {"refs/heads/main": c1})
    new = make_bundle(
        repo,
        {"refs/heads/main": c3},
        caps=["object-format=sha1", "filter=blob:none"],
        blobless=True,
    )
    fake, server = await serve(
        {NAME: repo},
        files={"old": old, "new": new},
        entries=[("old", "old", 1), ("new", "new", 2)],
        mode="any",
    )
    dest = tmp_path / "w"
    try:
        result = await clone_with_bundle(
            fake.url(NAME), dest, checkout=checkout, auto_resolve_token=False
        )
    finally:
        await server.close()
    assert result.success, result.error
    # the newest bundle is self-sufficient (no prerequisites), so it alone is taken
    assert fake.downloads == ["new"]
    assert "filter blob:none" in result.output and result.commit_oid == c3
    fetches = fake.requests_for("fetch")
    git_dir = dest / ".git"
    if checkout:
        # one fill round asked for exactly the blobs of the checked-out tree, by id
        tree = repo.objects[c3][1].decode().split("\n", 1)[0].split()[1]
        wanted = {oid for _, oid in repo._tree_entries(tree)}
        assert len(fetches) == 1
        assert {ln[5:] for ln in fetches[0].lines if ln.startswith("want ")} == wanted
        assert (dest / "f.txt").read_bytes() == b"version 2\n" * 50
        assert (dest / "f2.txt").read_bytes() == b"file 2\n"
        assert "were fetched from the server during checkout" in result.output
        status = subprocess.run(
            ["git", f"--git-dir={git_dir}", f"--work-tree={dest}", "status", "--porcelain"],
            capture_output=True,
            text=True,
        )
        assert status.returncode == 0 and status.stdout == ""
    else:
        assert fetches == [] and "stay missing" in result.output
        assert not (dest / "f.txt").exists()
        assert list_refs(git_dir, ("refs/heads/",)) == {"refs/heads/main": c3}


async def test_mode_any_where_no_bundle_is_self_sufficient_fails_with_the_missing_ids(
    tmp_path: pathlib.Path,
) -> None:
    repo, (c1, c2, c3) = _history()
    inc1 = make_bundle(repo, {"refs/heads/main": c2}, prerequisites=[c1])
    inc2 = make_bundle(repo, {"refs/heads/main": c3}, prerequisites=[c2])
    fake, server = await serve(
        {NAME: repo},
        files={"inc1": inc1, "inc2": inc2},
        entries=[("inc1", "inc1", 1), ("inc2", "inc2", 2)],
        mode="any",
    )
    dest = tmp_path / "w"
    try:
        result = await clone_with_bundle(fake.url(NAME), dest, auto_resolve_token=False)
    finally:
        await server.close()
    # the newest is declined at its header; the first is then taken whatever it needs, and cannot be applied
    assert fake.downloads == ["inc2", "inc1"]
    assert not result.success and result.error_kind == "bundle-prerequisite"
    assert c1 in result.error and "apply the bundle that contains them first" in result.error
    assert list((dest / ".git" / "objects" / "pack").glob("*")) == []
    assert list_refs(dest / ".git") == {}
    assert fake.requests_for("fetch") == []


async def test_mode_any_with_a_single_incremental_bundle_fails_the_same_way(
    tmp_path: pathlib.Path,
) -> None:
    repo, (c1, c2, _) = _history()
    inc = make_bundle(repo, {"refs/heads/main": c2}, prerequisites=[c1])
    fake, server = await serve(
        {NAME: repo}, files={"inc": inc}, entries=[("inc", "inc", 1)], mode="any"
    )
    try:
        result = await clone_with_bundle(fake.url(NAME), tmp_path / "w", auto_resolve_token=False)
    finally:
        await server.close()
    assert not result.success and result.error_kind == "bundle-prerequisite"
    assert fake.downloads == ["inc"]


# ------------------------------------------------------------------ (4) mode=all, a bundle that 404s


async def test_a_bundle_that_404s_mid_list_stops_the_clone_with_nothing_half_applied(
    tmp_path: pathlib.Path,
) -> None:
    repo, (c1, c2, c3) = _history()
    files = {
        "a": make_bundle(repo, {"refs/heads/main": c1}),
        "b": make_bundle(repo, {"refs/heads/main": c2}, prerequisites=[c1]),
        "c": make_bundle(repo, {"refs/heads/main": c3}, prerequisites=[c2]),
    }
    # listed newest first; creationToken puts a, b, c in that order, and b is gone
    fake, server = await serve(
        {NAME: repo},
        files=files,
        entries=[("c", "c", 3), ("b", "b", 2), ("a", "a", 1)],
        broken={"b"},
    )
    dest = tmp_path / "w"
    try:
        result = await clone_with_bundle(fake.url(NAME), dest, auto_resolve_token=False)
        assert not result.success and result.error_kind == "protocol"
        assert "HTTP 404" in result.error and "/bundles/b" in result.error
        # a was applied whole; b was never applied and c was never downloaded
        assert fake.downloads == ["a", "b"]
        git_dir = dest / ".git"
        assert len(list((git_dir / "objects" / "pack").glob("*.idx"))) == 1
        assert list_refs(git_dir, ("refs/heads/",)) == {}
        assert fake.requests_for("fetch") == []
        _fsck_sha1(dest)

        # the failure is retryable: once b is back, the same destination clones through all three
        fake.broken.clear()
        fake.downloads.clear()
        again = await clone_with_bundle(fake.url(NAME), dest, auto_resolve_token=False)
        assert again.success, again.error
        assert again.commit_oid == c3 and fake.downloads == ["a", "b", "c"]
        assert (dest / "f2.txt").read_bytes() == b"file 2\n"
        _fsck_sha1(dest)
    finally:
        await server.close()


# ------------------------------------------------------------------ (5) odd chains


async def test_an_unreachable_prerequisite_mid_chain_stops_there_naming_the_ids(
    tmp_path: pathlib.Path,
) -> None:
    repo, (c1, c2, c3) = _history()
    # a history the server and the other bundles never had
    other = FakeRepo()
    f1 = other.commit(other.snapshot({"x": b"x\n"}), [], "foreign", 1_400_000_000)
    other.set_branch("main", f1)
    f2 = other.commit(other.snapshot({"x": b"y\n"}), [f1], "foreign 2", 1_400_000_100)
    other.set_branch("main", f2)
    files = {
        "a": make_bundle(repo, {"refs/heads/main": c1}),
        "b": make_bundle(other, {"refs/heads/main": f2}, prerequisites=[f1]),
        "c": make_bundle(repo, {"refs/heads/main": c3}, prerequisites=[c2]),
    }
    fake, server = await serve(
        {NAME: repo}, files=files, entries=[("a", "a", 1), ("b", "b", 2), ("c", "c", 3)]
    )
    dest = tmp_path / "w"
    try:
        result = await clone_with_bundle(fake.url(NAME), dest, auto_resolve_token=False)
    finally:
        await server.close()
    assert not result.success and result.error_kind == "bundle-prerequisite"
    assert f1 in result.error
    assert fake.downloads == ["a", "b"]
    git_dir = dest / ".git"
    assert len(list((git_dir / "objects" / "pack").glob("*.idx"))) == 1
    assert list_refs(git_dir, ("refs/heads/",)) == {}


async def test_a_clone_through_duplicated_bundles_succeeds(
    tmp_path: pathlib.Path,
) -> None:
    repo, (c1, c2, c3) = _history()
    full = make_bundle(repo, {"refs/heads/main": c1})
    inc = make_bundle(repo, {"refs/heads/main": c2}, prerequisites=[c1])
    fake, server = await serve(
        {NAME: repo},
        files={"full": full, "inc": inc},
        # the full bundle is listed twice under two ids, and the incremental one twice
        entries=[
            ("a", "full", 1),
            ("a2", "full", 2),
            ("b", "inc", 3),
            ("b2", "inc", 4),
        ],
    )
    dest = tmp_path / "w"
    try:
        result = await clone_with_bundle(fake.url(NAME), dest, auto_resolve_token=False)
    finally:
        await server.close()
    assert result.success, result.error
    assert fake.downloads == ["full", "full", "inc", "inc"]
    assert result.commit_oid == c3
    assert len(fake.requests_for("fetch")) == 1  # only c3 was missing
    assert (dest / "f2.txt").read_bytes() == b"file 2\n"
    _fsck_sha1(dest)


def _empty_pack(algo: str) -> bytes:
    import hashlib
    import struct

    body = b"PACK" + struct.pack(">II", 2, 0)
    return body + hashlib.new(algo, body).digest()


@pytest.mark.parametrize("algo", ["sha1", "sha256"])
def test_an_empty_bundle_applies_cleanly_and_so_does_one_applied_twice(
    tmp_path: pathlib.Path, algo: str
) -> None:
    repo = FakeRepo(algo)
    (c1,) = linear(repo, 1)
    caps = [f"object-format={algo}"]
    git_dir = _git_dir(tmp_path, algo)
    apply_bundle(git_dir, parse_bundle(make_bundle(repo, {"refs/heads/main": c1}, caps=caps)))
    packs = sorted((git_dir / "objects" / "pack").iterdir())

    def empty(refs: dict[str, str], prerequisites: list[str]) -> bytes:
        head = b"# v3 git bundle\n" + f"@object-format={algo}\n".encode()
        head += b"".join(f"-{p} held\n".encode() for p in prerequisites)
        head += b"".join(f"{oid} {name}\n".encode() for name, oid in refs.items())
        return head + b"\n" + _empty_pack(algo)

    # no refs and no objects
    assert apply_bundle(git_dir, parse_bundle(empty({}, []))) == {}
    # a ref at an object the repository holds, on top of a prerequisite it holds, and no new object
    written = apply_bundle(git_dir, parse_bundle(empty({"refs/tags/seen": c1}, [c1])))
    assert written == {"refs/tags/seen": c1}
    assert (git_dir / "refs" / "tags" / "seen").read_bytes() == c1.encode() + b"\n"
    # the same bundle again, and the original again: same files, nothing duplicated or broken
    apply_bundle(git_dir, parse_bundle(empty({"refs/tags/seen": c1}, [c1])))
    apply_bundle(git_dir, parse_bundle(make_bundle(repo, {"refs/heads/main": c1}, caps=caps)))
    assert {
        p for p in (git_dir / "objects" / "pack").iterdir() if p.suffix in (".pack", ".idx")
    } >= set(packs)
    assert len(list((git_dir / "objects" / "pack").glob("*.idx"))) <= 2
    _fsck_for(algo, tmp_path)


@pytest.mark.parametrize("algo", ["sha1", "sha256"])
def test_an_empty_bundle_naming_an_object_the_repository_lacks_is_still_refused(
    tmp_path: pathlib.Path, algo: str
) -> None:
    git_dir = _git_dir(tmp_path, algo)
    bogus = "c" * (40 if algo == "sha1" else 64)
    head = f"# v3 git bundle\n@object-format={algo}\n{bogus} refs/heads/main\n\n".encode()
    with pytest.raises(CorruptDataError, match="does not contain"):
        apply_bundle(git_dir, parse_bundle(head + _empty_pack(algo)))
    assert list((git_dir / "objects" / "pack").iterdir()) == []
    assert not (git_dir / "refs" / "heads" / "main").exists()


async def test_a_clone_through_an_empty_bundle_after_a_full_one_succeeds(
    tmp_path: pathlib.Path,
) -> None:
    repo, (_c1, c2) = _history(count=2)
    full = make_bundle(repo, {"refs/heads/main": c2})
    head = f"# v3 git bundle\n@object-format=sha1\n-{c2} held\n{c2} refs/heads/main\n\n"
    fake, server = await serve(
        {NAME: repo},
        files={"full": full, "empty": head.encode() + _empty_pack("sha1")},
        entries=[("full", "full", 1), ("empty", "empty", 2)],
    )
    dest = tmp_path / "w"
    try:
        result = await clone_with_bundle(fake.url(NAME), dest, auto_resolve_token=False)
    finally:
        await server.close()
    assert result.success, result.error
    assert fake.downloads == ["full", "empty"] and fake.requests_for("fetch") == []
    assert len(list((dest / ".git" / "objects" / "pack").glob("*.idx"))) == 1
    _fsck_sha1(dest)
