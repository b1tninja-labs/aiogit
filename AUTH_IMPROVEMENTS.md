# Authentication and Transport Improvements for aiogit

**Date:** 2026-12-09  
**Context:** aiogit currently supports HTTP(S) only. This document explores improvements for HTTPS, SSH, and GitHub authentication.

## Current State

### What aiogit Does Today

1. **HTTP Smart Protocol (v1 and v2)**
   - Ref discovery via `info/refs`
   - Fetch via `git-upload-pack` with protocol v2
   - Thin-pack base chasing
   - Shallow and blobless clones

2. **Authentication Handling**
   - **No authentication support currently**
   - GitHub's 401 for private/nonexistent repos is folded into `RepositoryNotFound`
   - No token, basic auth, or SSH key support

3. **Error Handling**
   - 401/403/404 → `RepositoryNotFound` (not "bad credentials")
   - Rationale: GitHub returns 401 for both "doesn't exist" and "private", so mapping 401 to "credentials problem" would mislead users

### What's Missing

From README.md:
> **HTTP(S) only.** No `git://` and no SSH. SSH is planned separately.

From ROADMAP.md:
> Not implemented, and not close: commit, push, tag, branch creation, merge, `git://`, SSH.

## Improvement Areas

### 1. HTTPS Authentication

#### 1.1 Personal Access Tokens (PAT)

**Use case:** Access private repositories on GitHub/GitLab

**Implementation:**
```python
# Option A: Environment variable
GITHUB_TOKEN=ghp_xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx

# Option B: Explicit parameter
await clone(
    "https://github.com/org/private-repo.git",
    dest,
    token=os.environ.get("GITHUB_TOKEN")
)

# Option C: Credential helper interface
credentials = TokenCredentials(token="ghp_xxx...")
await clone(url, dest, credentials=credentials)
```

**GitHub PAT types:**
- **Classic token:** `ghp_...` - full account access
- **Fine-grained token:** `github_pat_...` - repository-specific, time-limited
- **Required scope for read-only:** `repo` (or `public_repo` for public repos only)

**Where to inject:**
- `http_client.py`: Add `Authorization: Bearer <token>` header
- `protocol_v2.py`: Add `Authorization: Bearer <token>` header to both `info/refs` and `git-upload-pack`

#### 1.2 Basic Authentication (Username/Password)

**Use case:** Legacy systems, some GitLab instances

**Implementation:**
```python
await clone(
    "https://gitlab.com/org/repo.git",
    dest,
    username="user",
    password="token_or_password"
)
```

**Where to inject:**
- HTTP Basic Auth header: `Authorization: Basic base64(username:password)`

#### 1.3 GitHub App Installation Tokens

**Use case:** Short-lived tokens for GitHub Apps

**Flow:**
1. GitHub App generates installation token (1 hour expiry)
2. Use token for git operations
3. Token auto-expires

**Implementation:**
```python
# Token provider interface
class TokenProvider(Protocol):
    async def get_token(self, repo_url: str) -> str: ...

# GitHub App provider
app_provider = GitHubAppProvider(
    app_id=12345,
    installation_id=67890,
    private_key=path_to_key
)

await clone(url, dest, token_provider=app_provider)
```

### 2. SSH Transport

#### 2.1 SSH URL Support

**URL format:** `git@github.com:org/repo.git` or `ssh://git@github.com/org/repo.git`

**Current state:** `ls_remote` returns `{}` for non-HTTP schemes

**Implementation path:**

Option A: **Integrate with aiossh** (the project we just scaffolded)
```python
# aiogit uses aiossh as transport
from aiossh import SSHClient

async def clone_ssh(url, dest):
    async with SSHClient() as ssh:
        # SSH connection to github.com
        # Run git-upload-pack
        # Stream pack data
```

Option B: **Subprocess to system ssh** (simpler, less pure)
```python
async def clone_ssh(url, dest):
    # Parse SSH URL
    # Run: ssh git@github.com "git-upload-pack 'org/repo.git'"
    # Stream stdout as pack data
```

Option C: **External git binary for SSH only**
```python
# Hybrid: use aiogit for HTTPS, git binary for SSH
if url.startswith("git@") or url.startswith("ssh://"):
    subprocess.run(["git", "clone", url, str(dest)])
else:
    await clone(url, dest)
```

#### 2.2 SSH Authentication Methods

**From aiossh ROADMAP:**
- Public key authentication (ed25519, rsa-sha2-256/512)
- Host key verification

**Not in scope for first release:**
- Agent forwarding
- Keyboard-interactive
- GSSAPI
- PAM

#### 2.3 Host Key Management

**Problem:** Trust on first use (TOFU) vs. pinned host keys

**Options:**
1. **Trust system SSH config:** Read `~/.ssh/known_hosts`
2. **Explicit pinning:** User provides host key fingerprint
3. **Skip verification:** Insecure, for testing only

```python
await clone(
    "git@github.com:org/repo.git",
    dest,
    known_hosts="~/.ssh/known_hosts"  # or None to skip
)
```

### 3. GitHub-Specific Improvements

#### 3.1 GitHub Authentication Methods

| Method | Use Case | Expiry | Scopes |
|--------|----------|--------|--------|
| **PAT (Classic)** | Personal scripts | No expiry | Account-wide |
| **PAT (Fine-grained)** | CI/CD, specific repos | Up to 1 year | Repo-specific |
| **GitHub App token** | Installed apps | 1 hour | Installation-specific |
| **Deploy key** | Single repo access | No expiry | Read-only (default) or read-write |
| **OAuth token** | User authorization | Varies | User-granted scopes |

#### 3.2 Rate Limiting

**Current:** aiogit uses git protocol directly, not GitHub REST API
- ✅ No rate limits for cloning
- ✅ No rate limits for ls-remote
- ⚠️ GitHub may rate-limit SSH connections from same IP

**GitHub's git protocol rate limits:**
- Anonymous HTTPS: 60 requests/hour per IP (very generous)
- Authenticated: Higher limits, tied to account
- SSH: No explicit limit, but connection limits apply

#### 3.3 Enterprise GitHub (GHES)

**Difference from github.com:**
- Custom domain: `git.company.com`
- May use self-signed certificates
- May require SAML SSO for private repos

**Implementation:**
```python
await clone(
    "https://git.company.com/org/repo.git",
    dest,
    token=get_ghes_token(),
    verify_ssl=True  # or path to CA bundle
)
```

### 4. Credential Storage and Rotation

#### 4.1 Git Credential Helper Integration

**Standard git credential helpers:**
- `git-credential-store` - plaintext file
- `git-credential-cache` - memory cache
- `git-credential-osxkeychain` - macOS Keychain
- `git-credential-wincred` - Windows Credential Manager

**Implementation:**
```python
# Use git's credential helper system
async def get_credentials(url: str) -> Credentials:
    # Run: echo "url=https://..." | git credential fill
    # Parse output for username/password
    pass
```

#### 4.2 Token Rotation

**For CI/CD:**
```python
# Environment variable
GITHUB_TOKEN=$(gh token create --scopes repo --expiration 8760h)

# Or use secrets manager
from aiogit import clone
from mycompany import secrets

token = secrets.get("github-token")
await clone(url, dest, token=token)
```

#### 4.3 Token Validation

**Check token before use:**
```python
async def validate_token(token: str) -> TokenInfo:
    # GET https://api.github.com/user
    # Returns: login, scopes, expiration
    pass
```

### 5. Error Messages and User Experience

#### 5.1 Better Authentication Errors

**Current:**
```
RepositoryNotFound: repository not available (status=401)
```

**Improved:**
```
AuthenticationRequired: 
  Repository 'org/private-repo' requires authentication.
  
  Options:
  1. Use a personal access token: GITHUB_TOKEN=ghp_xxx
  2. Use SSH: git@github.com:org/private-repo.git
  3. Check token scopes: needs 'repo' scope
  
  GitHub docs: https://docs.github.com/en/authentication
```

#### 5.2 Helpful Error Hierarchy

```python
class AuthenticationError(AiogitError):
    kind = "authentication"
    
class AuthorizationError(AuthenticationError):
    kind = "authorization"
    
class TokenExpiredError(AuthenticationError):
    kind = "token-expired"
    
class InsufficientScopeError(AuthorizationError):
    kind = "insufficient-scope"
```

### 6. Implementation Priority

#### Phase 1: HTTPS with PAT (Highest Priority)

**Why:** Most common use case, simplest to implement

1. Add `token` parameter to `clone()`, `ls_remote()`, `fetch()`
2. Inject `Authorization: Bearer <token>` header
3. Update error messages for 401/403
4. Add tests with fine-grained tokens

**Estimated effort:** 1-2 days

#### Phase 2: GitHub App Installation Tokens

**Why:** Short-lived tokens are best practice for CI/CD

1. Implement `TokenProvider` interface
2. Add `GitHubAppProvider` implementation
3. Token caching and refresh
4. Integration tests

**Estimated effort:** 3-5 days

#### Phase 3: SSH Transport via aiossh

**Why:** Enables private repo access without HTTPS tokens

1. Integrate aiossh as transport
2. Parse SSH URLs (`git@github.com:...`)
3. Host key verification
4. Test against GitHub SSH

**Estimated effort:** 1-2 weeks (depends on aiossh maturity)

#### Phase 4: Credential Helper Integration

**Why:** Reuse existing git credential infrastructure

1. Implement git credential helper protocol
2. Support store, cache, osxkeychain, wincred
3. Fallback to environment variables

**Estimated effort:** 3-5 days

### 7. Security Considerations

#### 7.1 Token Handling

**Do:**
- ✅ Accept tokens via environment variables
- ✅ Accept tokens via parameter (for programmatic use)
- ✅ Clear tokens from memory after use
- ✅ Log token fingerprints, never full tokens

**Don't:**
- ❌ Write tokens to disk
- ❌ Include tokens in error messages
- ❌ Log full tokens
- ❌ Store tokens in repository

#### 7.2 Host Key Verification

**For SSH:**
- ✅ Verify host keys by default
- ✅ Support `known_hosts` file
- ✅ Allow explicit fingerprint pinning
- ⚠️ Allow skipping verification with explicit flag (testing only)

#### 7.3 TLS Verification

**For HTTPS:**
- ✅ Verify certificates by default
- ✅ Support custom CA bundles
- ✅ Support system certificate store
- ❌ Never disable verification in production

### 8. Testing Strategy

#### 8.1 Test Repositories

**Public repos (no auth):**
- `https://github.com/octocat/Hello-World.git`
- `https://github.com/git/git.git`

**Private repos (with token):**
- Create test repo in organization
- Generate fine-grained token with `repo` scope
- Test read-only access

**SSH repos:**
- Add deploy key to test repo
- Test SSH URL: `git@github.com:org/test-repo.git`

#### 8.2 Test Cases

**Authentication:**
- [ ] Valid token succeeds
- [ ] Invalid token fails with clear error
- [ ] Expired token fails with "expired" error
- [ ] Token with insufficient scope fails with "scope" error
- [ ] No token on private repo fails with "auth required" error

**SSH:**
- [ ] SSH URL parses correctly
- [ ] Host key verification works
- [ ] Known hosts file is read
- [ ] Unknown host key prompts (or fails in non-interactive)

**Error messages:**
- [ ] 401 includes actionable guidance
- [ ] Error kind is set correctly
- [ ] No tokens in error messages

### 9. Documentation Updates

#### 9.1 README.md

Add section:
```markdown
## Authentication

### Private Repositories

For private repositories, provide a GitHub personal access token:

\`\`\`python
import os
from aiogit import clone

await clone(
    "https://github.com/org/private-repo.git",
    Path("./clone"),
    token=os.environ["GITHUB_TOKEN"]
)
\`\`\`

The token needs `repo` scope (or `public_repo` for public repos only).

### SSH

SSH URLs are supported via the aiossh transport (coming soon):

\`\`\`python
await clone("git@github.com:org/private-repo.git", Path("./clone"))
\`\`\`
```

#### 9.2 ROADMAP.md

Update:
```markdown
## Current Status

- [x] HTTPS with token authentication
- [ ] SSH transport (via aiossh)
- [ ] GitHub App installation tokens
- [ ] Credential helper integration
```

### 10. Related Projects

#### aiossh (newly scaffolded)

**Status:** 11 obligations, all marked `[ok]`  
**Repository:** `D:\code\aiossh\`  
**Integration point:** Will provide SSH transport for aiogit

#### gitobj (support library)

**Status:** First pass in progress  
**Relevance:** Could share authentication infrastructure

#### certledger

**Status:** Phases 0-1 complete  
**Relevance:** May fetch signed artifacts over SSH/HTTPS

## Summary

### Quick Wins (This Week)

1. **HTTPS token support** - 1-2 days
   - Add `token` parameter
   - Inject Authorization header
   - Update error messages

2. **Better 401 handling** - Same PR
   - Distinguish "auth required" from "not found"
   - Add actionable error messages

### Medium Term (Next 2 Weeks)

3. **GitHub App tokens** - 3-5 days
   - Token provider interface
   - Installation token flow
   - Caching and refresh

4. **Credential helper** - 3-5 days
   - Git credential helper protocol
   - Platform-specific helpers

### Long Term (Next Month)

5. **SSH transport** - 1-2 weeks
   - Integrate aiossh
   - Host key management
   - Testing against GitHub SSH

### Dependencies

- **aiossh** must reach M2 (key exchange) before SSH transport integration
- **cryptography** library for token validation (if we validate tokens)
- **GitHub API** for token info endpoint (optional)

## References

- GitHub Authentication docs: https://docs.github.com/en/authentication
- Git credential helpers: https://git-scm.com/docs/gitcredentials
- GitHub App installation tokens: https://docs.github.com/en/apps/creating-github-apps/authenticating-with-a-github-app
- aiossh ROADMAP: `D:\code\aiossh\ROADMAP.md`
- aiogit ROADMAP: `D:\code\aiogit\ROADMAP.md`