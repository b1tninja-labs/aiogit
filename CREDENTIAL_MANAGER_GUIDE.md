# Credential Manager - User Guide

**Version:** 1.0  
**Date:** 2026-12-09

## Overview

The credential manager provides a flexible, pluggable system for resolving authentication tokens from multiple sources. It's designed to be:

- **Configurable:** Choose which sources to use and in what order
- **Extensible:** Add your own credential sources
- **Efficient:** Cache tokens to avoid repeated lookups
- **Safe:** Never logs or exposes tokens

## Quick Start

### Basic Usage

```python
from aiogit.credentials import CredentialManager

# Create a manager with default settings
manager = CredentialManager()

# Resolve a token
token = manager.get_token()
if token:
    print(f"Found token from: {manager.last_source}")
```

### Using with aiogit

```python
from aiogit import clone
from aiogit.credentials import CredentialManager

manager = CredentialManager()
token = manager.get_token()

await clone(
    "https://github.com/org/private.git",
    dest,
    token=token
)
```

### Convenience Functions

```python
from aiogit.credentials import resolve_token, resolve_token_for_url

# Resolve from default manager
token = resolve_token()

# Resolve for a specific URL
token = resolve_token_for_url("https://github.com/org/repo.git")
```

## Built-in Sources

### 1. Environment Variables (`env`)

Checks environment variables in order:
- `GH_TOKEN` (highest priority)
- `GITHUB_TOKEN`

```python
from aiogit.credentials import EnvVarSource

# Default env vars
source = EnvVarSource()

# Custom env vars
source = EnvVarSource(env_vars=["MY_TOKEN", "GITHUB_PAT"])
```

### 2. GitHub CLI (`gh_cli`)

Calls `gh auth token` to retrieve tokens. Handles OAuth refresh automatically.

```python
from aiogit.credentials import GhCliSource

source = GhCliSource(timeout=5)  # 5 second timeout
```

**Requirements:**
- GitHub CLI installed and in PATH
- User authenticated with `gh auth login`

### 3. System Keyring (`keyring`)

Accesses platform-native credential storage:
- **macOS:** Keychain
- **Windows:** Credential Manager
- **Linux:** Secret Service (GNOME Keyring, KWallet)

```python
from aiogit.credentials import KeyringSource

source = KeyringSource()
```

**Requirements:**
- `keyring` package installed (`pip install keyring`)

## Configuration

### CredentialConfig

```python
from aiogit.credentials import CredentialConfig, CredentialManager

config = CredentialConfig(
    # Sources to try, in order
    sources=["env", "gh_cli", "keyring"],
    
    # Environment variable names
    env_vars=["GH_TOKEN", "GITHUB_TOKEN"],
    
    # Cache tokens for the session
    cache_tokens=True,
    
    # Cache TTL in seconds (0 = no expiration)
    cache_ttl=0,
    
    # Timeout for subprocess calls
    timeout=5,
)

manager = CredentialManager(config)
```

### Common Configurations

#### Only Environment Variables

```python
config = CredentialConfig(sources=["env"])
manager = CredentialManager(config)
```

#### Environment + GitHub CLI

```python
config = CredentialConfig(sources=["env", "gh_cli"])
manager = CredentialManager(config)
```

#### Custom Environment Variables

```python
config = CredentialConfig(
    sources=["env"],
    env_vars=["MY_GITHUB_TOKEN", "GITHUB_PAT"],
)
manager = CredentialManager(config)
```

#### No Caching

```python
config = CredentialConfig(
    sources=["env", "gh_cli"],
    cache_tokens=False,
)
manager = CredentialManager(config)
```

## Custom Sources

### Implementing a Custom Source

```python
from aiogit.credentials import CredentialSource, CredentialManager

class VaultSource(CredentialSource):
    """Resolve tokens from HashiCorp Vault."""
    
    def __init__(self, vault_addr: str):
        self.vault_addr = vault_addr
        self._client = None
    
    @property
    def name(self) -> str:
        return "HashiCorp Vault"
    
    def get_token(self, hostname: str = "github.com") -> Optional[str]:
        # Initialize client on first use
        if self._client is None:
            import hvac
            self._client = hvac.Client(url=self.vault_addr)
        
        # Read token from Vault
        try:
            secret = self._client.secrets.kv.v2.read_secret_version(
                path=f"github/{hostname}"
            )
            return secret["data"]["data"]["token"]
        except Exception:
            return None
    
    def is_available(self) -> bool:
        try:
            import hvac  # noqa: F401
            return True
        except ImportError:
            return False

# Use it
config = CredentialConfig(sources=[VaultSource("https://vault.company.com"), "env"])
manager = CredentialManager(config)
```

### Advanced Custom Source

```python
class ConfigFileSource(CredentialSource):
    """Resolve tokens from a configuration file."""
    
    def __init__(self, config_path: str):
        self.config_path = config_path
        self._config = None
    
    @property
    def name(self) -> str:
        return "configuration file"
    
    def get_token(self, hostname: str = "github.com") -> Optional[str]:
        if self._config is None:
            self._load_config()
        
        return self._config.get("tokens", {}).get(hostname)
    
    def _load_config(self):
        import json
        from pathlib import Path
        
        path = Path(self.config_path)
        if path.exists():
            with open(path) as f:
                self._config = json.load(f)
        else:
            self._config = {}
    
    def is_available(self) -> bool:
        from pathlib import Path
        return Path(self.config_path).exists()
```

## Caching

### Enable Caching (Default)

```python
config = CredentialConfig(cache_tokens=True)
manager = CredentialManager(config)

# First call resolves from source
token1 = manager.get_token()
print(manager.last_source)  # "environment variables"

# Second call uses cache
token2 = manager.get_token()
print(manager.last_source)  # "cache"
```

### Disable Caching

```python
config = CredentialConfig(cache_tokens=False)
manager = CredentialManager(config)

# Every call resolves from source
token1 = manager.get_token()
token2 = manager.get_token()
print(manager.last_source)  # "environment variables" (both times)
```

### Clear Cache

```python
manager = CredentialManager()
manager.get_token()  # Resolves and caches

manager.clear_cache()  # Clears cache
manager.get_token()  # Resolves again
```

## Source Information

### Check Available Sources

```python
manager = CredentialManager()

available = manager.get_available_sources()
print(available)  # ["environment variables", "GitHub CLI"]
```

### Get Source Info

```python
manager = CredentialManager()

info = manager.get_source_info()
print(info)
# {
#     "environment variables": True,
#     "GitHub CLI": True,
#     "system keyring": False,
# }
```

## Error Handling

### Graceful Degradation

```python
manager = CredentialManager()

# Tries all sources, returns None if none work
token = manager.get_token()
if token is None:
    print("No credentials available")
    print(f"Available sources: {manager.get_available_sources()}")
```

### Source Failures

```python
class FailingSource(CredentialSource):
    @property
    def name(self) -> str:
        return "failing"
    
    def get_token(self, hostname: str = "github.com"):
        raise Exception("Source failed!")

config = CredentialConfig(sources=[FailingSource(), "env"])
manager = CredentialManager(config)

# Failing source is skipped, tries next source
token = manager.get_token()
```

## GitHub Enterprise

### Multiple Hosts

```python
manager = CredentialManager()

# Resolve for different hosts
github_token = manager.get_token("github.com")
ghes_token = manager.get_token("git.company.com")

# Or use URL-based resolution
token = manager.get_token_for_url("https://git.company.com/org/repo.git")
```

### Environment Variables for GHES

```python
config = CredentialConfig(
    sources=["env"],
    env_vars=["GHES_TOKEN", "GITHUB_ENTERPRISE_TOKEN"],
)
manager = CredentialManager(config)

token = manager.get_token("git.company.com")
```

## Best Practices

### 1. Use Caching

```python
# Good: Cache tokens
config = CredentialConfig(cache_tokens=True)
manager = CredentialManager(config)

# Avoid: Repeated lookups
manager = CredentialManager()
for repo in repos:
    token = manager.get_token()  # Resolves every time!
```

### 2. Check Source Availability

```python
manager = CredentialManager()

if "GitHub CLI" not in manager.get_available_sources():
    print("Warning: GitHub CLI not available")
```

### 3. Handle Missing Tokens

```python
token = manager.get_token()
if token is None:
    # Provide helpful error message
    print("No GitHub token found. Options:")
    print("1. Set GITHUB_TOKEN environment variable")
    print("2. Install and authenticate with GitHub CLI")
    print("3. Install keyring package for system keyring support")
```

### 4. Never Log Tokens

```python
# Bad
print(f"Resolved token: {token}")

# Good
print(f"Resolved token from {manager.last_source}")
print(f"Token fingerprint: {token[:8]}...")
```

## Migration from Old API

The old functions still work but are deprecated:

```python
# Old (deprecated)
from aiogit.auth import resolve_github_token
token = resolve_github_token()

# New (recommended)
from aiogit.credentials import resolve_token
token = resolve_token()

# Or for more control
from aiogit.credentials import CredentialManager
manager = CredentialManager()
token = manager.get_token()
```

## Examples

### Complete Example

```python
import asyncio
from pathlib import Path
from aiogit import clone
from aiogit.credentials import CredentialManager, CredentialConfig

async def main():
    # Configure credential manager
    config = CredentialConfig(
        sources=["env", "gh_cli", "keyring"],
        cache_tokens=True,
    )
    manager = CredentialManager(config)
    
    # Check available sources
    print(f"Available sources: {manager.get_available_sources()}")
    
    # Resolve token
    token = manager.get_token()
    if not token:
        print("No token available!")
        return
    
    print(f"Using token from: {manager.last_source}")
    
    # Clone repository
    result = await clone(
        "https://github.com/org/private.git",
        Path("./clone"),
        token=token,
    )
    
    if result.success:
        print(f"Cloned successfully: {result.commit_oid}")
    else:
        print(f"Clone failed: {result.error}")

asyncio.run(main())
```

### CI/CD Example

```python
# In CI/CD, only use environment variables
from aiogit.credentials import CredentialManager, CredentialConfig

config = CredentialConfig(
    sources=["env"],
    env_vars=["CI_GITHUB_TOKEN", "GITHUB_TOKEN"],
)
manager = CredentialManager(config)

token = manager.get_token()
```

### Local Development Example

```python
# On local dev machine, try gh CLI first
from aiogit.credentials import CredentialManager, CredentialConfig

config = CredentialConfig(
    sources=["gh_cli", "env", "keyring"],
)
manager = CredentialManager(config)

token = manager.get_token()
```

## API Reference

See `src/aiogit/credentials.py` for full API documentation.

### Classes

- `CredentialSource` - Abstract base class for sources
- `EnvVarSource` - Environment variable source
- `GhCliSource` - GitHub CLI source
- `KeyringSource` - System keyring source
- `CredentialConfig` - Configuration dataclass
- `CredentialManager` - Main manager class

### Functions

- `resolve_token(hostname)` - Resolve token using default manager
- `resolve_token_for_url(url)` - Resolve token for URL
- `get_default_manager()` - Get default manager instance

## Troubleshooting

### Token Not Found

```python
manager = CredentialManager()
token = manager.get_token()

if token is None:
    print("Available sources:", manager.get_available_sources())
    print("Source info:", manager.get_source_info())
```

### gh CLI Not Working

```python
from aiogit.credentials import GhCliSource

source = GhCliSource()
print(f"gh available: {source.is_available()}")

# Check if authenticated
import subprocess
result = subprocess.run(["gh", "auth", "status"], capture_output=True)
print(f"Authenticated: {result.returncode == 0}")
```

### Keyring Not Available

```python
try:
    import keyring
    print("keyring available")
except ImportError:
    print("Install keyring: pip install keyring")
```

## See Also

- `GH_CLI_INTEGRATION.md` - GitHub CLI integration details
- `AUTH_IMPROVEMENTS.md` - Overall authentication roadmap
- `PHASE1_COMPLETE.md` - HTTPS authentication implementation