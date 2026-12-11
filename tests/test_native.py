"""Tests for native git protocol implementation."""

import pytest
from aiogit import native_ls_remote


@pytest.mark.asyncio
async def test_native_ls_remote_https():
    """Test native ls-remote with HTTPS URL."""
    # Use a small public repo
    refs = await native_ls_remote("https://github.com/git/git.git", timeout=30)
    assert isinstance(refs, dict)
    assert len(refs) > 0

    # Check that HEAD is present
    assert "HEAD" in refs

    # Check that refs/heads exists
    heads = [ref for ref in refs.keys() if ref.startswith("refs/heads/")]
    assert len(heads) > 0


@pytest.mark.asyncio
async def test_native_ls_remote_invalid_url():
    """Test native ls-remote with invalid URL."""
    with pytest.raises(ValueError):
        await native_ls_remote("invalid://example.com/repo.git")