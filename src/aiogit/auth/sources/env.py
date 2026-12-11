"""Environment variable credential source.

Resolves tokens from environment variables like GH_TOKEN and GITHUB_TOKEN.
"""

from __future__ import annotations

import os
from typing import Optional, Sequence

from ..base import CredentialSource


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


__all__ = ["EnvVarSource"]