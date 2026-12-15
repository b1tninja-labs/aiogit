# PyPI Publication Summary

**Date:** 2026-12-15
**Package:** aiogit 0.2.0
**Status:** ✅ Published to PyPI

## What Happened

### Publication via GitHub Actions Trusted Publishing (OIDC)

The release was published automatically — no API token needed:

1. `v0.2.0` tag pushed with the release commit.
2. GitHub Release `v0.2.0` created.
3. `.github/workflows/publish.yml` fired on the release.
4. PyPI trusted publishing exchanged the OIDC token for a short-lived
   upload credential and published the package.

**Live:** https://pypi.org/project/aiogit/ — version 0.2.0, requires
Python >=3.10.

### CI status

- Test workflow: green on Python 3.10, 3.11, 3.12, 3.13 (lint + mypy +
  pytest + coverage).
- Publish workflow: "Publish to PyPI" succeeded; the TestPyPI and
  GitHub-Release steps failed (see below).

## Release Commits

- `0c92738` Release prep: pass CI lint, fix 401 with token on public repos
- `841c385` Drop Python 3.9: EOL and absent from GitHub's Ubuntu 26.04 runners
- `3125efe` Use collections.abc.Callable (ruff UP035, py310 target)
- `c959c92` Sort progress.py imports (I001)
- `4518dd0` Publish workflow: tolerate pre-existing release, clobber upload

## Fixes Made During Release Prep

### 1. Python 3.9 dropped

GitHub's Ubuntu 26.04 runners no longer provide Python 3.9, and 3.9 is EOL
(October 2025). `requires-python` bumped to `>=3.10`; classifier and CI
matrix updated.

### 2. 401 with a token on public repositories

Once a token was auto-resolved (e.g. a gh CLI OAuth token), every
network test failed with 401 — GitHub rejects an invalid or insufficient
token even for world-readable repos. `GitHTTPClient.ls_refs` now retries
unauthenticated on 401/403 when a token was sent. The bug was invisible
before the credential system, because no token was ever sent.

### 3. CI lint

- Pinned `ruff==0.17.7` in dev deps and CI so local and CI agree.
- Fixed 148 findings (import sorting, `Optional`, dunder `__all__`).
- Added targeted per-rule ignores in `[tool.ruff.lint]` for intentional
  patterns (blind except, subprocess-in-async, etc.).

### 4. Test suite

All 112 tests pass (was 9 failed + 4 network failures).

## Remaining Follow-ups

1. **TestPyPI trusted publisher** — the TestPyPI step failed with
   `invalid-publisher`: no trusted-publisher registration exists on
   TestPyPI for `b1tninja-labs/aiogit` with environment `testpypi`.
   Register at https://test.pypi.org/manage/account/publishing/ with:
   - Owner: `b1tninja-labs`
   - Repository: `aiogit`
   - Workflow: `publish.yml`
   - Environment: `testpypi`

2. **GitHub Release step** — failed with "not a git repository" (the
   checkout isn't a git repo in that job). The release itself exists and
   the artifacts + sigstore signatures were uploaded manually. The
   workflow's release step was fixed (`gh release create || gh release
   edit`, `--clobber` on upload) for future releases.

3. **PyPI README badge** (optional):

   ```markdown
   [![PyPI version](https://badge.fury.io/py/aiogit.svg)](https://pypi.org/project/aiogit/)
   ```

## What Users Get

```bash
pip install aiogit
```

```python
from aiogit import clone, fetch, CredentialManager

# Automatic authentication (env vars, gh CLI, keyring)
await clone("https://github.com/org/private.git", dest)

# Or with an explicit token
token = CredentialManager().get_token()
await clone(url, dest, token=token)
```

## Resources

- **PUBLISHING.md** — detailed publication guide
- **publish.py** — helper script (build / check / --test / --production)
- **PyPI trusted publishing** — https://docs.pypi.org/trusted-publishers/
- **TestPyPI** — https://test.pypi.org/