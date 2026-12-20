# aiogit architecture

How the package is laid out today and why. Verified against `src/aiogit/`; the module list below is the code, not a
proposal. (An earlier version of this file proposed a reorganisation. It was carried out in 0.2.0, minus the parts
listed under "Not built".)

## Layout

```
src/aiogit/
├── __init__.py            public API and __version__ (everything below is re-exported from here)
├── ops.py                 high-level operations: clone, fetch, checkout, ls_remote, batch variants
├── log.py                 rev_list: the rev-list equivalent over a local .git directory
├── cli.py                 the `aiogit` command (argparse); exit codes chosen from AiogitError.kind
├── progress.py            Progress, ProgressCallback, ProgressTracker, PHASE_* constants
├── errors.py              AiogitError hierarchy, translate()
│
├── core/                  the git protocol; works with any smart-HTTP git server
│   ├── transport/
│   │   ├── http.py        GitHTTPClient (HTTP smart protocol; session reuse)
│   │   └── guarded.py     HttpPolicy, guarded_request: redirect, decompression and read-timeout limits for every request
│   ├── protocol/
│   │   ├── pkt_line.py    PktLineReader / PktLineWriter
│   │   ├── upload_pack.py GitProtocolV2Client: capabilities, ls-refs, fetch, bundle-uri; RemoteRef, FetchResult
│   │   └── bundle.py      bundle-uri: list_bundles, fetch_bundle, bundle list files, v2/v3 bundle headers
│   ├── objects/
│   │   ├── pack.py        PackFile, PackIndex, PackObject (OFS and REF delta resolution)
│   │   └── format.py      object format (sha1 or sha256): read from .git/config, hex and raw lengths, hashing
│   └── repository/
│       ├── atomic.py      crash-safe writes: atomic_write_bytes, locked_write_bytes, ref_lock, sweep_stale_temps
│       ├── boundedread.py reads of small text files in .git with a ceiling (HEAD, refs, config, index, tag record)
│       ├── fetch.py       fetch_pack, fetch_pack_set, NativePackStore, build_pack_index, thin-pack helpers
│       ├── indexer.py     index_pack: one-pass, bounded-memory pack indexer (see Large packs)
│       ├── checkout.py    ObjectExtractor, WorkingDirectoryChecker, write_index, read_index, checkout
│       ├── refs.py        list_refs, resolve_rev (HEAD, branches, tags, packed-refs, abbreviated ids)
│       ├── graph.py       Commit, Signature, CommitGraph, walk_commits (what rev_list runs on)
│       ├── incremental.py have-line collection, tip checks, branch/tag selection for fetch into an existing repo
│       └── bundle_apply.py apply_bundle, clone_with_bundle, BundlePrerequisiteError
│
├── auth/                  credentials; platform-agnostic
│   ├── credentials.py     CredentialManager, CredentialConfig, resolve_token, resolve_token_for_url, ...
│   ├── base.py            CredentialSource ABC
│   ├── legacy.py          deprecated pre-0.2 functions (resolve_github_token, ...)
│   └── sources/           env.py (GH_TOKEN, GITHUB_TOKEN), gh_cli.py (`gh auth token`), keyring.py (optional)
│
├── github/                placeholder: a docstring only. No GitHub API code exists.
└── utils/                 placeholder: a docstring only.
```

Dependencies point one way: `ops` and `cli` use `core` and `auth`. The one exception is
`core/repository/bundle_apply.py`, whose `clone_with_bundle` imports `ops` and `auth.credentials` inside the function
(a module-level import would be circular), because a bundle clone falls back to, and is built from, the same operations.

## Layers

**Core (`core/`).** The wire protocol and the on-disk repository format. It knows pkt-line framing, the HTTP smart
protocol, protocol v2 `git-upload-pack` (`ls-refs`, `fetch`, `bundle-uri`), packfiles, indexes, loose objects, refs and
the commit graph. It has no credential lookup: a token arrives as an argument and `GitHTTPClient` /
`GitProtocolV2Client` send it as `Authorization: Bearer`, only to the repository's host.

**Authentication (`auth/`).** `CredentialManager` asks an ordered list of `CredentialSource`s (environment, GitHub CLI,
keyring) for a token for a host and remembers which one answered (`last_source`). Nothing here depends on GitHub's API,
only on the conventions of where tokens live.

**High-level API (`ops.py`, `log.py`, `progress.py`).** `clone`, `fetch`, `checkout`, `ls_remote`, `shallow_clone`,
`blobless_clone`, `parallel_clone`, `parallel_ls_remote` return a `NativeGitResult` (success flag, `error`,
`error_kind`, `error_cause`, `refs_updated`, `refs_rejected`, `up_to_date`, ...); each has an `_or_raise` variant where
the failure should be an exception. The token is resolved once per operation (`auto_resolve_token`, on by default) and
the same one is used for every request of it.

## Behaviour worth knowing before you change it

- **One session per operation.** `GitHTTPClient` and `GitProtocolV2Client` take `session=` or are used as
  `async with client:`; the capability advertisement is cached per client. `clone` and `fetch_pack_set` run all their
  requests over one session and one client. Without either, each request opens its own session.
- **Incremental fetch.** A fetch into an existing repository sends `have` lines (tips of `refs/remotes` and
  `refs/heads`, plus up to 255 ancestors, from `incremental.collect_haves`) and `shallow` lines from `.git/shallow`,
  then completes the thin pack from local objects. Remote-tracking refs and `FETCH_HEAD` are written only after the
  pack is indexed and every tip's commit and tree are readable. The local branch only fast-forwards, and only after the
  working tree was written.
- **Limits fail early.** `max_bytes` counts side-band pack bytes as they arrive and raises `SizeLimitError` at the
  moment the total passes it; bundle downloads are counted exactly and a `Content-Length` over the remaining budget is
  refused before the body is read. A filtered fetch against a server that does not advertise `filter` raises
  `FilterNotSupportedError` before any pack is requested (`require_filter=False` opts out).
- **One response parser, two sinks (`core/protocol/upload_pack.py`).** `fetch` and `fetch_to_file` run the same
  request (`_run_fetch`) and the same section parser (`_read_response`); only the pack sink differs. `_MemorySink`
  buffers (what `fetch` returns as `pack_data`); `_FileSink` writes each side-band channel-1 packet to a path, a
  caller's stream or a memory-then-temporary-file spool, and hashes it holding back the last 20 (SHA-1) or 32
  (SHA-256) bytes, which are the checksum. The check happens when the pack section ends, so a damaged or cut-short
  pack is `CorruptDataError` and its file is removed along with any failure or cancellation (`except BaseException`).
  A caller-named `dest` goes through a `.part` file and `os.replace`; a stream the caller supplied cannot be unwritten
  and is left as it is. `max_bytes`, `max_pack_bytes` and progress sit in `_read_packfile`, so both paths share them.
- **Checkout is exact and cautious.** The working tree and `.git/index` are made to match the target commit: removed
  files and directories left empty are deleted, executable bits and symlinks follow the commit. Untracked files are never
  deleted; a tracked file with local edits that would be overwritten, or an untracked file in the way, raises
  `WorktreeConflictError` (kind `worktree-conflict`) before anything is written.
- **Bundles.** `clone_with_bundle` follows `bundle-uri`: bundle files and bundle lists (one level of nesting, cycles
  refused), `mode=all` in `creationToken` order, `mode=any` one bundle. `apply_bundle` refuses a bundle of another
  object format with `ProtocolError`, and raises `BundlePrerequisiteError` when the repository lacks a prerequisite.
  Afterwards the remaining history comes from a normal fetch with the bundle tips as `have` lines.
- **Large packs (`core/repository/indexer.py`).** `ObjectSet` and the whole-pack `build_pack_index` hold the pack and
  every inflated body (about 0.9 KB of bookkeeping an object): a 2.4 to 25 GiB pack cannot go through them.
  `index_pack(source, ...)` indexes the way `git index-pack` does, in two passes over bytes, a path (mapped) or a seekable
  file, and keeps about 60 bytes an object. Pass 1 hashes each whole object while inflating it a chunk at a time (the body
  is never held), inflates a delta only to find its end, records offset, CRC-32 and the base (an `OFS_DELTA`'s entry, a
  `REF_DELTA`'s name), and checks the trailing checksum with the algorithm from `format.py`. Pass 2 resolves deltas depth
  first from each whole object; the base of the delta in hand comes from an LRU of bodies bounded by total bytes
  (`base_cache_bytes`, default 256 MiB; the object last used is always kept, a finished subtree is dropped), and an
  evicted base is rebuilt from the nearest cached ancestor or whole object by re-inflating the chain from the pack, so
  the output does not depend on the cache size. The `.idx` is written in pieces through `atomic_write_chunks`; the pack
  is installed first (`atomic_install_file`: rename, or a copy across volumes) and the `.idx` last. `NativePackStore.save`
  and `build_pack_index` use it above 64 MiB (`stream_threshold=`) or with `streaming=True`; below that the old code runs
  unchanged. `save_file(path, move=)` indexes and installs a pack that is already on disk. A thin pack is completed from
  a `repository` (git directory, `PackStore` or function): the index still lists only the pack's own entries, and
  `fix_thin` / `complete_to` append the bases it used as `git index-pack --fix-thin` does, so git can read the pack on its
  own. Unlike the whole-pack reader, an entry whose stream inflates to other than its declared size is refused. The caps
  are those of `ObjectSet`: `max_inflated_bytes` bounds the declared sizes of all entries and, separately, what the
  deltas reconstruct. `tools/bench_scale.py` (`stream_old`, `stream_new`, `stream_save`) measures it; `tests/test_stream_index.py`
  pins it against `build_pack_index` byte for byte and against git when git is installed.
- **Operations on large packs (`core/repository/streamfetch.py`, `ops.py`, `bundle_apply.py`).** `request_pack` asks for a
  pack with `fetch_to_file`, spooling to a temporary file named like an `atomic` temp (`.aiogit-pack.<pid>.<8 hex>.tmp`,
  so `sweep_stale_temps` removes what a killed run left) in `objects/pack`; `install` hands a file to `save_file(move=True,
  fix_thin=True)` and a memory-resident pack to `save`. Which one applies is the pack's actual size against
  `indexer.STREAMING_THRESHOLD_BYTES`. `fetch_and_save_pack_set` is the clone loop: a thin first pack raises
  `ThinPackError` carrying the bases it lacks and the commits it holds, and up to eight follow-up rounds ask for the
  bases with those commits as `have` lines. Blob-fill rounds (`iter_blob_packs`, `_fill_round`) walk trees through
  `PackStore`/`ObjectExtractor`; a memory-resident fill pack becomes loose objects, a file a pack. `clone_with_bundle`
  downloads each bundle to a file (`fetch_bundle(spool_threshold=, temp_dir=)`), `apply_bundle(consume=True)` verifies
  the trailer in 1 MiB chunks and installs it with `save_file`, and what the repository holds is asked of the pack
  indexes (`_RepoObjects`) instead of a set of every name. The write order and the crash-safety points are unchanged:
  the `.pack` renamed first, the `.idx` last, refs after; `tests/test_crash_safety.py` runs clone, fetch and bundle apply
  in both modes.
- **Crash safety (`core/repository/atomic.py`).** A file is never seen half-written. `atomic_write_bytes` writes
  `.<name>.<pid>.<8 hex>.tmp` beside the target, fsyncs it and renames it over the target (the parent directory is
  fsynced afterwards on POSIX); `locked_write_bytes` and `ref_lock` take git's `<file>.lock` with `O_EXCL` for refs,
  `HEAD`, `packed-refs`, `index`, `shallow`, `config` and the tag record (`.git/aiogit/remote-tags/<remote>`, whose whole
  read-modify-write is under its lock). A held `.lock` raises `LockHeldError` with its age and is never deleted. Order
  follows git: objects (`.pack`, then `.idx`) before the refs that name them. `sweep_stale_temps` removes this
  module's own `.tmp` names older than a day at the start of clone, fetch and `apply_bundle`, and nothing else. On
  Windows a rename refused with `PermissionError` is retried briefly, then `LocalRepositoryError` names the file.
  `tests/test_crash_safety.py` fails every write in turn.
- **HTTP policy (`core/transport/guarded.py`).** Every request, including bundle downloads, goes through
  `guarded_request` under an `HttpPolicy`: 5 redirects, none cross-host or https to http unless allowed (bundle
  downloads always allow cross-host, since a bundle may live on a CDN), `Authorization` only to the repository's
  origin, `gzip`/`deflate` bodies capped after decoding (2 GiB), optional `read_timeout`.
- **Bounded local reads (`core/repository/boundedread.py`).** A repository directory is untrusted input. `HEAD` and
  loose refs (4 KiB), `config` (16 MiB), `index` (1 GiB, 10 million entries), `packed-refs` and `shallow` (64 MiB) and
  the tag record (256 MiB) are read through `read_bounded_*`; over the limit is `CorruptDataError`, not memory.
- **Object format (`core/objects/format.py`).** Every hash, raw id and hex length takes its algorithm from the
  repository (`extensions.objectformat`), and mixing sha1 and sha256 in one operation is refused.
- **Bundle guards.** A header is at most 1,000,000 lines of 16 KiB each, and a line that has not ended after 16 KiB
  stops the download while it streams; a list is bounded in text, lines and line length; a relative `uri` resolves
  against the list's final URL; one level of nested lists; an `http` URI for an `https` repository is refused. A write
  that fails while applying a bundle is a `LocalRepositoryError` and, with `fallback_to_fetch=True` into a directory the
  call created, becomes a plain clone.
- **Limits and what is opt-in.** On by default: ref advertisement (1,000,000 refs, 256 MiB, 16 KiB a line), bundle
  headers and lists, local text-file reads, decoded HTTP bodies, redirects, the `prune` empty-advertisement guard
  (`prune_empty=True` lifts it, in `fetch` and `clone`). Off unless asked: `max_bytes` (total pack bytes),
  `max_pack_bytes` (one request), `max_inflated_bytes` (per pack), `max_bundle_bytes`/`max_download_bytes`, a
  `read_timeout`, cross-host or insecure redirects. Pack data is uncapped by default because a pack may be tens of
  gigabytes.
- **A rejected token does not lock out public repositories.** On 401/403 with a token, `GitHTTPClient`
  (`core/transport/http.py`) retries the request unauthenticated. GitHub answers a nonexistent repository with 401, which is folded into `RepositoryNotFound`.

## Errors

Everything derives from `AiogitError` (`errors.py`); each leaf has a stable `kind` that the CLI maps to an exit code
(`cli._EXIT_BY_KIND`; a test fails when a new kind has no entry).

```
AiogitError
  ConfigurationError    -> UnsupportedSchemeError
  TransportError        -> ConnectionError_, TimeoutError_
  ProtocolError
  ServerError
  RepositoryNotFound
  FetchError            -> EmptyPackError, ThinPackError, ServerSideError
  FilterNotSupportedError     (kind "filter-unsupported")
  SizeLimitError              (kind "size-limit")
  ObjectNotFoundError   -> CommitNotFoundError, BundlePrerequisiteError
  NotARepositoryError
  LocalRepositoryError        (kind "local-repository": a rename or write of a local file failed)
  CorruptDataError
  WorktreeConflictError       (kind "worktree-conflict")
```

`FilterNotSupportedError` and `SizeLimitError` are deliberately not `FetchError`s, so a batch loop that skips a failed
chunk does not carry on past a spent budget or a silently unfiltered pack.

## Tests

`python -m pytest` is offline. `tests/conftest.py` serves a small repository over the smart HTTP protocol on loopback
(`git_server`) and refuses every other connection, so a stray network call fails instead of passing. Crash safety
is tested by failing the Nth `open`, `write` or `replace` of `atomic.py` for every N (`tests/test_crash_safety.py`,
`test_stale_temps.py`, `test_replace_retry.py`, `test_tag_record_lock.py`); the HTTP policy, bounded reads, object
format and bundle guards each have their own file (`test_http_guards.py`, `test_bounded_reads.py`, `test_sha256.py`,
`test_bundle_guards.py`). Tests marked
`network` need `--network`. Checks against the real `git` binary (`fsck`, `status`, `git clone` of the fixture) run
when `git` is on the path. `tests/packfab.py` builds small packs in memory without git.

## Not built

These appeared in the earlier proposal and do not exist: `core/transport/ssh.py`, `core/protocol/receive_pack.py`,
`core/objects/loose.py` and `index.py` (loose-object reading and index reading and writing live in
`repository/checkout.py`), `core/repository/clone.py` (clone is in `ops.py`), `auth/tokens.py`, `utils/hashing.py`,
`utils/encoding.py`, and everything under `github/` (`api`, `fork`, `pr`, `repo`). aiogit is read-only: no commit, push,
tag or branch creation, no `git://`, no SSH.
