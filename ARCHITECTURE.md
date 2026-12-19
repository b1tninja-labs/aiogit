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
│   │   └── http.py        GitHTTPClient (HTTP smart protocol; session reuse)
│   ├── protocol/
│   │   ├── pkt_line.py    PktLineReader / PktLineWriter
│   │   ├── upload_pack.py GitProtocolV2Client: capabilities, ls-refs, fetch, bundle-uri; RemoteRef, FetchResult
│   │   └── bundle.py      bundle-uri: list_bundles, fetch_bundle, bundle list files, v2/v3 bundle headers
│   ├── objects/
│   │   └── pack.py        PackFile, PackIndex, PackObject (OFS and REF delta resolution)
│   └── repository/
│       ├── fetch.py       fetch_pack, fetch_pack_set, NativePackStore, build_pack_index, thin-pack helpers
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
- **Checkout is exact and cautious.** The working tree and `.git/index` are made to match the target commit: removed
  files and directories left empty are deleted, executable bits and symlinks follow the commit. Untracked files are never
  deleted; a tracked file with local edits that would be overwritten, or an untracked file in the way, raises
  `WorktreeConflictError` (kind `worktree-conflict`) before anything is written.
- **Bundles.** `clone_with_bundle` follows `bundle-uri`: bundle files and bundle lists (one level of nesting, cycles
  refused), `mode=all` in `creationToken` order, `mode=any` one bundle. `apply_bundle` refuses a bundle of another
  object format with `ProtocolError`, and raises `BundlePrerequisiteError` when the repository lacks a prerequisite.
  Afterwards the remaining history comes from a normal fetch with the bundle tips as `have` lines.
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
  CorruptDataError
  WorktreeConflictError       (kind "worktree-conflict")
```

`FilterNotSupportedError` and `SizeLimitError` are deliberately not `FetchError`s, so a batch loop that skips a failed
chunk does not carry on past a spent budget or a silently unfiltered pack.

## Tests

`python -m pytest` is offline. `tests/conftest.py` serves a small repository over the smart HTTP protocol on loopback
(`git_server`) and refuses every other connection, so a stray network call fails instead of passing. Tests marked
`network` need `--network`. Checks against the real `git` binary (`fsck`, `status`, `git clone` of the fixture) run
when `git` is on the path. `tests/packfab.py` builds small packs in memory without git.

## Not built

These appeared in the earlier proposal and do not exist: `core/transport/ssh.py`, `core/protocol/receive_pack.py`,
`core/objects/loose.py` and `index.py` (loose-object reading and index reading and writing live in
`repository/checkout.py`), `core/repository/clone.py` (clone is in `ops.py`), `auth/tokens.py`, `utils/hashing.py`,
`utils/encoding.py`, and everything under `github/` (`api`, `fork`, `pr`, `repo`). aiogit is read-only: no commit, push,
tag or branch creation, no `git://`, no SSH.
