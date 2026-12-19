# aiogit Roadmap

## Current status

Verified, not asserted. `python -m pytest tests/` is the reference, and
`verify_large.py` checks a large clone against the real `git` binary.

- [x] Ref discovery over HTTP smart protocol (`ls_remote`)
- [x] Clone: full, shallow (`depth`), filtered (`blob:none`)
- [x] Fetch into an existing repository
- [x] Checkout a commit, with index written
- [x] Protocol v2 `git-upload-pack`, incl. thin-pack base chasing
- [x] Pack parsing, delta resolution (OFS and REF), index building
- [x] Parallel batch operations
- [x] Exception hierarchy: `AiogitError` and its leaves, each with a `kind`
- [x] Test suite: 48 tests, several checked against real `git`

Not implemented, and not close: commit, push, tag, branch creation, merge,
`git://`, SSH. aiogit reads and materialises; it does not author history.

## Before the CLI

See CLI.md for the full reasoning. In order:

1. [x] Drop the `native_` prefix; rename `native_ops.py` to `ops.py`
2. [x] Fix the version mismatch — both say 0.2.0
3. [x] Replace the bare `except Exception` with a real error taxonomy
       (`aiogit/errors.py`); every failure now has a `kind` and a message
4. [ ] Progress callbacks for `fetch_pack_set` — a large clone can issue ~128
       server round trips in silence. This is the last item blocking the CLI.
5. [ ] `cli.py` with `ls-remote`, `clone`, `info`, `verify`
6. [ ] `[project.scripts]` entry point
7. [ ] `clone-many` and `fetch` commands, once 4 lands

## Later

- [ ] Commit graph traversal (`rev-list` equivalent)
- [ ] Incremental fetch against a local repository
- [ ] Object writing, if authoring history ever becomes a goal
- [x] Connection reuse: `GitProtocolV2Client` and `GitHTTPClient` take `session=` or `async with client:`; the capability advertisement is cached per client; `clone` and `fetch_pack_set` run over one session (`tests/test_connection_reuse.py`)

## Notes

This project extracts the async git implementation from repoark into a
standalone library. It speaks git's wire protocols directly rather than
wrapping subprocess calls.