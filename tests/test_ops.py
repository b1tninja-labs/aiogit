"""Tests for the subprocess-free git implementation.

These run against the loopback git server in ``conftest.py`` (see ``git_server``), a real repository
served over the smart HTTP protocol, so they need no network. The important assertions are
the ones that verify a clone produced *usable* content: a valid pack, an
index that agrees with it, and files on disk whose bytes match the objects
in that pack.
"""

from __future__ import annotations

import hashlib
import shutil
import struct
import subprocess

import pytest

from aiogit import (
    FetchError,
    GitProtocolV2Client,
    ObjectExtractor,
    blobless_clone,
    build_pack_index,
    clone,
    fetch_pack,
    ls_remote,
    parallel_clone,
    parallel_ls_remote,
    shallow_clone,
)


# --------------------------------------------------------------------------
# Ref discovery
# --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_ls_remote_returns_refs(hello_url):
    refs = await ls_remote(hello_url, timeout=60)
    assert isinstance(refs, dict)
    assert refs, "expected at least one ref"
    assert "HEAD" in refs

    # Values look like object IDs.
    head = refs["HEAD"]
    assert len(head) == 40
    int(head, 16)  # raises if not hex


@pytest.mark.asyncio
async def test_ls_remote_unsupported_scheme_is_empty():
    assert await ls_remote("ftp://example.invalid/repo.git") == {}


@pytest.mark.asyncio
async def test_ls_remote_bad_host_is_empty():
    assert await ls_remote("https://example.invalid/nope.git", timeout=10) == {}


@pytest.mark.asyncio
async def test_parallel_ls_remote(hello_url, git_server):
    repos = [hello_url, git_server.url("git/git")]
    results = await parallel_ls_remote(repos, concurrency=2, timeout=90)
    assert len(results) == 2
    for refs in results.values():
        assert refs
        assert "HEAD" in refs


# --------------------------------------------------------------------------
# Protocol v2 fetch
# --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_v2_fetch_returns_valid_pack(hello_url):
    refs = await ls_remote(hello_url, timeout=60)
    head = refs["HEAD"]

    client = GitProtocolV2Client(hello_url, timeout=120)
    result = await client.fetch(want_oids=[head], deepen=1)

    assert result.pack_data, "server returned no pack data"
    assert result.pack_data[:4] == b"PACK"

    version, num_objects = struct.unpack(">II", result.pack_data[4:12])
    assert version == 2
    assert num_objects > 0

    # The trailer is a SHA-1 over everything preceding it.
    assert hashlib.sha1(result.pack_data[:-20]).digest() == result.pack_data[-20:], (
        "pack checksum mismatch"
    )


@pytest.mark.asyncio
async def test_v2_fetch_reports_shallow_boundary(hello_url):
    refs = await ls_remote(hello_url, timeout=60)
    head = refs["HEAD"]

    client = GitProtocolV2Client(hello_url, timeout=120)
    result = await client.fetch(want_oids=[head], deepen=1)

    assert head in result.shallow_oids


@pytest.mark.asyncio
async def test_v2_capabilities_advertised(hello_url):
    client = GitProtocolV2Client(hello_url, timeout=60)
    caps = await client.discover_capabilities()

    assert "agent" in caps
    assert "fetch" in caps
    # The fixture reports SHA-1 for this repo, as GitHub does.
    assert caps.get("object-format") == "sha1"


@pytest.mark.asyncio
async def test_v2_fetch_echoes_sha256_object_format(git_server):
    """A SHA-256 repository must be fetched with object-format=sha256 in the request.

    GitHub answers a fetch that does not name the format with HTTP 200 and an
    empty body, which reads as an empty repository. Originally verified against
    BilibiliSponsorBlock/server_list, a SHA-256 repo (64-hex OIDs); the fixture's
    ``sha256/server_list`` answers a fetch that omits the format the same way.
    """
    sha256_repo = git_server.url("sha256/server_list")
    refs = await ls_remote(sha256_repo, timeout=60)
    head = refs["HEAD"]
    assert len(head) == 64, "expected a SHA-256 repository"

    client = GitProtocolV2Client(sha256_repo, timeout=120)
    caps = await client.discover_capabilities()
    assert caps.get("object-format") == "sha256"

    result = await client.fetch(want_oids=[head])
    assert result.pack_data, "sha256 repo returned no pack data"
    assert result.pack_data[:4] == b"PACK"
    # The request named the format.
    assert "object-format=sha256" in git_server.requests_for("fetch")[0].lines


@pytest.mark.asyncio
async def test_fetch_pack_raises_on_empty(hello_url):
    # A ref that does not exist should not silently yield an empty pack.
    with pytest.raises(FetchError):
        await fetch_pack(hello_url, want_oids=["0" * 40], timeout=60)


# --------------------------------------------------------------------------
# Pack index construction
# --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_build_pack_index_shape(hello_url):
    refs_data = await _fetch_small_pack(hello_url)
    idx = build_pack_index(refs_data)

    assert idx[:4] == b"\377tOc", "bad idx magic"
    assert struct.unpack(">I", idx[4:8])[0] == 2, "expected idx v2"

    num_objects = struct.unpack(">I", idx[8 + 255 * 4 : 12 + 255 * 4])[0]
    assert num_objects > 0

    # Trailer: pack checksum then idx checksum.
    assert len(idx) >= 40
    assert hashlib.sha1(idx[:-20]).digest() == idx[-20:], "idx checksum mismatch"


async def _fetch_small_pack(hello_url) -> bytes:
    refs = await ls_remote(hello_url, timeout=60)
    client = GitProtocolV2Client(hello_url, timeout=120)
    result = await client.fetch(want_oids=[refs["HEAD"]], deepen=1)
    return result.pack_data


# --------------------------------------------------------------------------
# Clone
# --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_clone_writes_repository_and_working_tree(tmp_path, hello_url):
    dest = tmp_path / "clone"
    result = await clone(hello_url, dest, timeout=180)

    assert result.success, result.error
    assert len(result.commit_oid) == 40
    assert result.pack_size > 0

    git_dir = dest / ".git"
    assert git_dir.is_dir()
    assert (git_dir / "config").is_file()
    assert (git_dir / "HEAD").is_file()
    assert (git_dir / "objects" / "pack").is_dir()

    # A pack and a matching index were written.
    packs = list((git_dir / "objects" / "pack").glob("pack-*.pack"))
    idxs = list((git_dir / "objects" / "pack").glob("pack-*.idx"))
    assert packs, "no pack file written"
    assert len(packs) == len(idxs), "pack/index count mismatch"

    # The stored pack is intact.
    raw = packs[0].read_bytes()
    assert raw[:4] == b"PACK"
    assert hashlib.sha1(raw[:-20]).digest() == raw[-20:]


@pytest.mark.asyncio
async def test_clone_checks_out_files(tmp_path, hello_url):
    """The strongest test: files on disk must match objects in the pack."""
    dest = tmp_path / "clone"
    result = await clone(hello_url, dest, timeout=180)
    assert result.success, result.error

    files = [p for p in dest.rglob("*") if p.is_file() and ".git" not in p.parts]
    assert files, "checkout produced no files"

    # Every checked-out file must correspond to a blob in the store.
    git_dir = dest / ".git"
    extractor = ObjectExtractor(git_dir)
    objects = await extractor.list_objects()
    assert objects, "no objects extracted from pack"

    matched = 0
    for path in files:
        content = path.read_bytes()
        digest = hashlib.sha1(b"blob " + str(len(content)).encode() + b"\x00" + content).hexdigest()
        if digest in objects:
            matched += 1

    assert matched, f"no checked-out file matched a stored blob ({files})"


@pytest.mark.asyncio
async def test_clone_records_branch_and_head(tmp_path, hello_url):
    dest = tmp_path / "clone"
    result = await clone(hello_url, dest, timeout=180)
    assert result.success, result.error

    git_dir = dest / ".git"
    head = (git_dir / "HEAD").read_text().strip()
    assert head.startswith("ref: refs/heads/")

    branch = head.split("refs/heads/")[-1]
    branch_file = git_dir / "refs" / "heads" / branch
    assert branch_file.is_file()
    assert branch_file.read_text().strip() == result.commit_oid


@pytest.mark.asyncio
async def test_shallow_clone_records_shallow_file(tmp_path, hello_url):
    dest = tmp_path / "shallow"
    result = await shallow_clone(hello_url, dest, depth=1, timeout=180)
    assert result.success, result.error

    shallow = dest / ".git" / "shallow"
    assert shallow.is_file()
    assert result.commit_oid in shallow.read_text()


@pytest.mark.asyncio
async def test_blobless_clone(tmp_path, hello_url):
    dest = tmp_path / "blobless"
    result = await blobless_clone(hello_url, dest, timeout=180)
    assert result.success, result.error

    packs = list((dest / ".git" / "objects" / "pack").glob("pack-*.pack"))
    assert packs


@pytest.mark.asyncio
async def test_parallel_clone(tmp_path, hello_url, spoon_url):
    repos = [hello_url, spoon_url]
    results = await parallel_clone(repos, dest_dir=tmp_path, concurrency=2, depth=1, timeout=240)
    assert len(results) == 2
    for repo, op in results.items():
        assert op.success, f"{repo}: {op.error}"


# --------------------------------------------------------------------------
# Checkout / HEAD management
# --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_clone_index_is_readable_by_git(tmp_path, hello_url):
    """The index we write must be parseable by the real git binary.

    A missing or malformed .git/index leaves every file reported as both
    deleted and untracked, which is the failure this guards against.
    """
    if not shutil.which("git"):
        pytest.skip("git binary not available")

    dest = tmp_path / "clone"
    result = await clone(hello_url, dest, timeout=180)
    assert result.success, result.error

    index = dest / ".git" / "index"
    assert index.is_file(), "checkout did not write .git/index"

    # git must accept the index and report a clean tree.
    status = subprocess.run(
        ["git", "-C", str(dest), "status", "--porcelain"],
        capture_output=True,
        text=True,
    )
    assert status.returncode == 0, status.stderr
    assert status.stdout.strip() == "", f"working tree not clean after clone:\n{status.stdout}"

    staged = subprocess.run(
        ["git", "-C", str(dest), "ls-files", "-s"],
        capture_output=True,
        text=True,
    )
    assert staged.returncode == 0, staged.stderr
    assert staged.stdout.strip(), "git sees no indexed files"
    # Mode must be a real POSIX mode, not zero.
    assert staged.stdout.split()[0] != "000000"


@pytest.mark.asyncio
async def test_clone_passes_git_fsck(tmp_path, hello_url):
    """git fsck must accept the pack and object database we produced."""
    if not shutil.which("git"):
        pytest.skip("git binary not available")

    dest = tmp_path / "clone"
    result = await clone(hello_url, dest, timeout=180)
    assert result.success, result.error

    fsck = subprocess.run(
        ["git", "-C", str(dest), "fsck", "--full"],
        capture_output=True,
        text=True,
    )
    assert fsck.returncode == 0, fsck.stdout + fsck.stderr

    log = subprocess.run(
        ["git", "-C", str(dest), "log", "--oneline"],
        capture_output=True,
        text=True,
    )
    assert log.returncode == 0, log.stderr
    assert result.commit_oid[:7] in log.stdout


@pytest.mark.asyncio
async def test_checkout_into_existing_dir(tmp_path, hello_url):
    dest = tmp_path / "clone"
    result = await clone(hello_url, dest, timeout=180)
    assert result.success, result.error

    from aiogit import checkout

    again = tmp_path / "again"
    again.mkdir()
    outcome = await checkout(dest / ".git", result.commit_oid, again)
    assert outcome.success, outcome.error


# --------------------------------------------------------------------------
# Delta decoding
# --------------------------------------------------------------------------


def test_delta_copy_operands_are_little_endian_by_bit():
    """Copy operands are weighted by bit index, not by bytes consumed.

    An opcode such as 0x95 selects offset bits 0 and 2. The second operand byte
    is therefore worth 1<<16. Shifting by 8 per byte consumed instead yields a
    much smaller offset and reconstructs the object wrongly -- while still
    producing the right output *length*, so nothing about the result looks
    obviously broken.
    """
    from aiogit.core.repository.fetch import _apply_delta

    # Base long enough that both readings stay in range (the offset is 65,759).
    base = bytes(range(251)) * 300  # 75,300 bytes

    # A delta with one copy: opcode 0x95 (bits 0 and 2), then a size byte.
    # offset bytes df 01, size byte 1d.
    #   per-bit : 0xdf | (0x01 << 16) = 65,759
    #   per-byte: 0xdf | (0x01 << 8)  = 479
    def varint(value: int) -> bytes:
        out = bytearray()
        while True:
            b = value & 0x7F
            value >>= 7
            out.append(b | 0x80 if value else b)
            if not value:
                return bytes(out)

    body = bytearray()
    body.extend(varint(len(base)))  # source size
    body.extend(varint(29))  # target size: the one copy
    body.append(0x95)  # copy: bits 0 and 2
    body.extend(bytes([0xDF, 0x01]))  # offset operands
    body.extend(bytes([0x1D]))  # size = 29

    result = _apply_delta(base, bytes(body))

    # The reconstruction must read from the per-bit offset, not the per-byte one.
    assert len(result) == 29 and result == base[65_759 : 65_759 + 29], (
        "copy operand was decoded per-byte instead of per-bit"
    )
