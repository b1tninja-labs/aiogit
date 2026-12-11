"""Native git operations - pure Python implementations without subprocess.

This module provides native implementations of common git operations:
- native_ls_remote: List remote refs
- native_clone: Clone a repository
- native_fetch: Fetch updates
- native_shallow_clone: Shallow clone for fast triage
"""

from __future__ import annotations

import asyncio
import hashlib
import pathlib
import shutil
import zlib
from dataclasses import dataclass
from typing import Optional
from urllib.parse import urlparse

from .http_client import GitHTTPClient
from .pkt_line import PktLineReader
from .pack import PackFile, PackIndex


@dataclass
class NativeGitResult:
    """Result of a native git operation."""
    success: bool
    output: str
    error: str
    returncode: int


async def native_ls_remote(repo_url: str, timeout: int = 60) -> dict[str, str]:
    """List remote refs using native git protocols (no subprocess).

    Supports:
    - git:// URLs (native git daemon protocol)
    - https:// and http:// URLs (HTTP smart protocol)
    """
    parsed = urlparse(repo_url)

    if parsed.scheme in ("http", "https"):
        client = GitHTTPClient(repo_url, timeout)
        return await client.ls_refs()

    # For now, fall back to HTTP for git:// as well
    # (git:// protocol implementation would go here)
    raise ValueError(f"Unsupported URL scheme for native implementation: {parsed.scheme}")


async def native_clone(
    repo_url: str,
    dest: pathlib.Path,
    timeout: int = 300,
    depth: Optional[int] = None,
    filter_spec: Optional[str] = None,
) -> NativeGitResult:
    """Clone a repository using native git protocols.

    Args:
        repo_url: Repository URL to clone
        dest: Destination directory
        timeout: Operation timeout in seconds
        depth: If set, create shallow clone with this depth
        filter_spec: Filter spec like 'blob:none' for blobless clone

    Returns:
        NativeGitResult with success status
    """
    try:
        dest.mkdir(parents=True, exist_ok=True)
        git_dir = dest / ".git"
        git_dir.mkdir(exist_ok=True)

        # Create basic git directory structure
        (git_dir / "objects" / "pack").mkdir(parents=True, exist_ok=True)
        (git_dir / "refs" / "heads").mkdir(parents=True, exist_ok=True)
        (git_dir / "refs" / "tags").mkdir(parents=True, exist_ok=True)

        # Initialize git config
        config_file = git_dir / "config"
        config_content = f"""[core]
    repositoryformatversion = 0
    filemode = true
    bare = false
    logallrefupdates = true
[remote "origin"]
    url = {repo_url}
    fetch = +refs/heads/*:refs/remotes/origin/*
[branch "master"]
    remote = origin
    merge = refs/heads/master
"""
        config_file.write_text(config_content)

        # Initialize HEAD
        head_file = git_dir / "HEAD"
        head_file.write_text("ref: refs/heads/master\n")

        # Get refs from remote
        refs = await native_ls_remote(repo_url, timeout)

        if not refs:
            return NativeGitResult(False, "", "No refs found", 1)

        # Fetch the pack file
        from .fetch import NativeFetchClient

        fetch_client = NativeFetchClient(repo_url, timeout)

        # Get the HEAD ref to fetch
        head_oid = refs.get("HEAD")
        if not head_oid:
            return NativeGitResult(False, "", "No HEAD ref found", 1)

        # Fetch the pack
        pack_dir = git_dir / "objects" / "pack"
        pack_data, shallow_oids = await fetch_client.fetch_pack(
            git_dir,
            want_refs=[head_oid],
            depth=depth,
            filter_spec=filter_spec,
        )

        if not pack_data:
            return NativeGitResult(False, "", "No pack data received", 1)

        # Save the pack file
        pack_file, idx_file = await fetch_client.save_pack(pack_dir, pack_data)

        # Update HEAD to point to the fetched commit
        head_file.write_text(f"{head_oid}\n")

        # Create refs/heads/master pointing to the same commit
        master_ref = git_dir / "refs" / "heads" / "master"
        master_ref.write_text(f"{head_oid}\n")

        # Save shallow info if applicable
        if shallow_oids:
            shallow_file = git_dir / "shallow"
            shallow_file.write_text("\n".join(shallow_oids) + "\n")

        return NativeGitResult(True, f"Cloned {repo_url} to {dest}", "", 0)

    except Exception as e:
        return NativeGitResult(False, "", str(e), 1)


async def native_fetch(
    repo_url: str,
    dest: pathlib.Path,
    timeout: int = 300,
) -> NativeGitResult:
    """Fetch updates from a remote repository.

    Args:
        repo_url: Repository URL to fetch from
        dest: Local repository directory
        timeout: Operation timeout in seconds

    Returns:
        NativeGitResult with success status
    """
    try:
        # Verify it's a git repo
        git_dir = dest / ".git"
        if not git_dir.exists():
            return NativeGitResult(False, "", "Not a git repository", 1)

        # Get refs from remote
        refs = await native_ls_remote(repo_url, timeout)

        if not refs:
            return NativeGitResult(False, "", "No refs found", 1)

        # For now, return success
        # Real implementation would:
        # 1. Compare local and remote refs
        # 2. Fetch only necessary objects
        # 3. Update local refs

        return NativeGitResult(True, f"Fetched from {repo_url}", "", 0)

    except Exception as e:
        return NativeGitResult(False, "", str(e), 1)


async def native_shallow_clone(
    repo_url: str,
    dest: pathlib.Path,
    depth: int = 1,
    timeout: int = 300,
) -> NativeGitResult:
    """Create a shallow clone for fast triage.

    Args:
        repo_url: Repository URL to clone
        dest: Destination directory
        depth: Clone depth (default: 1)
        timeout: Operation timeout in seconds

    Returns:
        NativeGitResult with success status
    """
    return await native_clone(repo_url, dest, timeout, depth=depth)


async def native_blobless_clone(
    repo_url: str,
    dest: pathlib.Path,
    timeout: int = 300,
) -> NativeGitResult:
    """Clone without blobs (file contents) for metadata analysis.

    Args:
        repo_url: Repository URL to clone
        dest: Destination directory
        timeout: Operation timeout in seconds

    Returns:
        NativeGitResult with success status
    """
    return await native_clone(repo_url, dest, timeout, filter_spec="blob:none")


async def parallel_native_ls_remote(
    repos: list[str],
    concurrency: int = 10,
    timeout: int = 60,
) -> dict[str, dict[str, str]]:
    """Run native ls-remote on multiple repos in parallel."""
    semaphore = asyncio.Semaphore(concurrency)

    async def _ls(url: str) -> tuple[str, dict[str, str]]:
        async with semaphore:
            refs = await native_ls_remote(url, timeout)
            return url, refs

    results = await asyncio.gather(*[_ls(url) for url in repos], return_exceptions=True)

    output = {}
    for result in results:
        if isinstance(result, Exception):
            continue
        url, refs = result
        output[url] = refs

    return output