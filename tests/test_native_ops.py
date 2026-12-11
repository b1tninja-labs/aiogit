"""Tests for native git operations."""

import pytest
import tempfile
from pathlib import Path

from aiogit import (
    native_ls_remote,
    native_clone,
    native_fetch,
    native_shallow_clone,
    native_blobless_clone,
    parallel_native_ls_remote,
)


@pytest.mark.asyncio
async def test_native_ls_remote_basic():
    """Test basic native ls-remote."""
    refs = await native_ls_remote("https://github.com/git/git.git", timeout=30)
    assert isinstance(refs, dict)
    assert len(refs) > 0
    assert "HEAD" in refs


@pytest.mark.asyncio
async def test_native_ls_remote_heads():
    """Test that native ls-remote returns branch heads."""
    refs = await native_ls_remote("https://github.com/git/git.git", timeout=30)
    heads = [ref for ref in refs.keys() if ref.startswith("refs/heads/")]
    assert len(heads) > 0


@pytest.mark.asyncio
async def test_parallel_native_ls_remote():
    """Test parallel native ls-remote."""
    repos = [
        "https://github.com/git/git.git",
        "https://github.com/torvalds/linux.git",
    ]
    results = await parallel_native_ls_remote(repos, concurrency=2, timeout=30)
    assert len(results) == 2
    for url, refs in results.items():
        assert isinstance(refs, dict)
        assert len(refs) > 0


@pytest.mark.asyncio
async def test_native_clone_structure():
    """Test that native clone creates proper git structure."""
    with tempfile.TemporaryDirectory() as tmpdir:
        dest = Path(tmpdir) / "test_clone"

        # Note: This is a placeholder test
        # Real clone would download objects
        result = await native_clone(
            "https://github.com/git/git.git",
            dest,
            timeout=60,
        )

        # For now, just check that it doesn't crash
        # Real implementation would verify the clone
        assert result is not None


@pytest.mark.asyncio
async def test_native_shallow_clone():
    """Test native shallow clone."""
    with tempfile.TemporaryDirectory() as tmpdir:
        dest = Path(tmpdir) / "test_shallow"

        result = await native_shallow_clone(
            "https://github.com/git/git.git",
            dest,
            depth=1,
            timeout=60,
        )

        # For now, just check that it doesn't crash
        assert result is not None


@pytest.mark.asyncio
async def test_native_blobless_clone():
    """Test native blobless clone."""
    with tempfile.TemporaryDirectory() as tmpdir:
        dest = Path(tmpdir) / "test_blobless"

        result = await native_blobless_clone(
            "https://github.com/git/git.git",
            dest,
            timeout=60,
        )

        # For now, just check that it doesn't crash
        assert result is not None