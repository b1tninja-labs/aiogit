# Examples for aiogit

This directory contains example scripts demonstrating aiogit usage.

## Basic Operations

### List Remote Refs

```python
import asyncio
from aiogit import ls_remote

async def main():
    refs = await ls_remote("https://github.com/user/repo.git")
    print(f"Found {len(refs)} refs")
    for ref, sha in list(refs.items())[:5]:
        print(f"  {ref}: {sha[:8]}")

asyncio.run(main())
```

### Shallow Clone

```python
import asyncio
from pathlib import Path
from aiogit import shallow_clone

async def main():
    result = await shallow_clone(
        "https://github.com/user/repo.git",
        Path("./clone"),
        depth=1
    )
    if result.success:
        print("Clone successful!")
    else:
        print(f"Clone failed: {result.error}")

asyncio.run(main())
```

### Blobless Clone

```python
import asyncio
from pathlib import Path
from aiogit import blobless_clone

async def main():
    # Clone without file contents (metadata only)
    result = await blobless_clone(
        "https://github.com/user/repo.git",
        Path("./metadata-only")
    )
    if result.success:
        print("Blobless clone successful!")

asyncio.run(main())
```

## Batch Operations

### Parallel ls-remote

```python
import asyncio
from aiogit import parallel_ls_remote

async def main():
    repos = [
        "https://github.com/user/repo1.git",
        "https://github.com/user/repo2.git",
        "https://github.com/user/repo3.git",
    ]
    
    results = await parallel_ls_remote(repos, concurrency=10)
    
    for url, refs in results.items():
        name = url.split("/")[-1].replace(".git", "")
        print(f"{name}: {len(refs)} refs")

asyncio.run(main())
```

### Parallel Shallow Clones

```python
import asyncio
from pathlib import Path
from aiogit import parallel_shallow_clone

async def main():
    repos = [
        "https://github.com/user/repo1.git",
        "https://github.com/user/repo2.git",
    ]
    
    results = await parallel_shallow_clone(
        repos,
        Path("./clones"),
        concurrency=5,
        depth=1
    )
    
    for repo, op in results.items():
        name = repo.split("/")[-1].replace(".git", "")
        status = "✓" if op.success else "✗"
        print(f"{status} {name}")

asyncio.run(main())
```

## Repository Inspection

### Inspect Local Repo

```python
import asyncio
from pathlib import Path
from aiogit import inspect_repo, shallow_clone

async def main():
    # Clone first
    await shallow_clone(
        "https://github.com/user/repo.git",
        Path("./repo"),
        depth=1
    )
    
    # Inspect
    info = await inspect_repo(Path("./repo"))
    
    print(f"Commit count: {info.get('commit_count')}")
    print(f"Branches: {info.get('branches')}")
    print(f"Tags: {info.get('tags')}")
    print(f"Size: {info.get('size_kb', 0) / 1024:.1f} MB")

asyncio.run(main())
```

## Advanced Usage

### Custom Timeout Handling

```python
import asyncio
from aiogit import ls_remote

async def main():
    try:
        refs = await ls_remote(
            "https://github.com/user/repo.git",
            timeout=10
        )
        print(f"Success: {len(refs)} refs")
    except Exception as e:
        print(f"Failed: {e}")

asyncio.run(main())
```

### Cleanup Temporary Directories

```python
import asyncio
import tempfile
from pathlib import Path
from aiogit import shallow_clone, cleanup_temp_dirs

async def main():
    with tempfile.TemporaryDirectory() as tmpdir:
        tmpdir = Path(tmpdir)
        
        await shallow_clone(
            "https://github.com/user/repo.git",
            tmpdir / "repo",
            depth=1
        )
        
        # ... do work ...
        
        # Cleanup
        await cleanup_temp_dirs(tmpdir / "repo")

asyncio.run(main())
```