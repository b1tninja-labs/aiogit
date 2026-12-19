# aiogit CLI

`aiogit` is installed as a console script (`[project.scripts] aiogit = "aiogit.cli:main"`); `python -m aiogit.cli`
runs the same thing. It is read-only: it fetches and materialises, it does not commit or push. Every command is a
thin layer over a library function, so the CLI is also the list of what the library is for.

## Commands

```
aiogit [--version] COMMAND ...

aiogit ls-remote URL [--timeout S] [--token T] [--no-auto-token] [--max-bytes N] [--max-refs N] [--max-line-bytes N]
                        [--max-redirects N] [--allow-cross-host-redirects] [--read-timeout S]
aiogit clone URL [DEST] [--depth N] [--filter SPEC] [--no-checkout] [--max-bytes N] [--no-require-filter]
                        [--remote-name NAME] [--branch NAME]... [--tags] [-q] [--timeout S]
                        [--token T] [--no-auto-token] [--max-inflated-bytes N] [--max-redirects N]
                        [--allow-cross-host-redirects] [--read-timeout S]
aiogit fetch URL [DEST] [--depth N] [--no-checkout] [--max-bytes N] [--no-require-filter]
                        [--remote-name NAME] [--branch NAME]... [--tags] [--prune] [-q] [--timeout S]
                        [--token T] [--no-auto-token] [--max-inflated-bytes N] [--max-redirects N]
                        [--allow-cross-host-redirects] [--read-timeout S]
aiogit clone-many FILE --dest DIR [--depth N] [--concurrency N] [--timeout S] [--max-bytes N] [--no-require-filter]
                        [--max-inflated-bytes N] [--max-redirects N] [--allow-cross-host-redirects] [--read-timeout S]
aiogit info [REPO]
aiogit verify [REPO] [--sample N]
```

| Command | Library function |
|---|---|
| `ls-remote` | `ls_remote_or_raise` |
| `clone` | `clone_or_raise` (`--filter` is `filter_spec`; `--no-checkout` is `checkout=False`) |
| `fetch` | `fetch_or_raise` (default `DEST` is `.`; no `--filter`, a fetch keeps the repository's own) |
| `clone-many` | `parallel_clone` (one URL per line; blank lines and `#` comments ignored; default depth 1, concurrency 5) |
| `info` | `ObjectExtractor` and `WorkingDirectoryChecker` |
| `verify` | runs the real `git` (`fsck`, `status`, and a hash of a sample of tracked files, default 200) |

There is no `checkout` command and no `log` command: `checkout` and `rev_list` are library functions only.

`--branch` takes a name or a glob (`release/*`) and is repeatable; `--branch '*'` is every branch. Without it only the
remote HEAD is fetched. `--tags` adds every tag. `--remote-name` changes where remote-tracking refs are recorded
(default `origin`).

Results go to stdout, progress to stderr (suppressed by `-q`). On a terminal one line is rewritten in place; otherwise
one line per phase change. `verify` is the only command that runs `git`, and the repository's own tests also compare
against the real binary rather than trusting aiogit's self-consistency.

## Exit codes

Chosen from `AiogitError.kind` by `aiogit.cli._EXIT_BY_KIND`; a test fails if a new kind has no entry.

| Code | Meaning |
|---|---|
| 0 | success |
| 1 | an `AiogitError` with no more specific code |
| 2 | bad command line (argparse) |
| 3 | configuration (`configuration`, `unsupported-scheme`) |
| 4 | transport (`transport`, `connection`, `timeout`) |
| 5 | not found (`not-found`) |
| 6 | server (`server`, `server-error`) |
| 7 | protocol / fetch (`protocol`, `fetch`, `empty-pack`, `thin-pack`) |
| 8 | filter not supported (`filter-unsupported`) |
| 9 | size limit (`size-limit`) |
| 10 | local repository (`not-a-repository`, `object-not-found`, `commit-not-found`, `corrupt-data`, `worktree-conflict`, `local-repository`) |
| 11 | `verify` found a problem |
| 12 | `verify` needs `git` and it is not on `PATH` |
| 13 | `clone-many`: some repositories failed |

Some errors print a second `aiogit: hint:` line saying what to do next (raise `--max-bytes`, pass `--no-require-filter`,
set `GH_TOKEN`, ...).

## Library decisions the CLI forced

- **Errors.** Everything derives from `AiogitError`; each leaf carries a `kind` (see `ARCHITECTURE.md` for the tree).
  `AiogitError` refuses an empty message, because `asyncio.TimeoutError` stringifies to `''` and a timed-out clone used
  to report nothing. GitHub answers a nonexistent repository with 401, which is folded into `RepositoryNotFound`
  instead of being reported as bad credentials.
- **Result objects and exceptions.** `clone`, `fetch` and friends return a `NativeGitResult` with `error_kind` and
  `error_cause`, so batch callers need no `try`; every one has an `_or_raise` variant. The CLI uses the raising form.
- **`ls_remote` vs `ls_remote_or_raise`.** `ls_remote` returns `{}` for an unreachable host (useful for scanning many
  URLs); `ls_remote_or_raise` says why.
- **Progress.** `on_progress` callbacks on `clone`, `fetch` and `fetch_pack_set`; the CLI is the main consumer.
- **Limits.** `--max-bytes` raises `SizeLimitError` as soon as the pack passes it; `--no-require-filter` is the opt-out
  for `FilterNotSupportedError`.
- **Timeouts** are per call (`--timeout`, default 300 s for clone and fetch, 60 s for ls-remote). There is no global
  budget.
- **Tokens.** Resolved once from `--token`, else the environment, `gh` and the keyring (`--no-auto-token` to skip),
  and sent only to the repository's host.

## Out of scope

Anything that writes history: commit, push, tag, branch creation. `git://` and SSH transports: `GitHTTPClient` speaks
HTTP(S) only and a URL with another scheme is an `UnsupportedSchemeError` (exit 3; `ls_remote` returns `{}`).
