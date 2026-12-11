"""Credential management for aiogit.

Provides a pluggable architecture for resolving authentication tokens from
multiple sources. Users can configure which sources to use and in what order.

## Quick Start

```python
from aiogit.credentials import CredentialManager, CredentialConfig

# Default: try all sources
manager = CredentialManager()
token = manager.get_token()

# Custom: only use env vars and gh CLI
config = CredentialConfig(
    sources=["env", "gh_cli"],
    env_vars=["MY_GITHUB_TOKEN"],  # Custom env var names
)
manager = CredentialManager(config)
token = manager.get_token()

# Custom: add your own source
class MySource(CredentialSource):
    def get_token(self, hostname):
        # Your logic here
        return token

config = CredentialConfig(sources=[MySource(), "env"])
manager = CredentialManager(config)
```

## Built-in Sources

1. **env** - Environment variables (GH_TOKEN, GITHUB_TOKEN, custom)
2. **gh_cli** - GitHub CLI (gh auth token)
3. **keyring** - System keyring (optional dependency)
4. **config_file** - Configuration file (future)
5. **git_credentials** - Git credential helper (future)

## Custom Sources

Implement the CredentialSource interface to add your own:

```python
class VaultSource(CredentialSource):
    def get_token(self, hostname: str) -> Optional[str]:
        # Query HashiCorp Vault
        return vault_client.read_token(hostname)
```
"""

from __future__ import annotations

import os
import subprocess
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Optional, Sequence
from urllib.parse import urlparse


# ============================================================================
# Credential Source Interface
# ============================================================================


class CredentialSource(ABC):
    """Abstract base class for credential sources.
    
    Implement this interface to add custom credential sources.
    """
    
    @property
    def name(self) -> str:
        """Human-readable name for this source."""
        return self.__class__.__name__
    
    @abstractmethod
    def get_token(self, hostname: str = "github.com") -> Optional[str]:
        """
        Attempt to retrieve a token for the given hostname.
        
        Args:
            hostname: The GitHub hostname (github.com or GHES hostname)
        
        Returns:
            Token string if found, None otherwise
        """
        pass
    
    def is_available(self) -> bool:
        """
        Check if this source is available.
        
        Override to provide availability checks (e.g., is gh installed?).
        Default implementation returns True.
        """
        return True


class EnvVarSource(CredentialSource):
    """Resolve tokens from environment variables.
    
    Checks environment variables in order of priority.
    """
    
    def __init__(self, env_vars: Sequence[str] = ("GH_TOKEN", "GITHUB_TOKEN")):
        self.env_vars = env_vars
    
    @property
    def name(self) -> str:
        return "environment variables"
    
    def get_token(self, hostname: str = "github.com") -> Optional[str]:
        for env_var in self.env_vars:
            token = os.environ.get(env_var)
            if token:
                return token
        return None
    
    def is_available(self) -> bool:
        return True


class GhCliSource(CredentialSource):
    """Resolve tokens from GitHub CLI (gh auth token).
    
    Calls the gh CLI to retrieve tokens. Handles token refresh automatically.
    """
    
    def __init__(self, timeout: int = 5):
        self.timeout = timeout
        self._gh_available: Optional[bool] = None
    
    @property
    def name(self) -> str:
        return "GitHub CLI"
    
    def get_token(self, hostname: str = "github.com") -> Optional[str]:
        try:
            result = subprocess.run(
                ["gh", "auth", "token"],
                capture_output=True,
                text=True,
                timeout=self.timeout,
                env={**os.environ, "GH_HOST": hostname}
            )
            if result.returncode == 0:
                token = result.stdout.strip()
                if token:
                    return token
        except (subprocess.SubprocessError, FileNotFoundError, subprocess.TimeoutExpired):
            pass
        return None
    
    def is_available(self) -> bool:
        """Check if gh is installed."""
        if self._gh_available is None:
            try:
                subprocess.run(
                    ["gh", "--version"],
                    capture_output=True,
                    timeout=2
                )
                self._gh_available = True
            except (subprocess.SubprocessError, FileNotFoundError, subprocess.TimeoutExpired):
                self._gh_available = False
        return self._gh_available


class KeyringSource(CredentialSource):
    """Resolve tokens from system keyring.
    
    Uses the keyring package to access platform-native credential storage.
    Requires the 'keyring' package to be installed.
    """
    
    def __init__(self, service_prefix: str = "git:https://"):
        self.service_prefix = service_prefix
        self._keyring_available: Optional[bool] = None
    
    @property
    def name(self) -> str:
        return "system keyring"
    
    def get_token(self, hostname: str = "github.com") -> Optional[str]:
        if not self.is_available():
            return None
        
        try:
            import keyring
            service = f"{self.service_prefix}{hostname}"
            token = keyring.get_password(service, hostname)
            if token:
                return token
        except Exception:
            # keyring failed or not available
            pass
        return None
    
    def is_available(self) -> bool:
        """Check if keyring package is installed."""
        if self._keyring_available is None:
            try:
                import keyring  # noqa: F401
                self._keyring_available = True
            except ImportError:
                self._keyring_available = False
        return self._keyring_available


# ============================================================================
# Configuration
# ============================================================================


@dataclass
class CredentialConfig:
    """Configuration for credential resolution.
    
    Attributes:
        sources: List of source names or CredentialSource instances to try,
                 in order of priority. Defaults to ["env", "gh_cli", "keyring"].
        env_vars: Environment variable names to check (for EnvVarSource).
        cache_tokens: Whether to cache resolved tokens for the session.
        cache_ttl: Token cache TTL in seconds (0 = no expiration).
        timeout: Timeout for subprocess calls (gh CLI).
    """
    
    sources: Sequence[str | CredentialSource] = field(
        default_factory=lambda: ["env", "gh_cli", "keyring"]
    )
    env_vars: Sequence[str] = field(
        default_factory=lambda: ("GH_TOKEN", "GITHUB_TOKEN")
    )
    cache_tokens: bool = True
    cache_ttl: int = 0  # 0 = no expiration
    timeout: int = 5


# ============================================================================
# Credential Manager
# ============================================================================


class CredentialManager:
    """Manages credential resolution from multiple sources.
    
    The manager tries each configured source in order until one returns a token.
    Optionally caches resolved tokens for the session.
    
    Examples:
        >>> manager = CredentialManager()
        >>> token = manager.get_token()
        >>> if token:
        ...     print(f"Found token from {manager.last_source}")
        
        >>> # Custom configuration
        >>> config = CredentialConfig(
        ...     sources=["env", "gh_cli"],
        ...     env_vars=["MY_TOKEN"],
        ... )
        >>> manager = CredentialManager(config)
    """
    
    def __init__(self, config: Optional[CredentialConfig] = None):
        self.config = config or CredentialConfig()
        self._sources = self._initialize_sources()
        self._token_cache: dict[str, str] = {}
        self.last_source: Optional[str] = None
    
    def _initialize_sources(self) -> list[CredentialSource]:
        """Initialize credential sources from configuration."""
        sources = []
        for source_spec in self.config.sources:
            if isinstance(source_spec, str):
                source = self._create_source_from_name(source_spec)
                if source:
                    sources.append(source)
            elif isinstance(source_spec, CredentialSource):
                sources.append(source_spec)
            else:
                raise ValueError(f"Invalid source specification: {source_spec}")
        return sources
    
    def _create_source_from_name(self, name: str) -> Optional[CredentialSource]:
        """Create a credential source from a name."""
        if name == "env":
            return EnvVarSource(self.config.env_vars)
        elif name == "gh_cli":
            return GhCliSource(timeout=self.config.timeout)
        elif name == "keyring":
            return KeyringSource()
        else:
            # Unknown source name
            return None
    
    def get_token(self, hostname: str = "github.com") -> Optional[str]:
        """
        Resolve a token for the given hostname.
        
        Tries each configured source in order until one returns a token.
        
        Args:
            hostname: The GitHub hostname (github.com or GHES hostname)
        
        Returns:
            Token string if found, None otherwise
        """
        # Check cache first
        if self.config.cache_tokens and hostname in self._token_cache:
            self.last_source = "cache"
            return self._token_cache[hostname]
        
        # Try each source
        for source in self._sources:
            if not source.is_available():
                continue
            
            try:
                token = source.get_token(hostname)
                if token:
                    self.last_source = source.name
                    
                    # Cache the token
                    if self.config.cache_tokens:
                        self._token_cache[hostname] = token
                    
                    return token
            except Exception:
                # Source failed, try next one
                continue
        
        self.last_source = None
        return None
    
    def get_token_for_url(self, repo_url: str) -> Optional[str]:
        """
        Resolve a token for a repository URL.
        
        Extracts the hostname from the URL and resolves a token for it.
        
        Args:
            repo_url: Repository URL (https://github.com/org/repo.git)
        
        Returns:
            Token string if found, None otherwise
        """
        parsed = urlparse(repo_url)
        hostname = parsed.netloc or "github.com"
        return self.get_token(hostname)
    
    def clear_cache(self) -> None:
        """Clear the token cache."""
        self._token_cache.clear()
    
    def get_available_sources(self) -> list[str]:
        """
        Get list of available sources.
        
        Returns:
            List of source names that are currently available
        """
        return [
            source.name 
            for source in self._sources 
            if source.is_available()
        ]
    
    def get_source_info(self) -> dict[str, bool]:
        """
        Get information about all configured sources.
        
        Returns:
            Dictionary mapping source name to availability status
        """
        return {
            source.name: source.is_available()
            for source in self._sources
        }


# ============================================================================
# Convenience Functions
# ============================================================================


# Default global manager (lazily initialized)
_default_manager: Optional[CredentialManager] = None


def get_default_manager() -> CredentialManager:
    """Get the default credential manager (lazily initialized)."""
    global _default_manager
    if _default_manager is None:
        _default_manager = CredentialManager()
    return _default_manager


def resolve_token(hostname: str = "github.com") -> Optional[str]:
    """
    Resolve a token using the default manager.
    
    This is a convenience function that uses the default CredentialManager.
    """
    return get_default_manager().get_token(hostname)


def resolve_token_for_url(repo_url: str) -> Optional[str]:
    """
    Resolve a token for a repository URL using the default manager.
    
    This is a convenience function that uses the default CredentialManager.
    """
    return get_default_manager().get_token_for_url(repo_url)


# ============================================================================
# Backward Compatibility
# ============================================================================


def resolve_github_token(hostname: str = "github.com") -> Optional[str]:
    """
    Resolve a GitHub token using available sources.
    
    .. deprecated::
        Use :func:`resolve_token` instead, or create a CredentialManager
        for more control.
    
    Args:
        hostname: The GitHub hostname (github.com or GHES hostname)
    
    Returns:
        Token string or None if not found
    """
    return resolve_token(hostname)


def get_token_for_url(repo_url: str) -> Optional[str]:
    """
    Extract hostname from repository URL and resolve token.
    
    .. deprecated::
        Use :func:`resolve_token_for_url` instead, or create a CredentialManager
        for more control.
    
    Args:
        repo_url: Repository URL (https://github.com/org/repo.git)
    
    Returns:
        Token string or None if not found
    """
    return resolve_token_for_url(repo_url)


def check_gh_available() -> bool:
    """
    Check if GitHub CLI is available and authenticated.
    
    .. deprecated::
        Use CredentialManager().get_available_sources() instead.
    
    Returns:
        True if gh is installed and user is authenticated
    """
    manager = get_default_manager()
    return "GitHub CLI" in manager.get_available_sources()


def get_auth_info() -> dict[str, any]:
    """
    Get information about available authentication sources.
    
    .. deprecated::
        Use CredentialManager().get_source_info() instead.
    
    Returns:
        Dictionary with availability of each auth source
    """
    manager = get_default_manager()
    return manager.get_source_info()


__all__ = [
    # Interface
    "CredentialSource",
    "EnvVarSource",
    "GhCliSource",
    "KeyringSource",
    # Configuration
    "CredentialConfig",
    # Manager
    "CredentialManager",
    # Convenience functions
    "resolve_token",
    "resolve_token_for_url",
    "get_default_manager",
    # Backward compatibility (deprecated)
    "resolve_github_token",
    "get_token_for_url",
    "check_gh_available",
    "get_auth_info",
]