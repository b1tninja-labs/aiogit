# Trusted Publishing Setup Complete

**Date:** 2026-12-11  
**Status:** ✅ Workflows Created

## What's Been Set Up

### 1. GitHub Actions Workflows

**Test Workflow** (`.github/workflows/test.yml`):
- Runs on every push and PR
- Tests Python 3.9, 3.10, 3.11, 3.12, 3.13
- Runs linting (ruff) and type checking (mypy)
- Runs tests with coverage
- Builds package and verifies with twine

**Publish Workflow** (`.github/workflows/publish.yml`):
- Triggers on GitHub release creation
- Builds package
- Publishes to TestPyPI (automatic)
- Publishes to PyPI (on tagged releases)
- Signs artifacts with Sigstore
- Uses **trusted publishing (OIDC)** - no API tokens needed!

### 2. Trusted Publishing Configuration

The workflows are configured for **trusted publishing**, which means:
- ✅ No API tokens to store or manage
- ✅ Short-lived OIDC tokens (more secure)
- ✅ Automatic audit trail
- ✅ Sigstore artifact signing

## Setup Steps (Manual - One Time)

### Step 1: Configure PyPI Trusted Publisher

1. **Go to**: https://pypi.org/manage/account/publishing/
2. **Click**: "Add a new pending trusted publisher"
3. **Fill in**:
   - PyPI Project Name: `aiogit`
   - Owner: `b1tninja-labs`
   - Repository name: `aiogit`
   - Workflow name: `publish.yml`
   - Environment name: `pypi`
4. **Click**: "Add"

### Step 2: Configure TestPyPI Trusted Publisher (Optional)

1. **Go to**: https://test.pypi.org/manage/account/publishing/
2. **Click**: "Add a new pending trusted publisher"
3. **Fill in**:
   - PyPI Project Name: `aiogit`
   - Owner: `b1tninja-labs`
   - Repository name: `aiogit`
   - Workflow name: `publish.yml`
   - Environment name: `testpypi`
4. **Click**: "Add"

### Step 3: Create GitHub Environments

1. **Go to**: https://github.com/b1tninja-labs/aiogit/settings/environments
2. **Create environment**: `pypi`
   - Click "New environment"
   - Name: `pypi`
   - Configure protection rules (optional):
     - ✅ Require reviewers (add yourself)
3. **Create environment**: `testpypi`
   - Name: `testpypi`
   - No protection rules needed

### Step 4: Test the Setup

1. **Create a test release**:
   ```bash
   git tag v0.2.0-test
   git push origin v0.2.0-test
   ```

2. **Check GitHub Actions**:
   - Go to: https://github.com/b1tninja-labs/aiogit/actions
   - Verify the "Publish to PyPI" workflow runs
   - Check for any errors

3. **Verify on TestPyPI**:
   - Go to: https://test.pypi.org/project/aiogit/
   - Check if package appears

### Step 5: Publish to Production

Once everything works:

1. **Create a release on GitHub**:
   - Go to: https://github.com/b1tninja-labs/aiogit/releases/new
   - Tag: `v0.2.0`
   - Title: `aiogit v0.2.0`
   - Description: Copy from CHANGELOG.md
   - Click "Publish release"

2. **The workflow will automatically**:
   - Build the package
   - Publish to TestPyPI
   - Publish to PyPI
   - Sign artifacts
   - Upload to GitHub Release

## How It Works

### Trusted Publishing Flow

1. **You create a GitHub release** (tag `v0.2.0`)
2. **GitHub Actions triggers** the publish workflow
3. **Workflow builds** the package
4. **Workflow requests OIDC token** from GitHub
5. **PyPI verifies** the OIDC token against your repo
6. **PyPI issues temporary upload token**
7. **Package is uploaded** using the temporary token
8. **Artifacts are signed** with Sigstore
9. **Release is created** on GitHub with artifacts

### Why This is Better Than API Tokens

| Aspect | API Token | Trusted Publishing |
|--------|-----------|-------------------|
| **Security** | Long-lived secret | Short-lived token |
| **Management** | Store in secrets | No secrets needed |
| **Rotation** | Manual | Automatic |
| **Audit** | Limited | Full audit trail |
| **Compromise** | High risk | Low risk |

## Workflow Details

### Test Workflow

- **Triggers**: Push to main/master, PRs
- **Runs**: Linting, type checking, tests, build
- **Matrix**: Python 3.9, 3.10, 3.11, 3.12, 3.13
- **Coverage**: Uploads to Codecov (optional)

### Publish Workflow

- **Triggers**: GitHub release created, manual dispatch
- **Jobs**:
  1. `build`: Build package
  2. `publish-to-testpypi`: Publish to TestPyPI
  3. `publish-to-pypi`: Publish to PyPI (tags only)
  4. `github-release`: Sign and upload to GitHub Release

## Environment Protection (Optional but Recommended)

For the `pypi` environment, consider adding:

1. **Required reviewers**: 
   - Adds manual approval step
   - Prevents accidental publishes
   - Add yourself or team members

2. **Wait timer**:
   - Adds delay before deployment
   - Gives time to cancel if needed

3. **Deployment branches**:
   - Restrict which branches can deploy
   - Usually only tags

## Monitoring

After setup, monitor:

1. **GitHub Actions**:
   - https://github.com/b1tninja-labs/aiogit/actions
   - Check workflow runs and logs

2. **PyPI Account**:
   - https://pypi.org/manage/account/
   - Review upload history

3. **TestPyPI** (if used):
   - https://test.pypi.org/manage/account/
   - Verify test uploads

## Troubleshooting

### "Invalid or non-existent authentication"

**Check**:
1. PyPI trusted publisher configuration matches exactly
2. GitHub environment exists and is named correctly
3. Workflow has `id-token: write` permission

### "Environment not found"

**Fix**:
1. Go to repository settings → Environments
2. Create environment named `pypi` (exact match)

### "Project does not exist"

**For first publication**:
1. Use TestPyPI first to verify setup
2. Or upload manually once to create the project
3. Then switch to trusted publishing

### Workflow doesn't trigger

**Check**:
1. Release tag starts with `v` (e.g., `v0.2.0`)
2. Workflow file is in `.github/workflows/publish.yml`
3. Workflow has correct trigger configuration

## Next Steps

1. ✅ **Commit the workflows**:
   ```bash
   git add .github/workflows/
   git commit -m "Add GitHub Actions workflows for testing and publishing"
   git push origin main
   ```

2. ✅ **Configure PyPI trusted publishing** (see Step 1 above)

3. ✅ **Configure TestPyPI trusted publishing** (see Step 2 above)

4. ✅ **Create GitHub environments** (see Step 3 above)

5. ✅ **Test with a test release** (see Step 4 above)

6. ✅ **Publish to production** (see Step 5 above)

## Resources

- **Setup Guide**: `.github/workflows/README.md`
- **Publication Guide**: `PUBLISHING.md`
- **PyPI Trusted Publishing**: https://docs.pypi.org/trusted-publishers/
- **GitHub OIDC**: https://docs.github.com/en/actions/deployment/security-hardening-your-deployments/about-security-hardening-with-openid-connect

## Summary

You now have:

✅ **Automated testing** on every push and PR  
✅ **Automated publishing** on releases  
✅ **Trusted publishing** (no API tokens)  
✅ **Artifact signing** with Sigstore  
✅ **Multi-version testing** (Python 3.9-3.13)  
✅ **Coverage reporting** (optional)  

**The workflows are ready to use!** Just configure the trusted publishers on PyPI and TestPyPI, create the GitHub environments, and you're done.

---

**For detailed setup instructions, see**: `.github/workflows/README.md`