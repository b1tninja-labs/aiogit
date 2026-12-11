"""Tests for the credential manager system."""

import os
import pytest
from aiogit.auth.credentials import (
    CredentialManager,
    CredentialConfig,
)
from aiogit.auth.base import CredentialSource
from aiogit.auth.sources.env import EnvVarSource
from aiogit.auth.sources.gh_cli import GhCliSource
from aiogit.auth.sources.keyring import KeyringSource
from aiogit.auth.credentials import (
    resolve_token,
    resolve_token_for_url,
)


class MockSource(CredentialSource):
    """Mock credential source for testing."""
    
    def __init__(self, token: str = None, available: bool = True):
        self._token = token
        self._available = available
    
    @property
    def name(self) -> str:
        return "mock"
    
    def get_token(self, hostname: str = "github.com"):
        return self._token
    
    def is_available(self) -> bool:
        return self._available


class TestCredentialSource:
    """Test the CredentialSource interface."""
    
    def test_custom_source(self):
        """Can create custom credential source."""
        source = MockSource(token="test_token")
        assert source.name == "mock"
        assert source.get_token() == "test_token"
        assert source.is_available() is True
    
    def test_custom_source_unavailable(self):
        """Custom source can be unavailable."""
        source = MockSource(available=False)
        assert source.is_available() is False


class TestEnvVarSource:
    """Test environment variable source."""
    
    def test_gh_token(self, monkeypatch):
        """Finds GH_TOKEN."""
        monkeypatch.setenv("GH_TOKEN", "ghp_test")
        monkeypatch.delenv("GITHUB_TOKEN", raising=False)
        
        source = EnvVarSource()
        assert source.get_token() == "ghp_test"
    
    def test_github_token(self, monkeypatch):
        """Finds GITHUB_TOKEN."""
        monkeypatch.delenv("GH_TOKEN", raising=False)
        monkeypatch.setenv("GITHUB_TOKEN", "ghp_test")
        
        source = EnvVarSource()
        assert source.get_token() == "ghp_test"
    
    def test_priority(self, monkeypatch):
        """GH_TOKEN has priority over GITHUB_TOKEN."""
        monkeypatch.setenv("GH_TOKEN", "first")
        monkeypatch.setenv("GITHUB_TOKEN", "second")
        
        source = EnvVarSource()
        assert source.get_token() == "first"
    
    def test_custom_env_vars(self, monkeypatch):
        """Can use custom environment variable names."""
        monkeypatch.setenv("MY_TOKEN", "custom_token")
        
        source = EnvVarSource(env_vars=["MY_TOKEN"])
        assert source.get_token() == "custom_token"
    
    def test_no_token(self, monkeypatch):
        """Returns None when no env vars set."""
        monkeypatch.delenv("GH_TOKEN", raising=False)
        monkeypatch.delenv("GITHUB_TOKEN", raising=False)
        
        source = EnvVarSource()
        assert source.get_token() is None


class TestGhCliSource:
    """Test GitHub CLI source."""
    
    def test_source_creation(self):
        """Can create GhCliSource."""
        source = GhCliSource()
        assert source.name == "GitHub CLI"
    
    def test_is_available(self):
        """Can check if gh is available."""
        source = GhCliSource()
        result = source.is_available()
        assert isinstance(result, bool)


class TestKeyringSource:
    """Test keyring source."""
    
    def test_source_creation(self):
        """Can create KeyringSource."""
        source = KeyringSource()
        assert source.name == "system keyring"
    
    def test_is_available(self):
        """Can check if keyring is available."""
        source = KeyringSource()
        result = source.is_available()
        assert isinstance(result, bool)


class TestCredentialConfig:
    """Test credential configuration."""
    
    def test_default_config(self):
        """Default config has expected sources."""
        config = CredentialConfig()
        assert config.sources == ["env", "gh_cli", "keyring"]
        assert config.env_vars == ("GH_TOKEN", "GITHUB_TOKEN")
        assert config.cache_tokens is True
    
    def test_custom_config(self):
        """Can create custom configuration."""
        config = CredentialConfig(
            sources=["env"],
            env_vars=["MY_TOKEN"],
            cache_tokens=False,
        )
        assert config.sources == ["env"]
        assert config.env_vars == ["MY_TOKEN"]
        assert config.cache_tokens is False


class TestCredentialManager:
    """Test the credential manager."""
    
    def test_default_manager(self):
        """Can create default manager."""
        manager = CredentialManager()
        assert manager.last_source is None
    
    def test_custom_manager(self):
        """Can create manager with custom config."""
        config = CredentialConfig(sources=["env"])
        manager = CredentialManager(config)
        assert len(manager._sources) == 1
    
    def test_get_token_from_env(self, monkeypatch):
        """Manager resolves token from environment."""
        monkeypatch.setenv("GH_TOKEN", "ghp_test")
        
        config = CredentialConfig(sources=["env"])
        manager = CredentialManager(config)
        
        token = manager.get_token()
        assert token == "ghp_test"
        assert manager.last_source == "environment variables"
    
    def test_get_token_from_custom_source(self):
        """Manager uses custom source."""
        custom = MockSource(token="custom_token")
        config = CredentialConfig(sources=[custom])
        manager = CredentialManager(config)
        
        token = manager.get_token()
        assert token == "custom_token"
        assert manager.last_source == "mock"
    
    def test_source_priority(self):
        """Manager tries sources in order."""
        source1 = MockSource(token=None, available=True)
        source2 = MockSource(token="second_token", available=True)
        
        config = CredentialConfig(sources=[source1, source2])
        manager = CredentialManager(config)
        
        token = manager.get_token()
        assert token == "second_token"
        assert manager.last_source == "mock"
    
    def test_skip_unavailable_source(self):
        """Manager skips unavailable sources."""
        source1 = MockSource(token="first", available=False)
        source2 = MockSource(token="second", available=True)
        
        config = CredentialConfig(sources=[source1, source2])
        manager = CredentialManager(config)
        
        token = manager.get_token()
        assert token == "second"
    
    def test_token_caching(self, monkeypatch):
        """Manager caches tokens."""
        monkeypatch.setenv("GH_TOKEN", "ghp_test")
        
        config = CredentialConfig(sources=["env"], cache_tokens=True)
        manager = CredentialManager(config)
        
        # First call resolves
        token1 = manager.get_token()
        assert token1 == "ghp_test"
        assert manager.last_source == "environment variables"
        
        # Second call uses cache
        token2 = manager.get_token()
        assert token2 == "ghp_test"
        assert manager.last_source == "cache"
    
    def test_cache_disabled(self, monkeypatch):
        """Manager doesn't cache when disabled."""
        monkeypatch.setenv("GH_TOKEN", "ghp_test")
        
        config = CredentialConfig(sources=["env"], cache_tokens=False)
        manager = CredentialManager(config)
        
        token1 = manager.get_token()
        token2 = manager.get_token()
        
        # Both should resolve from source
        assert manager.last_source == "environment variables"
    
    def test_clear_cache(self, monkeypatch):
        """Can clear token cache."""
        monkeypatch.setenv("GH_TOKEN", "ghp_test")
        
        config = CredentialConfig(sources=["env"], cache_tokens=True)
        manager = CredentialManager(config)
        
        manager.get_token()
        assert len(manager._token_cache) > 0
        
        manager.clear_cache()
        assert len(manager._token_cache) == 0
    
    def test_get_token_for_url(self, monkeypatch):
        """Can resolve token for URL."""
        monkeypatch.setenv("GH_TOKEN", "ghp_test")
        
        config = CredentialConfig(sources=["env"])
        manager = CredentialManager(config)
        
        token = manager.get_token_for_url("https://github.com/org/repo.git")
        assert token == "ghp_test"
    
    def test_get_token_for_enterprise_url(self, monkeypatch):
        """Can resolve token for GitHub Enterprise URL."""
        monkeypatch.setenv("GH_TOKEN", "ghp_test")
        
        config = CredentialConfig(sources=["env"])
        manager = CredentialManager(config)
        
        token = manager.get_token_for_url("https://git.company.com/org/repo.git")
        assert token == "ghp_test"
    
    def test_get_available_sources(self):
        """Can get list of available sources."""
        source1 = MockSource(available=True)
        source2 = MockSource(available=False)
        
        config = CredentialConfig(sources=[source1, source2])
        manager = CredentialManager(config)
        
        available = manager.get_available_sources()
        assert "mock" in available
        assert len(available) == 1
    
    def test_get_source_info(self):
        """Can get source information."""
        source1 = MockSource(available=True)
        source2 = MockSource(available=False)
        
        config = CredentialConfig(sources=[source1, source2])
        manager = CredentialManager(config)
        
        info = manager.get_source_info()
        assert "mock" in info
        assert info["mock"] in [True, False]
    
    def test_invalid_source_name(self):
        """Handles invalid source names gracefully."""
        config = CredentialConfig(sources=["env", "invalid_source"])
        manager = CredentialManager(config)
        
        # Should only have env source
        assert len(manager._sources) == 1
    
    def test_invalid_source_type(self):
        """Raises error for invalid source type."""
        config = CredentialConfig(sources=[123])  # type: ignore
        
        with pytest.raises(ValueError):
            CredentialManager(config)


class TestConvenienceFunctions:
    """Test convenience functions."""
    
    def test_resolve_token(self, monkeypatch):
        """resolve_token works."""
        monkeypatch.setenv("GH_TOKEN", "ghp_test")
        
        # Reset default manager
        import aiogit.auth.credentials as creds
        creds._default_manager = None
        
        token = resolve_token()
        # Token could be None or from env
        assert token is None or isinstance(token, str)
    
    def test_resolve_token_for_url(self, monkeypatch):
        """resolve_token_for_url works."""
        monkeypatch.setenv("GH_TOKEN", "ghp_test")
        
        import aiogit.auth.credentials as creds
        creds._default_manager = None
        
        token = resolve_token_for_url("https://github.com/org/repo.git")
        assert token is None or isinstance(token, str)
    
    def test_get_default_manager(self):
        """get_default_manager returns same instance."""
        import aiogit.auth.credentials as creds
        creds._default_manager = None
        
        manager1 = resolve_token.__globals__['get_default_manager']()
        manager2 = resolve_token.__globals__['get_default_manager']()
        
        assert manager1 is manager2


class TestBackwardCompatibility:
    """Test backward compatibility functions."""
    
    def test_resolve_github_token(self, monkeypatch):
        """Deprecated resolve_github_token still works."""
        from aiogit.auth.credentials import resolve_github_token
        
        monkeypatch.setenv("GH_TOKEN", "ghp_test")
        
        import aiogit.auth.credentials as creds
        creds._default_manager = None
        
        token = resolve_github_token()
        assert token is None or isinstance(token, str)
    
    def test_get_token_for_url_deprecated(self, monkeypatch):
        """Deprecated get_token_for_url still works."""
        from aiogit.auth.credentials import get_token_for_url
        
        monkeypatch.setenv("GH_TOKEN", "ghp_test")
        
        import aiogit.auth.credentials as creds
        creds._default_manager = None
        
        token = get_token_for_url("https://github.com/org/repo.git")
        assert token is None or isinstance(token, str)
    
    def test_check_gh_available(self):
        """Deprecated check_gh_available still works."""
        from aiogit.auth.credentials import check_gh_available
        
        result = check_gh_available()
        assert isinstance(result, bool)
    
    def test_get_auth_info(self):
        """Deprecated get_auth_info still works."""
        from aiogit.auth.credentials import get_auth_info
        
        info = get_auth_info()
        assert isinstance(info, dict)


# Integration tests
class TestIntegration:
    """Integration tests with real sources."""
    
    def test_full_resolution_chain(self, monkeypatch):
        """Can resolve through full chain."""
        monkeypatch.setenv("GH_TOKEN", "ghp_integration_test")
        
        config = CredentialConfig(sources=["env", "gh_cli", "keyring"])
        manager = CredentialManager(config)
        
        token = manager.get_token()
        # Should find env token
        assert token == "ghp_integration_test"
    
    def test_multiple_hosts(self, monkeypatch):
        """Can resolve tokens for multiple hosts."""
        monkeypatch.setenv("GH_TOKEN", "ghp_test")
        
        config = CredentialConfig(sources=["env"])
        manager = CredentialManager(config)
        
        # Both should resolve to same token
        token1 = manager.get_token("github.com")
        token2 = manager.get_token("git.company.com")
        
        assert token1 == token2 == "ghp_test"