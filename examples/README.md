# Examples for aiogit

Every snippet here uses an API that exists and is covered by the test suite.
`python -m pytest tests/` is the reference for what actually works.

No `git` subprocess is involved in any of these.

**Network.** The snippets below name `github.com` and need a network. To run the same calls offline, use
`python examples/offline_clone.py`: it starts the test suite's loopback git server and clones, lists refs
and reports progress against it (a source checkout with `pip install -e ".[dev]"`). The scripts at the
repository root take `--loopback` for the same thing: `verify_with_git.py`, `verify_progress.py` and
`verify_large.py`.

## Ref discovery

```python
import asyncio
from aiogit import ls_remote

async def main():
    refs = await ls_remote("https://github.com/git/git.git")
    print(f"Found {len(refs)} refs")
    for ref, oid in list(refs.items())[:5]:
        print(f"  {ref}: {oid[:8]}")

asyncio.run(main())
```

`ls_remote` returns `{}` when the URL is not HTTP(S), the host is unreachable,
or the request times out — it does not distinguish those cases. A genuinely
empty repository also yields `{}`.

## Clone

```python
import asyncio
from pathlib import Path
from aiogit import clone

async def main():
    result = await clone(
        "https://github.com/git/git.git",
        Path("./clone"),
        depth=1,           # shallow
        timeout=900,
    )
    if result.success:
        print(f"cloned {result.commit_oid[:8]}")
        print(f"  pack: {result.pack_size:,} bytes")
        print(f"  objects: {result.object_count:,}")
    else:
        print(f"failed: {result.error}")

asyncio.run(main())
```

A full clone of git/git is ~200 MB; prefer `depth` unless you need history.

### Blobless clone

Commits and trees without file contents. The server must advertise the
`filter` capability; GitHub does.

```python
from aiogit import blobless_clone

result = await blobless_clone(
    "https://github.com/git/git.git",
    Path("./metadata"),
)
```

This does not check out a working tree — `blobless_clone` passes
`checkout=False`.

## Batch operations

```python
import asyncio
from pathlib import Path
from aiogit import parallel_clone, parallel_ls_remote

async def main():
    repos = [
        "https://github.com/octocat/Hello-World.git",
        "https://github.com/octocat/Spoon-Knife.git",
    ]

    for url, refs in (await parallel_ls_remote(repos, concurrency=10)).items():
        print(f"{url.rsplit('/', 1)[-1]}: {len(refs)} refs")

    results = await parallel_clone(
        repos,
        dest_dir=Path("./clones"),
        concurrency=2,
        depth=1,
    )
    for url, result in results.items():
        mark = "ok" if result.success else "FAILED"
        print(f"{mark}: {url.rsplit('/', 1)[-1]}")

asyncio.run(main())
```

`parallel_clone` names each destination after the repo, stripping `.git`.
It does not create `dest_dir` for you.

## Inspecting a clone

There is no `inspect_repo`. Read the repository directly instead:

```python
import asyncio
from pathlib import Path
from aiogit import ObjectExtractor, WorkingDirectoryChecker, clone

async def main():
    repo = Path("./clone")
    await clone("https://github.com/git/git.git", repo, depth=1)

    git_dir = repo / ".git"

    head = await WorkingDirectoryChecker(git_dir).get_current_commit()
    extractor = ObjectExtractor(git_dir)

    # Every object the packs hold, with deltas applied.
    objects = await extractor.list_objects()
    print(f"{len(objects):,} objects")

    # Walk the tree at HEAD.
    commit = await extractor.extract_object(head)
    tree_oid = extractor.parse_commit(commit)
    entries = await extractor.extract_tree(tree_oid)
    for entry in entries[:10]:
        kind = "dir" if entry.is_tree else "file"
        print(f"  {kind}  {entry.name}")

asyncio.run(main())
```

`list_objects` returns the whole object table, so it is expensive on a large
repo; use `extract_object(oid)` for a single object.

## Timeouts

`timeout` is per call, in seconds, and defaults to 300 for clone/fetch and 60
for `ls_remote`.

```python
refs = await ls_remote("https://github.com/git/git.git", timeout=10)
```

Note that `ls_remote` swallows exceptions and returns `{}`, and `clone` returns a
failed result (`result.success`, `result.error_kind`) rather than raising. When you
want the exception, use `ls_remote_or_raise` and `clone_or_raise`; see CLI.md,
"Library decisions the CLI forced".

## Cleanup

`shallow_clone` into a temp directory, then let the context manager remove it:

```python
import tempfile
from pathlib import Path
from aiogit import shallow_clone

with tempfile.TemporaryDirectory() as tmp:
    await shallow_clone("https://github.com/git/git.git", Path(tmp) / "repo", depth=1)
```

There is no `cleanup_temp_dirs` helper.

## What is not here

aiogit reads and materialises; it does not author history. There is no commit,
push, tag, or branch-creation API, and no `git://` or SSH transport.