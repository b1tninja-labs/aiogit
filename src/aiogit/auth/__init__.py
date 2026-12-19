"""Authentication and credential management.

Platform-agnostic credential management:
- credentials: credential manager, configuration and convenience functions (also exported by ``aiogit``)
- base: the ``CredentialSource`` interface and ``normalize_token``
- sources: environment variables, gh CLI, keyring
- legacy: the original standalone ``resolve_github_token`` and friends
"""
