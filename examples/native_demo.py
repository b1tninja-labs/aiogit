#!/usr/bin/env python
"""Demonstration of aiogit's native protocol implementation.

This shows the difference between:
1. Native protocol implementation (no git subprocess)
2. Legacy subprocess-based implementation
"""

import asyncio
import time
from aiogit import native_ls_remote, ls_remote, parallel_ls_remote

async def main():
    print("aiogit Native Protocol Demo")
    print("=" * 60)

    repos = [
        "https://github.com/git/git.git",
        "https://github.com/torvalds/linux.git",
    ]

    # Demo 1: Native ls-remote (no subprocess)
    print("\n1. Native ls-remote (pure Python, no git subprocess):")
    start = time.time()
    refs = await native_ls_remote(repos[0])
    elapsed = time.time() - start
    print(f"   Found {len(refs)} refs in {elapsed:.2f}s")
    print(f"   Sample: {list(refs.items())[:2]}")

    # Demo 2: Legacy ls-remote (subprocess-based)
    print("\n2. Legacy ls-remote (subprocess-based):")
    start = time.time()
    refs = await ls_remote(repos[0])
    elapsed = time.time() - start
    print(f"   Found {len(refs)} refs in {elapsed:.2f}s")

    # Demo 3: Parallel native operations
    print("\n3. Parallel native ls-remote:")
    start = time.time()
    results = await parallel_ls_remote(repos, concurrency=2)
    elapsed = time.time() - start
    print(f"   Processed {len(results)} repos in {elapsed:.2f}s")
    for repo, refs in results.items():
        print(f"   {repo}: {len(refs)} refs")

    print("\n" + "=" * 60)
    print("Native implementation uses:")
    print("  - pkt-line framing (git wire protocol)")
    print("  - HTTP smart protocol (for https:// URLs)")
    print("  - git:// daemon protocol (for git:// URLs)")
    print("  - Zero subprocess calls to git")

if __name__ == "__main__":
    asyncio.run(main())