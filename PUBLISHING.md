# Publishing to PyPI

This document describes how to publish aiogit to PyPI.

## Prerequisites

1. **PyPI Account**: You need a PyPI account with permissions to upload to the `aiogit` package
2. **API Token**: Generate an API token from https://pypi.org/manage/account/token/
3. **Twine**: Install twine (`pip install twine`)

## Pre-Publication Checklist

- [x] Version number updated in `pyproject.toml`
- [x] CHANGELOG.md updated with release notes
- [x] All tests passing
- [x] Package builds successfully
- [x] Package passes twine check
- [ ] README.md is up to date
- [ ] Documentation is complete
- [ ] Git tag created for the release

## Building the Package

```bash
# Clean previous builds
Remove-Item -Recurse -Force dist\, build\, *.egg-info -ErrorAction SilentlyContinue

# Build the package
python -m build

# Check the package
python -m twine check dist\*
```

## Testing Installation Locally

Before uploading to PyPI, test the package locally:

```bash
# Create a temporary virtual environment
python -m venv test_env
.\test_env\Scripts\Activate.ps1  # Windows
# or: source test_env/bin/activate  # Unix

# Install from the built wheel
pip install dist\aiogit-0.2.0-py3-none-any.whl

# Test basic functionality
python -c "from aiogit import clone, fetch, checkout, CredentialManager; print('OK')"

# Run tests if available
pytest tests/

# Deactivate and clean up
deactivate
Remove-Item -Recurse -Force test_env
```

## Uploading to PyPI

### Test PyPI (Recommended First)

Upload to Test PyPI first to verify everything works:

```bash
# Upload to Test PyPI
python -m twine upload --repository testpypi dist\*

# Test installation from Test PyPI
pip install -i https://test.pypi.org/simple/ aiogit==0.2.0
```

### Production PyPI

Once verified on Test PyPI, upload to production:

```bash
# Upload to PyPI
python -m twine upload dist\*

# You'll be prompted for:
# Username: __token__
# Password: <your-pypi-api-token>
```

## Post-Publication

1. **Verify on PyPI**: Check https://pypi.org/project/aiogit/
2. **Test Installation**: `pip install aiogit`
3. **Create Git Tag**: 
   ```bash
   git tag -a v0.2.0 -m "Release v0.2.0"
   git push origin v0.2.0
   ```
4. **Create GitHub Release**: Upload the dist files to the release
5. **Announce**: Share the release with users

## Version Numbering

We use [Semantic Versioning](https://semver.org/):

- **MAJOR**: Incompatible API changes
- **MINOR**: Backwards-compatible functionality additions
- **PATCH**: Backwards-compatible bug fixes

Current version: **0.2.0**

## Troubleshooting

### "Already exists" Error

If you get "This name is invalid" or "File already exists":
- Version numbers cannot be reused on PyPI
- Increment the version number in `pyproject.toml`
- Rebuild and re-upload

### Authentication Error

If authentication fails:
- Verify your API token is correct
- Use `__token__` as the username
- Use the token as the password (not your PyPI password)

### Package Not Found

If the package isn't found after upload:
- Wait a few minutes for PyPI to index it
- Check https://pypi.org/project/aiogit/
- Clear pip cache: `pip cache purge`

## Automated Publishing (Future)

For automated publishing, consider using GitHub Actions:

```yaml
name: Publish to PyPI

on:
  release:
    types: [created]

jobs:
  deploy:
    runs-on: ubuntu-latest
    steps:
    - uses: actions/checkout@v3
    - name: Set up Python
      uses: actions/setup-python@v4
      with:
        python-version: '3.x'
    - name: Install dependencies
      run: |
        python -m pip install --upgrade pip
        pip install build twine
    - name: Build package
      run: python -m build
    - name: Publish to PyPI
      env:
        TWINE_USERNAME: __token__
        TWINE_PASSWORD: ${{ secrets.PYPI_API_TOKEN }}
      run: twine upload dist/*
```

## Resources

- [PyPI Upload Guide](https://packaging.python.org/tutorials/packaging-projects/)
- [Test PyPI](https://test.pypi.org/)
- [PyPI](https://pypi.org/)
- [Semantic Versioning](https://semver.org/)