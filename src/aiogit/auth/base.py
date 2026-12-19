"""Base credential source interface.

This module exists to break the circular import between credentials.py
and the source modules.
"""

from __future__ import annotations

from abc import ABC, abstractmethod


def normalize_token(value: object) -> str | None:
    """Return ``value`` as a token, or ``None`` if it cannot be one.

    Surrounding whitespace is removed. What remains must be a non-empty ``str`` of printable ASCII with no
    whitespace or control characters: a token that holds a newline would split the ``Authorization`` header
    it is sent in, and a source that printed an error message instead of a token would otherwise be sent
    as one.
    """
    if not isinstance(value, str):
        return None
    token = value.strip()
    if not token or not all("!" <= ch <= "~" for ch in token):
        return None
    return token


class CredentialSource(ABC):
    """Abstract base class for credential sources.

    Implement this interface to add custom credential sources.
    """

    @property
    def name(self) -> str:
        """Human-readable name for this source."""
        return self.__class__.__name__

    @abstractmethod
    def get_token(self, hostname: str = "github.com") -> str | None:
        """
        Attempt to retrieve a token for the given hostname.

        Args:
            hostname: The GitHub hostname (github.com or GHES hostname)

        Returns:
            Token string if found, None otherwise
        """

    def is_available(self) -> bool:
        """
        Check if this source is available.

        Override to provide availability checks (e.g., is gh installed?).
        Default implementation returns True.
        """
        return True


__all__ = ["CredentialSource", "normalize_token"]
