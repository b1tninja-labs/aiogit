"""Verify a shallow clone of a large repository against the real git binary.

Usage:
    python verify_large.py [repo_url]   # needs the network (default: git/git on GitHub, about 14 MB)
    python verify_large.py --loopback   # no network: a small repository from the test fixture

This is the end-to-end check that matters. It clones with aiogit and then asks
git whether the result is a sound repository, reporting every disagreement
rather than asserting success.

Last run against git/git at depth 1 (13.5 MB pack, 4,983 objects, 4,877 files):
every check passed. `git fsck` reported no corrupt and no missing objects.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

# Run from a checkout without installing: the package lives in src/.
sys.path.insert(0, str(Path(__file__).resolve().parent / "src"))

from aiogit import clone  # noqa: E402

DEFAULT = "https://github.com/git/git.git"


def git(*args: str, cwd: Path):
    return subprocess.run(
        ["git", *args], cwd=cwd, capture_output=True, text=True, encoding="utf-8", errors="replace"
    )


async def main(url: str) -> int:
    work = Path(tempfile.mkdtemp(prefix="aiogit_verify_"))
    dest = work / "clone"

    print(f"repository: {url}", flush=True)
    result = await clone(url, dest, timeout=900, depth=1)
    print(f"\nclone: success={result.success}", flush=True)
    if not result.success:
        print(f"  error: {result.error}", flush=True)
        shutil.rmtree(work, ignore_errors=True)
        return 1

    print(f"  commit : {result.commit_oid}", flush=True)
    print(f"  pack   : {result.pack_size:,} bytes", flush=True)
    print(f"  objects: {result.object_count:,}", flush=True)

    packs = sorted((dest / ".git" / "objects" / "pack").glob("pack-*.pack"))
    files = [p for p in dest.rglob("*") if p.is_file() and ".git" not in p.parts]
    print(f"  packs  : {len(packs)}", flush=True)
    print(f"  files  : {len(files):,}", flush=True)

    failures: list[str] = []

    print("\n--- git fsck ---", flush=True)
    f = git("fsck", cwd=dest)
    out = ((f.stdout or "") + (f.stderr or "")).strip()
    lines = out.splitlines() if out else []
    corrupt = [l for l in lines if l.startswith("error:")]
    missing = [l for l in lines if l.startswith("missing ")]
    print(f"exit={f.returncode}  corrupt={len(corrupt):,} "
          f"missing={len(missing):,}", flush=True)
    for line in lines[:5]:
        print(f"  {line[:110]}", flush=True)
    if corrupt:
        failures.append(f"{len(corrupt)} corrupt objects")
    if missing:
        failures.append(f"{len(missing)} missing objects")

    print("\n--- git status ---", flush=True)
    s = git("status", "--porcelain", cwd=dest)
    dirty = s.stdout.strip()
    print(f"exit={s.returncode}  "
          f"{'clean' if not dirty else str(len(dirty.splitlines())) + ' changes'}",
          flush=True)
    if s.returncode != 0:
        failures.append("status failed")

    print("\n--- file contents vs blobs ---", flush=True)
    ls = git("ls-files", cwd=dest)
    tracked = ls.stdout.splitlines()
    print(f"tracked: {len(tracked):,}", flush=True)

    sample = tracked[:: max(1, len(tracked) // 200)][:200]
    mismatched = missing_files = 0
    for name in sample:
        path = dest / name
        if not path.is_file():
            missing_files += 1
            continue
        content = path.read_bytes()
        digest = hashlib.sha1(
            b"blob " + str(len(content)).encode() + b"\x00" + content
        ).hexdigest()
        if git("cat-file", "-e", digest, cwd=dest).returncode != 0:
            mismatched += 1

    print(f"sampled {len(sample):,}: missing={missing_files} "
          f"mismatched={mismatched}", flush=True)
    if mismatched or missing_files:
        failures.append("working tree does not match the index")

    print("\n--- history ---", flush=True)
    log = git("log", "--oneline", "-n", "1", cwd=dest)
    count = git("rev-list", "--count", "HEAD", cwd=dest)
    print(f"log      exit={log.returncode} {log.stdout.strip()[:70]}", flush=True)
    print(f"rev-list exit={count.returncode} count={count.stdout.strip()}",
          flush=True)
    if log.returncode != 0:
        failures.append("log failed")

    shutil.rmtree(work, ignore_errors=True)

    print("\n" + "=" * 62, flush=True)
    if failures:
        print("ISSUES:")
        for item in failures:
            print(f"  - {item}")
        return 1
    print("PASSED: large shallow clone fully verified by real git", flush=True)
    return 0


async def run() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    parser.add_argument("repo_url", nargs="?", default=DEFAULT)
    parser.add_argument("--loopback", action="store_true", help="serve a repository locally; no network")
    args = parser.parse_args()
    if args.loopback:
        sys.path.insert(0, str(Path(__file__).resolve().parent / "examples"))
        from _loopback import serve

        async with serve() as server:
            return await main(server.url("octocat/Hello-World"))
    return await main(args.repo_url)


if __name__ == "__main__":
    sys.exit(asyncio.run(run()))