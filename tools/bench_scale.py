"""Scale benchmark: wall time and peak memory of the paths that read big packs. Offline; not a test.

    python tools/bench_scale.py [--work DIR] [--only NAME[,NAME...]] [--sizes small|full]

Every scenario runs in a fresh subprocess so that its peak memory (peak working set on Windows, ``ru_maxrss``
elsewhere) is its own. Synthetic repositories are written under ``--work`` and reused between runs. Nothing
touches the network. Set ``PYTHONPATH=src`` (or install the package) before running.

Scenarios (``full`` sizes in brackets):

* ``idx_load``      load a PackIndex of 200k and 2M names
* ``idx_lookup``    1000 single-object lookups in each
* ``checkout``      check out a commit whose tree has 100k files, from one pack
* ``rev_list``      walk 100k commits (a linear chain) with ``walk_commits``
* ``haves``         ``collect_haves`` in a repository whose history is 100k commits
* ``delta_extract`` 1000 random reads out of a pack of 20k blobs stored as 50-deep OFS_DELTA chains
* ``delta_save``    ``NativePackStore.save`` of that pack (builds the index)
* ``blobs_save``    ``NativePackStore.save`` of a pack of 300k blobs of 100 random bytes (~35 MiB)
* ``blobs_read``    1000 ``PackFile.get_object`` reads from that pack, through its index
* ``blobs_extract`` 1000 ``ObjectExtractor.extract_object`` reads from it
* ``stream_old``    index a pack of 300 MiB (random 256 KiB blobs, a third of the entries OFS_DELTAs) with the
                    whole-pack path (``build_pack_index(..., streaming=False)``, the pack read into memory)
* ``stream_new``    the same pack with ``index_pack`` on its path (one pass, mapped, no bodies kept)
* ``stream_save``   ``NativePackStore.save_file`` of the same pack (index, install, write the .idx last)
* ``blobs_stream`` ``index_pack`` of the ``blobs_save`` pack (300k small objects), for its per-object cost
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import random
import struct
import subprocess
import sys
import time
import zlib
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tests"))

_TYPES = {"commit": 1, "tree": 2, "blob": 3}


# ----------------------------------------------------------------------------------------------------------------
# synthesis
# ----------------------------------------------------------------------------------------------------------------


def _header(type_code: int, size: int) -> bytes:
    first = (type_code << 4) | (size & 0x0F)
    size >>= 4
    out = bytearray()
    while size:
        out.append(first | 0x80)
        first = size & 0x7F
        size >>= 7
    out.append(first)
    return bytes(out)


def _entry(kind: str, data: bytes) -> bytes:
    return _header(_TYPES[kind], len(data)) + zlib.compress(data, 1)


def _oid(kind: str, data: bytes) -> bytes:
    return hashlib.sha1(f"{kind} {len(data)}".encode() + b"\0" + data).digest()


def _neg_offset(value: int) -> bytes:
    out = [value & 0x7F]
    value >>= 7
    while value:
        value -= 1
        out.append(0x80 | (value & 0x7F))
        value >>= 7
    return bytes(reversed(out))


class PackWriter:
    """Streams a pack to disk and remembers ``(raw oid, crc, offset)`` rows for the index."""

    def __init__(self, path: Path, count: int) -> None:
        self.path = path
        self.count = count
        self.file = path.open("wb")
        self.sha = hashlib.sha1()
        self.rows: list[tuple[bytes, int, int]] = []
        self.pos = 0
        self._write(b"PACK" + struct.pack(">II", 2, count))

    def _write(self, data: bytes) -> None:
        self.file.write(data)
        self.sha.update(data)
        self.pos += len(data)

    def add(self, kind: str, data: bytes) -> bytes:
        oid = _oid(kind, data)
        offset = self.pos
        blob = _entry(kind, data)
        self.rows.append((oid, zlib.crc32(blob), offset))
        self._write(blob)
        return oid

    def add_raw(self, oid: bytes, blob: bytes) -> int:
        offset = self.pos
        self.rows.append((oid, zlib.crc32(blob), offset))
        self._write(blob)
        return offset

    def close(self) -> Path:
        assert len(self.rows) == self.count, (len(self.rows), self.count)
        self.file.write(self.sha.digest())
        self.file.close()
        return self.finish_index()

    def finish_index(self) -> Path:
        from aiogit.core.repository.fetch import _encode_idx

        pack_data = self.path.read_bytes()
        rows = sorted(self.rows, key=lambda r: r[0])
        idx = _encode_idx(rows, pack_data)
        digest = hashlib.sha1(pack_data[:-20]).hexdigest()
        final = self.path.parent / f"pack-{digest}.pack"
        self.path.replace(final)
        final.with_suffix(".idx").write_bytes(idx)
        return final


def _tree(entries: list[tuple[str, bytes]], mode: str = "100644") -> bytes:
    return b"".join(f"{mode} {n}".encode() + b"\0" + o for n, o in sorted(entries))


def _commit(tree: bytes, parent: bytes | None, when: int) -> bytes:
    lines = [f"tree {tree.hex()}"]
    if parent:
        lines.append(f"parent {parent.hex()}")
    ident = f"b <b@example.invalid> {when} +0000"
    lines += [f"author {ident}", f"committer {ident}", "", f"commit {when}", ""]
    return "\n".join(lines).encode()


def _fresh_repo(base: Path) -> tuple[Path, Path]:
    if base.exists():
        import shutil

        shutil.rmtree(base)
    git_dir = base / ".git"
    pack_dir = git_dir / "objects" / "pack"
    pack_dir.mkdir(parents=True)
    (git_dir / "refs" / "heads").mkdir(parents=True)
    (git_dir / "HEAD").write_text("ref: refs/heads/main\n")
    return git_dir, pack_dir


def make_idx(path: Path, n: int) -> None:
    """A v2 index of ``n`` random names (no pack beside it), a few offsets past 2 GiB."""
    rng = random.Random(7)
    names = sorted(rng.randbytes(20) for _ in range(n))
    rows = []
    for i, name in enumerate(names):
        offset = i * 64 + 12
        if i % 1000 == 999:
            offset += 1 << 33
        rows.append((name, (i * 2654435761) & 0xFFFFFFFF, offset))
    from aiogit.core.repository.fetch import _encode_idx

    path.write_bytes(_encode_idx(rows, b"x" * 40))


def make_tree_repo(base: Path, files: int) -> tuple[Path, str]:
    git_dir, pack_dir = _fresh_repo(base)
    per_dir = 100
    dirs = (files + per_dir - 1) // per_dir
    total = files + dirs + 1 + 1  # blobs, subtrees, root tree, commit
    w = PackWriter(pack_dir / "tmp.pack", total)
    top: list[tuple[str, bytes]] = []
    made = 0
    for d in range(dirs):
        inner = []
        for f in range(min(per_dir, files - made)):
            body = f"file {made}\n".encode() * 5
            inner.append((f"f{f:03d}.txt", w.add("blob", body)))
            made += 1
        top.append((f"d{d:05d}", w.add("tree", _tree(inner))))
    root = w.add("tree", b"".join(f"40000 {n}".encode() + b"\0" + o for n, o in sorted(top)))
    commit = w.add("commit", _commit(root, None, 1_600_000_000))
    w.close()
    (git_dir / "refs" / "heads" / "main").write_text(commit.hex() + "\n")
    return git_dir, commit.hex()


def make_history_repo(base: Path, commits: int) -> tuple[Path, str]:
    git_dir, pack_dir = _fresh_repo(base)
    w = PackWriter(pack_dir / "tmp.pack", commits + 1)
    tree = w.add("tree", b"")
    parent = None
    for i in range(commits):
        parent = w.add("commit", _commit(tree, parent, 1_600_000_000 + i))
    w.close()
    assert parent is not None
    (git_dir / "refs" / "heads" / "main").write_text(parent.hex() + "\n")
    return git_dir, parent.hex()


def _delta(base: bytes, tail: bytes) -> bytes:
    """A delta that copies all of ``base`` and appends ``tail``."""

    def varint(n: int) -> bytes:
        out = bytearray()
        while True:
            b = n & 0x7F
            n >>= 7
            out.append(b | (0x80 if n else 0))
            if not n:
                return bytes(out)

    ops = bytearray()
    pos = 0
    while pos < len(base):
        take = min(0x10000 - 1, len(base) - pos)
        ops.append(0x80 | 0x01 | 0x02 | 0x10 | 0x20)
        ops += struct.pack("<H", pos) + struct.pack("<H", take)
        pos += take
    for i in range(0, len(tail), 127):
        piece = tail[i : i + 127]
        ops.append(len(piece))
        ops += piece
    return varint(len(base)) + varint(len(base) + len(tail)) + bytes(ops)


def make_delta_repo(base: Path, blobs: int, depth: int) -> tuple[Path, list[bytes]]:
    git_dir, pack_dir = _fresh_repo(base)
    w = PackWriter(pack_dir / "tmp.pack", blobs)
    oids: list[bytes] = []
    rng = random.Random(3)
    chain_base = 0
    prev_data = b""
    prev_offset = 0
    for i in range(blobs):
        if i % depth == 0:
            prev_data = rng.randbytes(2000) + b"\n"
            prev_offset = w.pos
            oids.append(w.add("blob", prev_data))
            continue
        tail = f"line {i}\n".encode() * 3
        data = prev_data + tail
        delta = _delta(prev_data, tail)
        offset = w.pos
        blob = _header(6, len(delta)) + _neg_offset(offset - prev_offset) + zlib.compress(delta, 1)
        w.add_raw(_oid("blob", data), blob)
        oids.append(_oid("blob", data))
        prev_data, prev_offset = data, offset
        chain_base += 1
    w.close()
    return git_dir, oids


def make_blobs_repo(base: Path, blobs: int) -> Path:
    git_dir, pack_dir = _fresh_repo(base)
    w = PackWriter(pack_dir / "tmp.pack", blobs)
    rng = random.Random(11)
    for _ in range(blobs):
        w.add("blob", rng.randbytes(100))
    w.close()
    return git_dir


def ensure(work: Path, what: str, *args: int) -> Path:
    marker = work / f"{what}-{'-'.join(map(str, args))}"
    done = marker / "DONE"
    if done.exists():
        return marker
    marker.mkdir(parents=True, exist_ok=True)
    if what == "idx":
        make_idx(marker / "x.idx", *args)
    elif what == "tree":
        make_tree_repo(marker / "repo", *args)
    elif what == "history":
        make_history_repo(marker / "repo", *args)
    elif what == "blobs":
        make_blobs_repo(marker / "repo", *args)
    elif what == "delta":
        make_delta_repo(marker / "repo", *args)
    elif what == "bigpack":
        import packstream

        packstream.write_big_pack(marker / "big.pack", args[0] * 2**20)
    done.write_text("ok")
    return marker


# ----------------------------------------------------------------------------------------------------------------
# measurement
# ----------------------------------------------------------------------------------------------------------------


def peak_memory_mib() -> float:
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes

        class Counters(ctypes.Structure):
            _fields_ = [
                ("cb", wintypes.DWORD),
                ("PageFaultCount", wintypes.DWORD),
                ("PeakWorkingSetSize", ctypes.c_size_t),
                ("WorkingSetSize", ctypes.c_size_t),
                ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                ("PagefileUsage", ctypes.c_size_t),
                ("PeakPagefileUsage", ctypes.c_size_t),
            ]

        counters = Counters()
        counters.cb = ctypes.sizeof(Counters)
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        psapi = ctypes.WinDLL("psapi", use_last_error=True)
        psapi.GetProcessMemoryInfo.argtypes = [wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD]
        kernel.GetCurrentProcess.restype = wintypes.HANDLE
        psapi.GetProcessMemoryInfo(kernel.GetCurrentProcess(), ctypes.byref(counters), counters.cb)
        return counters.PeakPagefileUsage / 2**20
    import resource

    rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return rss / (2**20 if sys.platform == "darwin" else 2**10)


def timed(fn):  # type: ignore[no-untyped-def]
    start = time.perf_counter()
    result = fn()
    return result, time.perf_counter() - start


def run_scenario(name: str, work: Path, size: str) -> dict[str, object]:
    full = size == "full"
    out: dict[str, object] = {"scenario": name}
    if name in ("idx_load", "idx_lookup"):
        from aiogit.core.objects.pack import PackIndex

        for n in (200_000, 2_000_000) if full else (20_000, 200_000):
            d = ensure(work, "idx", n)
            idx, t = timed(lambda: PackIndex(d / "x.idx", "sha1"))
            row: dict[str, object] = {"load_s": round(t, 3)}
            if name == "idx_lookup":
                names = [idx.get_oid(i) for i in random.Random(1).sample(range(n), 1000)]
                names[::10] = ["ab" * 20] * len(names[::10])
                _, t2 = timed(lambda: [idx.get_offset(o) for o in names])
                row["lookup_x1000_s"] = round(t2, 4)
            out[f"n={n}"] = row
    elif name == "checkout":
        from aiogit.core.repository.checkout import ObjectExtractor

        files = 100_000 if full else 10_000
        d = ensure(work, "tree", files)
        git_dir = d / "repo" / ".git"
        commit = (git_dir / "refs" / "heads" / "main").read_text().strip()
        dest = d / "repo"
        for p in dest.iterdir():
            if p.name != ".git":
                import shutil

                shutil.rmtree(p)
        (git_dir / "index").unlink(missing_ok=True)
        _, t = timed(lambda: asyncio.run(ObjectExtractor(git_dir).checkout_commit(commit, dest)))
        out["files"] = files
        out["checkout_s"] = round(t, 2)
    elif name in ("rev_list", "haves"):
        from aiogit.core.repository.graph import walk_commits
        from aiogit.core.repository.incremental import collect_haves

        n = 100_000 if full else 10_000
        d = ensure(work, "history", n)
        git_dir = d / "repo" / ".git"
        tip = (git_dir / "refs" / "heads" / "main").read_text().strip()
        if name == "rev_list":

            async def walk() -> int:
                return sum([1 async for _ in walk_commits(git_dir, [tip])])

            count, t = timed(lambda: asyncio.run(walk()))
            out.update(commits=count, rev_list_s=round(t, 2))
        else:
            haves, t = timed(lambda: asyncio.run(collect_haves(git_dir)))
            out.update(commits=n, haves=len(haves), collect_haves_s=round(t, 2))
    elif name in ("delta_extract", "delta_save"):
        blobs = 20_000 if full else 4_000
        d = ensure(work, "delta", blobs, 50)
        git_dir = d / "repo" / ".git"
        if name == "delta_extract":
            from aiogit.core.repository.checkout import ObjectExtractor

            names = _idx_names(next((git_dir / "objects" / "pack").glob("*.idx")))
            oids = random.Random(5).sample(names, 1000)

            async def go() -> int:
                ex = ObjectExtractor(git_dir)
                total = 0
                for o in oids:
                    total += len(await ex.extract_object(o) or b"")
                return total

            total, t = timed(lambda: asyncio.run(go()))
            out.update(blobs=blobs, bytes=total, extract_1000_s=round(t, 2))
        else:
            from aiogit.core.repository.fetch import NativePackStore

            pack = next((git_dir / "objects" / "pack").glob("*.pack")).read_bytes()
            scratch = d / "save"
            if scratch.exists():
                import shutil

                shutil.rmtree(scratch)
            _, t = timed(lambda: NativePackStore(scratch / "objects" / "pack", "sha1").save(pack))
            out.update(blobs=blobs, pack_mib=round(len(pack) / 2**20, 1), save_s=round(t, 2))
    elif name in ("blobs_save", "blobs_read", "blobs_extract"):
        count = 300_000 if full else 30_000
        d = ensure(work, "blobs", count)
        git_dir = d / "repo" / ".git"
        pack_path = next((git_dir / "objects" / "pack").glob("*.pack"))
        if name == "blobs_save":
            from aiogit.core.repository.fetch import NativePackStore

            pack = pack_path.read_bytes()
            scratch = d / "save"
            if scratch.exists():
                import shutil

                shutil.rmtree(scratch)
            _, t = timed(lambda: NativePackStore(scratch / "objects" / "pack", "sha1").save(pack))
            out.update(blobs=count, pack_mib=round(len(pack) / 2**20, 1), save_s=round(t, 2))
        else:
            names = _idx_names(pack_path.with_suffix(".idx"))
            oids = random.Random(5).sample(names, 1000)
            if name == "blobs_read":
                from aiogit.core.objects.pack import PackFile

                def read_all() -> int:
                    pack = PackFile(pack_path, algo="sha1")
                    return sum(len(pack.get_object(o).data or b"") for o in oids)  # type: ignore[union-attr]

                total, t = timed(read_all)
            else:
                from aiogit.core.repository.checkout import ObjectExtractor

                async def go() -> int:
                    ex = ObjectExtractor(git_dir)
                    total = 0
                    for o in oids:
                        total += len(await ex.extract_object(o) or b"")
                    return total

                total, t = timed(lambda: asyncio.run(go()))
            out.update(blobs=count, bytes=total, read_1000_s=round(t, 2))
    elif name == "blobs_stream":
        from aiogit.core.repository.indexer import index_pack

        count = 300_000 if full else 30_000
        d = ensure(work, "blobs", count)
        pack_path = next((d / "repo" / ".git" / "objects" / "pack").glob("*.pack"))
        result, t = timed(lambda: index_pack(pack_path))
        out.update(
            blobs=count, pack_mib=round(pack_path.stat().st_size / 2**20, 1), index_s=round(t, 2)
        )
        assert result.count == count
    elif name in ("stream_old", "stream_new", "stream_save"):
        mib = 300 if full else 30
        d = ensure(work, "bigpack", mib)
        pack_path = d / "big.pack"
        out["pack_mib"] = round(pack_path.stat().st_size / 2**20, 1)
        if name == "stream_old":
            from aiogit.core.repository.fetch import build_pack_index

            def old() -> int:
                return len(build_pack_index(pack_path.read_bytes(), streaming=False))

            idx_len, t = timed(old)
            out.update(idx_bytes=idx_len, index_s=round(t, 2))
        elif name == "stream_new":
            from aiogit.core.repository.indexer import index_pack

            result, t = timed(lambda: index_pack(pack_path))
            out.update(objects=result.count, idx_bytes=len(result.idx_bytes()), index_s=round(t, 2))
        else:
            import shutil

            from aiogit.core.repository.fetch import NativePackStore

            scratch = d / "installed"
            if scratch.exists():
                shutil.rmtree(scratch)
            _, t = timed(
                lambda: NativePackStore(scratch / "objects" / "pack", "sha1").save_file(pack_path)
            )
            out.update(save_file_s=round(t, 2))
    else:
        raise SystemExit(f"unknown scenario {name}")
    out["peak_mib"] = round(peak_memory_mib(), 1)
    return out


def _idx_names(idx_path: Path) -> list[str]:
    data = idx_path.read_bytes()
    n = struct.unpack(">I", data[8 + 255 * 4 : 8 + 256 * 4])[0]
    base = 8 + 256 * 4
    return [data[base + i * 20 : base + i * 20 + 20].hex() for i in range(n)]


SCENARIOS = [
    "idx_load",
    "idx_lookup",
    "checkout",
    "rev_list",
    "haves",
    "delta_extract",
    "delta_save",
    "blobs_save",
    "blobs_read",
    "blobs_extract",
    "stream_old",
    "stream_new",
    "stream_save",
    "blobs_stream",
]


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--work", default=str(ROOT.parent / "scale-work"))
    parser.add_argument("--only", default=",".join(SCENARIOS))
    parser.add_argument("--sizes", choices=["small", "full"], default="full")
    parser.add_argument("--child", default=None)
    args = parser.parse_args()
    work = Path(args.work)
    work.mkdir(parents=True, exist_ok=True)
    if args.child:
        print("RESULT " + json.dumps(run_scenario(args.child, work, args.sizes)))
        return
    for name in args.only.split(","):
        proc = subprocess.run(
            [sys.executable, __file__, "--work", str(work), "--sizes", args.sizes, "--child", name],
            capture_output=True,
            text=True,
        )
        line = next((ln for ln in proc.stdout.splitlines() if ln.startswith("RESULT ")), None)
        print(line[7:] if line else f"{name}: FAILED\n{proc.stdout}\n{proc.stderr}", flush=True)


if __name__ == "__main__":
    main()
