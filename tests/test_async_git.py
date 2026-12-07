"""Tests for aiogit."""

import pytest
from pathlib import Path
import tempfile

from aiogit import (
    ls_remote,
    shallow_clone,
    blobless_clone,
    inspect_repo,
    parallel_ls_remote,
    parallel_shallow_clone,
)


@pytest.mark.asyncio
async def test_ls_remote():
    """Test ls-remote returns refs."""
    # Use a small public repo
    refs = await ls_remote("https://github.com/git/git.git", timeout=30)
    assert isinstance(refs, dict)
    # git/git has many refs
    assert len(refs) > 0


@pytest.mark.asyncio
async def test_shallow_clone():
    """Test shallow clone creates a repo."""
    with tempfile.TemporaryDirectory() as tmpdir:
        dest = Path(tmpdir) / "test_clone"
        result = await shallow_clone(
            "https://github.com/git/git.git",
            dest,
            depth=1,
            timeout=60,
        )
        assert result.success
        assert dest.exists()
        assert (dest / ".git").exists()


@pytest.mark.asyncio
async def test_blobless_clone():
    """Test blobless clone skips file contents."""
    with tempfile.TemporaryDirectory() as tmpdir:
        dest = Path(tmpdir) / "test_blobless"
        result = await blobless_clone(
            "https://github.com/git/git.git",
            dest,
            timeout=60,
        )
        assert result.success
        assert dest.exists()


@pytest.mark.asyncio
async def test_inspect_repo():
    """Test repo inspection."""
    with tempfile.TemporaryDirectory() as tmpdir:
        dest = Path(tmpdir) / "test_repo"
        await shallow_clone(
            "https://github.com/git/git.git",
            dest,
            depth=1,
            timeout=60,
        )
        
        info = await inspect_repo(dest)
        assert info["exists"]
        assert "commit_count" in info
        assert info["commit_count"] >= 1


@pytest.mark.asyncio
async def test_parallel_ls_remote():
    """Test parallel ls-remote operations."""
    repos = [
        "https://github.com/git/git.git",
        "https://github.com/torvalds/linux.git",
    ]
    results = await parallel_ls_remote(repos, concurrency=2, timeout=30)
    assert len(results) == 2
    for url, refs in results.items():
        assert isinstance(refs, dict)


@pytest.mark.asyncio
async def test_parallel_shallow_clone():
    """Test parallel shallow clones."""
    with tempfile.TemporaryDirectory() as tmpdir:
        dest_dir = Path(tmpdir)
        repos = [
            "https://github.com/git/git.git",
            "https://github.com/torvalds/linux.git",
        ]
        results = await parallel_shallow_clone(
            repos,
            dest_dir,
            concurrency=2,
            depth=1,
            timeout=60,
        )
        assert len(results) == 2
        for repo, op in results.items():
            assert op.success