"""Tests for HTTPS authentication with personal access tokens.

These tests verify that the token parameter is properly passed through the
API and injected into HTTP Authorization headers. The "public repository" is
the loopback fixture in ``conftest.py``, which serves Hello-World to anyone.
"""

import pytest

from aiogit import (
    clone,
    ls_remote,
    ls_remote_or_raise,
)


@pytest.mark.asyncio
async def test_ls_remote_without_token(hello_url):
    """ls_remote works without a token for public repos."""
    refs = await ls_remote(hello_url, timeout=30)
    assert len(refs) > 0
    assert "HEAD" in refs


@pytest.mark.asyncio
async def test_ls_remote_with_token_parameter(hello_url, git_server):
    """ls_remote accepts a token parameter (even for public repos)."""
    # Using a dummy token - should still work for public repos
    # The token is just ignored if not needed
    refs = await ls_remote_or_raise(
        hello_url,
        timeout=30,
        token="ghp_test_token_should_be_ignored_for_public",
    )
    assert len(refs) > 0
    # The token went out as a bearer credential.
    assert (
        git_server.requests[0].authorization == "Bearer ghp_test_token_should_be_ignored_for_public"
    )


@pytest.mark.asyncio
async def test_clone_without_token(hello_url):
    """clone works without a token for public repos."""
    import tempfile
    from pathlib import Path

    with tempfile.TemporaryDirectory() as tmp:
        dest = Path(tmp) / "clone"
        result = await clone(hello_url, dest, depth=1, timeout=60)
        assert result.success
        assert result.commit_oid


@pytest.mark.asyncio
async def test_clone_with_token_parameter(hello_url):
    """clone accepts a token parameter (even for public repos)."""
    import tempfile
    from pathlib import Path

    with tempfile.TemporaryDirectory() as tmp:
        dest = Path(tmp) / "clone"
        result = await clone(
            hello_url,
            dest,
            depth=1,
            timeout=60,
            token="ghp_test_token_should_be_ignored_for_public",
        )
        assert result.success
        assert result.commit_oid


# Note: Testing with actual private repositories requires:
# 1. A private test repository
# 2. A personal access token with 'repo' scope
# 3. Environment variable or config for the token
#
# Example of how that would work:
#
# @pytest.mark.asyncio
# @pytest.mark.skipif(not os.environ.get("GITHUB_TOKEN"), reason="No token")
# async def test_ls_remote_private_with_token():
#     """ls_remote works with a token for private repos."""
#     token = os.environ["GITHUB_TOKEN"]
#     private_repo = "https://github.com/test-org/private-test.git"
#     refs = await ls_remote_or_raise(private_repo, timeout=30, token=token)
#     assert len(refs) > 0
#
# @pytest.mark.asyncio
# @pytest.mark.skipif(not os.environ.get("GITHUB_TOKEN"), reason="No token")
# async def test_clone_private_with_token():
#     """clone works with a token for private repos."""
#     import tempfile
#     from pathlib import Path
#
#     token = os.environ["GITHUB_TOKEN"]
#     private_repo = "https://github.com/test-org/private-test.git"
#
#     with tempfile.TemporaryDirectory() as tmp:
#         dest = Path(tmp) / "clone"
#         result = await clone(private_repo, dest, depth=1, timeout=60, token=token)
#         assert result.success
#         assert result.commit_oid
