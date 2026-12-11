"""Authentication token resolution for aiogit.

Provides automatic token resolution from multiple sources:
1. Environment variables (GH_TOKEN, GITHUB_TOKEN)
2. GitHub CLI (gh auth token)
3. System keyring (optional)

This allows aiogit to reuse credentials from users who have already
authenticated with the GitHub CLI, providing a zero-config experience.
"""

from __future__ import annotations

import os
import subprocess
from typing import Optional
from urllib.parse import urlparse


def resolve_github_token(hostname: str = "github.com") -> Optional[str]:
    """
    Resolve a GitHub token using available sources.
    
    Tries in order:
    1. Environment variables (GH_TOKEN, GITHUB_TOKEN)
    2. gh auth token command (if gh is installed)
    3. System keyring (if keyring library available)
    
    Args:
        hostname: The GitHub hostname (github.com or GHES hostname)
    
    Returns:
        Token string or None if not found
    
    Examples:
        >>> token = resolve_github_token()
        >>> if token:
        ...     print("Token found")
    """
    # 1. Environment variables (fastest, no dependencies)
    for env_var in ["GH_TOKEN", "GITHUB_TOKEN"]:
        token = os.environ.get(env_var)
        if token:
            return token
    
    # 2. Try gh auth token (handles all gh logic including refresh)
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
        # keyring not available or failed - that's okay
        pass
    
    return None


def get_token_for_url(repo_url: str) -> Optional[str]:
    """
    Extract hostname from repository URL and resolve token.
    
    Args:
        repo_url: Repository URL (https://github.com/org/repo.git)
    
    Returns:
        Token string or None if not found
    
    Examples:
        >>> token = get_token_for_url("https://github.com/org/private.git")
    """
    parsed = urlparse(repo_url)
    hostname = parsed.netloc or "github.com"
    return resolve_github_token(hostname)


def check_gh_available() -> bool:
    """
    Check if GitHub CLI is available and authenticated.
    
    Returns:
        True if gh is installed and user is authenticated
    """
    try:
        result = subprocess.run(
            ["gh", "auth", "status"],
            capture_output=True,
            timeout=5
        )
        return result.returncode == 0
    except (subprocess.SubprocessError, FileNotFoundError, subprocess.TimeoutExpired):
        return False


def get_auth_info() -> dict[str, any]:
    """
    Get information about available authentication sources.
    
    Returns:
        Dictionary with availability of each auth source:
        - env: bool (GH_TOKEN or GITHUB_TOKEN set)
        - gh_cli: bool (gh installed and authenticated)
        - keyring: bool (keyring library available)
    
    Examples:
        >>> info = get_auth_info()
        >>> if info['gh_cli']:
        ...     print("GitHub CLI available")
    """
    info = {
        "env": bool(os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")),
        "gh_cli": check_gh_available(),
        "keyring": False,
    }
    
    # Check if keyring is available
    try:
        import keyring  # noqa: F401
        info["keyring"] = True
    except ImportError:
        pass
    
    return info


__all__ = [
    "resolve_github_token",
    "get_token_for_url",
    "check_gh_available",
    "get_auth_info",
]