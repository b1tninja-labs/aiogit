"""Clone with aiogit, then verify the result with the real `git` binary.

This is the definitive cross-check: if `git fsck` and `git log` accept
what we wrote, our pack, index, refs and objects are genuinely correct --
not merely self-consistent.

Usage:
    python verify_with_git.py [repo_url]   # needs the network (default: octocat/Hello-World on GitHub)
    python verify_with_git.py --loopback   # no network: a local server from the test fixture (dev checkout)
"""

from __future__ import annotations

import argparse
import asyncio
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

# Run from a checkout without installing: the package lives in src/.
sys.path.insert(0, str(Path(__file__).resolve().parent / "src"))

from aiogit import clone  # noqa: E402

DEFAULT_REPO = "https://github.com/octocat/Hello-World.git"


def git(*args: str, cwd: Path) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", *args],
        cwd=cwd,
        capture_output=True,
        text=True,
    )


async def main(REPO: str) -> int:
    workdir = Path(tempfile.mkdtemp(prefix="aiogit_verify_"))
    dest = workdir / "clone"

    print(f"repository : {REPO}")
    print(f"dest       : {dest}\n")

    # --- Clone using aiogit (no git subprocess involved) ---
    result = await clone(REPO, dest, timeout=240)
    print(f"aiogit clone: success={result.success}")
    if not result.success:
        print(f"  error: {result.error}")
        shutil.rmtree(workdir, ignore_errors=True)
        return 1
    print(f"  commit : {result.commit_oid}")
    print(f"  pack   : {result.pack_size} bytes")
    print(f"  objects: {result.object_count}\n")

    failures: list[str] = []

    # --- 1. git fsck: is the object database well-formed? ---
    print("1) git fsck")
    fsck = git("fsck", "--full", cwd=dest)
    fsck_out = (fsck.stdout + fsck.stderr).strip()
    print(f"   exit={fsck.returncode} {fsck_out[:400]}")
    if fsck.returncode != 0:
        failures.append("git fsck failed")

    # --- 2. git log: can git read our commit? ---
    print("\n2) git log")
    log = git("log", "--oneline", "-n", "3", cwd=dest)
    print(f"   exit={log.returncode}")
    print("   " + (log.stdout.strip() or log.stderr.strip())[:400])
    if log.returncode != 0:
        failures.append("git log failed")
    elif result.commit_oid[:7] not in log.stdout:
        failures.append(f"{result.commit_oid[:7]} absent from git log")

    # --- 3. git status: does the working tree match HEAD? ---
    print("\n3) git status")
    status = git("status", "--porcelain", cwd=dest)
    print(f"   exit={status.returncode}")
    dirty = status.stdout.strip()
    if dirty:
        print(f"   working tree differs from HEAD:\n{dirty[:400]}")
    else:
        print("   clean -- checkout matches HEAD exactly")
    if status.returncode != 0:
        failures.append("git status failed")

    # --- 4. git cat-file: can git read specific objects? ---
    print("\n4) git cat-file -t HEAD^{tree}")
    tree = git("cat-file", "-t", "HEAD^{tree}", cwd=dest)
    print(f"   exit={tree.returncode} type={tree.stdout.strip()!r}")
    if tree.returncode != 0 or tree.stdout.strip() != "tree":
        failures.append("git cat-file could not read HEAD's tree")

    # --- 5. git rev-list: object graph is traversable? ---
    print("\n5) git rev-list --count HEAD")
    count = git("rev-list", "--count", "HEAD", cwd=dest)
    print(f"   exit={count.returncode} count={count.stdout.strip()!r}")
    if count.returncode != 0:
        failures.append("git rev-list failed")

    # --- Summary ---
    print("\n" + "=" * 60)
    if failures:
        print("VERIFICATION FAILED:")
        for f in failures:
            print(f"  - {f}")
    else:
        print("VERIFICATION PASSED: the real git binary accepts")
        print("everything aiogit wrote, with no git subprocess used")
        print("to produce it.")

    shutil.rmtree(workdir, ignore_errors=True)
    return 1 if failures else 0


async def run() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    parser.add_argument("repo_url", nargs="?", default=DEFAULT_REPO)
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