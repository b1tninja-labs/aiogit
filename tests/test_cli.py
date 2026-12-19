"""The command line: exit codes by error kind, option pass-through, and the local commands.

No test touches a real host. A loopback aiohttp server plays the remote, as in test_fetch_guards.py, and the
ref advertisement is patched in where a clone would otherwise ask for it.
"""

from __future__ import annotations

import io
import shutil
import subprocess
import sys

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from aiogit import GitProtocolV2Client, ProgressTracker, cli, ops
from aiogit.core.protocol.pkt_line import FLUSH_PKT, encode_pkt
from aiogit.errors import AiogitError, ConnectionError_, RepositoryNotFound, TimeoutError_
from aiogit.progress import Progress

OID = "a" * 40


async def _run(*argv: str) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    code = await cli.run(list(argv), out, err)
    return code, out.getvalue(), err.getvalue()


class _Remote:
    def __init__(self, fetch_features: str, chunks: list[bytes]) -> None:
        self.fetch_features = fetch_features
        self.chunks = chunks
        self.requests: list[bytes] = []

    async def info_refs(self, request: web.Request) -> web.Response:
        body = encode_pkt(b"version 2\n") + encode_pkt(f"fetch={self.fetch_features}\n".encode())
        body += encode_pkt(b"object-format=sha1\n") + FLUSH_PKT
        return web.Response(body=body, content_type="application/x-git-upload-pack-advertisement")

    async def upload_pack(self, request: web.Request) -> web.Response:
        self.requests.append(await request.read())
        body = encode_pkt(b"packfile\n")
        for chunk in self.chunks:
            body += encode_pkt(b"\x01" + chunk)
        return web.Response(
            body=body + FLUSH_PKT, content_type="application/x-git-upload-pack-result"
        )


async def _serve(remote: _Remote) -> TestServer:
    app = web.Application()
    app.router.add_get("/r.git/info/refs", remote.info_refs)
    app.router.add_post("/r.git/git-upload-pack", remote.upload_pack)
    server = TestServer(app)
    await server.start_server()
    return server


def _url(server: TestServer) -> str:
    return f"http://{server.host}:{server.port}/r"


@pytest.fixture
def advertised_refs(monkeypatch: pytest.MonkeyPatch) -> None:
    async def refs(*args: object, **kwargs: object) -> dict[str, str]:
        return {"refs/heads/main": OID, "HEAD": OID}

    monkeypatch.setattr(ops, "ls_remote_or_raise", refs)


# --------------------------------------------------------------------------
# ls-remote
# --------------------------------------------------------------------------


async def test_ls_remote_prints_head_first_then_refs_sorted(
    advertised_refs: None, capsys: pytest.CaptureFixture[str]
) -> None:
    code, out, _ = await _run("ls-remote", "http://loopback.invalid/r")
    assert code == 0
    assert out.splitlines() == [f"{OID}\tHEAD", f"{OID}\trefs/heads/main"]


async def test_ls_remote_passes_timeout_and_token_options_through(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: dict[str, object] = {}

    async def refs(url: str, timeout: int, **kwargs: object) -> dict[str, str]:
        seen.update(url=url, timeout=timeout, **kwargs)
        return {}

    monkeypatch.setattr(ops, "ls_remote_or_raise", refs)
    await _run("ls-remote", "http://x/r", "--timeout", "7", "--token", "t", "--no-auto-token")
    assert seen == {
        "url": "http://x/r",
        "timeout": 7,
        "token": "t",
        "auto_resolve_token": False,
    }


async def test_ls_remote_on_an_unsupported_scheme_exits_3_with_a_hint() -> None:
    code, out, err = await _run("ls-remote", "ftp://example.invalid/r.git")
    assert (code, out) == (cli.EXIT_CONFIGURATION, "")
    assert "scheme" in err and "hint:" in err


@pytest.mark.parametrize(
    ("exc", "code"),
    [
        (TimeoutError_("timed out"), cli.EXIT_TRANSPORT),
        (ConnectionError_("refused"), cli.EXIT_TRANSPORT),
        (RepositoryNotFound("gone"), cli.EXIT_NOT_FOUND),
        (AiogitError("odd"), cli.EXIT_ERROR),
    ],
)
async def test_each_error_kind_maps_to_its_exit_code_and_message(
    monkeypatch: pytest.MonkeyPatch, exc: AiogitError, code: int
) -> None:
    async def refs(*args: object, **kwargs: object) -> dict[str, str]:
        raise exc

    monkeypatch.setattr(ops, "ls_remote_or_raise", refs)
    got, _, err = await _run("ls-remote", "http://x/r")
    assert got == code
    assert err.startswith("aiogit: error: ") and exc.message in err


def test_every_kind_in_the_error_module_has_a_deliberate_exit_code() -> None:
    from aiogit import errors

    kinds = {
        cls.kind
        for cls in vars(errors).values()
        if isinstance(cls, type) and issubclass(cls, AiogitError) and cls is not AiogitError
    }
    assert kinds <= set(cli._EXIT_BY_KIND), kinds - set(cli._EXIT_BY_KIND)


# --------------------------------------------------------------------------
# clone
# --------------------------------------------------------------------------


async def test_clone_exits_8_when_the_filter_is_unadvertised_and_requests_no_pack(
    advertised_refs: None, tmp_path
) -> None:
    remote = _Remote("shallow", [b"PACK" + b"x" * 100])
    server = await _serve(remote)
    try:
        code, _, err = await _run(
            "clone", _url(server), str(tmp_path / "c"), "--filter", "blob:none", "--no-checkout"
        )
    finally:
        await server.close()
    assert code == cli.EXIT_FILTER_UNSUPPORTED
    assert "--no-require-filter" in err
    assert remote.requests == []


async def test_no_require_filter_gets_past_the_guard_and_sends_no_filter_line(
    advertised_refs: None, tmp_path
) -> None:
    remote = _Remote("shallow", [b"PACK" + b"x" * 100])
    server = await _serve(remote)
    try:
        code, _, err = await _run(
            "clone",
            _url(server),
            str(tmp_path / "c"),
            "--filter",
            "blob:none",
            "--no-checkout",
            "--no-require-filter",
            "-q",
        )
    finally:
        await server.close()
    assert remote.requests and b"filter" not in remote.requests[0]
    # The canned pack is not a real pack, so the clone fails later, and not on the guard.
    assert code != cli.EXIT_FILTER_UNSUPPORTED
    assert "filter-unsupported" not in err and "advertise" not in err


async def test_clone_max_bytes_exits_9_and_stops_the_transfer(
    advertised_refs: None, tmp_path
) -> None:
    remote = _Remote("shallow filter", [b"x" * 1000 for _ in range(10)])
    server = await _serve(remote)
    try:
        code, _, err = await _run(
            "clone", _url(server), str(tmp_path / "c"), "--no-checkout", "--max-bytes", "2500", "-q"
        )
    finally:
        await server.close()
    assert code == cli.EXIT_SIZE_LIMIT
    assert "2500" in err and "--max-bytes" in err


async def test_clone_defaults_the_destination_to_the_name_in_the_url(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    seen: dict[str, object] = {}

    async def fake_clone(url: str, dest: object, **kwargs: object) -> ops.NativeGitResult:
        seen.update(dest=dest, **kwargs)
        return ops.NativeGitResult(True, "", "", 0, commit_oid=OID, object_count=3, pack_size=1234)

    monkeypatch.setattr(ops, "clone_or_raise", fake_clone)
    code, out, _ = await _run(
        "clone", "http://x/org/proj.git", "--depth", "1", "--filter", "blob:none", "-q"
    )
    assert code == 0
    assert str(seen["dest"]) == "proj"
    assert (seen["depth"], seen["filter_spec"], seen["checkout"]) == (1, "blob:none", True)
    assert (seen["max_bytes"], seen["require_filter"]) == (None, True)
    assert OID in out and "1,234" in out


# --------------------------------------------------------------------------
# fetch, clone-many
# --------------------------------------------------------------------------


async def test_fetch_into_a_directory_that_is_not_a_repository_exits_with_the_local_code(
    tmp_path,
) -> None:
    code, _, err = await _run("fetch", "http://x/r", str(tmp_path), "-q")
    assert code == cli.EXIT_LOCAL
    assert "not a git repository" in err


async def test_clone_many_reports_each_url_and_exits_13_when_any_failed(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    urls = tmp_path / "urls.txt"
    urls.write_text("# comment\nhttp://x/a.git\n\nhttp://x/b.git  # trailing\n", encoding="utf-8")
    seen: dict[str, object] = {}

    async def fake_parallel(repos: list[str], dest_dir: object, **kwargs: object):
        seen.update(repos=repos, **kwargs)
        return {
            "http://x/a.git": ops.NativeGitResult(True, "", "", 0, commit_oid=OID),
            "http://x/b.git": ops.NativeGitResult(False, "", "timed out", 1, error_kind="timeout"),
        }

    monkeypatch.setattr(ops, "parallel_clone", fake_parallel)
    code, out, err = await _run(
        "clone-many", str(urls), "--dest", str(tmp_path / "d"), "--concurrency", "2"
    )
    assert code == cli.EXIT_PARTIAL
    assert seen["repos"] == ["http://x/a.git", "http://x/b.git"]
    assert (seen["concurrency"], seen["depth"]) == (2, 1)
    assert out.splitlines() == [
        f"ok\thttp://x/a.git\t{OID}",
        "FAIL\thttp://x/b.git\ttimeout\ttimed out",
    ]
    assert "1 of 2 cloned" in err


async def test_clone_many_with_an_empty_list_is_a_usage_error(tmp_path) -> None:
    urls = tmp_path / "urls.txt"
    urls.write_text("# nothing\n", encoding="utf-8")
    code, _, err = await _run("clone-many", str(urls), "--dest", str(tmp_path))
    assert code == cli.EXIT_USAGE and "no URLs" in err


# --------------------------------------------------------------------------
# progress
# --------------------------------------------------------------------------


async def test_pack_packets_reach_a_progress_callback_through_the_protocol_client() -> None:
    """ROADMAP item 4: a fetch reports each side-band packet, with a running byte total."""
    events: list[Progress] = []
    remote = _Remote("shallow filter", [b"x" * 100, b"y" * 50])
    server = await _serve(remote)
    try:
        tracker = ProgressTracker(events.append)
        await GitProtocolV2Client(_url(server), progress=tracker).fetch(want_oids=[OID])
    finally:
        await server.close()
    received = [e for e in events if e.extras.get("pack_bytes") or "received" in e.detail]
    assert [e.bytes_downloaded for e in received] == [100, 150]
    assert tracker.bytes_downloaded == 150


async def test_a_clone_always_hands_the_library_a_progress_printer_unless_quiet(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    seen: list[object] = []

    async def fake_clone(url: str, dest: object, **kwargs: object) -> ops.NativeGitResult:
        seen.append(kwargs["on_progress"])
        return ops.NativeGitResult(True, "", "", 0, commit_oid=OID)

    monkeypatch.setattr(ops, "clone_or_raise", fake_clone)
    assert (await _run("clone", "http://x/r.git", str(tmp_path / "c")))[0] == 0
    assert (await _run("clone", "-q", "http://x/r.git", str(tmp_path / "d")))[0] == 0
    assert isinstance(seen[0], cli._ProgressPrinter) and seen[1] is None


def test_the_progress_printer_writes_a_line_per_phase_change_when_not_a_terminal() -> None:
    stream = io.StringIO()
    printer = cli._ProgressPrinter(stream, interval=3600)
    printer(Progress("fetch", "received 8,192 bytes", bytes_downloaded=8192))
    printer(Progress("fetch", "received 8,192 bytes", bytes_downloaded=16384))
    printer(Progress("fill", "fetching 3 missing objects", bytes_downloaded=16384))
    printer.finish()
    assert stream.getvalue().splitlines() == [
        "fetch: received 8,192 bytes (8,192 bytes total)",
        "fill: fetching 3 missing objects (16,384 bytes total)",
    ]


# --------------------------------------------------------------------------
# info, verify: against a repository made locally with the real git
# --------------------------------------------------------------------------

needs_git = pytest.mark.skipif(shutil.which("git") is None, reason="git binary not on PATH")


def _git(repo, *args: str) -> None:
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args],
        cwd=repo,
        check=True,
        capture_output=True,
    )


@pytest.fixture
def local_repo(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    (repo / "a.txt").write_bytes(b"alpha\n")
    (repo / "b.txt").write_bytes(b"beta\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "one")
    _git(repo, "gc", "-q")
    return repo


@needs_git
async def test_info_reports_head_objects_and_packs(local_repo) -> None:
    code, out, _ = await _run("info", str(local_repo))
    assert code == 0
    fields = dict(line.split(":", 1) for line in out.splitlines())
    head = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=local_repo, capture_output=True, text=True
    ).stdout.strip()
    assert fields["commit"].strip() == head
    assert fields["objects"].strip() == "4"  # commit, tree, two blobs
    assert fields["packs"].strip().startswith("1 ")
    assert fields["shallow"].strip() == "no"


@needs_git
async def test_verify_passes_on_a_sound_repository_and_exits_11_on_a_tampered_file(
    local_repo,
) -> None:
    code, out, _ = await _run("verify", str(local_repo))
    assert code == 0 and "OK: every check passed" in out
    (local_repo / "a.txt").write_bytes(b"not what the object database holds\n")
    code, out, _ = await _run("verify", str(local_repo))
    assert code == cli.EXIT_VERIFY_FAILED
    assert "mismatched=1" in out and "FAIL: working tree" in out


async def test_info_and_verify_on_a_plain_directory_exit_with_the_local_code(tmp_path) -> None:
    for command in ("info", "verify"):
        code, _, err = await _run(command, str(tmp_path))
        assert code == cli.EXIT_LOCAL and "no git repository" in err


def test_main_returns_the_exit_code_and_argparse_rejects_an_unknown_command(
    capsys: pytest.CaptureFixture[str],
) -> None:
    with pytest.raises(SystemExit) as caught:
        cli.main(["frobnicate"])
    assert caught.value.code == cli.EXIT_USAGE
    assert cli.main(["info", sys.argv[0]]) == cli.EXIT_LOCAL


async def test_fetch_and_clone_many_pass_the_size_cap_and_filter_policy_on(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    seen: list[dict[str, object]] = []

    async def fake_fetch(url: str, dest: object, **kwargs: object) -> ops.NativeGitResult:
        seen.append(kwargs)
        return ops.NativeGitResult(True, "", "", 0, commit_oid=OID)

    async def fake_parallel(repos: list[str], dest_dir: object, **kwargs: object):
        seen.append(kwargs)
        return {r: ops.NativeGitResult(True, "", "", 0, commit_oid=OID) for r in repos}

    monkeypatch.setattr(ops, "fetch_or_raise", fake_fetch)
    monkeypatch.setattr(ops, "parallel_clone", fake_parallel)
    urls = tmp_path / "urls.txt"
    urls.write_text("http://x/a.git\n", encoding="utf-8")
    assert (await _run("fetch", "http://x/r", "-q", "--max-bytes", "99", "--no-require-filter"))[
        0
    ] == 0
    assert (await _run("fetch", "http://x/r", "-q"))[0] == 0
    args = ("clone-many", str(urls), "--dest", str(tmp_path / "d"))
    assert (await _run(*args, "--max-bytes", "7", "--no-require-filter"))[0] == 0
    assert (await _run(*args))[0] == 0
    caps = [(k["max_bytes"], k["require_filter"]) for k in seen]
    assert caps == [(99, False), (None, True), (7, False), (None, True)]
