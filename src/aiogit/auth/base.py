"""Base credential source interface.

This module exists to break the circular import between credentials.py
and the source modules.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Optional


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


__all__ = ["CredentialSource"]