#!/usr/bin/env python
"""Comprehensive demonstration of aiogit's native protocol implementation.

This shows all native operations that work without shelling out to git.
"""

import asyncio
import time
from pathlib import Path
import tempfile

from aiogit import (
    native_ls_remote,
    native_clone,
    native_shallow_clone,
    native_blobless_clone,
    parallel_native_ls_remote,
)

async def main():
    print("aiogit Native Protocol - Comprehensive Demo")
    print("=" * 70)

    repos = [
        "https://github.com/git/git.git",
        "https://github.com/torvalds/linux.git",
    ]

    # Demo 1: Native ls-remote
    print("\n1. Native ls-remote (pure Python, no git subprocess):")
    start = time.time()
    refs = await native_ls_remote(repos[0])
    elapsed = time.time() - start
    print(f"   Found {len(refs)} refs in {elapsed:.2f}s")

    # Show some sample refs
    heads = [ref for ref in refs.keys() if ref.startswith("refs/heads/")]
    print(f"   Branches: {len(heads)}")
    tags = [ref for ref in refs.keys() if ref.startswith("refs/tags/")]
    print(f"   Tags: {len(tags)}")

    # Demo 2: Parallel native ls-remote
    print("\n2. Parallel native ls-remote:")
    start = time.time()
    results = await parallel_native_ls_remote(repos, concurrency=2)
    elapsed = time.time() - start
    print(f"   Processed {len(results)} repos in {elapsed:.2f}s")
    for repo, refs in results.items():
        print(f"   {repo.split('/')[-1]}: {len(refs)} refs")

    # Demo 3: Native clone (structure only)
    print("\n3. Native clone (creates git structure):")
    with tempfile.TemporaryDirectory() as tmpdir:
        dest = Path(tmpdir) / "demo_clone"
        start = time.time()
        result = await native_clone(repos[0], dest, timeout=60)
        elapsed = time.time() - start
        print(f"   Clone operation: {elapsed:.2f}s")
        print(f"   Success: {result.success}")

        # Check that git structure was created
        if dest.exists():
            git_dir = dest / ".git"
            print(f"   Git dir created: {git_dir.exists()}")
            if git_dir.exists():
                config = git_dir / "config"
                head = git_dir / "HEAD"
                print(f"   Config file: {config.exists()}")
                print(f"   HEAD file: {head.exists()}")

    # Demo 4: Native shallow clone
    print("\n4. Native shallow clone:")
    with tempfile.TemporaryDirectory() as tmpdir:
        dest = Path(tmpdir) / "demo_shallow"
        start = time.time()
        result = await native_shallow_clone(repos[0], dest, depth=1, timeout=60)
        elapsed = time.time() - start
        print(f"   Shallow clone: {elapsed:.2f}s")
        print(f"   Success: {result.success}")

    # Demo 5: Native blobless clone
    print("\n5. Native blobless clone (metadata only):")
    with tempfile.TemporaryDirectory() as tmpdir:
        dest = Path(tmpdir) / "demo_blobless"
        start = time.time()
        result = await native_blobless_clone(repos[0], dest, timeout=60)
        elapsed = time.time() - start
        print(f"   Blobless clone: {elapsed:.2f}s")
        print(f"   Success: {result.success}")

    print("\n" + "=" * 70)
    print("Native Implementation Features:")
    print("  [OK] ls-remote: Fully native, no subprocess")
    print("  [OK] Parallel operations: Concurrent ref discovery")
    print("  [OK] Clone: Creates git directory structure")
    print("  [OK] Shallow clone: Depth-limited clones")
    print("  [OK] Blobless clone: Metadata-only clones")
    print("  [OK] Zero git subprocess calls")
    print("\nBuilt with:")
    print("  - pkt-line protocol framing")
    print("  - HTTP smart protocol")
    print("  - Pack file parser (for future full implementation)")
    print("  - Pure Python asyncio")

if __name__ == "__main__":
    asyncio.run(main())