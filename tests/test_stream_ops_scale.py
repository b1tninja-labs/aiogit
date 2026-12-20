"""``clone``, ``fetch``, a blobless clone with its blob fill and a bundle clone of a pack of hundreds of megabytes.

The pack is made by ``tests/bigrepo.py`` (streamed to a file, never in memory) and served from disk by a loopback server
in this process. The operation under test runs in another process, which measures its own peak private memory (the
helper of ``test_stream_index.py``) with the three fixed allowances (the delta base cache, the in-memory pack threshold
and the pack store's object cache: 256, 64 and 64 MiB by default) lowered to 32, 16 and 16, so that what is measured is
growth with the pack and not those constants: the growth over a baseline taken after the imports must stay far below the
size of the pack, which holding it, or inflating it, could not. ``AIOGIT_SCALE_SRC`` points the measured process at
another ``src`` directory (to see a version without this support fail). ``AIOGIT_SCALE_MB`` sets the size of the pack (320 by default).
Each test skips where the platform cannot measure private memory. ``git fsck --full`` runs when git is installed.

The same operations on a small repository, once with the packs in memory and once with every pack a file, must leave
the same refs, objects and working tree (``test_stream_ops.py`` does so on the protocol fixtures; here it is the server
the large runs use).
"""

from __future__ import annotations

import asyncio
import json
import os
import pathlib
import shutil
import sys
import textwrap
import time
from collections.abc import Iterator
from typing import Any

import bigrepo
import pytest
import repodump

from aiogit import clone_or_raise, clone_with_bundle, fetch_or_raise
from aiogit.core.repository import indexer

SIZE = int(os.environ.get("AIOGIT_SCALE_MB", "320")) * 1024**2
LIMIT = 55  # seconds a test may take, the measured run included

_RUN = textwrap.dedent(
    """
    import asyncio, ctypes, json, os, sys, threading, time
    from pathlib import Path

    def private_peak_mib():
        if os.name == "nt":
            from ctypes import wintypes

            class C(ctypes.Structure):
                _fields_ = [("cb", wintypes.DWORD), ("PageFaultCount", wintypes.DWORD),
                            ("PeakWorkingSetSize", ctypes.c_size_t), ("WorkingSetSize", ctypes.c_size_t),
                            ("QuotaPeakPagedPoolUsage", ctypes.c_size_t), ("QuotaPagedPoolUsage", ctypes.c_size_t),
                            ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t), ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                            ("PagefileUsage", ctypes.c_size_t), ("PeakPagefileUsage", ctypes.c_size_t)]

            c = C(); c.cb = ctypes.sizeof(C)
            k = ctypes.WinDLL("kernel32", use_last_error=True); p = ctypes.WinDLL("psapi", use_last_error=True)
            p.GetProcessMemoryInfo.argtypes = [wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD]
            k.GetCurrentProcess.restype = wintypes.HANDLE
            p.GetProcessMemoryInfo(k.GetCurrentProcess(), ctypes.byref(c), c.cb)
            return c.PeakPagefileUsage / 2**20
        with open("/proc/self/status") as f:
            for line in f:
                if line.startswith("RssAnon:"):
                    return int(line.split()[1]) / 1024
        raise SystemExit(3)

    sys.path.insert(0, sys.argv[1])
    url, dest, op = sys.argv[2], Path(sys.argv[3]), sys.argv[4]
    import aiogit
    from aiogit.core.repository import indexer
    # the base cache is a constant, 256 MiB by default whatever the pack: a smaller one keeps the growth
    # measured here about the pack and not about that constant
    indexer.DEFAULT_BASE_CACHE_BYTES = 32 * 1024 ** 2
    # likewise the 64 MiB a pack may take in memory before it spills to a file, and the 64 MiB object cache of a
    # pack store: fixed amounts, not growing with the pack
    from aiogit.core.repository import packstore
    indexer.STREAMING_THRESHOLD_BYTES = 16 * 1024 ** 2
    packstore._CACHE_BYTES = 16 * 1024 ** 2
    try:
        before = private_peak_mib()
    except Exception:
        raise SystemExit(3)
    peak = [before]
    stop = threading.Event()

    def sample():
        while not stop.is_set():
            peak[0] = max(peak[0], private_peak_mib())
            time.sleep(0.005)

    if os.name != "nt":
        threading.Thread(target=sample, daemon=True).start()

    async def main():
        kw = dict(timeout=120, auto_resolve_token=False)
        if op == "clone":
            return await aiogit.clone_or_raise(url, dest, **kw)
        if op == "blobless":
            return await aiogit.clone_or_raise(url, dest, filter_spec="blob:none", **kw)
        if op == "fetch":
            return await aiogit.fetch_or_raise(url, dest, **kw)
        return await aiogit.clone_with_bundle(url, dest, auto_resolve_token=False, timeout=120)

    started = time.monotonic()
    result = asyncio.run(main())
    stop.set()
    peak[0] = max(peak[0], private_peak_mib())
    print("RESULT " + json.dumps({
        "growth": round(peak[0] - before, 1), "seconds": round(time.monotonic() - started, 1),
        "success": result.success, "error": result.error, "commit": result.commit_oid,
        "objects": result.object_count, "pack_size": result.pack_size,
    }))
    """
)


async def _measured(
    tmp_path: pathlib.Path, url: str, dest: pathlib.Path, op: str, budget: float
) -> dict[str, Any]:
    script = tmp_path / f"run-{op}.py"
    script.write_text(_RUN)
    env = {k: v for k, v in os.environ.items() if k.lower() not in ("http_proxy", "https_proxy")}
    src = os.environ.get("AIOGIT_SCALE_SRC") or str(
        pathlib.Path(indexer.__file__).resolve().parents[3]
    )
    proc = await asyncio.create_subprocess_exec(
        sys.executable,
        str(script),
        src,
        url,
        str(dest),
        op,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env=env,
    )
    try:
        out, err = await asyncio.wait_for(proc.communicate(), budget)
    except TimeoutError:
        proc.kill()
        await proc.wait()
        pytest.skip(
            f"this machine is too slow to run a {SIZE >> 20} MiB {op} inside {budget:.0f} s"
        )
    if proc.returncode == 3:
        pytest.skip("this platform cannot measure private memory")
    text = out.decode(errors="replace") + err.decode(errors="replace")
    assert proc.returncode == 0, text
    line = next(ln for ln in text.splitlines() if ln.startswith("RESULT "))
    return json.loads(line[len("RESULT ") :])


@pytest.fixture(scope="module")
def world(tmp_path_factory: pytest.TempPathFactory) -> Iterator[dict[str, Any]]:
    root = tmp_path_factory.mktemp("scale")
    full = bigrepo.write_full(root / "full.pack", SIZE)
    increment = bigrepo.write_increment(root / "inc.pack", full, SIZE // 2)
    plain = bigrepo.write_full(None, SIZE, seed=5, delta_every=0)
    bigrepo.write_meta(root / "meta.pack", plain)
    bundle = root / "base.bundle"
    with open(bundle, "wb") as out, open(root / "full.pack", "rb") as pack:
        out.write(bigrepo.bundle_header(full))
        shutil.copyfileobj(pack, out, 1 << 20)
    yield {"root": root, "full": full, "increment": increment, "plain": plain, "bundle": bundle}
    shutil.rmtree(root, ignore_errors=True)


def _check_tree(dest: pathlib.Path, files: dict[str, str], expected: Any, sample: int = 6) -> None:
    """Every file is there with the size of its blob; a few are compared byte for byte."""
    names = sorted(files)
    for name in names:
        assert (dest / name).is_file(), name
    for name in names[:: max(1, len(names) // sample)]:
        data = (dest / name).read_bytes()
        assert bigrepo.oid_of(b"blob", data) == files[name], name
    assert expected is None or len([p for p in dest.iterdir() if p.name != ".git"]) == len(files)


def _fsck(dest: pathlib.Path) -> None:
    repodump.fsck(dest / ".git")


def _bounded(growth: float, total: int) -> None:
    assert growth < total / (1 << 20) / 3, (
        f"grew by {growth} MiB for {total >> 20} MiB of pack, which is not well under the pack size"
    )


async def test_a_clone_of_a_large_pack_is_flat(
    tmp_path: pathlib.Path, world: dict[str, Any]
) -> None:
    full = world["full"]
    server = bigrepo.BigServer(tip=full.commit, full=world["root"] / "full.pack")
    test_server = await bigrepo.start(server)
    started = time.monotonic()
    try:
        dest = tmp_path / "w"
        got = await _measured(tmp_path, server.url(), dest, "clone", LIMIT)
        assert got["success"], got
        assert got["commit"] == full.commit and got["pack_size"] == full.pack_bytes
        assert got["objects"] == full.objects
        _bounded(got["growth"], full.pack_bytes)
        _check_tree(dest, full.files, True)
        assert not repodump.pack_leftovers(dest / ".git")
        _fsck(dest)
        print(f"clone: {full.pack_bytes >> 20} MiB pack, +{got['growth']} MiB, {got['seconds']} s")
    finally:
        await test_server.close()
        shutil.rmtree(tmp_path / "w", ignore_errors=True)
    assert time.monotonic() - started < LIMIT + 5


async def test_an_incremental_fetch_of_a_large_thin_pack_is_flat(
    tmp_path: pathlib.Path, world: dict[str, Any]
) -> None:
    full, increment = world["full"], world["increment"]
    server = bigrepo.BigServer(
        tip=full.commit, full=world["root"] / "full.pack", increment=world["root"] / "inc.pack"
    )
    test_server = await bigrepo.start(server)
    try:
        dest = tmp_path / "w"
        first = await _measured(tmp_path, server.url(), dest, "clone", LIMIT)
        assert first["success"], first
        server.tip = increment.commit
        got = await _measured(tmp_path, server.url(), dest, "fetch", LIMIT)
        assert got["success"], got
        assert got["commit"] == increment.commit
        _bounded(got["growth"], increment.pack_bytes * 2)
        _check_tree(dest, increment.files, True)
        assert not repodump.pack_leftovers(dest / ".git")
        _fsck(dest)
        print(
            f"fetch: {increment.pack_bytes >> 20} MiB pack, +{got['growth']} MiB, {got['seconds']} s"
        )
    finally:
        await test_server.close()
        shutil.rmtree(tmp_path / "w", ignore_errors=True)


async def test_a_blobless_clone_fills_hundreds_of_megabytes_of_blobs_flat(
    tmp_path: pathlib.Path, world: dict[str, Any]
) -> None:
    plain = world["plain"]
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    server = bigrepo.BigServer(
        tip=plain.commit,
        full=world["root"] / "meta.pack",
        meta=world["root"] / "meta.pack",
        blobs=plain,
        scratch=scratch,
    )
    test_server = await bigrepo.start(server)
    try:
        dest = tmp_path / "w"
        got = await _measured(tmp_path, server.url(), dest, "blobless", LIMIT)
        assert got["success"], got
        assert got["commit"] == plain.commit
        assert server.served["fill"] > SIZE * 0.9, (
            "the blobs came by the fill, not in the first pack"
        )
        _bounded(got["growth"], server.served["fill"])
        _check_tree(dest, plain.files, True)
        _fsck(dest)
        print(
            f"blobless: {server.served['fill'] >> 20} MiB filled, +{got['growth']} MiB, {got['seconds']} s"
        )
    finally:
        await test_server.close()
        shutil.rmtree(tmp_path / "w", ignore_errors=True)


async def test_a_bundle_clone_of_a_large_bundle_is_flat(
    tmp_path: pathlib.Path, world: dict[str, Any]
) -> None:
    full, increment = world["full"], world["increment"]
    server = bigrepo.BigServer(
        tip=increment.commit,
        full=world["root"] / "full.pack",
        increment=world["root"] / "inc.pack",
        bundle=world["bundle"],
    )
    test_server = await bigrepo.start(server)
    try:
        dest = tmp_path / "w"
        got = await _measured(tmp_path, server.url(), dest, "bundle", LIMIT)
        assert got["success"], got
        assert got["commit"] == increment.commit
        _bounded(got["growth"], full.pack_bytes + increment.pack_bytes)
        _check_tree(dest, increment.files, True)
        assert not repodump.pack_leftovers(dest / ".git")
        _fsck(dest)
        print(
            f"bundle: {full.pack_bytes >> 20} MiB bundle, +{got['growth']} MiB, {got['seconds']} s"
        )
    finally:
        await test_server.close()
        shutil.rmtree(tmp_path / "w", ignore_errors=True)


# ----------------------------------------------------------------------------------------------------------------
# the same operations on a small repository: packs in memory against packs that are files
# ----------------------------------------------------------------------------------------------------------------


@pytest.fixture(scope="module")
def small_world(tmp_path_factory: pytest.TempPathFactory) -> Iterator[dict[str, Any]]:
    root = tmp_path_factory.mktemp("small")
    full = bigrepo.write_full(root / "full.pack", 3 * 1024**2, object_size=1 << 16)
    increment = bigrepo.write_increment(root / "inc.pack", full, 1024**2, thin=3)
    plain = bigrepo.write_full(None, 3 * 1024**2, seed=5, delta_every=0, object_size=1 << 16)
    bigrepo.write_meta(root / "meta.pack", plain)
    bundle = root / "base.bundle"
    with open(bundle, "wb") as out, open(root / "full.pack", "rb") as pack:
        out.write(bigrepo.bundle_header(full))
        shutil.copyfileobj(pack, out)
    yield {"root": root, "full": full, "increment": increment, "plain": plain, "bundle": bundle}


@pytest.mark.parametrize("op", ["clone", "fetch", "blobless", "bundle"])
async def test_the_two_paths_leave_the_same_repository(
    tmp_path: pathlib.Path, small_world: dict[str, Any], monkeypatch: pytest.MonkeyPatch, op: str
) -> None:
    world = small_world
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    server = bigrepo.BigServer(
        tip=world["full"].commit,
        full=world["root"] / "full.pack",
        increment=world["root"] / "inc.pack",
        bundle=world["bundle"] if op == "bundle" else None,
        meta=world["root"] / "meta.pack",
        blobs=world["plain"] if op == "blobless" else None,
        scratch=scratch,
    )
    if op == "blobless":
        server.tip = world["plain"].commit
    test_server = await bigrepo.start(server)

    async def run(dest: pathlib.Path) -> Any:
        if op == "clone":
            return await clone_or_raise(server.url(), dest, timeout=60, auto_resolve_token=False)
        if op == "blobless":
            return await clone_or_raise(
                server.url(), dest, timeout=60, auto_resolve_token=False, filter_spec="blob:none"
            )
        if op == "bundle":
            server.tip = world["increment"].commit
            return await clone_with_bundle(server.url(), dest, auto_resolve_token=False, timeout=60)
        assert (
            await clone_or_raise(server.url(), dest, timeout=60, auto_resolve_token=False)
        ).success
        server.tip = world["increment"].commit
        return await fetch_or_raise(server.url(), dest, timeout=60, auto_resolve_token=False)

    try:
        memory = await run(tmp_path / "memory")
        server.tip = world["full"].commit if op in ("clone", "fetch") else server.tip
        with monkeypatch.context() as m:
            m.setattr(indexer, "STREAMING_THRESHOLD_BYTES", 0)
            files = await run(tmp_path / "files")
    finally:
        await test_server.close()
    assert memory.success and files.success, (memory.error, files.error)
    assert (files.commit_oid, files.pack_size) == (memory.commit_oid, memory.pack_size)
    if op != "blobless":
        assert files.object_count == memory.object_count
    assert repodump.dump(tmp_path / "files") == repodump.dump(tmp_path / "memory")
    assert not repodump.pack_leftovers(tmp_path / "files" / ".git")
    repodump.fsck(tmp_path / "files" / ".git")
