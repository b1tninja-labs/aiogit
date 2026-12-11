"""System keyring credential source.

Resolves tokens from the system keyring (Keychain, Credential Manager, Secret Service).
"""

from __future__ import annotations

from typing import Optional

from ..base import CredentialSource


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


__all__ = ["KeyringSource"]