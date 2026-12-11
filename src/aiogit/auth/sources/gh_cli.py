"""GitHub CLI credential source.

Resolves tokens from the GitHub CLI (gh auth token).
"""

from __future__ import annotations

import os
import subprocess
from typing import Optional

from ..base import CredentialSource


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


__all__ = ["GhCliSource"]