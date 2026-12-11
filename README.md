# aiogit

Custom async git implementation using git's native protocols.

Unlike wrappers that shell out to `git` subprocess calls, aiogit leverages git's native protocols directly for maximum efficiency and concurrency.

## Features

- **Native Protocol Support**: Implements git wire protocols directly (pkt-line, HTTP smart protocol, git:// daemon protocol)
- **Async/Await Throughout**: Efficient concurrency with asyncio
- **Parallel Operations**: Semaphore-based concurrency control for batch operations
- **Smart Cloning**: Shallow clones (depth=1) and blobless clones (blob:none filter) for fast triage
- **No API Limits**: Uses git protocol directly, no GitHub API rate limits
- **No Git Subprocess**: Pure Python implementation - no shelling out to `git` executable

## Installation

