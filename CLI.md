# aiogit CLI: design and what it forces

Framing the CLI is a way to decide what the library is *for*. A CLI is a
commitment: every command has to do something the library already does, or the
library has a gap. Writing this down first exposes which gaps matter.

## What exists today

Verified against the code, not the docs:

| Capability | Function | Verified |
|---|---|---|
| List remote refs | `ls_remote` | yes, tests pass |
| Clone (full / shallow / filtered) | `clone` | yes, `git fsck` clean on git/git |
| Fetch into existing repo | `fetch` | yes |
| Checkout a commit | `checkout` | yes |
| Parallel batch | `parallel_clone`, `parallel_ls_remote` | yes |
| Read objects from a repo on disk | `ObjectExtractor` | yes |
| Read HEAD | `WorkingDirectoryChecker` | yes |

Not implemented, and not a CLI question: commit, push, merge, rebase, log
graph traversal, diff. Those need object *writing* or a revision walker,
neither of which exists.

## The commands worth building

Only the ones backed by working code.

```
aiogit ls-remote <url>                 # ls_remote
aiogit clone <url> [dest]              # clone
    --depth N                         #   -> depth=N
    --filter blob:none                #   -> filter_spec
    --no-checkout                     #   -> checkout=False
aiogit fetch <url> [dest]              # fetch
aiogit checkout <oid> [--dest DIR]     # checkout
aiogit info <repo>                     # ObjectExtractor + WorkingDirectoryChecker
aiogit clone-many <file> --dest DIR    # parallel_clone
aiogit verify <repo>                   # the verify_large.py checks, as a command
```

`verify` is the interesting one. `verify_large.py` already encodes the only
tests that found real bugs — comparing against the real `git` binary rather
than trusting self-consistency. Making it a command means the correctness
harness ships with the tool instead of living in a scratch file.

## What the CLI forces the library to decide

These are the actual questions, and each one changes the code.

### 1. Errors — resolved

Everything now derives from `AiogitError`, in `aiogit/errors.py`. Each leaf
carries a `kind` string for exit-code mapping, plus `url` and `status` where
they apply:

```
AiogitError
  ConfigurationError -> UnsupportedSchemeError
  TransportError     -> ConnectionError_, TimeoutError_
  ProtocolError
  ServerError
  RepositoryNotFound
  FetchError         -> EmptyPackError, ThinPackError, ServerSideError
  ObjectNotFoundError -> CommitNotFoundError
  NotARepositoryError
  CorruptDataError
```

Two things this fixed that were worse than "no types":

* `asyncio.TimeoutError.str()` is the **empty string**, so a timed-out clone
  reported `error=''` with nothing to show. `AiogitError.__init__` refuses an
  empty message and falls back to `kind`.
* GitHub answers a nonexistent repository with **401**, not 404. Mapping 401 to
  "bad credentials" would send a caller looking for a token; it folds into
  `RepositoryNotFound` instead.

The result-object contract is preserved, so batch callers do not have to wrap
every call. `NativeGitResult` gained `error_kind` and `error_cause`, and
`raise_for_error()` bridges back. Alongside each operation there is now an
`_or_raise` variant:

```python
result = await clone(url, dest)          # result.error_kind == "timeout"
await clone_or_raise(url, dest)          # raises TimeoutError_
```

Verified against live failures: timeout, DNS failure, refused connection,
missing repository and bad scheme each produce a distinct kind and a message.

### 2. `ls_remote` — resolved by adding a second entry point

`ls_remote` still returns `{}` for an unreachable host. That behaviour is
asserted by tests and is genuinely useful for batch scanning, so it stays.

What it did not have was a way to ask *why*. `ls_remote_or_raise` raises the
specific error instead, and `ls_remote` is now a thin wrapper over it. Both
behave as before for existing callers.

### 3. No progress reporting

`fetch_pack_set` and `_fill_missing_and_checkout` can issue many round trips
(`max_rounds=8`, `_FOLLOW_UP_BATCH=16`, plus up to 6 fill rounds). On a large
repo that is minutes of silence.

**Forces**: a callback or an async iterator. This is the single largest piece of
new surface the CLI would require, and it is worth building regardless — a
library user driving a long clone wants the same thing.

### 4. Timeouts are per-call, with no budget

`timeout=300` is a default on every function. A CLI user typing `clone` has no
notion of what 300 seconds means for their repo.

**Forces**: probably keep the per-call timeout, and let the CLI expose `--timeout`
plainly. Do not invent a global budget until there is evidence one is needed.

### 5. Naming — resolved

The `native_` prefix is gone. `ls_remote`, `clone`, `fetch`, `shallow_clone`,
`blobless_clone`, `checkout`, `parallel_clone`, `parallel_ls_remote` are the
names; the module is `aiogit/ops.py`, not `native_ops.py`.

The prefix distinguished these from a subprocess implementation that has been
deleted, so carrying it forward labelled an absence. The old names are not
aliased — this is a clean break, which is correct at alpha with a single
consumer, but would not be once anything depends on the package.

Note `examples/README.md` still documents six names that never existed
(`inspect_repo`, `cleanup_temp_dirs`, and others). Those docs are wrong
independently of this rename.

### 6. Version — resolved

`pyproject.toml` and `__init__.py` both say `0.2.0`. An editable install made
from the old metadata will still report 0.1.0 until it is reinstalled; that is
local state, not a source problem.

## Suggested order

1. ~~Fix the naming.~~ Done — `native_` dropped, module renamed to `ops.py`.
2. ~~Fix the version mismatch.~~ Done — both say 0.2.0.
3. ~~Replace the bare `except Exception` with a real error taxonomy.~~ Done —
   `aiogit/errors.py`, see above.
4. Add progress callbacks to `fetch_pack_set`. Needed by the CLI, useful alone.
5. Write `cli.py` with `ls-remote`, `clone`, `info`, `verify` — the four that
   need no new library work. Error handling is now good enough to map `kind`
   onto exit codes directly.
6. Add `[project.scripts] aiogit = "aiogit.cli:main"`.
7. `clone-many` and `fetch` after the above, since they depend on progress.

## Deliberately out of scope

Anything that writes to a repository — commit, push, tag, branch creation.
aiogit reads and materialises; it does not author history. Saying so in the CLI
help (`aiogit --help` listing only read operations) is more honest than having
commands that fail.

Also out: `git://` and SSH transports. `GitHTTPClient` handles HTTP only, and
`ls_remote` returns `{}` for other schemes. SSH is noted in the README as
planned via a separate project.