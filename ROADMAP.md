# aiogit Roadmap

## Current status

Verified, not asserted. `python -m pytest tests/` is the reference, and
`verify_large.py` checks a large clone against the real `git` binary.

- [x] Ref discovery over HTTP smart protocol (`ls_remote`) (`test_ls_remote_returns_refs`, `test_parallel_ls_remote` in `tests/test_ops.py`)
- [x] Clone: full, shallow (`depth`), filtered (`blob:none`) (`test_clone_writes_repository_and_working_tree`, `test_shallow_clone_records_shallow_file`, `test_blobless_clone`, `test_clone_passes_git_fsck` in `tests/test_ops.py`)
- [x] Fetch into an existing repository, incremental (`have` lines) (`tests/test_incremental_fetch.py`)
- [x] Checkout a commit, with index written; files and directories the commit removed are deleted, and local work is never overwritten or deleted (`tests/test_checkout_deletions.py`)
- [x] Protocol v2 `git-upload-pack`, incl. thin-pack base chasing (`test_v2_fetch_returns_valid_pack` in `tests/test_ops.py`, `tests/test_thin_pack.py`)
- [x] Pack parsing, delta resolution (OFS and REF), index building (`tests/test_pack_read.py`, `test_build_pack_index_shape` and `test_delta_copy_operands_are_little_endian_by_bit` in `tests/test_ops.py`, `tests/test_delta_bound.py`)
- [x] Parallel batch operations (`test_parallel_clone`, `test_parallel_ls_remote` in `tests/test_ops.py`; `test_clone_many_reports_each_url_and_exits_13_when_any_failed` in `tests/test_cli.py`)
- [x] Exception hierarchy: `AiogitError` and its leaves, each with a `kind` (`test_everything_derives_from_aiogit_error`, `test_kind_is_set_and_unique_per_leaf` in `tests/test_errors.py`)
- [x] Test suite: offline by default (loopback `git_server` fixture, `--network` opts in); several checked against real `git` (`tests/test_offline_fixture.py`: `test_the_guard_refuses_to_resolve_a_real_name`, `test_real_git_clones_and_fscks_the_fixture`)

Not implemented, and not close: commit, push, tag, branch creation, merge,
`git://`, SSH. aiogit reads and materialises; it does not author history.

## Before the CLI

See CLI.md for the full reasoning. In order:

1. [x] Drop the `native_` prefix; rename `native_ops.py` to `ops.py` (every test imports `aiogit.ops` or the package root; no test pins the absence of the old name)
2. [x] Fix the version mismatch — `pyproject.toml` and `__init__.py` agree (`test_pyproject_and_package_version_agree` in `tests/test_version.py` keeps it so)
3. [x] Replace the bare `except Exception` with a real error taxonomy
       (`aiogit/errors.py`); every failure now has a `kind` and a message
       (`tests/test_errors.py`)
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
6. [x] `[project.scripts]` entry point: `aiogit = "aiogit.cli:main"` (`tests/test_cli.py` drives `cli.run`; the console-script wiring itself is not tested)
7. [x] `clone-many` and `fetch` commands. `clone` takes `--max-bytes` and
       `--no-require-filter`; `fetch` takes `--max-bytes` and
       `--no-require-filter` too
       (`test_fetch_and_clone_many_pass_the_size_cap_and_filter_policy_on` in `tests/test_cli.py`).

Exit codes are chosen from `AiogitError.kind` (`aiogit.cli._EXIT_BY_KIND`; a
test fails if a new kind has no entry): 3 configuration, 4 transport, 5
not-found, 6 server, 7 protocol/fetch, 8 filter-unsupported, 9 size-limit, 10
local repository, 11 verify failed, 12 no git binary, 13 clone-many partial.

## Later

- [x] Commit graph traversal (`rev-list` equivalent) (`tests/test_graph.py`: `test_parse_commit_full_fields`, `test_newest_first`, `test_limit`)
- [x] Revision names for `rev_list` tips (`resolve_rev`: HEAD, branches, tags, packed-refs, abbreviated ids) (`tests/test_refs.py`)
- [x] Incremental fetch against a local repository (`tests/test_incremental_fetch.py`)
- [x] Crash safety: every write is a temporary file renamed over its target or a git `.lock`; a killed run leaves the old file or the whole new one, stale `.tmp` files are swept, a Windows rename refused by an open file is retried (`tests/test_crash_safety.py`, `tests/test_stale_temps.py`, `tests/test_replace_retry.py`, `tests/test_tag_record_lock.py`)
- [x] Bounded reads and downloads: the HTTP policy (redirects, decompression, read timeout), bounded local reads, bundle header and list limits (`tests/test_http_guards.py`, `tests/test_bounded_reads.py`, `tests/test_bundle_guards.py`, `tests/test_resource_limits.py`, `tests/test_plumb_limits.py`)
- [x] SHA-256 repositories: the object format is read from `.git/config` and carried through packs, bundles and checkout (`tests/test_sha256.py`)
- [x] Bundle clone through bundle lists, exact byte budget, every branch's remote ref, v3 capabilities
      (`tests/test_bundle_lists.py`, `tests/test_bundle_apply.py`, `tests/test_bundle_uri.py`)
- [x] Fetch and clone other branches and tags, and a remote under another name: `remote_name`, `branches`, `tags` on `fetch`/`clone`, `--remote-name`/`--branch`/`--tags` on the CLI, tips from protocol-v2 `ls-refs` (`tests/test_fetch_refs.py`)
- [x] Commit history, bundles, session reuse, incremental fetch: released in 0.3.0 (see CHANGELOG.md; tests: `tests/test_graph.py`, `tests/test_bundle_apply.py`, `tests/test_connection_reuse.py`, `tests/test_incremental_fetch.py`)
- [ ] Object writing, if authoring history ever becomes a goal
- [x] Connection reuse: `GitProtocolV2Client` and `GitHTTPClient` take `session=` or `async with client:`; the capability advertisement is cached per client; `clone` and `fetch_pack_set` run over one session (`tests/test_connection_reuse.py`)

## Notes

This project extracts the async git implementation from repoark into a
standalone library. It speaks git's wire protocols directly rather than
wrapping subprocess calls.