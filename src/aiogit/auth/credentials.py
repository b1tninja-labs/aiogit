"""Credential management for aiogit.

Provides a pluggable architecture for resolving authentication tokens from
multiple sources. Users can configure which sources to use and in what order.

## Quick Start

```python
from aiogit import CredentialManager, CredentialConfig, CredentialSource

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
    def get_token(self, hostname="github.com"):
        # Your logic here
        return token

config = CredentialConfig(sources=[MySource(), "env"])
manager = CredentialManager(config)
```

## Built-in Sources

1. **env** - Environment variables (GH_TOKEN, GITHUB_TOKEN, custom)
2. **gh_cli** - GitHub CLI (gh auth token)
3. **keyring** - System keyring (optional dependency)

No configuration-file or ``git credential`` source exists; write a ``CredentialSource`` for one.
A token from any source must be printable ASCII without whitespace; anything else is ignored.

## Custom Sources

Implement the CredentialSource interface to add your own:

```python
class VaultSource(CredentialSource):
    def get_token(self, hostname: str = "github.com") -> str | None:
        # Query HashiCorp Vault
        return vault_client.read_token(hostname)
```
"""

from __future__ import annotations

import time
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlparse

from ..errors import ConfigurationError

# Import CredentialSource from base to break circular imports
from .base import CredentialSource, normalize_token

# Import sources from separate modules
from .sources.env import EnvVarSource
from .sources.gh_cli import GhCliSource
from .sources.keyring import KeyringSource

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
        timeout: Timeout in seconds for the ``gh auth token`` call.
    """

    sources: Sequence[str | CredentialSource] = field(
        default_factory=lambda: ["env", "gh_cli", "keyring"]
    )
    env_vars: Sequence[str] = field(default_factory=lambda: ("GH_TOKEN", "GITHUB_TOKEN"))
    cache_tokens: bool = True
    cache_ttl: int = 0  # 0 = no expiration
    timeout: int = 30


_SOURCE_NAMES = ("env", "gh_cli", "keyring")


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

    def __init__(self, config: CredentialConfig | None = None):
        self.config = config or CredentialConfig()
        self._sources = self._initialize_sources()
        self._token_cache: dict[str, str] = {}
        self._cached_at: dict[str, float] = {}
        self.last_source: str | None = None

    def _initialize_sources(self) -> list[CredentialSource]:
        """Initialize credential sources from configuration."""
        sources = []
        for source_spec in self.config.sources:
            if isinstance(source_spec, str):
                source = self._create_source_from_name(source_spec)
                if source is None:
                    # A typo ("ghcli") used to drop the source silently, and a manager with no sources
                    # resolves no token without saying why. The name is echoed only when it looks like a
                    # name: a string in this list may be a token put there by mistake.
                    shown = (
                        f" {source_spec!r}"
                        if len(source_spec) <= 32 and source_spec.isidentifier()
                        else ""
                    )
                    raise ConfigurationError(
                        f"unknown credential source{shown}: the names are {', '.join(_SOURCE_NAMES)}"
                    )
                sources.append(source)
            elif isinstance(source_spec, CredentialSource):
                sources.append(source_spec)
            else:
                # Name the type, not the value: a source object's repr is its author's to leak.
                raise ConfigurationError(
                    f"invalid credential source of type {type(source_spec).__name__}: "
                    "use a name ('env', 'gh_cli', 'keyring') or a CredentialSource instance"
                )
        return sources

    def _create_source_from_name(self, name: str) -> CredentialSource | None:
        """Create a credential source from a name."""
        if name == "env":
            return EnvVarSource(self.config.env_vars)
        elif name == "gh_cli":
            return GhCliSource(timeout=self.config.timeout)
        elif name == "keyring":
            return KeyringSource()
        return None

    @staticmethod
    def _is_available(source: CredentialSource) -> bool:
        """A source whose own availability check fails is unavailable, not fatal."""
        try:
            return bool(source.is_available())
        except Exception:
            return False

    def get_token(self, hostname: str = "github.com") -> str | None:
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
            ttl = self.config.cache_ttl
            if ttl > 0 and time.monotonic() - self._cached_at[hostname] >= ttl:
                del self._token_cache[hostname]
                del self._cached_at[hostname]
            else:
                self.last_source = "cache"
                return self._token_cache[hostname]

        # Try each source
        for source in self._sources:
            if not self._is_available(source):
                continue

            try:
                token = normalize_token(source.get_token(hostname))
                if token:
                    self.last_source = source.name

                    # Cache the token
                    if self.config.cache_tokens:
                        self._token_cache[hostname] = token
                        self._cached_at[hostname] = time.monotonic()

                    return token
            except Exception:
                # Source failed, try next one
                continue

        self.last_source = None
        return None

    def get_token_for_url(self, repo_url: str) -> str | None:
        """
        Resolve a token for a repository URL.

        Extracts the hostname from the URL and resolves a token for it.

        Args:
            repo_url: Repository URL (https://github.com/org/repo.git)

        Returns:
            Token string if found, None otherwise
        """
        try:
            netloc = urlparse(repo_url).netloc
        except ValueError:
            return None
        # ``user:secret@host`` names the host after the last ``@``; the userinfo is not part of it.
        hostname = netloc.rpartition("@")[2] or "github.com"
        return self.get_token(hostname)

    def clear_cache(self) -> None:
        """Clear the token cache."""
        self._token_cache.clear()
        self._cached_at.clear()

    def get_available_sources(self) -> list[str]:
        """
        Get list of available sources.

        Returns:
            List of source names that are currently available
        """
        return [source.name for source in self._sources if self._is_available(source)]

    def get_source_info(self) -> dict[str, bool]:
        """
        Get information about all configured sources.

        Returns:
            Dictionary mapping source name to availability status
        """
        return {source.name: self._is_available(source) for source in self._sources}


# ============================================================================
# Convenience Functions
# ============================================================================


# Default global manager (lazily initialized)
_default_manager: CredentialManager | None = None


def get_default_manager() -> CredentialManager:
    """Get the default credential manager (lazily initialized)."""
    global _default_manager
    if _default_manager is None:
        _default_manager = CredentialManager()
    return _default_manager


def resolve_token(hostname: str = "github.com") -> str | None:
    """
    Resolve a token using the default manager.

    This is a convenience function that uses the default CredentialManager.
    """
    return get_default_manager().get_token(hostname)


def resolve_token_for_url(repo_url: str) -> str | None:
    """
    Resolve a token for a repository URL using the default manager.

    This is a convenience function that uses the default CredentialManager.
    """
    return get_default_manager().get_token_for_url(repo_url)


# ============================================================================
# Backward Compatibility
# ============================================================================


def resolve_github_token(hostname: str = "github.com") -> str | None:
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


def get_token_for_url(repo_url: str) -> str | None:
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
    Check if GitHub CLI is installed (``gh --version`` runs).

    It does not check that the user is logged in; ``aiogit.auth.legacy.check_gh_available`` does
    (``gh auth status``).

    .. deprecated::
        Use CredentialManager().get_available_sources() instead.

    Returns:
        True if gh is installed
    """
    manager = get_default_manager()
    return "GitHub CLI" in manager.get_available_sources()


def get_auth_info() -> dict[str, Any]:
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
    # Configuration
    "CredentialConfig",
    # Manager
    "CredentialManager",
    # Interface
    "CredentialSource",
    "EnvVarSource",
    "GhCliSource",
    "KeyringSource",
    "check_gh_available",
    "get_auth_info",
    "get_default_manager",
    "get_token_for_url",
    # Backward compatibility (deprecated)
    "resolve_github_token",
    # Convenience functions
    "resolve_token",
    "resolve_token_for_url",
]
