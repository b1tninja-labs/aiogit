"""Bundle clones end to end against the loopback ``git_server``, in both hash algorithms.

``BundleServer`` is the conftest server plus the protocol-v2 ``bundle-uri`` command and a ``/bundles/<name>``
download path, so a bundle is made from a ``FakeRepo`` and a clone is checked against what the server really holds.
"""

from __future__ import annotations

import pathlib
import shutil
from dataclasses import dataclass, field

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer
from conftest import FLUSH, FakeGitServer, FakeRepo, SeenRequest, _pkt
from test_sha256 import _fsck as _fsck_sha256

from aiogit import clone_with_bundle, fetch_or_raise
from aiogit.core.objects.format import read_object_format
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
