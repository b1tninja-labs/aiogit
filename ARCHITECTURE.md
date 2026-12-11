# aiogit Architecture: Separating Git and GitHub

**Date:** 2026-12-11  
**Status:** 📋 Proposal  
**Goal:** Clear separation between universal git protocol and GitHub-specific features

## Current State

```
src/aiogit/
├── __init__.py          # Public API
├── ops.py               # High-level operations (clone, fetch, checkout)
├── credentials.py       # Authentication (env, gh CLI, keyring)
├── auth.py              # Backward compat layer
├── http_client.py       # HTTP transport
├── protocol_v2.py       # Git protocol v2
├── pkt_line.py          # Pkt-line encoding
├── pack.py              # Pack file handling
├── fetch.py             # Fetch operations
├── checkout.py          # Checkout operations
├── progress.py          # Progress tracking
└── errors.py            # Exception hierarchy
```

**Problem:** Everything is mixed together. No clear boundary between:
- Git protocol (universal, works with any git server)
- GitHub-specific features (API, forks, PRs)

## Proposed Architecture

```
src/aiogit/
├── __init__.py              # Public API (re-exports)
│
├── # ============================================================================
├── # CORE: Git Protocol (Universal)
├── # ============================================================================
│
├── core/                    # Git protocol implementation
│   ├── __init__.py
│   ├── transport/          # Transport layer
│   │   ├── __init__.py
│   │   ├── http.py        # HTTP/HTTPS transport
│   │   └── ssh.py         # SSH transport (future, via aiossh)
│   ├── protocol/          # Git wire protocols
│   │   ├── __init__.py
│   │   ├── pkt_line.py    # Pkt-line encoding
│   │   ├── upload_pack.py # git-upload-pack (fetch)
│   │   └── receive_pack.py # git-receive-pack (push, future)
│   ├── objects/           # Git object model
│   │   ├── __init__.py
│   │   ├── pack.py        # Pack files
│   │   ├── loose.py       # Loose objects
│   │   └── index.py       # Index file
│   ├── repository/        # Repository operations
│   │   ├── __init__.py
│   │   ├── clone.py       # Clone operations
│   │   ├── fetch.py       # Fetch operations
│   │   ├── checkout.py    # Checkout operations
│   │   └── refs.py        # Ref management
│   └── errors.py          # Core exceptions
│
├── # ============================================================================
├── # AUTHENTICATION: Credential Management
├── # ============================================================================
│
├── auth/                    # Authentication (platform-agnostic)
│   ├── __init__.py
│   ├── credentials.py     # Credential manager
│   ├── sources/           # Credential sources
│   │   ├── __init__.py
│   │   ├── env.py         # Environment variables
│   │   ├── gh_cli.py      # GitHub CLI
│   │   └── keyring.py     # System keyring
│   └── tokens.py          # Token handling
│
├── # ============================================================================
├── # HIGH-LEVEL: User-Facing API
├── # ============================================================================
│
├── ops.py                 # High-level operations (clone, fetch, etc.)
├── progress.py            # Progress tracking
│
├── # ============================================================================
├── # PLATFORM: GitHub-Specific (Optional)
├── # ============================================================================
│
├── github/                # GitHub-specific features
│   ├── __init__.py
│   ├── api.py            # GitHub REST/GraphQL API
│   ├── fork.py           # Fork operations
│   ├── pr.py             # Pull request operations
│   └── repo.py           # Repository management
│
└── # ============================================================================
    # UTILITIES
    # ============================================================================
    
    utils/               # Shared utilities
        ├── __init__.py
        ├── hashing.py   # SHA-1/SHA-256
        └── encoding.py  # Encoding helpers
```

## Layer Breakdown

### Layer 1: Core (Git Protocol)

**Purpose:** Implement git wire protocols. Works with ANY git server (GitHub, GitLab, Gitea, self-hosted).

**Contents:**
- `core/transport/` - HTTP, SSH, git:// transports
- `core/protocol/` - Pkt-line, upload-pack, receive-pack
- `core/objects/` - Pack files, loose objects, index
- `core/repository/` - Clone, fetch, checkout, refs
- `core/errors.py` - Core exceptions

**Dependencies:** None (pure git protocol)

**Example:**
```python
from aiogit.core.repository.clone import clone
from aiogit.core.transport.http import HttpTransport

# Works with any git server
transport = HttpTransport("https://gitlab.com/user/repo.git")
await clone(transport, dest)
```

### Layer 2: Authentication

**Purpose:** Credential management. Platform-agnostic, works with any service.

**Contents:**
- `auth/credentials.py` - Credential manager
- `auth/sources/` - Environment, gh CLI, keyring
- `auth/tokens.py` - Token handling

**Dependencies:** Core (for transport authentication)

**Example:**
```python
from aiogit.auth.credentials import CredentialManager

manager = CredentialManager()
token = manager.get_token("gitlab.com")  # Works with any host
```

### Layer 3: High-Level API

**Purpose:** User-facing operations. Combines core + auth.

**Contents:**
- `ops.py` - clone, fetch, checkout, etc.
- `progress.py` - Progress tracking

**Dependencies:** Core, Auth

**Example:**
```python
from aiogit import clone

# Automatic auth resolution
await clone("https://github.com/user/repo.git", dest)
```

### Layer 4: Platform (GitHub-Specific)

**Purpose:** GitHub API integration. Optional, only for GitHub users.

**Contents:**
- `github/api.py` - REST/GraphQL client
- `github/fork.py` - Fork operations
- `github/pr.py` - Pull request operations
- `github/repo.py` - Repository management

**Dependencies:** Core, Auth

**Example:**
```python
from aiogit.github.fork import fork

# GitHub-specific
fork_info = await fork("https://github.com/original/repo.git")
```

## Import Patterns

### For Most Users (High-Level API)

```python
from aiogit import clone, fetch, checkout

# Automatic auth, works with any git server
await clone("https://github.com/user/repo.git", dest)
```

### For Advanced Users (Core API)

```python
from aiogit.core.repository.clone import clone
from aiogit.core.transport.http import HttpTransport
from aiogit.auth.credentials import CredentialManager

# Fine-grained control
manager = CredentialManager()
token = manager.get_token("gitlab.com")
transport = HttpTransport(url, token=token)
await clone(transport, dest)
```

### For GitHub-Specific Features

```python
from aiogit.github.fork import fork
from aiogit.github.pr import create_pr

# GitHub API operations
fork_info = await fork(repo_url)
pr = await create_pr(fork_info.clone_url, ...)
```

## Migration Strategy

### Phase 1: Reorganize (No Breaking Changes)

1. Create new directory structure
2. Move files to new locations
3. Update imports in `__init__.py`
4. Keep backward compatibility aliases

```python
# __init__.py
from aiogit.core.repository.clone import clone as _clone
from aiogit.core.repository.fetch import fetch as _fetch

# Backward compatibility
clone = _clone
fetch = _fetch
```

### Phase 2: Deprecate Old Paths

1. Add deprecation warnings
2. Update documentation
3. Provide migration guide

```python
# Old path (deprecated)
from aiogit.ops import clone  # Deprecated

# New path (recommended)
from aiogit import clone  # Or aiogit.core.repository.clone
```

### Phase 3: Clean Up

1. Remove deprecated paths
2. Update all tests
3. Update all documentation

## Benefits

### 1. Clear Separation

- **Core:** Pure git protocol, no platform dependencies
- **Auth:** Platform-agnostic credential management
- **GitHub:** Optional, only for GitHub users

### 2. Testability

- **Core:** Can test with any git server
- **Auth:** Can test with mock sources
- **GitHub:** Can test with GitHub API mocks

### 3. Extensibility

- **New transports:** Add SSH, git:// without touching core
- **New auth sources:** Add Vault, AWS without touching auth
- **New platforms:** Add GitLab, Gitea without touching core

### 4. Maintainability

- **Clear boundaries:** Easy to understand what depends on what
- **Focused modules:** Each module has one responsibility
- **Reduced coupling:** Changes in one layer don't affect others

## Implementation Plan

### Step 1: Create Directory Structure

```bash
mkdir -p src/aiogit/core/{transport,protocol,objects,repository}
mkdir -p src/aiogit/auth/sources
mkdir -p src/aiogit/github
mkdir -p src/aiogit/utils
```

### Step 2: Move Files

```bash
# Core
git mv src/aiogit/pkt_line.py src/aiogit/core/protocol/
git mv src/aiogit/protocol_v2.py src/aiogit/core/protocol/upload_pack.py
git mv src/aiogit/pack.py src/aiogit/core/objects/
git mv src/aiogit/fetch.py src/aiogit/core/repository/
git mv src/aiogit/checkout.py src/aiogit/core/repository/
git mv src/aiogit/http_client.py src/aiogit/core/transport/

# Auth
git mv src/aiogit/credentials.py src/aiogit/auth/
git mv src/aiogit/auth.py src/aiogit/auth/legacy.py

# Keep at root
# ops.py, progress.py, errors.py, __init__.py
```

### Step 3: Update Imports

Update all internal imports to use new paths.

### Step 4: Update __init__.py

Re-export from new locations with backward compatibility.

### Step 5: Add Tests

Test each layer independently.

## Example: Future Write Operations

With this structure, write operations fit naturally:

```
src/aiogit/core/
├── protocol/
│   ├── receive_pack.py    # NEW: git-receive-pack (push)
│   └── ...
├── objects/
│   ├── writer.py          # NEW: Object writing
│   └── ...
└── repository/
    ├── commit.py          # NEW: Commit operations
    ├── branch.py          # NEW: Branch operations
    ├── tag.py             # NEW: Tag operations
    └── ...

src/aiogit/github/
├── fork.py                # NEW: Fork operations
├── pr.py                  # NEW: PR operations
└── ...
```

## Comparison: Before vs. After

### Before (Mixed)

```python
# Everything mixed together
from aiogit import clone

# Can't tell what's git protocol vs. GitHub-specific
# Hard to test independently
# Hard to extend
```

### After (Separated)

```python
# Clear separation
from aiogit import clone  # High-level, works with any git server
from aiogit.core import clone  # Core git protocol
from aiogit.github import fork  # GitHub-specific

# Can test each layer independently
# Can extend each layer independently
# Clear what depends on what
```

## Questions to Consider

1. **Should `ops.py` stay at root or move to `core/`?**
   - Pro root: Familiar to users
   - Pro core: Clearer separation

2. **Should `errors.py` be per-layer or shared?**
   - Pro shared: Simpler, fewer imports
   - Pro per-layer: Clearer boundaries

3. **Should we keep backward compatibility?**
   - Pro: No breaking changes
   - Con: More complex, longer migration

4. **When to implement write operations?**
   - Before reorganization: Easier to add to current structure
   - After reorganization: Fits naturally into new structure

## Recommendation

**Reorganize first, then implement write operations:**

1. **Phase 1:** Reorganize with backward compatibility (1-2 days)
2. **Phase 2:** Implement write operations in new structure (2-3 weeks)
3. **Phase 3:** Deprecate old paths (next release)
4. **Phase 4:** Clean up (following release)

This gives us:
- Clear structure for write operations
- No breaking changes for users
- Easy migration path
- Better long-term maintainability

## References

- **Current structure:** `src/aiogit/` (11 files, flat)
- **Proposed structure:** 4 layers, clear boundaries
- **Migration:** 3 phases, backward compatible
- **Benefits:** Testability, extensibility, maintainability