# Reusing GitHub CLI Credentials for aiogit

**Date:** 2026-12-09  
**Source:** Analysis of `github.com/cli/cli` (GitHub CLI)

## Overview

The GitHub CLI (`gh`) has a sophisticated authentication system that stores credentials in the system keyring. If a user has already authenticated with `gh auth login`, aiogit could potentially reuse those credentials instead of requiring users to set `GITHUB_TOKEN` manually.

## How GitHub CLI Stores Credentials

### 1. Keyring Integration

**Location:** `internal/keyring/keyring.go`

GitHub CLI uses the `zalando/go-keyring` package to store tokens in the system keyring:
- **macOS:** Keychain
- **Linux:** Secret Service (GNOME Keyring, KWallet)
- **Windows:** Credential Manager

The keyring is accessed via:
```go
keyring.Get(service, user)  // service="git:https://github.com", user=<hostname>
```

### 2. Token Resolution Order

From `pkg/cmd/api/api.go` and related files, gh checks in this order:

1. **Environment variables:**
   - `GH_TOKEN` (highest priority)
   - `GITHUB_TOKEN`
   - `GH_ENTERPRISE_TOKEN`
   - `GITHUB_ENTERPRISE_TOKEN`

2. **Config file:**
   - `~/.config/gh/hosts.yml` (Linux/macOS)
   - `%APPDATA%\GitHub CLI\hosts.yml` (Windows)

3. **Keyring:**
   - Stored per host (github.com, ghe.company.com, etc.)
   - Service name: `git:https://<hostname>`

### 3. Credential Structure

From `pkg/auth/credential.go`:

```go
type Credential struct {
    Source string           // "env", "config", "keyring"
    Token string            // The actual token
    RefreshToken string     // For OAuth refresh
    ExpiresIn int           // Token lifetime in seconds
    ExpiresAt *time.Time    // Absolute expiry
    RefreshTokenExpiresAt *time.Time
}
```

Tokens can be:
- **Non-refreshable:** Personal access tokens (PATs)
- **Refreshable:** OAuth tokens with refresh tokens

## Potential Integration Paths for aiogit

### Option 1: Read from gh's Config File

**Pros:**
- Simple to implement
- No dependency on keyring libraries
- Works across platforms

**Cons:**
- Token may be in keyring, not config file
- Requires parsing YAML
- Doesn't handle token refresh

**Implementation:**
```python
import yaml
from pathlib import Path

def get_gh_token_from_config(hostname="github.com"):
    """Read token from gh's hosts.yml config file."""
    if sys.platform == "win32":
        config_path = Path(os.environ["APPDATA"]) / "GitHub CLI" / "hosts.yml"
    else:
        config_path = Path.home() / ".config" / "gh" / "hosts.yml"
    
    if not config_path.exists():
        return None
    
    with open(config_path) as f:
        config = yaml.safe_load(f)
    
    host_config = config.get("hosts", {}).get(hostname, {})
    return host_config.get("oauth_token") or host_config.get("user")
```

### Option 2: Use System Keyring Directly

**Pros:**
- Accesses the same credentials as gh
- Handles token refresh automatically
- Platform-native security

**Cons:**
- Requires keyring library (`keyring` on PyPI)
- Platform-specific behavior
- May require additional dependencies

**Implementation:**
```python
import keyring

def get_gh_token_from_keyring(hostname="github.com"):
    """Read token from system keyring where gh stores it."""
    service = f"git:https://{hostname}"
    try:
        # gh stores tokens with the hostname as the user
        token = keyring.get_password(service, hostname)
        return token
    except keyring.errors.PasswordGetError:
        return None
```

### Option 3: Call `gh auth token` Command

**Pros:**
- Simplest implementation
- Uses gh's own token resolution logic
- Handles all edge cases (refresh, multiple hosts)
- No additional dependencies

**Cons:**
- Requires `gh` to be installed and in PATH
- Subprocess overhead
- Requires gh to be authenticated

**Implementation:**
```python
import subprocess

def get_gh_token_via_cli():
    """Get token by calling gh auth token."""
    try:
        result = subprocess.run(
            ["gh", "auth", "token"],
            capture_output=True,
            text=True,
            timeout=5
        )
        if result.returncode == 0:
            return result.stdout.strip()
    except (subprocess.SubprocessError, FileNotFoundError):
        pass
    return None
```

### Option 4: Hybrid Approach (Recommended)

**Strategy:**
1. Check environment variables first (fast, no dependencies)
2. Try `gh auth token` if available (handles all gh logic)
3. Fall back to keyring or config file reading
4. Return None if no token found

**Implementation:**
```python
import os
import subprocess
from typing import Optional

def resolve_github_token(hostname: str = "github.com") -> Optional[str]:
    """
    Resolve a GitHub token using multiple strategies.
    
    Tries in order:
    1. Environment variables (GH_TOKEN, GITHUB_TOKEN)
    2. gh auth token command (if gh is installed)
    3. System keyring (if keyring library available)
    
    Returns:
        Token string or None if not found
    """
    # 1. Environment variables
    for env_var in ["GH_TOKEN", "GITHUB_TOKEN"]:
        token = os.environ.get(env_var)
        if token:
            return token
    
    # 2. Try gh auth token
    try:
        result = subprocess.run(
            ["gh", "auth", "token"],
            capture_output=True,
            text=True,
            timeout=5,
            env={**os.environ, "GH_HOST": hostname}
        )
        if result.returncode == 0:
            token = result.stdout.strip()
            if token:
                return token
    except (subprocess.SubprocessError, FileNotFoundError, subprocess.TimeoutExpired):
        pass
    
    # 3. Try keyring (optional dependency)
    try:
        import keyring
        service = f"git:https://{hostname}"
        token = keyring.get_password(service, hostname)
        if token:
            return token
    except (ImportError, Exception):
        pass
    
    return None
```

## Recommended Implementation for aiogit

### Add to `ops.py`:

```python
async def ls_remote_or_raise(
    repo_url: str, 
    timeout: int = 60, 
    *, 
    token: Optional[str] = None,
    auto_gh_token: bool = True,  # NEW: Try to use gh's token
) -> dict[str, str]:
    """..."""
    # If no token provided and auto_gh_token is True, try to get one from gh
    if token is None and auto_gh_token:
        from .auth import resolve_github_token
        token = resolve_github_token()
    
    # ... rest of implementation
```

### Create `auth.py` module:

```python
"""Authentication token resolution for aiogit."""

import os
import subprocess
from typing import Optional

def resolve_github_token(hostname: str = "github.com") -> Optional[str]:
    """Resolve a GitHub token using available sources."""
    # Implementation from Option 4 above
    pass

def get_token_for_url(repo_url: str) -> Optional[str]:
    """Extract hostname from URL and resolve token."""
    from urllib.parse import urlparse
    parsed = urlparse(repo_url)
    hostname = parsed.netloc or "github.com"
    return resolve_github_token(hostname)
```

## Usage Examples

### Automatic Token Resolution

```python
from aiogit import clone

# Automatically tries to use gh's token if available
await clone("https://github.com/org/private.git", dest)
```

### Explicit Control

```python
# Don't use gh's token (use environment variable or None)
await clone(url, dest, auto_gh_token=False)

# Explicit token
await clone(url, dest, token="ghp_xxx...")
```

### Manual Resolution

```python
from aiogit.auth import resolve_github_token

token = resolve_github_token()
if token:
    print(f"Found token from: {source}")
    await clone(url, dest, token=token)
else:
    print("No token available")
```

## Benefits

1. **Zero-config for gh users:** If users have `gh auth login` done, aiogit just works
2. **Fallback to env vars:** Still supports `GITHUB_TOKEN` for CI/CD
3. **No forced dependency:** Keyring is optional
4. **Platform-native:** Uses system keyring when available
5. **Token refresh:** gh handles OAuth refresh automatically

## Considerations

### Security
- Never log or store resolved tokens
- Clear tokens from memory after use
- Don't expose tokens in error messages

### Performance
- `gh auth token` adds ~50-100ms overhead
- Cache resolved tokens for the session
- Make auto-resolution opt-out, not opt-in

### Compatibility
- Works with GitHub.com and GitHub Enterprise
- Handles multiple hosts
- Degrades gracefully if gh not installed

## Next Steps

1. **Implement `auth.py` module** with token resolution logic
2. **Add `auto_gh_token` parameter** to public API functions
3. **Add tests** for each resolution strategy
4. **Document** the behavior in README
5. **Consider adding** `keyring` as an optional dependency

## References

- GitHub CLI source: `m:\github\cli\cli`
- Keyring package: https://github.com/zalando/go-keyring
- Python keyring: https://pypi.org/project/keyring/
- gh auth command: `gh auth --help`