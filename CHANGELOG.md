# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

## [0.4.1] - 2026-12-27

### Fixed

- A slow GitHub CLI no longer loses the token silently. `gh` gets 30 seconds where it had 2 for the availability check
  and 5 for the token (`CredentialConfig.timeout`), a timeout is logged as a warning, and a timed-out check is retried
  the next time instead of being remembered as "`gh` is not installed".

## [0.4.0] - 2026-12-27

The first release on PyPI since 0.2.0. It includes everything under 0.3.0 below, which was never published.

### Breaking

- Python 3.12 or newer is required; 3.10 and 3.11 are no longer supported.
- `aiohttp` is replaced by `asyncio-http` (0.1.1 or newer) as the HTTP client. Cookies set by a server are no longer
  kept between redirects, and a host name with a character that IDNA 2003 would map away (such as `ß`) is refused;
  give its `xn--` form. Code that reads `aiohttp` types from an error's `cause` sees `asyncio_http` types instead.
- A response that cannot be parsed (a bad status line, conflicting `Content-Length`, an oversized header) raises
  `TransportError` where it raised `ServerError`.

### Added

- `aiogit.core.repository.indexer.index_pack(source, *, algo=None, base_cache_bytes=256 MiB, max_inflated_bytes=None,
  repository=None, idx_path=None, complete_to=None) -> PackIndexResult`: a `git index-pack`-style indexer for packs
  too large for `ObjectSet`. One pass hashes each object while inflating it and discards the body; deltas (`OFS_DELTA`
  and `REF_DELTA`) are resolved depth first through a cache bounded by total bytes and re-inflated from the pack when
  evicted; the trailer is verified for sha1 and sha256; the v2 `.idx` (with the 8-byte table past 2 GiB) is written in
  pieces and atomically. Memory is about 60 bytes an object plus the cache: a 316 MiB pack that took 1140 MiB through
  `build_pack_index` took 38 MiB. The result has names, offsets, CRC-32s, types, sizes, object counts and delta counts.
  A thin pack is completed from `repository` (a git directory, a `PackStore` or a function); `complete_to` also writes
  the pack with the bases it used appended, as `git index-pack --fix-thin` does. The output is identical to
  `build_pack_index`'s, byte for byte.
- `NativePackStore.save`, `save_set` and `build_pack_index` take keyword-only `streaming`, `stream_threshold` (default
  64 MiB) and `base_cache_bytes`; a pack over the threshold, or any with `streaming=True`, goes through `index_pack`.
  `save` and `save_set` also take `repository` and `fix_thin`. Packs under the threshold take the code they always did.
- `NativePackStore.save_file(pack_path, *, move=False, base_cache_bytes=None, repository=None, fix_thin=False)`:
  index and install a pack that is already a file without reading it into memory; the `.pack` is renamed or copied
  into place first and the `.idx` written last.
- `atomic_write_chunks` and `atomic_install_file` in `core/repository/atomic.py`: the crash-safe write of content
  produced piece by piece, and of a file moved or copied into place without reading it whole.
- `tools/bench_scale.py` scenarios `stream_old`, `stream_new`, `stream_save` and `blobs_stream`.
- Large-pack safe clone, fetch and bundle clone. `clone`, `clone_or_raise`, `fetch`, `fetch_or_raise`, `blobless_clone`,
  `shallow_clone`, `parallel_clone`, the blob-fill rounds and `clone_with_bundle` request each
  pack with `fetch_to_file` (a temporary file inside `.git/objects/pack`, so the install is a same-volume rename) and
  install a pack larger than `indexer.STREAMING_THRESHOLD_BYTES` (64 MiB) with `save_file(move=True, fix_thin=True)`,
  walking history and trees through `PackStore` one object at a time. A pack under the threshold takes the code it
  always did; the choice is made by the pack's actual size and there is no cap. A thin pack's missing bases are fetched
  in follow-up rounds with the held commits as `have` lines. Results (`NativeGitResult` fields) are unchanged; with
  packs that are files the filled objects of a blobless clone are in packs, so `object_count` is larger by their number
  than with loose objects. The whole-pack functions `fetch_pack_set` and `fetch_missing_blobs` of `core/repository/fetch.py`
  are unchanged and no longer used by these operations. Measured with a synthetic 284-320 MiB pack served from disk by a loopback server: memory
  grew by 31 MiB for a clone, an incremental thin fetch, a blobless clone with its blob fill and a bundle clone, where
  the previous code grew by more than the pack.
- `ThinPackError(message="", *, missing=(), held_commits=(), url=None, status=None, cause=None)`: the new keyword-only
  attributes `missing` (names of the bases a thin pack lacks) and `held_commits` (commits of the pack, for `have`
  lines) are filled by `index_pack`.
- `fetch_bundle(..., spool_threshold=None, temp_dir=None)` and `fetch_bundle_or_list(..., spool_threshold=None,
  temp_dir=None)`: with a threshold the bundle's pack goes to a temporary file past that many bytes while it downloads
  (the size bound counted on every chunk), and the `Bundle` holds it as `pack_path`. `Bundle.pack_path`, `pack_size`,
  `open_pack()`, `close()` and the context manager are additive; `pack_data` is `b""` for a file-backed bundle.
  `parse_bundle_file(path, *, temp_dir=None, spool_threshold=0, ...)` parses a bundle on disk the same way, and
  `apply_bundle(..., consume=False)` takes such a bundle (the trailer verified a megabyte at a time, installed with
  `save_file`; `consume=True` moves the file). Without a threshold nothing changes.

- `GitProtocolV2Client.fetch_to_file(want_oids, have_oids=None, dest=None, *, deepen, deepen_since, filter_spec,
  want_refs, max_bytes, shallow_oids, spool_threshold=64 MiB, temp_dir=None)` and `FetchFileResult` (exported from
  `aiogit`): `fetch` with the pack streamed to a path, a binary stream, or memory then a temporary file, never held
  as one `bytes`. The pack's trailing checksum (SHA-1 or SHA-256 by the server's object format) is computed while it
  arrives and checked at the end (`CorruptDataError`); `max_bytes`/`max_pack_bytes` raise `SizeLimitError` mid-stream;
  a failed or cancelled fetch removes its partial file. `FetchFileResult` has the non-pack fields of `FetchResult`
  plus `pack_path`, `pack_size`, `pack_checksum`, `open()` and `close()` (also a context manager; it deletes only a
  temporary file the client made). `fetch` and `FetchResult.pack_data` are unchanged.
- `DEFAULT_SPOOL_THRESHOLD` in `aiogit.core.protocol.upload_pack`.
- `LocalRepositoryError` (`aiogit.errors`, `kind = "local-repository"`, exit code 10): a rename or write of a local file
  failed. Raised by `atomic.py` when Windows refuses a rename after retries (see Changed) and by `clone_with_bundle`
  when an `OSError` interrupts writing a bundle.
- `prune_empty: bool = False` (keyword-only) on `clone` and `clone_or_raise`, as on `fetch`: a clone into a directory
  that already holds remote-tracking branches (or, with `tags`, recorded tags) of `remote_name` refuses, with
  `ServerError`, to prune against an advertisement with no branches.
- `aiogit.core.repository.atomic.sweep_stale_temps`, `TEMP_NAME`, `STALE_TEMP_SECONDS` (one day) and
  `REPLACE_BACKOFF_SECONDS`: clone, fetch and `apply_bundle` start by removing the `.<name>.<pid>.<8 hex>.tmp` files
  a killed process left in `.git` that are older than a day. Nothing else is removed, never a `.lock`. Temporary
  files of the working tree are not swept.
- `tools/bench_scale.py`: an offline benchmark of index load and lookup, checkout of 100k files, `rev_list` over
  100k commits, `collect_haves` and delta-heavy reads and saves, reporting wall time and peak memory of each in a
  subprocess of its own.
- `max_inflated_bytes: int | None = None` (keyword-only) on `apply_bundle` and `clone_with_bundle`: the per-pack
  inflation cap now reaches the bundle's pack, the repository's own packs read to complete a thin one
  (`missing_delta_bases`, `ObjectSet.from_packs`), the incremental fetch and the fill rounds. `clone_with_bundle`
  also passes `policy` to its plain-clone fallback, the whole-history refetch, the fill rounds and its `ls-remote`,
  which went without it.
- `max_pack_bytes`, `max_inflated_bytes` and `policy` (keyword-only) on `shallow_clone`, as on `clone`.
- `max_refs`, `max_response_bytes` and `max_line_bytes` (keyword-only) on `ls_remote` and `ls_remote_or_raise`
  (the limits `GitHTTPClient.ls_refs` already had, with the same defaults).
- CLI: `ls-remote` takes `--max-bytes` (the advertisement), `--max-refs`, `--max-line-bytes`, `--max-redirects`,
  `--allow-cross-host-redirects` and `--read-timeout`; `clone-many` takes `--max-inflated-bytes`, `--max-redirects`,
  `--allow-cross-host-redirects` and `--read-timeout` beside its `--max-bytes`. `ls-remote` has no
  `--max-inflated-bytes`: it receives no pack.

- `credentials: CredentialManager | None = None` (keyword-only) on `clone`, `clone_or_raise`, `fetch`,
  `fetch_or_raise`, `ls_remote`, `ls_remote_or_raise`, `blobless_clone`, `parallel_clone` and `clone_with_bundle`.
  The operation resolves its token once through that manager, so a custom `CredentialConfig` applies; before, each
  call built a default `CredentialManager()` and so ran `gh --version` and `gh auth token` every time. An explicit
  `token=` never consults a source. `parallel_clone` resolves once per distinct host, not once per repository.

- `fallback_to_fetch: bool = False` and `policy: HttpPolicy | None = None` (keyword-only) on `clone_with_bundle`.
  git treats a failed bundle as an optimisation failure; with `fallback_to_fetch=True` a bundle that cannot be
  downloaded or applied discards the bundles applied so far and clones with `ops.clone`, but only when `dest` did
  not exist before the call. A size limit and a bundle of another hash algorithm (`BundleFormatError`, a new
  `ProtocolError` subclass raised where `ProtocolError` was) still fail the clone. The default keeps the error.
  `policy` reaches the repository requests and, with cross-host redirects always allowed, the bundle downloads.
- `prune_empty: bool = False` (keyword-only) on `fetch` and `fetch_or_raise`: with `prune`, a server that advertises
  no branches while remote-tracking branches exist is refused with `ServerError` and nothing is deleted; before, a
  failing proxy or an emptied repository made `prune` delete every `refs/remotes/<remote>/*` branch.
- `HttpPolicy` (`aiogit.core.transport.guarded`) and a keyword-only `policy=` on `GitProtocolV2Client` and
  `GitHTTPClient`: at most 5 redirects, none to another host or from https to http unless
  `allow_cross_host_redirects` / `allow_insecure_redirects`, `Authorization` never sent to another host or port,
  a `gzip` or `deflate` body capped after decoding (`max_decoded_bytes`, 2 GiB, `SizeLimitError`) and decoded
  incrementally, and an optional `read_timeout` beside the total timeout. A `Content-Encoding` other than
  `gzip`, `deflate` or `identity`, a corrupt or truncated compressed body, and a refused redirect are
  `ProtocolError`. Redirects were followed by `aiohttp` to any host, up to ten, and a bomb was inflated unbounded.
  Bundle downloads use it too (see below).
- `policy: HttpPolicy | None = None` (keyword-only) on `list_bundles`, `fetch_bundle`, `fetch_bundle_list` and
  `fetch_bundle_or_list`: their four requests went straight to `aiohttp`, so redirects (ten, to any host, even
  https to http) and `gzip` inflation were unbounded. They now go through `guarded_request`. A bundle may live on
  another host than the repository (`git.kernel.org` advertises `cdn.kernel.org`), so the three bundle and
  list downloads allow cross-host redirects whatever `policy` says; the rest of the policy applies, an `http`
  bundle URI for an `https` `repo_url` is `ProtocolError` unless `allow_insecure_redirects`, and `Authorization`
  goes only to the repository's host and is dropped on any redirect to another origin. `list_bundles` talks to
  the repository, so it uses `policy` or the client's own, with no cross-host allowance.

- `aiogit.core.repository.atomic` (`atomic_write_bytes`, `atomic_symlink`, `locked_write_bytes`, `ref_lock`,
  `LockHeldError`) and `NativePackStore.save_set`, which `save` now calls (it still returns the primary pair; `save_set`
  returns every pair). Every write aiogit makes is a temporary file in the same directory, fsynced and renamed over the
  target, so an interrupted run leaves a file whole under its final name or not at all. Refs, `HEAD`, `packed-refs`,
  `index`, `shallow` and `config` are written under git's `<file>.lock` protocol: a `.lock` that already exists stops the
  update with `LockHeldError` (an `AiogitError`, `kind = "lock-held"`) naming the file, and is never deleted.
  Two fetches into one repository now end with one success and the other either succeeding or failing that way.

- The opt-in limits reach the high-level API; each is keyword-only and off unless given. `max_pack_bytes`,
  `max_inflated_bytes` and `policy: HttpPolicy | None` on `clone`, `clone_or_raise`, `fetch`, `fetch_or_raise`,
  `blobless_clone` and `parallel_clone`; `max_pack_bytes` and `policy` on `fetch_pack_set`, `fetch_pack` and
  `fetch_missing_blobs`; `policy` on `ls_remote` and `ls_remote_or_raise`. The policy goes to the discovery
  request, the pack requests and the blob-fill rounds, and `max_inflated_bytes` to every pack the operation stores
  (and, for a fetch, to the thin pack before it is completed). Pack data is still not capped by default. The CLI
  `clone` and `fetch` take `--max-inflated-bytes`, `--max-redirects`, `--allow-cross-host-redirects` and
  `--read-timeout` (`--max-bytes` was already there); a policy flag not given keeps the library default.

- Reads that were still unbounded now are, through `aiogit.core.repository.boundedread` (new
  `read_bounded_bytes`, `MAX_TAG_RECORD_BYTES`): `HEAD` in a fetch (`current_branch`) and in `aiogit info` (4 KiB),
  the record of fetched tags (256 MiB), and `packed-refs` and `.git/shallow` in `aiogit info` (64 MiB); a local file
  over its limit is `CorruptDataError` and `aiogit info` exits with the local code instead of reading it.
  `GitHTTPClient.ls_refs` takes `max_refs`, `max_response_bytes` and `max_line_bytes` (1,000,000, 256 MiB, 16 KiB, the
  limits of the v2 `ls_refs`; `None` lifts one) and raises `SizeLimitError` while reading. `PackIndex(max_bytes=)`
  refuses an `.idx` over `MAX_IDX_BYTES` (2 GiB, about 70 million objects) without reading it, and
  `PackFile(max_pack_bytes=, max_idx_bytes=)` takes the same for the pack; a pack file is still not capped by default.
  The bundle download paths do not use it yet.
- `--loopback` on `verify_large.py`, `verify_progress.py` and `verify_with_git.py`, and `examples/offline_clone.py`: the
  same checks against the test suite's local git server, with no network. `tests/test_scripts.py` runs them.

### Changed

- `LockHeldError` says how long ago the `.lock` was last modified, so a lock hours old is recognisably a dead
  process's. It is still never deleted.
- On Windows a rename (`os.replace`) refused with `PermissionError`, because another process holds the file open, is
  retried after 0.05, 0.1, 0.2, 0.4 and 0.8 seconds and then raised as `LocalRepositoryError` naming the file. On POSIX
  the parent directory is fsynced after each rename (not for the working tree, which is written without fsync).
- A bundle list's relative `uri` resolves against the URL the list was served from after redirects
  (`fetch_bundle_list`, `fetch_bundle_or_list`), not the URL first asked for.
- `ObjectExtractor.count_pack_objects()` (new) counts the distinct objects in the repository's packs from their
  indexes. `clone`, `checkout` and the CLI's status line used `len(await extractor.list_objects())`, which inflated
  and held every object of every pack just to count them; they use the new method.
- `ObjectExtractor.checkout_commit` computed the directories the new tree keeps once for every file it removed
  (`_keep_paths`, quadratic in the files), asked the file system four to six questions about every file it wrote
  (`is_symlink`, `is_file`, `is_dir`, `exists`), and about each parent directory once per file in it. It now
  computes the set once, looks at a path with one `lstat`, and looks at each parent once.
- Indexing a pack inflated it three times (`ObjectSet.from_packs`, then `build_pack_index`, then `ObjectSet.blocked`),
  and `missing_delta_bases` twice more. `ObjectSet.from_packs` now records where every entry begins and ends and
  which bases its REF_DELTAs ask for, and `build_pack_index` and `missing_delta_bases` use that: one walk of a pack.
  The set keeps one tuple per object for its two tables, `build_pack_index` takes each entry's CRC from a
  `memoryview` instead of a copy, and `_PackEntry` has slots. Behaviour and errors are unchanged (a hand-built
  `ObjectSet` still has its pack walked by `build_pack_index`).
- `ObjectExtractor` reads an object from the repository's packs through each pack's `.idx`: it inflates that entry
  and the chain of deltas under it from a mapped pack and keeps a 64 MiB cache of the bases it rebuilt, instead of
  reading every pack whole and resolving every object of it in memory the first time anything was asked for.
  `extract_object`, `checkout_commit`, `CommitGraph`, `walk_commits`, `collect_haves` and abbreviated-name lookup
  therefore cost the objects they touch, not the size of the repository. A rebuilt object is hashed and must be the
  one asked for; a pack with an unreadable `.idx`, or an entry that does not check out, is read the old way (all
  packs whole), as are `extract_all_objects` and `list_objects`. `max_inflated_bytes` bounds one entry's declared
  size and one rebuilt object in the one-at-a-time read (the whole-pack total in the whole read). Additive:
  `ObjectExtractor.hold()`, `close()` and the context manager keep the packs mapped across many reads (nothing stays
  mapped once a method returns, so a pack can be replaced on Windows), `pack_oids_with_prefix()`, and the new
  `aiogit.core.repository.packstore.PackStore`. `CommitGraph` keeps the last 16384 commits it parsed, not all of them.
- A loose object is opened directly instead of after an `exists()` call (one system call fewer per object).
- `PackFile` maps the pack while it reads an object instead of reading the whole file into memory when it is
  opened, and `read_object` no longer copies everything after the entry (`data[pos:]`) to inflate it: it feeds
  the decompressor in chunks. Nothing stays mapped between calls, so the pack can be deleted or replaced at any
  time (a mapped file cannot be on Windows); `with PackFile(path) as pack:` holds one map for a run of reads and
  `PackFile.close()` releases it early. New in `aiogit.core.objects.pack`: `MappedPack`, `RawEntry`, `read_entry`
  and `open_pack_bytes`.
- Walking a pack for `NativePackStore.save`, `missing_delta_bases` and `build_pack_index` fed every entry a 64 KiB
  chunk and so copied up to 64 KiB per object (twice, with `unused_data`); the first chunk is now sized to the
  entry and sliced through a `memoryview`.
- `PackIndex` no longer builds a list of every name when it is loaded, and a lookup no longer scans them:
  `get_offset` goes through the fan-out table and a binary search of the name table. `oids`, `crc32s`, `offsets`
  and `large_offsets` are now read-only sequences that decode an item when asked (equal to a list of the same
  items, supporting indexing, slicing, iteration, `len`, and `in` and `index` by lookup). Added `PackIndex.find`,
  `PackIndex.get_crc32` and `in`. An index whose names disagree with its fan-out table is searched through a
  table built from its names, as before.
- Behaviour change: `CredentialConfig(sources=[...])` with a string that is not `"env"`, `"gh_cli"` or `"keyring"`
  (`"ghcli"`, say) is now a `ConfigurationError` naming the valid names, raised when the `CredentialManager` is
  built. It used to be dropped silently, so a typo left a manager with no source and no token and no message. A
  `CredentialSource` instance is unaffected. A name that does not look like a name is not echoed in the message.
- Local reads that had no limit now have one; a file over it is `CorruptDataError` and is not read. `.git/config`
  (`read_object_format`): 16 MiB. `.git/index` (`read_index`): 1 GiB and 10 million entries (a missing, unreadable
  or malformed index is still `None`; one over a limit raises, so a checkout never proceeds as if nothing were
  tracked). The loose objects `clone_with_bundle` and `apply_bundle` read to complete a thin pack are inflated only
  to the size their header declares, and a header that declares more than its file could inflate to
  (about 1100 times the file) is `CorruptDataError`, as is the same lie in `ObjectExtractor`'s loose and packed
  objects. The `clone-many` URL file: 16 MiB and 100,000 URLs.
- `ObjectExtractor(git_dir, algo=None, *, max_inflated_bytes=None)`: the new keyword is the per-pack cap its
  `ObjectSet` applies to the repository's own packs; off by default, because a repository this library cloned may
  hold packs of tens of gigabytes. `clone`, `fetch` and `clone_with_bundle` pass their own `max_inflated_bytes` to
  the extractors of their fill rounds.
- A `CredentialConfig` source that is neither a name nor a `CredentialSource` raises `ConfigurationError` (an
  `AiogitError`) instead of `ValueError`, and the message names the type rather than the value.

### Fixed

- A token for `github.com` is sent as a Basic password. It was sent as `Bearer`, which GitHub's git endpoints answer with
  401, so an authenticated clone or fetch failed, even of a public repository. Other hosts still get `Bearer`.
- Before Python 3.14, resolving an over-long ref name raised a raw `OSError` instead of `CommitNotFoundError`.

- The record of fetched tags (`.git/aiogit/remote-tags/<remote>`) was read, changed and written back without a lock, so
  two processes fetching into one repository could each lose the other's tags (and `prune` then treat them as a
  person's own). The whole read-modify-write is under `<record>.lock`; a held lock stops the second with
  `LockHeldError`.
- `clone` with `prune` into a directory that already held remote-tracking branches had no empty-advertisement guard
  (see `prune_empty` above).
- A bundle download whose header line never ends (no newline) was buffered whole before being refused; it is refused
  as soon as the unfinished line passes 16 KiB (`fetch_bundle`, `fetch_bundle_or_list`).
- `clone_with_bundle(fallback_to_fetch=True)` did not fall back when an `OSError` (disk full, permission) interrupted
  writing a bundle; the error is now a `LocalRepositoryError` and takes the same path as any other bundle failure.
- `read_bounded_bytes` and `read_bounded_text` asked the file object for `limit + 1` bytes, which allocates that
  many before reading any: reading a 40-byte index with the 2 GiB pack-index limit, or a small `.git/index` with its
  1 GiB limit, reserved gigabytes. They now allocate for what the file holds; the limits are unchanged.
- The pack index writer put an offset of 4 GiB or more (one with bit 31 clear) in a 4-byte slot and failed with
  `struct.error`, so a pack past 4 GiB could not be indexed; every offset from 2 GiB up now goes in the 8-byte table.
- `GhCliSource`: the `timeout` could be outlived. `subprocess.run` kills only the direct child and then waits for
  its pipes to close, so a grandchild that held them (a wrapper script, an auth helper `gh` started) kept the
  caller waiting well past it. `gh auth token` and `gh --version` now run under `Popen` with
  `communicate(timeout)`, and on a timeout the whole process tree is killed (`taskkill /T /F` on Windows; a new
  session and `killpg` elsewhere). Output that is not UTF-8 is decoded with replacement and so yields no token,
  as before.

- `parse_bundle_header` (and `parse_bundle`, `fetch_bundle`, `fetch_bundle_or_list`) read a bundle's text header
  without a bound: millions of ref lines, or one line of megabytes, were all held. A header over 1,000,000 lines
  (`DEFAULT_MAX_HEADER_LINES`) or with a line over 16 KiB (`DEFAULT_MAX_HEADER_LINE_BYTES`; refs, prerequisites and
  capabilities alike) is `SizeLimitError`. Keyword-only `max_lines=` / `max_line_bytes=` on `parse_bundle_header`
  and `max_header_lines=` / `max_header_line_bytes=` on `parse_bundle`; `None` lifts a bound. The pack is still
  not bounded.
- `fetch_bundle_or_list` with `max_bundle_bytes=None` refused a bundle over 1 MB from its `Content-Length` (the early
  check used `max_list_bytes`) while the streaming check let it through. A bundle is now bounded only by
  `max_bytes`, `max_bundle_bytes` and `max_download_bytes` (`None` is no bound), a list file only by `max_bytes`
  and `max_list_bytes`, and the `Content-Length` is refused up front only when it is over both.
- A clone wrote its refs, `HEAD` and `.git/shallow` before the pack, so one interrupted (or failing) between the two
  left branches naming objects that were not on disk; the pack and its index are now written first, `.pack` files before
  any `.idx`. Packs, loose objects, refs, `FETCH_HEAD`, `.git/index`, `.git/shallow`, `config`, the tag record
  (`.git/aiogit/remote-tags`), working-tree files and symlinks were each written in place, so a failure mid-write left a
  truncated file under its final name (a truncated index makes git report the repository corrupt).
- Deleting a ref removed the loose file before the `packed-refs` line, so a failure between the two resurrected the
  deleted ref at its old value; `packed-refs` is rewritten first, as git does.
- `clone_with_bundle` removed every existing pack before fetching the replacement, so a network failure left refs
  naming objects no pack held; the replacement is fetched and written first and the old packs removed after.
- `prune_empty` now guards tags too: with `prune` and `tags`, a server that advertises neither branches nor tags is
  refused with `ServerError` (the same `prune_empty=True` remedy, nothing deleted) while tags fetched from that remote
  are on record. Before, only remote-tracking branches were protected, so a tags-only mirror lost every recorded tag to
  an empty answer. A server that has branches but no tags still prunes its tags.
- A valid delta could be refused as a lie: `_apply_delta` rejected any target over 65,536 bytes per delta byte, but a
  two-byte copy instruction (`0xC0 0xFF`) copies 16,711,680 bytes, so a dozen bytes of copies may rebuild tens of
  megabytes. The bound is now what the instruction bytes can make from the base at hand (pairs of two-byte copies,
  one-byte copies or inserts of 127 bytes, none past the base's length), and a larger declared target is still
  `CorruptDataError` before anything is allocated.
- `WorkingDirectoryChecker.get_current_commit` read HEAD and the ref with the locale's encoding and followed any
  `ref:` target, so `ref: ../../x` or an absolute path read a file outside the git directory, and a non-UTF-8
  file raised `UnicodeDecodeError`. A target must now be a plain `refs/` path that stays inside the git directory,
  a file over 4 KiB, with a NUL, or not UTF-8 is `CorruptDataError`, symbolic refs are followed at most 5 deep, and
  an empty HEAD or a ref that is not a file is `None`.
- Ceilings where a server or a repository directory could make aiogit buffer without end; each is a keyword
  argument and `None` lifts it. Nothing that bounds pack data is on by default, since a pack of tens of
  gigabytes is legitimate: `GitProtocolV2Client(max_pack_bytes=...)` (default `None`; `max_bytes` stays the other
  opt-in cap) and `max_download_bytes=` on `fetch_bundle` / `fetch_bundle_or_list` (default `None`) bound the
  pack or bundle held in memory, and `max_inflated_bytes=` (default `None`, see below) its inflation. The
  non-pack text is bounded by default: `ls_refs(max_refs=, max_response_bytes=, max_line_bytes=)` (1,000,000
  refs, 256 MiB, 16 KiB a line); `list_bundles(max_lines=, max_response_bytes=, max_line_bytes=)` and
  `parse_bundle_list_file` / `parse_bundle_list` (2,000,000 lines, 128 MiB, 16 KiB a line); a section of a fetch
  response other than the pack (shallow-info, wanted-refs, acknowledgments) may hold 1,000,000 lines. Past a
  ceiling the call raises `SizeLimitError` while reading.
- `HEAD` and loose refs are read up to 4 KiB, `packed-refs` and `.git/shallow` up to 64 MiB; a larger file is a
  `CorruptDataError` and is not read (`aiogit.core.repository.boundedread`).
- `max_inflated_bytes` (keyword-only, default `DEFAULT_MAX_INFLATED_BYTES` = `None`, off) on
  `ObjectSet.from_packs`, `build_pack_index`, `NativePackStore(...)`, `missing_delta_bases`,
  `store_loose_objects` and `fetch_pack_set`: per pack, the bytes the entries inflate to and, separately, the
  bytes its deltas reconstruct are capped when a limit is given, and a pack over either raises `SizeLimitError`
  before the memory is spent. A few hundred bytes of doubling deltas can be refused instead of expanding to
  gigabytes.

- `NativePackStore.save` and `build_pack_index` verify the pack's trailing hash (SHA-1 or SHA-256 by the
  repository's object format) and raise `CorruptDataError` on a mismatch; nothing is written for a bad pack.
  `verify_pack_trailer(pack, algo)` is the shared check.
- `apply_bundle` and `clone_with_bundle` no longer fail with `pack contains no entries` on a bundle whose pack holds no
  object (a valid bundle whose refs name objects the repository already has, or one with no refs): no pack is written and
  the refs are still checked and written.
- `GhCliSource` raised `PermissionError` for a non-executable `gh`, `ValueError` for a hostname with a NUL and
  `UnicodeDecodeError` for output that was not UTF-8, instead of returning no token; stdin is now closed so a
  prompting `gh` cannot wait for a person.
- A credential source could hand back a token that was whitespace, held a newline (which would split the
  `Authorization` header) or was not printable ASCII, for instance a `gh` that printed an error to stdout. `EnvVarSource`,
  `GhCliSource`, `KeyringSource` and `CredentialManager` now strip surrounding whitespace and ignore anything else
  (`aiogit.auth.base.normalize_token`). A source whose `is_available()` raised made `get_token`,
  `get_available_sources` and `get_source_info` raise; it is now unavailable.
- `CredentialManager.get_token_for_url` looked a token up under the URL's whole network location, so
  `https://user:secret@ghe.example/o/r` asked for the host `user:secret@ghe.example` and found nothing; it now uses the
  part after the last `@`. A URL `urlparse` rejects (`http://[::1/x`) gives no token instead of raising `ValueError`.
- `CredentialConfig.cache_ttl` was documented and ignored; a cached token now expires after that many seconds
  (0, the default, still means never).
- `CREDENTIAL_MANAGER_GUIDE.md` imported from `aiogit.credentials` (no such module; it is `aiogit` or `aiogit.auth.credentials`),
  said `cache_ttl` worked, showed repeated lookups as uncached, advised printing the first 8 characters of a token and
  did not say the `env` source answers for every host; its samples are now checked by `tests/test_credential_guide.py`.
- `.github/workflows/OVERVIEW.md` and `QUICK_SETUP.md` said the test matrix runs Python 3.9; it is 3.10 to 3.13, as
  `requires-python` says.
- `publish.py` ran its commands through a shell with a string and printed them one character at a time; it now
  uses argument lists and `sys.executable`. `verify_large.py`, `verify_progress.py` and `verify_with_git.py` took
  `--help` as a URL or as a directory to delete (`verify_progress.py` removed an existing destination) and ran on
  import; they now have an argument parser, find `src/` relative to the file, and `verify_progress.py` refuses a
  destination that exists.

## [0.3.0] - 2026-12-19 (not published to PyPI)

### Added

- Incremental `fetch` / `fetch_or_raise`: a fetch into an existing repository sends `have` lines for the tips of
  `refs/remotes` and `refs/heads` and up to 255 of their ancestors, `shallow` lines from `.git/shallow`, and
  completes the thin pack from local objects. A repository that already holds the remote HEAD makes no pack
  request; `NativeGitResult.up_to_date` is set. `refs/remotes/origin/<branch>` and `FETCH_HEAD` are written only
  after the pack is indexed and the tip's commit and tree are readable; the local branch only fast-forwards.
- `filter_spec` on `fetch` and `fetch_or_raise`; `shallow_oids` on `GitProtocolV2Client.fetch`;
  `aiogit.core.repository.refs.list_refs`; `aiogit.core.repository.incremental`.
- `max_bytes` on `fetch`, `fetch_pack`, `fetch_pack_set`, `fetch_missing_blobs`, `clone`, `clone_or_raise` and
  `blobless_clone`: pack bytes (side-band channel 1) are counted as they arrive and the transfer aborts with
  `SizeLimitError` the moment the total passes it.
- `list_bundles(client)` and `fetch_bundle(uri, max_bytes=...)` (`aiogit.core.protocol.bundle`): the protocol-v2
  `bundle-uri` command and the v2/v3 bundle file format. The repository token is sent only to the repository's host;
  `max_bytes` aborts the download with `SizeLimitError`. Applying a bundle to a repository is not done here.
- `FilterNotSupportedError`: a filtered fetch against a server that does not advertise `filter` now raises before any
  pack is requested. `require_filter=False` restores the old behaviour of dropping the filter and fetching in full.

- `clone_with_bundle` follows a `bundle-uri` entry that is a bundle list file (`fetch_bundle_or_list`, `DeclinedBundle`
  in `aiogit.core.protocol.bundle`): one level of nested lists, cycles and deeper nesting refused, `mode=all` in
  `creationToken` order, `mode=any` takes the newest self-sufficient bundle else the first. `fetch_bundle_list` and
  `parse_bundle_list_file` read the list form.
- Exact download budget for bundle clones: `Bundle.received_bytes` and `BundleList.received_bytes` (default 0);
  `max_bundle_bytes` keyword on `fetch_bundle` and `clone_with_bundle`; a `Content-Length` above the remaining budget
  or `max_bundle_bytes` raises `SizeLimitError` before the body is read.
- After a bundle clone `refs/remotes/origin/<branch>` follows the server's
  current tip for every branch, fetched with the head in one request; stale remote branches from the bundles are removed.
- `Bundle.object_format` and `Bundle.filter` (v3 `@object-format`, `@filter`); `apply_bundle(..., object_format=)`
  refuses a bundle of another hash algorithm with `ProtocolError`; a filtered bundle is noted in the clone result.
- `fetch`, `fetch_or_raise`, `clone` and `clone_or_raise` take keyword-only `remote_name='origin'`, `branches=None`
  (`None` is the remote HEAD as before; `'*'` or a list of names and globs fetches those branches) and
  `tags=False` (`True` fetches every tag, annotated tags followed to their commits with the tag objects stored).
  The tips come from a protocol-v2 `ls-refs` with `ref-prefix`, all of them are wanted in one `fetch` request
  with the `have` lines, and `refs/remotes/<remote_name>/<branch>` and `refs/tags/<tag>` are written only after
  the pack is indexed and every tip is readable. A tag already present at another object is not overwritten.
  `FETCH_HEAD` lists every fetched ref, all but the first marked `not-for-merge`.
- `NativeGitResult.refs_updated` and `refs_rejected`; `GitProtocolV2Client.ls_refs(ref_prefixes, peel=, symrefs=)`
  and `RemoteRef`; `aiogit fetch` and `aiogit clone` take `--remote-name`, `--branch` (repeatable) and `--tags`.
- SHA-256 repositories. The object format is a property of the repository (`extensions.objectformat` in
  `.git/config`, default `sha1`; `aiogit.core.objects.format.read_object_format`) and of the client
  (`GitProtocolV2Client.object_format()`, from the server's `object-format` capability). `clone` and
  `clone_or_raise` of a SHA-256 server write `core.repositoryformatversion = 1` and `extensions.objectformat =
  sha256`; pack parsing and indexing (`ObjectSet`, `build_pack_index`, `NativePackStore`, `pack_checksum`,
  `missing_delta_bases`, `store_loose_objects`, `PackIndex`, `PackFile`), tree parsing, the index file
  (`write_index`, `read_index`), thin-pack completion, `apply_bundle`, `fetch` and `rev_list` use 32-byte ids and
  SHA-256 checksums for such a repository. Each of these takes an `algo` argument (default: read from the
  repository, else `sha1`). A `fetch` from a server of the other hash algorithm, and a `checkout_commit` of an id of
  the other length, raise `ProtocolError` naming both formats before anything is written.
- `prune` (keyword-only, default `False`) on `fetch`, `fetch_or_raise`, `clone` and `clone_or_raise`, and
  `aiogit fetch --prune`: removes `refs/remotes/<remote_name>/<branch>` refs whose branch the server no longer
  advertises (whatever `branches` selects; the symbolic `HEAD` stays) before the new refs are written, and with
  `tags` the tags an earlier fetch stored from that remote (recorded in `.git/aiogit/remote-tags/<remote_name>`)
  that the server has dropped and that still point where they were fetched. Local branches, other remotes' refs
  and tags a person made or moved are never touched; a failed fetch prunes nothing. `NativeGitResult.pruned` lists
  the removed refs (default `[]`). `aiogit.core.repository.refs.delete_ref` removes a ref's loose file and its
  `packed-refs` line.

### Fixed

- Checkout (`checkout`, `checkout_or_raise`, and the fast-forward in `fetch`) now makes the working tree and
  `.git/index` match the target commit: files the commit removed are deleted, directories that leaves empty are
  removed, and a commit with no files writes an empty index. It never deletes an untracked file; a tracked file
  with local modifications that would be overwritten or deleted, and an untracked file in the way of a new path,
  raise the new `WorktreeConflictError` (kind `worktree-conflict`, CLI exit 10) naming the paths, before any file
  is written. A file the commit shares unchanged with the index is no longer rewritten. Executable bits and
  symlinks follow the commit, including a file turning into a symlink and back.
- `fetch` moves the local branch only after the working tree was written, so a refused checkout leaves the
  branch where it was.

### Added (checkout)

- `aiogit.core.repository.checkout.read_index(git_dir)`: the entries of a version 2 or 3 SHA-1 index.

### Changed

- `clone`, `clone_or_raise`, `clone_with_bundle` and `fetch_or_raise` resolve the token once and send that same
  token on every request (ref discovery, pack requests, fill rounds, bundle clone), never to another host.
  Before, only an explicit token reached the pack requests. `clone_or_raise` now shares one session and client.
- `fetch_or_raise`: `object_count` is the number of objects that arrived, not the repository total; the local
  branch is no longer overwritten unless the new tip is a fast-forward of it.

## [0.2.0] - 2026-12-15

First PyPI release. Published via GitHub Actions trusted publishing.

### Added

- **Authentication system** with pluggable credential sources
  - Environment variable support (GH_TOKEN, GITHUB_TOKEN)
  - GitHub CLI integration (gh auth token)
  - System keyring support (optional)
  - Configurable source priority and caching
- **Automatic token resolution** in all public API operations
  - `clone()`, `fetch()`, `checkout()` automatically resolve tokens
  - Configurable with `auto_resolve_token` parameter
- **Progress tracking** for long-running operations
- **Comprehensive error hierarchy** with typed exceptions
- **GitHub Enterprise support** for private instances
- **Architecture reorganization** separating git protocol from GitHub features
  - Core git protocol (universal, works with any server)
  - Platform-agnostic authentication
  - Optional GitHub-specific features

### Changed

- Renamed `native_ops.py` to `ops.py`
- Replaced bare `except Exception` with proper error taxonomy
- Improved error messages with stable `kind` identifiers
- Reorganized codebase into `core/`, `auth/`, and `github/` packages

### Deprecated

- Old `auth.py` functions (moved to `auth/legacy.py`)
  - Use `aiogit.auth.credentials.resolve_token()` instead

### Fixed

- Thin-pack base chasing for shallow clones
- Index writing for checkout operations
- Delta resolution across multiple packs
- A rejected token no longer locks out public repositories: `ls_refs`
  retries unauthenticated on 401/403 when a token was sent. GitHub answers
  an invalid or insufficient token with 401 even for world-readable repos.

### Removed

- Python 3.9 support: EOL (October 2025) and absent from GitHub's
  Ubuntu 26.04 runners. Minimum is now 3.10.

## [0.1.0] - 2026-11-15

### Added

- Initial release
- Async clone with shallow and blobless support
- Fetch into existing repositories
- Checkout commits with index writing
- Protocol v2 git-upload-pack support
- Pack file parsing and delta resolution
- Parallel batch operations

[0.3.0]: https://github.com/b1tninja-labs/aiogit/compare/v0.2.0...v0.3.0
[0.2.0]: https://github.com/b1tninja-labs/aiogit/compare/v0.1.0...v0.2.0
[0.1.0]: https://github.com/b1tninja-labs/aiogit/releases/tag/v0.1.0