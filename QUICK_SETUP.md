# Quick Reference: PyPI Trusted Publishing Setup

## 🚀 Quick Start (5 Steps)

### 1. Configure PyPI Trusted Publisher
**Go to**: https://pypi.org/manage/account/publishing/
```
Project: aiogit
Owner: b1tninja-labs
Repository: aiogit
Workflow: publish.yml
Environment: pypi
```

### 2. Configure TestPyPI (Optional)
**Go to**: https://test.pypi.org/manage/account/publishing/
```
Project: aiogit
Owner: b1tninja-labs
Repository: aiogit
Workflow: publish.yml
Environment: testpypi
```

### 3. Create GitHub Environments
**Go to**: https://github.com/b1tninja-labs/aiogit/settings/environments
- Create environment: `pypi`
- Create environment: `testpypi`
- Add protection rules to `pypi` (optional)

### 4. Commit Workflows
```bash
git add .github/workflows/
git commit -m "Add GitHub Actions workflows"
git push origin main
```

### 5. Test & Publish
```bash
# Create test release
git tag v0.2.0-test
git push origin v0.2.0-test

# Check workflow runs
# Go to: https://github.com/b1tninja-labs/aiogit/actions

# If successful, create production release
# Go to: https://github.com/b1tninja-labs/aiogit/releases/new
# Tag: v0.2.0
```

## 📋 Checklist

- [ ] PyPI trusted publisher configured
- [ ] TestPyPI trusted publisher configured (optional)
- [ ] GitHub environment `pypi` created
- [ ] GitHub environment `testpypi` created (optional)
- [ ] Workflows committed and pushed
- [ ] Test release created and verified
- [ ] Production release created

## 🔍 Verify Setup

### Check Workflow Configuration
```bash
# View workflows
ls .github/workflows/
# Should see: test.yml, publish.yml, README.md, OVERVIEW.md

# Check workflow syntax
# Go to: https://github.com/b1tninja-labs/aiogit/actions
```

### Check Trusted Publishers
- **PyPI**: https://pypi.org/manage/account/publishing/
- **TestPyPI**: https://test.pypi.org/manage/account/publishing/

### Check GitHub Environments
- https://github.com/b1tninja-labs/aiogit/settings/environments

## 🐛 Troubleshooting

| Problem | Solution |
|---------|----------|
| "Invalid authentication" | Check PyPI trusted publisher config matches exactly |
| "Environment not found" | Create environment in GitHub settings |
| "Project does not exist" | Use TestPyPI first, or upload manually once |
| Workflow doesn't trigger | Ensure tag starts with `v` (e.g., `v0.2.0`) |

## 📚 Documentation

- **Setup Guide**: `.github/workflows/README.md`
- **Overview**: `.github/workflows/OVERVIEW.md`
- **Summary**: `TRUSTED_PUBLISHING_SETUP.md`
- **Publication**: `PUBLISHING.md`

## 🔗 Important Links

- **PyPI Trusted Publishing**: https://docs.pypi.org/trusted-publishers/
- **GitHub Actions**: https://github.com/b1tninja-labs/aiogit/actions
- **PyPI Account**: https://pypi.org/manage/account/
- **TestPyPI Account**: https://test.pypi.org/manage/account/

## ✅ What You Get

- ✅ Automated testing on every push/PR
- ✅ Automated publishing on releases
- ✅ Trusted publishing (no API tokens)
- ✅ Sigstore artifact signing
- ✅ Multi-version Python testing (3.10-3.13)
- ✅ Coverage reporting

## 🎯 Next Steps

1. Follow the 5 steps above
2. Test with a test release
3. Verify on TestPyPI
4. Create production release
5. Monitor and verify

---

**Need help?** See `.github/workflows/README.md` for detailed instructions.