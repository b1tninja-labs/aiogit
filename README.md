# aiogit

Async git over the wire protocols. No `git` subprocess.

Where most Python git libraries shell out to the `git` executable, aiogit
speaks git's own protocols directly: pkt-line framing, the HTTP smart protocol,
and protocol v2 `git-upload-pack`. Clones are verified against the real `git`
binary with `git fsck` clean.

## What it does

```python
import asyncio
from pathlib import Path
from aiogit import clone

async def main():
    result = await clone(
        "https://github.com/git/git.git",
        Path("./clone"),
        depth=1,
    )
    print(result.commit_oid, result.object_count)

asyncio.run(main())
```

The clone is a real repository: git can read it, and `git status` on it is
clean.

## Features

- **Protocols, not subprocesses** — pkt-line, HTTP smart protocol, protocol v2
  `git-upload-pack`
- **Async throughout** — concurrency via asyncio, not threads
- **Shallow and filtered clones** — `depth=N` and `blob:none`
- **Thin-pack handling** — chases delta bases the server withholds, which is
  what makes large shallow clones work
- **Typed errors** — everything derives from `AiogitError`, each with a `kind`
- **No API rate limits** — it is the git protocol, not the GitHub REST API
- **Verified against real git** — tests compare against the `git` binary

## Error handling

Operations return a result object, so batch callers do not have to wrap every
call in `try`:

```python
result = await clone(url, dest)
if not result.success:
    print(result.error)        # a real message, never empty
    print(result.error_kind)   # "timeout", "not-found", ...
```

`error_kind` is a short stable string for mapping to an exit code. The caught
exception is kept on `result.error_cause`.

Prefer exceptions where you want them — every operation has a raising variant:

```python
from aiogit import AiogitError, TimeoutError_, clone_or_raise

try:
    await clone_or_raise(url, dest)
except TimeoutError_:
    ...          # timed out
except ConnectionError_:
    ...          # DNS failure or refused connection
except AiogitError as exc:
    ...          # anything else; exc.kind and exc.url are set
```

Two details worth knowing:

* A bare `asyncio.TimeoutError` stringifies to the empty string. aiogit never
  produces an empty error message.
* GitHub answers a request for a nonexistent repository with **401**, not 404.
  aiogit folds that into `RepositoryNotFound` rather than reporting it as a
  credentials problem.

`ls_remote` returns `{}` for any unreachable host, because batch scanning wants
to skip a bad URL. Use `ls_remote_or_raise` when you need to know why.

## Limitations

Worth knowing before you start:

- **Read-only.** There is no commit, push, tag, or branch creation. aiogit
  reads and materialises; it does not author history.
- **HTTP(S) only.** No `git://` and no SSH. SSH is planned separately.
- **No working-tree diff.** `git status` works because the index is written
  correctly, but aiogit does not compute status itself.

Each of these is discussed in CLI.md.

## Installation

```bash
pip install -e .
```

Requires Python 3.9+ and `aiohttp`.

## Documentation

- `examples/README.md` — working snippets for every public function
- `CLI.md` — the planned CLI, and the library decisions it forces
- `ROADMAP.md` — current status, verified against the test suite

## Tests

```bash
python -m pytest tests/          # 48 tests
python verify_large.py           # clone git/git, check with real git
```

`verify_large.py` is the more meaningful of the two: it does not trust
aiogit's own consistency, it asks `git` whether the result is sound.