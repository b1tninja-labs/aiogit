# PyPI Trusted Publishing Setup Guide

This guide explains how to set up **trusted publishing** (OIDC) for aiogit on PyPI. This eliminates the need to store API tokens in GitHub Secrets and provides a more secure publishing workflow.

## What is Trusted Publishing?

Trusted publishing uses OpenID Connect (OIDC) to allow GitHub Actions to publish to PyPI without storing long-lived API tokens. Instead:

1. GitHub Actions requests a short-lived OIDC token
2. PyPI verifies the token against your repository
3. PyPI issues a temporary upload token
4. The package is uploaded using the temporary token

**Benefits:**
- ✅ No secrets to manage or rotate
- ✅ Short-lived tokens (expire after use)
- ✅ Audit trail in PyPI
- ✅ More secure than API tokens

## Setup Steps

### Step 1: Configure PyPI Trusted Publishing

1. **Go to PyPI**: https://pypi.org/manage/account/publishing/
2. **Click "Add a new pending trusted publisher"**
3. **Fill in the form:**
   - **PyPI Project Name**: `aiogit`
   - **Owner**: `b1tninja-labs` (your GitHub org/user)
   - **Repository name**: `aiogit`
   - **Workflow name**: `publish.yml`
   - **Environment name**: `pypi` (leave empty for now, we'll create it)

4. **Click "Add"**

**Note**: You need to be an owner/maintainer of the `aiogit` project on PyPI. If the project doesn't exist yet, you'll need to create it first or use Test PyPI.

### Step 2: Configure TestPyPI Trusted Publishing (Optional but Recommended)

1. **Go to TestPyPI**: https://test.pypi.org/manage/account/publishing/
2. **Click "Add a new pending trusted publisher"**
3. **Fill in the form:**
   - **PyPI Project Name**: `aiogit`
   - **Owner**: `b1tninja-labs`
   - **Repository name**: `aiogit`
   - **Workflow name**: `publish.yml`
   - **Environment name**: `testpypi`

4. **Click "Add"**

### Step 3: Create GitHub Environments

1. **Go to your repository**: https://github.com/b1tninja-labs/aiogit/settings/environments
2. **Click "New environment"**
3. **Create environment named**: `pypi`
   - Click "Configure environment"
   - Add protection rules (optional but recommended):
     - ✅ Require reviewers (add yourself or team members)
     - ✅ Deploy fix branches (optional)
4. **Click "Save protection rules"**

5. **Create another environment named**: `testpypi`
   - No protection rules needed for test environment

### Step 4: Verify Workflow Configuration

The workflow file `.github/workflows/publish.yml` is already configured with:

```yaml
permissions:
  id-token: write  # Required for OIDC
  contents: read
```

And the publish steps use:

```yaml
- name: Publish distribution to PyPI
  uses: pypa/gh-action-pypi-publish@release/v1
  # No password needed - uses trusted publishing
```

### Step 5: Test the Setup

1. **Create a test release** (or push to a test branch):
   ```bash
   git tag v0.2.0-test
   git push origin v0.2.0-test
   ```

2. **Check the GitHub Actions workflow**:
   - Go to: https://github.com/b1tninja-labs/aiogit/actions
   - Look for the "Publish to PyPI" workflow
   - Check if it completes successfully

3. **Verify on TestPyPI**:
   - Go to: https://test.pypi.org/project/aiogit/
   - Check if the package appears

### Step 6: Publish to Production PyPI

Once everything works on TestPyPI:

1. **Create a release on GitHub**:
   - Go to: https://github.com/b1tninja-labs/aiogit/releases/new
   - Tag: `v0.2.0`
   - Title: `aiogit v0.2.0`
   - Description: Copy from CHANGELOG.md
   - Click "Publish release"

2. **The workflow will automatically**:
   - Build the package
   - Publish to TestPyPI (for verification)
   - Publish to PyPI (if tests pass)
   - Sign artifacts with Sigstore
   - Upload to GitHub Release

## Workflow Triggers

The publish workflow triggers on:

1. **GitHub Release created**: Automatically publishes when you create a release
2. **Manual workflow dispatch**: Can be triggered manually from GitHub Actions tab

## Manual Publishing (Fallback)

If you need to publish manually without the workflow:

```bash
# Build
python -m build

# Upload (will prompt for credentials)
python -m twine upload dist/*
```

But with trusted publishing configured, you should use the workflow instead.

## Troubleshooting

### "Invalid or non-existent authentication information"

**Problem**: The OIDC token is not being accepted.

**Solutions**:
1. Verify the PyPI trusted publisher configuration matches exactly:
   - Owner: `b1tninja-labs` (case-sensitive)
   - Repository: `aiogit` (case-sensitive)
   - Workflow: `publish.yml` (exact filename)
   - Environment: `pypi` (must match GitHub environment)

2. Check that the workflow has `id-token: write` permission

3. Verify the environment exists in GitHub repository settings

### "Environment not found"

**Problem**: The GitHub environment doesn't exist.

**Solution**: Create the environment in repository settings:
- Go to: Settings → Environments → New environment
- Name it exactly `pypi` (or `testpypi` for test)

### "Project does not exist"

**Problem**: The project doesn't exist on PyPI yet.

**Solution**: 
1. For first publication, you may need to upload manually once
2. Or use TestPyPI first to verify the setup
3. Or contact PyPI support to create a pending publisher

### Workflow doesn't trigger

**Problem**: The workflow doesn't run when you create a release.

**Solutions**:
1. Check that the release tag starts with `v` (e.g., `v0.2.0`)
2. Verify the workflow file is in `.github/workflows/publish.yml`
3. Check that the workflow has `on: release: types: [created]`

## Security Best Practices

1. **Use environment protection rules**:
   - Require manual approval for PyPI publishes
   - Add reviewers (team members)

2. **Verify OIDC claims**:
   - The workflow automatically verifies the OIDC token
   - Check the workflow logs for verification details

3. **Monitor PyPI uploads**:
   - Check PyPI account activity: https://pypi.org/manage/account/
   - Review upload history regularly

4. **Sign artifacts**:
   - The workflow includes Sigstore signing
   - Users can verify package authenticity

## Resources

- [PyPI Trusted Publishing docs](https://docs.pypi.org/trusted-publishers/)
- [GitHub OIDC docs](https://docs.github.com/en/actions/deployment/security-hardening-your-deployments/about-security-hardening-with-openid-connect)
- [pypa/gh-action-pypi-publish](https://github.com/pypa/gh-action-pypi-publish)
- [Sigstore](https://www.sigstore.dev/)

## Alternative: API Token (Not Recommended)

If you can't use trusted publishing, you can still use API tokens:

1. **Get API token**: https://pypi.org/manage/account/token/
2. **Add to GitHub Secrets**: 
   - Go to: Settings → Secrets and variables → Actions
   - Add secret: `PYPI_API_TOKEN`
3. **Update workflow**:
   ```yaml
   - name: Publish distribution to PyPI
     uses: pypa/gh-action-pypi-publish@release/v1
     with:
       password: ${{ secrets.PYPI_API_TOKEN }}
   ```

But trusted publishing is strongly recommended over API tokens.

## Next Steps

1. ✅ Configure PyPI trusted publishing
2. ✅ Configure TestPyPI trusted publishing
3. ✅ Create GitHub environments
4. ✅ Test with a test release
5. ✅ Publish to production PyPI
6. ✅ Monitor and verify

---

**For detailed publication instructions, see**: `PUBLISHING.md`  
**For publication summary, see**: `PYPI_PUBLICATION_SUMMARY.md`