# aiogit

[![PyPI version](https://badge.fury.io/py/aiogit.svg)](https://pypi.org/project/aiogit/)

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
- **Incremental fetch** — `fetch` into an existing repository names the commits it
  already holds as `have` lines, so only the new objects come back; nothing new is
  an `up_to_date` result, not an error
- **Offline tests** — a loopback git server stands in for the remote
- **Connection reuse** — the clients take `session=` or `async with client:`; `clone` and
  `fetch_pack_set` run every request over one session
- **Commit history** — `rev_list` walks a local repository; `resolve_rev` turns `HEAD`, branch, tag or
  abbreviated-id names into object ids
- **Bundles** — `bundle-uri` support: `clone_with_bundle`, `list_bundles`, `fetch_bundle`, `apply_bundle`
- **Typed errors** — everything derives from `AiogitError`, each with a `kind`
- **No API rate limits** — it is the git protocol, not the GitHub REST API
- **Verified against real git** — tests compare against the `git` binary

## Fetching into an existing repository

```python
from aiogit import fetch_or_raise

result = await fetch_or_raise(url, Path("./clone"))
if result.up_to_date:
    print("nothing new")
```

The request lists the tips of `refs/remotes` and `refs/heads` and up to 255 of their newest ancestors as
`have` lines, sends `.git/shallow` as `shallow` lines, and completes the thin pack from objects already on
disk. `refs/remotes/origin/<branch>` and `FETCH_HEAD` move only after the pack is indexed and the new tip's
commit and tree are readable. The local branch is fast-forwarded (and the working tree written) only when it is
the branch `HEAD` names, has the remote branch's name and descends from the old tip; a diverged branch keeps
its ref and files. `max_bytes`, `require_filter` and `filter_spec` apply as for `clone`.

### Other branches, tags and remote names

```python
await fetch_or_raise(url, dest, remote_name="upstream")              # refs/remotes/upstream/<branch>
await fetch_or_raise(url, dest, branches="*", tags=True)             # every branch and every tag
await fetch_or_raise(url, dest, branches=["main", "release/*"])      # names or globs
await clone_or_raise(url, dest, branches=["main", "dev"], tags=True)
```

`branches=None` (the default) is the remote HEAD alone, as before. A list or `'*'` learns the tips with one
protocol-v2 `ls-refs` request (`ref-prefix`), asks for all of them in one `fetch` request with the `have` lines,
and writes `refs/remotes/<remote_name>/<branch>` and `refs/tags/<tag>` only once the pack is indexed and every tip
is readable. Annotated tags are followed to their commits and the tag objects are stored; a tag the repository
already has at another object is left alone and reported in `NativeGitResult.refs_rejected` (`refs_updated`
lists what was written). A plain branch name the remote lacks is a `FetchError`. The local branch fast-forwards
as before, only when it is the one `HEAD` names. The `[remote "<name>"]` section of `.git/config` is written by
`clone` and never by `fetch`.

A checkout makes the working tree and `.git/index` match the target commit exactly: a tracked file the commit
no longer has is deleted, and so is a directory that leaves empty. It never deletes an untracked file, and it
refuses (`WorktreeConflictError`, which names the paths, before anything is written or the branch moves) to
overwrite or delete a file with local modifications or to overwrite an untracked one. A file the commit shares
unchanged with the index is not rewritten, so local edits to it survive.

## Large packs

`GitProtocolV2Client.fetch` returns the whole pack as `FetchResult.pack_data`, which for a repository of several
gigabytes is that much memory. `fetch_to_file` takes the same request and writes the pack out as it arrives:

```python
async with GitProtocolV2Client(url) as client:
    with await client.fetch_to_file(wants, haves, spool_threshold=64 * 1024**2) as got:
        # got.pack_path is a temporary file (None while the pack is still under the threshold; got.open() reads
        # either); got.pack_size and got.pack_checksum describe it, and got.shallow_oids and the other
        # non-pack fields are those of FetchResult
        ...
    # the temporary file is deleted here

await client.fetch_to_file(wants, haves, "objects/pack/pack-x.pack")   # straight to a path, never deleted
```

`dest` may be a path (written beside it as a hidden `.<name>.<pid>.<8 hex>.tmp` file and renamed into place once the pack checks out), a
binary stream (written to and left open) or `None`. With `None` the pack stays in memory up to `spool_threshold`
bytes (64 MiB by default, `0` for always a file), then goes to a temporary file in `temp_dir`. The pack's trailing
checksum, SHA-1 or SHA-256 as the server's object format says, is computed while the bytes arrive and checked
against the last bytes: a mismatch is `CorruptDataError`. A failure, `max_bytes` or `max_pack_bytes` exceeded
(`SizeLimitError`, raised mid-stream) or a cancelled task removes the partial file. `fetch` is unchanged.

`clone`, `fetch`, `blobless_clone`, the blob fills and `clone_with_bundle` are large-pack safe: each pack is received with
`fetch_to_file` into the repository's own `objects/pack` directory and, above 64 MiB, indexed and installed from that
file with `save_file`, with commits and trees read through the pack indexes one object at a time. A bundle is
downloaded to a file the same way (`fetch_bundle(..., spool_threshold=...)`) and applied with `apply_bundle`. Smaller
packs run the code they always did, chosen by size and never by a cap. Measured against a loopback server with a 284 MiB
pack (a 160 MiB thin increment, 320 MiB of blobs for the blobless fill): the process grew by 31 MiB for the clone, 32 MiB
for the fetch, 31 MiB for the blobless clone and 32 MiB for the bundle clone, with the delta cache, in-memory threshold
and object cache lowered to 32, 16 and 16 MiB (their defaults, 256, 64 and 64 MiB, are fixed amounts and do not grow with
the pack); `git fsck --full` is clean.

## Commit history and bundles

```python
from aiogit import rev_list

async for commit in rev_list("./clone/.git", "HEAD", limit=10):
    print(commit.oid, commit.message.splitlines()[0])
```

`rev_list` walks a local repository newest first, like `git rev-list`; tips and `stop_at` are revision names
(`HEAD`, branches, tags, abbreviated ids), and a `.git/shallow` boundary ends the walk quietly.

When a server advertises `bundle-uri`, `clone_with_bundle` downloads the bundles it lists (`list_bundles`,
`fetch_bundle`, `apply_bundle`), then fetches only what they lack with their tips as `have` lines; a server
without bundles gets a plain `clone`. The token goes to the repository's host only.

A `bundle-uri` entry may be a bundle file or a bundle *list* file (what git.kernel.org answers with); the first
bytes tell them apart (`# v2 git bundle` / `# v3 git bundle`). Lists are followed one level deep inside a list,
deeper nesting and cycles are refused, `mode=all` applies every bundle in `creationToken` order and `mode=any` one
(the newest if it has no prerequisites, else the first). `max_bytes` bounds all downloads together, lists and
bundles, counted exactly (`Bundle.received_bytes`); `max_bundle_bytes` bounds each bundle, and a `Content-Length`
over either bound is refused before any of the body is read. Afterwards `refs/remotes/origin/*` is set to the
server's current tip of every branch (`ls-refs`, wanted in the same request as the head), and a branch the bundles
carried that the server no longer has is removed. A bundle whose `@object-format` differs from the repository's is
refused; a `@filter` bundle (for example `blob:none`) is noted in the result and its missing blobs are fetched
during checkout.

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

## Authentication

Private repositories work without any configuration: aiogit resolves a token
from your environment (`GH_TOKEN`, `GITHUB_TOKEN`), your GitHub CLI login
(`gh auth token`), or the system keyring, and sends it in the
`Authorization` header: as a Basic password to `github.com`, as `Bearer` to any other host.

```python
from aiogit import CredentialManager

manager = CredentialManager()
token = manager.get_token()          # resolves from configured sources
print(manager.last_source)           # which source answered
```

Every operation accepts `token=` and `auto_resolve_token=` (on by default):

```python
await clone("https://github.com/org/private.git", dest)                 # auto
await clone(url, dest, token="ghp_...")                                 # explicit
await clone(url, dest, auto_resolve_token=False, token=os.environ["T"]) # explicit only
```

The token is resolved once per operation and the same one goes to every request of it (ref discovery, pack
requests, blob-fill rounds, bundle clone), and only to the repository's host.

A rejected token never locks you out of a public repository: if GitHub answers
401/403, aiogit retries the request unauthenticated.

## Command line

```bash
aiogit ls-remote URL
aiogit clone URL [DEST] [--depth N] [--filter blob:none] [--no-checkout] \
    [--max-bytes N] [--no-require-filter] [--remote-name NAME] [--branch NAME]... [--tags]
aiogit fetch URL [DEST] [--depth N] [--no-checkout] [--max-bytes N] [--no-require-filter] \
    [--remote-name NAME] [--branch NAME]... [--tags] [--prune]
aiogit clone-many urls.txt --dest DIR [--depth N] [--concurrency N]
aiogit info [REPO]
aiogit verify [REPO]       # fsck, status, and a file-vs-blob sample, via the real git
```

Results go to stdout and progress to stderr. Exit codes follow the error `kind`
(3 configuration, 4 transport, 5 not-found, 6 server, 7 protocol, 8 filter not
supported, 9 size limit, 10 local repository, 11 verify failed, 12 `verify` found no
`git` binary, 13 `clone-many` partial); `--help` on each command lists its options
(`-q`, `--timeout`, `--token`, `--no-auto-token` and the limit and HTTP-policy flags
`--max-inflated-bytes`, `--max-redirects`, `--allow-cross-host-redirects` and `--read-timeout` are not repeated
above; `ls-remote` also takes `--max-bytes`, `--max-refs` and `--max-line-bytes`). `verify` is the
only command that runs `git`. There is no `checkout` or `log` command; those are library
functions. See CLI.md.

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
pip install aiogit
```

Or from a checkout:

```bash
pip install -e .
```

Requires Python 3.12+ and `asyncio-http`; the test suite also uses `aiohttp` for its loopback servers.

## Documentation

- `examples/README.md` — working snippets for every public function
- `CLI.md` — the CLI, its exit codes, and the library decisions it forced
- `ARCHITECTURE.md` — the package layout and the behaviour worth knowing before changing it (large packs: `index_pack`, `NativePackStore.save_file`)
- `CHANGELOG.md` — what changed in each release
- `ROADMAP.md` — current status, verified against the test suite

## Tests

```bash
python -m pytest                 # offline; see Testing below
python verify_large.py           # clone git/git, check with real git (network)
```

`verify_large.py` is the more meaningful of the two: it does not trust
aiogit's own consistency, it asks `git` whether the result is sound (it clones from GitHub, so it needs the network).

What the offline suite pins, beyond the happy path:

- **Crash safety** (`core/repository/atomic.py`; `tests/test_crash_safety.py`, `test_stale_temps.py`,
  `test_replace_retry.py`, `test_tag_record_lock.py`). Every write is a temporary file renamed over its target, or git's
  `<file>.lock` protocol for refs, `HEAD`, `index`, `shallow`, `config` and the tag record. The Nth `open`, `write` or
  `replace` is made to fail for every N and the repository must stay one `git fsck` accepts, with no `.tmp` or `.lock`
  left. A leftover `.lock` is reported with its age and never deleted; a `.tmp` file this module named, a day old, is
  swept at the start of clone, fetch and bundle application. A Windows rename refused because another process holds the
  file is retried, then reported as `LocalRepositoryError`; POSIX syncs the directory after the rename.
- **HTTP policy** (`HttpPolicy`, `core/transport/guarded.py`; `tests/test_http_guards.py`, `test_bundle_guards.py`):
  at most 5 redirects, none to another host or from https to http unless allowed, `Authorization` never sent to another
  origin, a compressed body capped after decoding, an optional read timeout.
- **Bounded reads** (`core/repository/boundedread.py`; `tests/test_bounded_reads.py`, `test_resource_limits.py`): `HEAD`,
  loose refs, `packed-refs`, `shallow`, `config`, `index` and the tag record are read with a ceiling, and a file over it
  is `CorruptDataError`.
- **Object format** (`core/objects/format.py`; `tests/test_sha256.py`): SHA-1 and SHA-256 repositories, read from
  `.git/config`, never mixed within one operation.
- **Bundle guards** (`tests/test_bundle_guards.py`, `test_bundle_uri.py`, `test_bundle_apply.py`): header lines and
  count, list lines and size, a header line that never ends is refused while it streams, relative URIs resolve against the
  final URL, and a failed write falls back to a plain clone when asked.

The limits are opt-in unless a default is named: the total pack bytes (`max_bytes`), one request's pack
(`max_pack_bytes`, default off), what a pack inflates to (`max_inflated_bytes`, default off), a bundle (`max_bundle_bytes`,
default off) and the `HttpPolicy` knobs that relax the redirect rules. The guards on ref advertisements (1,000,000 refs,
256 MiB, 16 KiB a line), bundle headers (1,000,000 lines, 16 KiB a line), local text files and decompressed HTTP bodies
(2 GiB) are on by default. Pack data is not capped by default: a pack may be tens of gigabytes. The empty-advertisement
guard of `prune` is on by default and `prune_empty=True` lifts it.

## Testing

The default run is offline: `python -m pytest` contacts no real host. Tests that need a remote clone, fetch
and list refs from a small git repository served over the smart HTTP protocol on loopback (the
`git_server` fixture in `tests/conftest.py`), and every other test has non-loopback name resolution and
connections refused, so a stray network call fails instead of passing quietly. Tests marked
`@pytest.mark.network` (a shallow clone from GitHub, which the fixture cannot vouch for) are skipped unless
you pass `--network`. The fixture also serves the incremental-fetch tests: a test advances the server's repository by
a commit and reads the request the server saw to prove the `have` lines were sent:

```bash
python -m pytest              # offline
python -m pytest --network    # also the tests that reach real hosts
```

Checks against the real `git` binary (`fsck`, `status`, a `git clone` of the fixture) run when `git` is on
the path and are skipped when it is not; the fixture itself does not need it.
