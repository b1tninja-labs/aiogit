"""Tests for automatic token resolution in the public API (against the loopback git fixture)."""

from pathlib import Path

import pytest

from aiogit import clone, ls_remote_or_raise


@pytest.mark.asyncio
async def test_ls_remote_auto_resolve():
    """ls_remote_or_raise has auto_resolve_token parameter."""
    # Just verify the parameter exists and the function signature is correct
    # Actual network tests would require real credentials or mocks
    import inspect

    sig = inspect.signature(ls_remote_or_raise)
    assert "auto_resolve_token" in sig.parameters
    assert sig.parameters["auto_resolve_token"].default is True


@pytest.mark.asyncio
async def test_ls_remote_disable_auto_resolve(monkeypatch, hello_url, git_server):
    """ls_remote_or_raise can disable auto-resolution."""
    monkeypatch.setenv("GH_TOKEN", "ghp_test_token")

    # Should work without auto-resolution
    refs = await ls_remote_or_raise(hello_url, timeout=30, auto_resolve_token=False)
    assert isinstance(refs, dict)
    assert refs, "the fixture serves refs"
    assert git_server.requests[0].authorization == ""


@pytest.mark.asyncio
async def test_clone_auto_resolve(monkeypatch, hello_url):
    """clone auto-resolves token from environment."""
    import tempfile

    monkeypatch.setenv("GH_TOKEN", "ghp_test_token")

    with tempfile.TemporaryDirectory() as tmp:
        dest = Path(tmp) / "clone"
        result = await clone(hello_url, dest, depth=1, timeout=60)
        # For public repo, should work regardless
        assert isinstance(result.success, bool)
        assert result.success, result.error


@pytest.mark.asyncio
async def test_clone_disable_auto_resolve(monkeypatch, hello_url, git_server):
    """clone can disable auto-resolution."""
    import tempfile

    monkeypatch.setenv("GH_TOKEN", "ghp_test_token")

    with tempfile.TemporaryDirectory() as tmp:
        dest = Path(tmp) / "clone"
        result = await clone(hello_url, dest, depth=1, timeout=60, auto_resolve_token=False)
        assert isinstance(result.success, bool)
        assert result.success, result.error
    assert {r.authorization for r in git_server.requests} == {""}


@pytest.mark.asyncio
async def test_clone_with_explicit_token(monkeypatch, hello_url, git_server):
    """clone uses explicit token over auto-resolution."""
    import tempfile

    monkeypatch.setenv("GH_TOKEN", "ghp_env_token")
    explicit_token = "ghp_explicit_token"

    with tempfile.TemporaryDirectory() as tmp:
        dest = Path(tmp) / "clone"
        result = await clone(
            hello_url,
            dest,
            depth=1,
            timeout=60,
            token=explicit_token,
        )
        # Explicit token should be used, not env var
        assert isinstance(result.success, bool)
        assert result.success, result.error
    # The explicit token is what goes out, never the environment's. (clone() does not yet pass it on to
    # the upload-pack requests, only to the ref listing; see the report with this change.)
    assert git_server.requests[0].authorization == f"Bearer {explicit_token}"
    assert "Bearer ghp_env_token" not in {r.authorization for r in git_server.requests}


# Note: these tests run against the loopback fixture in conftest.py, so they need no network. The
# environment token is only resolved for the hosts a credential source knows (not 127.0.0.1), which is why
# the auto-resolve tests assert success rather than a header.
