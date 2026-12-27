"""Unit tests for HTTPS authentication with personal access tokens.

These tests verify that the token parameter is properly passed through the
API and injected into HTTP Authorization headers, without requiring network access.
"""

from aiogit.core.protocol.upload_pack import GitProtocolV2Client
from aiogit.core.transport.http import GitHTTPClient


def test_git_http_client_accepts_token():
    """GitHTTPClient accepts a token parameter."""
    client = GitHTTPClient("https://github.com/test/repo.git", token="ghp_test123")
    assert client.token == "ghp_test123"


def test_git_http_client_auth_headers_with_token():
    """GitHTTPClient builds Authorization header when token is present."""
    client = GitHTTPClient("https://github.com/test/repo.git", token="ghp_test123")
    headers = client._auth_headers()
    assert headers == {"Authorization": "Basic eC1hY2Nlc3MtdG9rZW46Z2hwX3Rlc3QxMjM="}


def test_git_http_client_auth_headers_without_token():
    """GitHTTPClient returns empty headers when no token is present."""
    client = GitHTTPClient("https://github.com/test/repo.git")
    headers = client._auth_headers()
    assert headers == {}


def test_git_protocol_v2_client_accepts_token():
    """GitProtocolV2Client accepts a token parameter."""
    client = GitProtocolV2Client("https://github.com/test/repo.git", token="ghp_test123")
    assert client.token == "ghp_test123"


def test_git_protocol_v2_client_auth_headers_with_token():
    """GitProtocolV2Client builds Authorization header when token is present."""
    client = GitProtocolV2Client("https://github.com/test/repo.git", token="ghp_test123")
    headers = client._auth_headers()
    assert headers == {"Authorization": "Basic eC1hY2Nlc3MtdG9rZW46Z2hwX3Rlc3QxMjM="}


def test_git_protocol_v2_client_auth_headers_without_token():
    """GitProtocolV2Client returns empty headers when no token is present."""
    client = GitProtocolV2Client("https://github.com/test/repo.git")
    headers = client._auth_headers()
    assert headers == {}


def test_ops_ls_remote_or_raise_signature():
    """ls_remote_or_raise accepts a token parameter."""
    import inspect

    from aiogit import ls_remote_or_raise

    sig = inspect.signature(ls_remote_or_raise)
    assert "token" in sig.parameters
    assert sig.parameters["token"].default is None


def test_ops_clone_signature():
    """clone accepts a token parameter."""
    import inspect

    from aiogit import clone

    sig = inspect.signature(clone)
    assert "token" in sig.parameters
    assert sig.parameters["token"].default is None


# Integration tests with actual network access would go here, but they require:
# 1. A private test repository
# 2. A personal access token with 'repo' scope
# 3. Network access
#
# Those tests are in test_auth.py and are skipped when no token is available.
