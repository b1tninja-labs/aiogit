# aiogit

Custom async git implementation using git's native protocols.

Unlike wrappers that shell out to `git` subprocess calls, aiogit leverages git's native protocols directly for maximum efficiency and concurrency.

## Features

- **Native Protocol Support**: Uses git's actual protocols (ls-remote, shallow clone, blobless clone) instead of wrapping subprocess calls
- **Async/Await Throughout**: Efficient concurrency with asyncio
- **Parallel Operations**: Semaphore-based concurrency control for batch operations
- **Smart Cloning**: Shallow clones (depth=1) and blobless clones (blob:none filter) for fast triage
- **No API Limits**: Uses git protocol directly, no GitHub API rate limits

## Installation

```bash
pip install aiogit
```

## Quick Start

```python
import asyncio
from aiogit import ls_remote, shallow_clone, parallel_ls_remote

async def main():
    # List remote refs (cheap, no data transfer)
    refs = await ls_remote("https://github.com/user/repo.git")
    print(f"Found {len(refs)} refs")
    
    # Shallow clone for fast triage
    await shallow_clone("https://github.com/user/repo.git", "./clone", depth=1)
    
    # Parallel operations
    repos = [
        "https://github.com/user/repo1.git",
        "https://github.com/user/repo2.git",
    ]
    results = await parallel_ls_remote(repos, concurrency=10)

asyncio.run(main())
```

## Use Cases

- **Fast Triage**: Analyze repositories without full clones
- **Efficient Sync**: Parallel fetch operations for mirrors
- **Metadata Analysis**: Blobless clones for file structure without contents
- **Batch Operations**: Process hundreds of repos concurrently

## Architecture

aiogit is built on three core principles:

1. **Native Protocols**: Use git's actual wire protocols instead of parsing subprocess output
2. **Async First**: All operations are non-blocking and composable
3. **Concurrency Control**: Semaphore-based limits prevent resource exhaustion

## Performance

- Parallel ls-remote: 10 repos in ~1s (vs 10s sequential)
- Shallow clones: 3.9 MB vs 67 MB full clone
- Blobless clones: metadata only, no file contents
- Batch operations: 5-10x speedup with concurrency

## License

MIT

## See Also

- [git documentation](https://git-scm.com/doc)
- [asyncio documentation](https://docs.python.org/3/library/asyncio.html)