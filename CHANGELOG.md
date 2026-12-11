# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [0.2.0] - 2026-12-11

### Added

- **Authentication system** with pluggable credential sources
  - Environment variable support (GH_TOKEN, GITHUB_TOKEN)
  - GitHub CLI integration (gh auth token)
  - System keyring support (optional)
  - Configurable source priority and caching
- **Automatic token resolution** in all public API operations
  - `clone()`, `fetch()`, `checkout()` automatically resolve tokens
  - Configurable with `auto_resolve_token` parameter
- **Progress tracking** for long-running operations
- **Comprehensive error hierarchy** with typed exceptions
- **GitHub Enterprise support** for private instances
- **Architecture reorganization** separating git protocol from GitHub features
  - Core git protocol (universal, works with any server)
  - Platform-agnostic authentication
  - Optional GitHub-specific features

### Changed

- Renamed `native_ops.py` to `ops.py`
- Replaced bare `except Exception` with proper error taxonomy
- Improved error messages with stable `kind` identifiers
- Reorganized codebase into `core/`, `auth/`, and `github/` packages

### Deprecated

- Old `auth.py` functions (moved to `auth/legacy.py`)
  - Use `aiogit.auth.credentials.resolve_token()` instead

### Fixed

- Thin-pack base chasing for shallow clones
- Index writing for checkout operations
- Delta resolution across multiple packs

## [0.1.0] - 2026-11-15

### Added

- Initial release
- Async clone with shallow and blobless support
- Fetch into existing repositories
- Checkout commits with index writing
- Protocol v2 git-upload-pack support
- Pack file parsing and delta resolution
- Parallel batch operations

[0.2.0]: https://github.com/b1tninja-labs/aiogit/compare/v0.1.0...v0.2.0
[0.1.0]: https://github.com/b1tninja-labs/aiogit/releases/tag/v0.1.0