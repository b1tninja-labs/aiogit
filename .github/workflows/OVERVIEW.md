# GitHub Actions Workflows

This directory contains GitHub Actions workflows for automated testing and publishing.

## Workflows

### test.yml - Continuous Integration

**Triggers**: Push to main/master, pull requests

**Jobs**:
- **test**: Runs tests across Python 3.9-3.13
  - Linting with ruff
  - Type checking with mypy
  - Tests with pytest
  - Coverage reporting
- **build**: Builds the package and verifies with twine
- **lint**: Runs linting and type checking

**Usage**: Automatically runs on every push and PR

### publish.yml - PyPI Publishing

**Triggers**: 
- GitHub release created
- Manual workflow dispatch

**Jobs**:
- **build**: Builds the package
- **publish-to-testpypi**: Publishes to TestPyPI
- **publish-to-pypi**: Publishes to PyPI (tags only)
- **github-release**: Signs artifacts and uploads to GitHub Release

**Features**:
- ✅ **Trusted publishing** (OIDC) - no API tokens needed
- ✅ **Sigstore signing** for artifact verification
- ✅ **Automatic testing** before publishing
- ✅ **Multi-environment** (test and production)

## Setup Requirements

### For Trusted Publishing

Before the publish workflow will work, you need to:

1. **Configure PyPI Trusted Publisher**:
   - Go to: https://pypi.org/manage/account/publishing/
   - Add publisher with these exact values:
     - Owner: `b1tninja-labs`
     - Repository: `aiogit`
     - Workflow: `publish.yml`
     - Environment: `pypi`

2. **Configure TestPyPI Trusted Publisher** (optional):
   - Go to: https://test.pypi.org/manage/account/publishing/
   - Add publisher with:
     - Environment: `testpypi`

3. **Create GitHub Environments**:
   - Go to: Settings → Environments
   - Create: `pypi` and `testpypi`
   - Add protection rules to `pypi` (optional)

**Detailed setup guide**: See `README.md` in this directory

## Usage

### Automatic Testing

Tests run automatically on every push and PR. No action needed.

### Publishing

1. **Create a GitHub release**:
   - Go to: Releases → Draft a new release
   - Tag: `v0.2.0` (must start with `v`)
   - Publish release

2. **Workflow automatically**:
   - Builds the package
   - Publishes to TestPyPI
   - Publishes to PyPI
   - Signs artifacts
   - Uploads to GitHub Release

### Manual Publishing

You can also trigger the workflow manually:

1. Go to: Actions → Publish to PyPI
2. Click "Run workflow"
3. Select branch
4. Click "Run workflow"

## Workflow Permissions

The publish workflow requires:

```yaml
permissions:
  id-token: write  # Required for OIDC trusted publishing
  contents: read   # Required for checking out code
```

These are already configured in the workflow file.

## Monitoring

After setup, monitor:

1. **Workflow runs**: https://github.com/b1tninja-labs/aiogit/actions
2. **PyPI uploads**: https://pypi.org/manage/account/
3. **TestPyPI uploads**: https://test.pypi.org/manage/account/

## Troubleshooting

### Workflow doesn't run

- Check that the trigger conditions are met
- Verify the workflow file is in `.github/workflows/`
- Check for syntax errors in the YAML

### Authentication fails

- Verify trusted publisher configuration on PyPI
- Check that GitHub environment exists
- Ensure workflow has `id-token: write` permission

### Package not found on PyPI

- Wait a few minutes for indexing
- Check PyPI project page
- Verify workflow completed successfully

## Resources

- **Setup Guide**: `README.md` (this directory)
- **GitHub Actions**: https://docs.github.com/en/actions
- **PyPI Trusted Publishing**: https://docs.pypi.org/trusted-publishers/
- **OIDC**: https://docs.github.com/en/actions/deployment/security-hardening-your-deployments/about-security-hardening-with-openid-connect

## Security

These workflows use:

- ✅ **Trusted publishing** (OIDC) instead of API tokens
- ✅ **Environment protection** (optional but recommended)
- ✅ **Sigstore signing** for artifact verification
- ✅ **Short-lived tokens** that expire after use

Never store PyPI API tokens in the workflow or repository secrets when using trusted publishing.

## Maintenance

### Updating Dependencies

Update action versions periodically:

```yaml
- uses: actions/checkout@v4  # Check for latest version
- uses: actions/setup-python@v5
- uses: pypa/gh-action-pypi-publish@release/v1
```

### Updating Python Versions

Update the test matrix in `test.yml`:

```yaml
strategy:
  matrix:
    python-version: ["3.9", "3.10", "3.11", "3.12", "3.13"]
```

### Customizing Workflows

Edit the YAML files to:
- Add/remove test steps
- Change trigger conditions
- Modify publish behavior
- Add notification steps

## Support

For issues with:
- **Workflows**: Check GitHub Actions documentation
- **PyPI publishing**: See PyPI trusted publishing docs
- **This project**: Open an issue on GitHub

---

**For detailed setup instructions, see**: `README.md` in this directory  
**For publication instructions, see**: `../PUBLISHING.md`  
**For setup summary, see**: `../TRUSTED_PUBLISHING_SETUP.md`