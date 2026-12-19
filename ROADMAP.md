# aiogit Roadmap

## Current status

Verified, not asserted. `python -m pytest tests/` is the reference, and
`verify_large.py` checks a large clone against the real `git` binary.

- [x] Ref discovery over HTTP smart protocol (`ls_remote`)
- [x] Clone: full, shallow (`depth`), filtered (`blob:none`)
- [x] Fetch into an existing repository, incremental (`have` lines)
- [x] Checkout a commit, with index written; files and directories the commit removed are deleted, and local work is never overwritten or deleted (`tests/test_checkout_deletions.py`)
- [x] Protocol v2 `git-upload-pack`, incl. thin-pack base chasing
- [x] Pack parsing, delta resolution (OFS and REF), index building
- [x] Parallel batch operations
- [x] Exception hierarchy: `AiogitError` and its leaves, each with a `kind`
- [x] Test suite: offline by default (loopback `git_server` fixture, `--network` opts in); several checked against real `git`

Not implemented, and not close: commit, push, tag, branch creation, merge,
`git://`, SSH. aiogit reads and materialises; it does not author history.

## Before the CLI

See CLI.md for the full reasoning. In order:

1. [x] Drop the `native_` prefix; rename `native_ops.py` to `ops.py`
2. [x] Fix the version mismatch — `pyproject.toml` and `__init__.py` agree (now 0.3.0; `tests/test_version.py` keeps it so)
3. [x] Replace the bare `except Exception` with a real error taxonomy
       (`aiogit/errors.py`); every failure now has a `kind` and a message
4. [x] Progress callbacks for `fetch_pack_set`. `clone`, `fetch` and
       `fetch_pack_set` take `on_progress`/`progress`, and
       `GitProtocolV2Client` reports each side-band packet. `refs`,
       `pack_bytes`, `missing` and `objects` travel in `Progress.extras`; a
       callback that raises is swallowed. Pinned by
       `tests/test_progress.py` and
       `test_pack_packets_reach_a_progress_callback_through_the_protocol_client`.
       The CLI always shows progress unless `--quiet`.
5. [x] `cli.py` with `ls-remote`, `clone`, `info`, `verify`
       (`tests/test_cli.py`)
6. [x] `[project.scripts]` entry point: `aiogit = "aiogit.cli:main"`
7. [x] `clone-many` and `fetch` commands. `clone` takes `--max-bytes` and
       `--no-require-filter`; `fetch` takes `--max-bytes` and
       `--no-require-filter` too.

Exit codes are chosen from `AiogitError.kind` (`aiogit.cli._EXIT_BY_KIND`; a
test fails if a new kind has no entry): 3 configuration, 4 transport, 5
not-found, 6 server, 7 protocol/fetch, 8 filter-unsupported, 9 size-limit, 10
local repository, 11 verify failed, 12 no git binary, 13 clone-many partial.

## Later

- [x] Commit graph traversal (`rev-list` equivalent)
- [x] Revision names for `rev_list` tips (`resolve_rev`: HEAD, branches, tags, packed-refs, abbreviated ids)
- [x] Incremental fetch against a local repository (`tests/test_incremental_fetch.py`)
- [x] Bundle clone through bundle lists, exact byte budget, every branch's remote ref, v3 capabilities
      (`tests/test_bundle_lists.py`, `tests/test_bundle_apply.py`, `tests/test_bundle_uri.py`)
- [x] Fetch and clone other branches and tags, and a remote under another name: `remote_name`, `branches`, `tags` on `fetch`/`clone`, `--remote-name`/`--branch`/`--tags` on the CLI, tips from protocol-v2 `ls-refs` (`tests/test_fetch_refs.py`)
- [x] Commit history, bundles, session reuse, incremental fetch: released in 0.3.0 (see CHANGELOG.md)
- [ ] Object writing, if authoring history ever becomes a goal
- [x] Connection reuse: `GitProtocolV2Client` and `GitHTTPClient` take `session=` or `async with client:`; the capability advertisement is cached per client; `clone` and `fetch_pack_set` run over one session (`tests/test_connection_reuse.py`)

## Notes

This project extracts the async git implementation from repoark into a
standalone library. It speaks git's wire protocols directly rather than
wrapping subprocess calls.