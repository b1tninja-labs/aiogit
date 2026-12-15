# PyPI Package Name Availability

**Date:** 2026-12-11  
**Status:** ⚠️ Name Conflicts Identified

## Problem

Both **aiohttp** and **aiossh** are already taken on PyPI:

### aiohttp ❌ TAKEN
- **PyPI**: https://pypi.org/project/aiohttp/
- **Status**: Established package with many versions (0.1 through 0.21+)
- **Description**: The famous async HTTP client/library for asyncio
- **Cannot use**: This name is occupied

### aiossh ❌ TAKEN
- **PyPI**: https://pypi.org/project/aiossh/
- **Status**: Has versions 1.0.0, 1.1.2, 1.1.3
- **Description**: Existing SSH library
- **Cannot use**: This name is occupied

### asyncssh ❌ TAKEN
- **PyPI**: https://pypi.org/project/asyncssh/
- **Status**: Established package with many versions
- **Description**: Another async SSH library
- **Cannot use**: This name is also occupied

## Available Alternatives

### For the Git Project

✅ **aiogit** - AVAILABLE
- **PyPI**: https://pypi.org/project/aiogit/ returns 404 (not found)
- **Status**: Name is available!
- **Recommendation**: Use this name for the git protocol library

### For the SSH Project

✅ **aio-ssh** - AVAILABLE
- **PyPI**: https://pypi.org/project/aio-ssh/ returns 404 (not found)
- **Status**: Name is available!
- **Recommendation**: Use this name (with hyphen) for the SSH library

Other potential alternatives to check:
- `async-git` (with hyphen)
- `git-async` (with hyphen)
- `aiogitlib` (added "lib" suffix)
- `aiosshlib` (added "lib" suffix)
- `aio-ssh-lib` (hyphenated with lib suffix)

## Recommended Actions

### 1. For aiogit (Git Library)

**Use**: `aiogit` ✅

This name is available and works well:
- Clear and descriptive
- Follows the `aio*` naming convention
- Short and memorable
- Already used in the project internally

**Action**: Update `pyproject.toml` to confirm the name is `aiogit` (it already is!)

### 2. For aiossh (SSH Library)

**Use**: `aio-ssh` ✅ (with hyphen)

Options:
1. **aio-ssh** - Available, clear, follows PEP 508 naming
2. **Check other alternatives** if you prefer no hyphen

**Action**: 
1. Decide on the final name
2. Update `D:\code\aiossh\pyproject.toml` with the chosen name
3. Update all documentation and workflows

## Name Check Script

To check if a name is available:

```bash
# Check if name exists on PyPI
curl -I https://pypi.org/simple/PACKAGE_NAME/

# 404 = Available ✅
# 200 = Taken ❌
```

Or use the PyPI JSON API:

```bash
curl https://pypi.org/pypi/PACKAGE_NAME/json
```

## Next Steps

### For aiogit:
1. ✅ Name is available (`aiogit`)
2. ✅ Already configured in `pyproject.toml`
3. ✅ Ready to publish!

### For aiossh:
1. ⚠️ Need to choose a new name (`aiossh` is taken)
2. ⚠️ Recommended: `aio-ssh` (available)
3. ⚠️ Update `pyproject.toml` with new name
4. ⚠️ Update workflows and documentation
5. ⚠️ Then ready to publish!

## Decision Needed

**For the SSH project, which name do you prefer?**

Options:
1. `aio-ssh` - Available, hyphenated
2. Check other alternatives (let me know and I'll check availability)
3. Use a completely different name

Once you decide, I can:
- Update the `pyproject.toml`
- Update all documentation
- Update the workflows
- Prepare for publication

## Resources

- **PyPI Name Policy**: https://packaging.python.org/en/latest/guides/distributing-packages-using-setuptools/#choosing-a-name
- **PEP 508**: https://www.python.org/dev/peps/pep-0508/
- **PyPI**: https://pypi.org/

---

**Summary**: 
- ✅ **aiogit** is available and ready to use
- ⚠️ **aiossh** needs a new name - `aio-ssh` is available as an alternative