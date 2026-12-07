"""Custom async git implementation using git's native protocols.

Leverages:
- git ls-remote for cheap ref discovery (no data transfer)
- git fetch --filter=blob:none for blob-less clones (triage without full data)
- git fetch --depth=1 for shallow clones (fast analysis)
- Async subprocess management for parallel operations
"""

from __future__ import annotations

import asyncio
import os
import pathlib
import shutil
from collections.abc import Callable
from dataclasses import dataclass

_ENV = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}


@dataclass
class GitOperation:
    """Result of a git operation."""

    success: bool
    output: str
    error: str
    returncode: int


async def _run_git(args: list[str], timeout: int = 300) -> GitOperation:
    """Run a git command asynchronously."""
    try:
        proc = await asyncio.create_subprocess_exec(
            "git", *args,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=_ENV,
        )
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout)
        return GitOperation(
            success=proc.returncode == 0,
            output=stdout.decode(errors="replace"),
            error=stderr.decode(errors="replace"),
            returncode=proc.returncode or 0,
        )
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        return GitOperation(False, "", f"timeout after {timeout}s", -1)
    except Exception as e:
        return GitOperation(False, "", str(e), -1)


async def ls_remote(repo_url: str, timeout: int = 60) -> dict[str, str]:
    """List remote refs without downloading data."""
    result = await _run_git(["ls-remote", repo_url], timeout)
    if not result.success:
        return {}

    refs = {}
    for line in result.output.splitlines():
        parts = line.split("\t")
        if len(parts) >= 2:
            sha, ref = parts[0], parts[1]
            refs[ref] = sha

    return refs


async def shallow_clone(repo_url: str, dest: pathlib.Path, depth: int = 1, timeout: int = 300) -> GitOperation:
    """Shallow clone for fast triage."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.exists():
        shutil.rmtree(dest)

    return await _run_git(
        ["clone", f"--depth={depth}", repo_url, str(dest)],
        timeout,
    )


async def blobless_clone(repo_url: str, dest: pathlib.Path, timeout: int = 300) -> GitOperation:
    """Clone without blobs (file contents) for metadata analysis."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.exists():
        shutil.rmtree(dest)

    # Use --filter=blob:none to skip file contents
    # Note: requires git 2.17+ and server support (GitHub supports it)
    return await _run_git(
        ["clone", "--filter=blob:none", repo_url, str(dest)],
        timeout,
    )


async def fetch_updates(
    dest: pathlib.Path,
    remote: str = "origin",
    prune: bool = True,
    timeout: int = 300,
) -> GitOperation:
    """Fetch updates for an existing mirror."""
    args = ["-C", str(dest), "fetch"]
    if prune:
        args.append("--prune")
    args.extend([remote, "--tags"])

    return await _run_git(args, timeout)


async def inspect_repo(path: pathlib.Path) -> dict[str, any]:
    """Inspect a local repo for triage (no network)."""
    if not path.exists() or not (path / ".git").exists():
        return {"error": "not a git repo"}

    result = {
        "path": str(path),
        "exists": True,
    }

    # Get basic info
    info = await _run_git(["-C", str(path), "rev-parse", "--git-dir"])
    if info.success:
        result["git_dir"] = info.output.strip()

    # Count commits (shallow if depth=1)
    count = await _run_git(["-C", str(path), "rev-list", "--all", "--count"])
    if count.success:
        result["commit_count"] = int(count.output.strip())

    # Get branches
    branches = await _run_git(["-C", str(path), "branch", "-a"])
    if branches.success:
        result["branches"] = len(branches.output.strip().split("\n"))

    # Get tags
    tags = await _run_git(["-C", str(path), "tag", "-l"])
    if tags.success:
        result["tags"] = len(tags.output.strip().split("\n")) if tags.output.strip() else 0

    # Get repo size
    size = await _run_git(["-C", str(path), "count-objects", "-v"])
    if size.success:
        for line in size.output.splitlines():
            if line.startswith("size-pack:"):
                result["size_kb"] = int(line.split(":")[1].strip())
                break

    return result


async def parallel_ls_remote(
    repos: list[str],
    concurrency: int = 10,
    timeout: int = 60,
) -> dict[str, dict[str, str]]:
    """Run ls-remote on multiple repos in parallel."""
    semaphore = asyncio.Semaphore(concurrency)

    async def _ls(url: str) -> tuple[str, dict[str, str]]:
        async with semaphore:
            refs = await ls_remote(url, timeout)
            return url, refs

    results = await asyncio.gather(*[_ls(url) for url in repos], return_exceptions=True)

    output = {}
    for result in results:
        if isinstance(result, Exception):
            continue
        url, refs = result
        output[url] = refs

    return output


async def parallel_shallow_clone(
    repos: list[str],
    dest_dir: pathlib.Path,
    concurrency: int = 5,
    depth: int = 1,
    timeout: int = 300,
) -> dict[str, GitOperation]:
    """Shallow clone multiple repos in parallel for triage."""
    semaphore = asyncio.Semaphore(concurrency)

    async def _clone(repo: str) -> tuple[str, GitOperation]:
        async with semaphore:
            name = repo.split("/")[-1] if "/" in repo else repo
            dest = dest_dir / name
            result = await shallow_clone(repo, dest, depth, timeout)
            return repo, result

    results = await asyncio.gather(*[_clone(repo) for repo in repos], return_exceptions=True)

    output = {}
    for result in results:
        if isinstance(result, Exception):
            continue
        repo, op = result
        output[repo] = op

    return output


async def cleanup_temp_dirs(*paths: pathlib.Path):
    """Remove temporary directories."""
    for path in paths:
        if path.exists():
            shutil.rmtree(path, ignore_errors=True)