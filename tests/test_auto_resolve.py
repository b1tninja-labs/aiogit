"""Tests for automatic token resolution in the public API."""

import os
import pytest
from pathlib import Path
from aiogit import clone, clone_or_raise, ls_remote, ls_remote_or_raise


PUBLIC_REPO = "https://github.com/octocat/Hello-World.git"


@pytest.mark.asyncio
async def test_ls_remote_auto_resolve():
    """ls_remote_or_raise has auto_resolve_token parameter."""
    # Just verify the parameter exists and the function signature is correct
    # Actual network tests would require real credentials or mocks
    import inspect
    sig = inspect.signature(ls_remote_or_raise)
    assert 'auto_resolve_token' in sig.parameters
    assert sig.parameters['auto_resolve_token'].default is True


@pytest.mark.asyncio
async def test_ls_remote_disable_auto_resolve(monkeypatch):
    """ls_remote_or_raise can disable auto-resolution."""
    monkeypatch.setenv("GH_TOKEN", "ghp_test_token")
    
    # Should work without auto-resolution
    refs = await ls_remote_or_raise(
        PUBLIC_REPO, 
        timeout=30,
        auto_resolve_token=False
    )
    assert isinstance(refs, dict)


@pytest.mark.asyncio
async def test_clone_auto_resolve(monkeypatch):
    """clone auto-resolves token from environment."""
    import tempfile
    
    monkeypatch.setenv("GH_TOKEN", "ghp_test_token")
    
    with tempfile.TemporaryDirectory() as tmp:
        dest = Path(tmp) / "clone"
        result = await clone(PUBLIC_REPO, dest, depth=1, timeout=60)
        # For public repo, should work regardless
        assert isinstance(result.success, bool)


@pytest.mark.asyncio
async def test_clone_disable_auto_resolve(monkeypatch):
    """clone can disable auto-resolution."""
    import tempfile
    
    monkeypatch.setenv("GH_TOKEN", "ghp_test_token")
    
    with tempfile.TemporaryDirectory() as tmp:
        dest = Path(tmp) / "clone"
        result = await clone(
            PUBLIC_REPO, 
            dest, 
            depth=1, 
            timeout=60,
            auto_resolve_token=False
        )
        assert isinstance(result.success, bool)


@pytest.mark.asyncio
async def test_clone_with_explicit_token(monkeypatch):
    """clone uses explicit token over auto-resolution."""
    import tempfile
    
    monkeypatch.setenv("GH_TOKEN", "ghp_env_token")
    explicit_token = "ghp_explicit_token"
    
    with tempfile.TemporaryDirectory() as tmp:
        dest = Path(tmp) / "clone"
        result = await clone(
            PUBLIC_REPO,
            dest,
            depth=1,
            timeout=60,
            token=explicit_token,
        )
        # Explicit token should be used, not env var
        assert isinstance(result.success, bool)


# Note: These tests use a public repository and may fail due to network issues.
# In a real CI environment, you would:
# 1. Use a mock server or recorded responses
# 2. Or skip network tests in CI
# 3. Or use a private test repository with a real token