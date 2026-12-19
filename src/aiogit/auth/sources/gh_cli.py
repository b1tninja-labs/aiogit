"""GitHub CLI credential source.

Resolves tokens from the GitHub CLI (gh auth token).
"""

from __future__ import annotations

import os
import subprocess

from ..base import CredentialSource, normalize_token


class GhCliSource(CredentialSource):
    """Resolve tokens from GitHub CLI (gh auth token).

    Calls the gh CLI to retrieve tokens. Handles token refresh automatically.
    """

    def __init__(self, timeout: int = 5):
        self.timeout = timeout
        self._gh_available: bool | None = None

    @property
    def name(self) -> str:
        return "GitHub CLI"

    def get_token(self, hostname: str = "github.com") -> str | None:
        # An argument list, never a shell, and a closed stdin so a prompt cannot wait for a person.
        # OSError covers a missing or non-executable gh; ValueError covers a hostname the OS refuses
        # in an environment (an embedded NUL) and output that is not UTF-8.
        try:
            result = subprocess.run(
                ["gh", "auth", "token"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                stdin=subprocess.DEVNULL,
                timeout=self.timeout,
                env={**os.environ, "GH_HOST": hostname},
            )
        except (subprocess.SubprocessError, OSError, ValueError):
            return None
        if result.returncode != 0:
            return None
        return normalize_token(result.stdout)

    def is_available(self) -> bool:
        """Check if gh is installed."""
        if self._gh_available is None:
            try:
                subprocess.run(
                    ["gh", "--version"],
                    capture_output=True,
                    stdin=subprocess.DEVNULL,
                    timeout=2,
                )
                self._gh_available = True
            except (subprocess.SubprocessError, OSError, ValueError):
                self._gh_available = False
        return self._gh_available


__all__ = ["GhCliSource"]
