"""Tests for authentication token resolution."""

import pytest

import aiogit.auth.credentials as creds
from aiogit.auth.credentials import (
    check_gh_available,
    get_auth_info,
    get_token_for_url,
    resolve_github_token,
)


@pytest.fixture(autouse=True)
def _fresh_default_manager():
    """Reset the module-level default manager so env changes take effect."""
    creds._default_manager = None
    yield
    creds._default_manager = None


def test_resolve_token_from_env_gh_token(monkeypatch):
    """resolve_github_token finds GH_TOKEN environment variable."""
    monkeypatch.setenv("GH_TOKEN", "ghp_test_gh_token")
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)

    token = resolve_github_token()
    assert token == "ghp_test_gh_token"


def test_resolve_token_from_env_github_token(monkeypatch):
    """resolve_github_token finds GITHUB_TOKEN environment variable."""
    monkeypatch.delenv("GH_TOKEN", raising=False)
    monkeypatch.setenv("GITHUB_TOKEN", "ghp_test_github_token")

    token = resolve_github_token()
    assert token == "ghp_test_github_token"


def test_resolve_token_prefers_gh_token(monkeypatch):
    """resolve_github_token prefers GH_TOKEN over GITHUB_TOKEN."""
    monkeypatch.setenv("GH_TOKEN", "ghp_first")
    monkeypatch.setenv("GITHUB_TOKEN", "ghp_second")

    token = resolve_github_token()
    assert token == "ghp_first"


def test_resolve_token_no_env_vars(monkeypatch):
    """resolve_github_token returns None when no env vars set."""
    monkeypatch.delenv("GH_TOKEN", raising=False)
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)

    # This will try gh CLI and keyring, which may or may not be available
    # We just verify it doesn't crash
    token = resolve_github_token()
    # Token could be None or from gh/keyring
    assert token is None or isinstance(token, str)


def test_get_token_for_url_github_com(monkeypatch):
    """get_token_for_url extracts hostname and resolves token."""
    monkeypatch.setenv("GH_TOKEN", "ghp_test_token")

    token = get_token_for_url("https://github.com/org/repo.git")
    assert token == "ghp_test_token"


def test_get_token_for_url_enterprise(monkeypatch):
    """get_token_for_url works with GitHub Enterprise URLs."""
    monkeypatch.setenv("GH_TOKEN", "ghp_enterprise_token")

    token = get_token_for_url("https://git.company.com/org/repo.git")
    assert token == "ghp_enterprise_token"


def test_check_gh_available():
    """check_gh_available doesn't crash."""
    # Just verify it returns a boolean
    result = check_gh_available()
    assert isinstance(result, bool)


def test_get_auth_info():
    """get_auth_info returns expected structure."""
    info = get_auth_info()

    assert isinstance(info, dict)
    # Keys are the sources' display names (see CredentialSource.name).
    assert "environment variables" in info
    assert "GitHub CLI" in info
    assert "system keyring" in info

    for value in info.values():
        assert isinstance(value, bool)


def test_get_auth_info_with_env_token(monkeypatch):
    """get_auth_info detects environment token."""
    monkeypatch.setenv("GH_TOKEN", "ghp_test")

    info = get_auth_info()
    assert info["environment variables"] is True


# Integration tests (require gh to be installed)
@pytest.mark.skipif(not check_gh_available(), reason="gh not available")
def test_resolve_token_from_gh_cli():
    """resolve_github_token can get token from gh CLI."""
    token = resolve_github_token()
    # If gh is available and authenticated, this should work
    # We can't assert the exact token, just that it doesn't crash
    assert token is None or isinstance(token, str)
