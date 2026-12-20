"""Command line interface: ``aiogit ls-remote | clone | fetch | clone-many | info | verify``.

Every command wraps a function the library already has (see CLI.md); there are no write commands because the
library does not author history. Failures are mapped from :attr:`aiogit.errors.AiogitError.kind` to an exit
code, so a script can tell a timeout from a missing repository without parsing prose.

Progress goes to stderr, results to stdout, so ``aiogit ls-remote URL | sort`` stays clean.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import pathlib
import shutil
import subprocess
import sys
import time
from collections.abc import Sequence
from typing import TextIO

from . import __version__, ops
from .core.objects.format import read_object_format
from .core.repository.boundedread import (
    MAX_PACKED_REFS_BYTES,
    MAX_REF_FILE_BYTES,
    MAX_SHALLOW_BYTES,
    read_bounded_text,
)
from .core.repository.checkout import ObjectExtractor, WorkingDirectoryChecker
from .core.transport.guarded import HttpPolicy
from .errors import AiogitError, CorruptDataError, NotARepositoryError
from .progress import PHASE_DONE, Progress

EXIT_OK = 0
EXIT_ERROR = 1  # an AiogitError with no more specific code
EXIT_USAGE = 2  # argparse's own code for a bad command line
EXIT_CONFIGURATION = 3
EXIT_TRANSPORT = 4
EXIT_NOT_FOUND = 5
EXIT_SERVER = 6
EXIT_PROTOCOL = 7
EXIT_FILTER_UNSUPPORTED = 8
EXIT_SIZE_LIMIT = 9
EXIT_LOCAL = 10  # the local repository is missing or unreadable
EXIT_VERIFY_FAILED = 11
EXIT_NO_GIT = 12  # verify needs the real git binary and it is not on PATH
EXIT_PARTIAL = 13  # clone-many: some repositories failed

_EXIT_BY_KIND: dict[str, int] = {
    "configuration": EXIT_CONFIGURATION,
    "unsupported-scheme": EXIT_CONFIGURATION,
    "transport": EXIT_TRANSPORT,
    "connection": EXIT_TRANSPORT,
    "timeout": EXIT_TRANSPORT,
    "not-found": EXIT_NOT_FOUND,
    "server": EXIT_SERVER,
    "server-error": EXIT_SERVER,
    "protocol": EXIT_PROTOCOL,
    "fetch": EXIT_PROTOCOL,
    "empty-pack": EXIT_PROTOCOL,
    "thin-pack": EXIT_PROTOCOL,
    "filter-unsupported": EXIT_FILTER_UNSUPPORTED,
    "size-limit": EXIT_SIZE_LIMIT,
    "not-a-repository": EXIT_LOCAL,
    "local-repository": EXIT_LOCAL,
    "object-not-found": EXIT_LOCAL,
    "commit-not-found": EXIT_LOCAL,
    "corrupt-data": EXIT_LOCAL,
    "worktree-conflict": EXIT_LOCAL,
}

#: A hint printed under an error, because the message alone does not say what to do next.
_HINT_BY_KIND: dict[str, str] = {
    "filter-unsupported": "the server ignores partial-clone filters; pass --no-require-filter to accept the full pack",
    "size-limit": "raise --max-bytes or --max-inflated-bytes, or clone with --depth 1 / --filter blob:none to transfer less",
    "timeout": "raise --timeout; the default is per call, not per clone",
    "not-found": "the repository is missing or private; set GH_TOKEN or pass --token",
    "unsupported-scheme": "only http:// and https:// URLs are supported",
    "worktree-conflict": "commit, move or delete the named paths, or fetch with --no-checkout",
}


def exit_code_for(exc: AiogitError) -> int:
    """The exit code for ``exc``, by its ``kind``; unknown kinds are a plain failure."""
    return _EXIT_BY_KIND.get(exc.kind, EXIT_ERROR)


def _report(exc: AiogitError, err: TextIO) -> int:
    print(f"aiogit: error: {exc}", file=err)
    hint = _HINT_BY_KIND.get(exc.kind)
    if hint:
        print(f"aiogit: hint: {hint}", file=err)
    return exit_code_for(exc)


class _ProgressPrinter:
    """Prints progress events to a stream, at most a few times a second.

    On a terminal a line is rewritten in place; otherwise one line per phase change, so a log file is not
    flooded with a line per 8 KiB packet.
    """

    def __init__(self, stream: TextIO, interval: float = 0.25) -> None:
        self.stream = stream
        self.interval = interval
        self.tty = stream.isatty()
        self._last = 0.0
        self._phase = ""
        self._open_line = False

    def __call__(self, event: Progress) -> None:
        now = time.monotonic()
        changed = event.phase != self._phase
        if not changed and event.phase != PHASE_DONE and now - self._last < self.interval:
            return
        self._last = now
        self._phase = event.phase
        text = f"{event.phase}: {event.detail} ({event.bytes_downloaded:,} bytes total)"
        if self.tty:
            self.stream.write("\r\x1b[K" + text)
            self._open_line = True
        elif changed:
            self.stream.write(text + "\n")
        self.stream.flush()

    def finish(self) -> None:
        if self._open_line:
            self.stream.write("\n")
            self.stream.flush()
            self._open_line = False


def _make_printer(args: argparse.Namespace, err: TextIO) -> _ProgressPrinter | None:
    if args.quiet:
        return None
    return _ProgressPrinter(err)


def _add_network_options(p: argparse.ArgumentParser, *, timeout: int) -> None:
    p.add_argument("--timeout", type=int, default=timeout, help=f"seconds (default {timeout})")
    p.add_argument("--token", help="access token for a private repository (default: auto-resolve)")
    p.add_argument(
        "--no-auto-token",
        action="store_true",
        help="do not look for a token in the environment, gh or the keyring",
    )


def _non_negative_int(text: str) -> int:
    try:
        value = int(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"{text!r} is not a whole number") from None
    if value < 0:
        raise argparse.ArgumentTypeError("must not be negative")
    return value


def _non_negative_float(text: str) -> float:
    try:
        value = float(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"{text!r} is not a number") from None
    if not value >= 0:
        raise argparse.ArgumentTypeError("must not be negative")
    return value


def _add_limit_options(p: argparse.ArgumentParser, *, packs: bool = True) -> None:
    """The opt-in limits of every network command beyond ``--max-bytes``; each is off (the library default) unless given.

    ``packs=False`` leaves out ``--max-inflated-bytes`` for a command that receives no pack (``ls-remote``).
    """
    if packs:
        p.add_argument(
            "--max-inflated-bytes",
            type=_non_negative_int,
            metavar="N",
            help="refuse a pack that inflates to, or whose deltas reconstruct, more than N bytes (default: no limit)",
        )
    p.add_argument(
        "--max-redirects",
        type=_non_negative_int,
        metavar="N",
        help="follow at most N redirects per request (default 5)",
    )
    p.add_argument(
        "--allow-cross-host-redirects",
        action="store_true",
        help="follow a redirect to another host or port (the token is still never sent there)",
    )
    p.add_argument(
        "--read-timeout",
        type=_non_negative_float,
        metavar="SECONDS",
        help="give up when the connection is silent this long (default: only the total --timeout)",
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="aiogit",
        description="Async git over the wire protocols. Read-only: it fetches and materialises, "
        "it does not commit or push.",
    )
    parser.add_argument("--version", action="version", version=f"aiogit {__version__}")
    sub = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")

    p = sub.add_parser("ls-remote", help="list the refs a remote advertises")
    p.add_argument("url")
    p.add_argument(
        "--max-bytes",
        type=_non_negative_int,
        metavar="N",
        help="refuse an advertisement of more than N bytes of ref lines (default 256 MiB)",
    )
    p.add_argument(
        "--max-refs",
        type=_non_negative_int,
        metavar="N",
        help="refuse an advertisement of more than N refs (default 1,000,000)",
    )
    p.add_argument(
        "--max-line-bytes",
        type=_non_negative_int,
        metavar="N",
        help="refuse a ref line longer than N bytes (default 16 KiB)",
    )
    _add_limit_options(p, packs=False)
    _add_network_options(p, timeout=60)

    p = sub.add_parser("clone", help="clone a repository (full, shallow or filtered)")
    p.add_argument("url")
    p.add_argument("dest", nargs="?", help="directory to clone into (default: name from the URL)")
    p.add_argument("--depth", type=int, metavar="N", help="shallow history of N commits")
    p.add_argument("--filter", dest="filter_spec", metavar="SPEC", help="e.g. blob:none")
    p.add_argument(
        "--no-checkout", action="store_true", help="fetch objects, write no working tree"
    )
    p.add_argument(
        "--max-bytes",
        type=int,
        metavar="N",
        help="abort once more than N pack bytes have arrived",
    )
    p.add_argument(
        "--no-require-filter",
        action="store_true",
        help="accept the full pack when the server does not advertise filter support",
    )
    p.add_argument(
        "--remote-name",
        default="origin",
        metavar="NAME",
        help="record remote-tracking branches under refs/remotes/NAME (default origin)",
    )
    p.add_argument(
        "--branch",
        action="append",
        dest="branches",
        metavar="NAME",
        help="fetch this branch (a name or glob such as 'release/*', or '*' for all; repeatable); "
        "default: the remote HEAD only",
    )
    p.add_argument(
        "--tags",
        action="store_true",
        help="also fetch every tag (annotated tags with their tag objects)",
    )
    p.add_argument("-q", "--quiet", action="store_true", help="no progress output")
    _add_limit_options(p)
    _add_network_options(p, timeout=300)

    p = sub.add_parser(
        "fetch",
        help="fetch the remote HEAD (or chosen branches and tags) into an existing repository",
    )
    p.add_argument("url")
    p.add_argument("dest", nargs="?", default=".", help="the repository (default: .)")
    p.add_argument("--depth", type=int, metavar="N", help="shallow history of N commits")
    p.add_argument(
        "--no-checkout", action="store_true", help="fetch objects, write no working tree"
    )
    p.add_argument(
        "--max-bytes",
        type=int,
        metavar="N",
        help="abort once more than N pack bytes have arrived",
    )
    p.add_argument(
        "--no-require-filter",
        action="store_true",
        help="accept the full pack when the server does not advertise filter support",
    )
    p.add_argument(
        "--remote-name",
        default="origin",
        metavar="NAME",
        help="record remote-tracking branches under refs/remotes/NAME (default origin)",
    )
    p.add_argument(
        "--branch",
        action="append",
        dest="branches",
        metavar="NAME",
        help="fetch this branch (a name or glob such as 'release/*', or '*' for all; repeatable); "
        "default: the remote HEAD only",
    )
    p.add_argument(
        "--tags",
        action="store_true",
        help="also fetch every tag (annotated tags with their tag objects)",
    )
    p.add_argument(
        "--prune",
        action="store_true",
        help="remove remote-tracking branches (and, with --tags, tags fetched earlier) the server no longer has",
    )
    p.add_argument("-q", "--quiet", action="store_true", help="no progress output")
    _add_limit_options(p)
    _add_network_options(p, timeout=300)

    p = sub.add_parser("clone-many", help="shallow-clone every URL listed in a file")
    p.add_argument("file", help="one URL per line; blank lines and # comments are ignored")
    p.add_argument(
        "--dest", required=True, help="directory that receives one subdirectory per repo"
    )
    p.add_argument("--depth", type=int, default=1, metavar="N", help="history depth (default 1)")
    p.add_argument("--concurrency", type=int, default=5, help="parallel clones (default 5)")
    p.add_argument("--timeout", type=int, default=300, help="seconds per clone (default 300)")
    p.add_argument(
        "--max-bytes",
        type=int,
        metavar="N",
        help="abort once more than N pack bytes have arrived",
    )
    p.add_argument(
        "--no-require-filter",
        action="store_true",
        help="accept the full pack when the server does not advertise filter support",
    )
    _add_limit_options(p)

    p = sub.add_parser("info", help="describe a local repository")
    p.add_argument("repo", nargs="?", default=".", help="repository or .git directory (default: .)")

    p = sub.add_parser("verify", help="ask the real git binary whether a repository is sound")
    p.add_argument("repo", nargs="?", default=".", help="repository (default: .)")
    p.add_argument("--sample", type=int, default=200, help="tracked files to hash (default 200)")
    return parser


def _auth(args: argparse.Namespace) -> dict[str, object]:
    return {"token": args.token, "auto_resolve_token": not args.no_auto_token}


def _policy(args: argparse.Namespace) -> HttpPolicy | None:
    """The :class:`HttpPolicy` the redirect and read-timeout flags ask for, or ``None`` for the library default."""
    policy: HttpPolicy | None = None
    if (
        args.max_redirects is not None
        or args.allow_cross_host_redirects
        or args.read_timeout is not None
    ):
        base = HttpPolicy()
        policy = HttpPolicy(
            max_redirects=base.max_redirects if args.max_redirects is None else args.max_redirects,
            allow_cross_host_redirects=args.allow_cross_host_redirects,
            read_timeout=args.read_timeout,
        )
    return policy


def _limits(args: argparse.Namespace) -> dict[str, object]:
    """``max_inflated_bytes`` and ``policy`` for a pack-fetching command; a flag not given keeps the library default."""
    return {"max_inflated_bytes": args.max_inflated_bytes, "policy": _policy(args)}


def _ls_limits(args: argparse.Namespace) -> dict[str, object]:
    """The advertisement bounds and ``policy`` for ``ls-remote``; a flag not given keeps the library default."""
    chosen: dict[str, object] = {}
    policy = _policy(args)
    if policy is not None:
        chosen["policy"] = policy
    for flag, name in (
        ("max_bytes", "max_response_bytes"),
        ("max_refs", "max_refs"),
        ("max_line_bytes", "max_line_bytes"),
    ):
        if getattr(args, flag) is not None:
            chosen[name] = getattr(args, flag)
    return chosen


def _default_dest(url: str) -> pathlib.Path:
    name = url.rstrip("/").rsplit("/", 1)[-1].removesuffix(".git")
    return pathlib.Path(name or "repository")


# ----------------------------------------------------------------------
# Commands. Each returns an exit code and never lets an AiogitError escape.
# ----------------------------------------------------------------------


async def _cmd_ls_remote(args: argparse.Namespace, out: TextIO, err: TextIO) -> int:
    try:
        refs = await ops.ls_remote_or_raise(
            args.url,
            args.timeout,
            **_auth(args),  # type: ignore[arg-type]
            **_ls_limits(args),  # type: ignore[arg-type]
        )
    except AiogitError as exc:
        return _report(exc, err)
    for name in sorted(refs, key=lambda n: (n != "HEAD", n)):
        print(f"{refs[name]}\t{name}", file=out)
    return EXIT_OK


async def _cmd_clone(args: argparse.Namespace, out: TextIO, err: TextIO) -> int:
    dest = pathlib.Path(args.dest) if args.dest else _default_dest(args.url)
    printer = _make_printer(args, err)
    try:
        result = await ops.clone_or_raise(
            args.url,
            dest,
            timeout=args.timeout,
            depth=args.depth,
            filter_spec=args.filter_spec,
            checkout=not args.no_checkout,
            on_progress=printer,
            max_bytes=args.max_bytes,
            require_filter=not args.no_require_filter,
            remote_name=args.remote_name,
            branches=args.branches,
            tags=args.tags,
            **_limits(args),  # type: ignore[arg-type]
            **_auth(args),  # type: ignore[arg-type]
        )
    except AiogitError as exc:
        if printer:
            printer.finish()
        return _report(exc, err)
    if printer:
        printer.finish()
    print(
        f"cloned {args.url} into {dest}: commit {result.commit_oid}, "
        f"{result.object_count} objects, {result.pack_size:,} pack bytes",
        file=out,
    )
    return EXIT_OK


async def _cmd_fetch(args: argparse.Namespace, out: TextIO, err: TextIO) -> int:
    dest = pathlib.Path(args.dest)
    printer = _make_printer(args, err)
    try:
        result = await ops.fetch_or_raise(
            args.url,
            dest,
            timeout=args.timeout,
            depth=args.depth,
            checkout=not args.no_checkout,
            on_progress=printer,
            max_bytes=args.max_bytes,
            require_filter=not args.no_require_filter,
            remote_name=args.remote_name,
            branches=args.branches,
            tags=args.tags,
            prune=args.prune,
            **_limits(args),  # type: ignore[arg-type]
            **_auth(args),  # type: ignore[arg-type]
        )
    except AiogitError as exc:
        if printer:
            printer.finish()
        return _report(exc, err)
    if printer:
        printer.finish()
    if result.up_to_date:
        print(f"{args.url} is already up to date: commit {result.commit_oid}", file=out)
    else:
        print(
            f"fetched {args.url} into {dest}: commit {result.commit_oid}, "
            f"{result.pack_size:,} pack bytes",
            file=out,
        )
    for ref in result.pruned:
        print(f"pruned {ref}", file=out)
    return EXIT_OK


# The URL file of ``clone-many``: a line per repository. 16 MiB and 100,000 URLs are far past any list a person
# writes; a file over either is not read (or not used) and is :class:`CorruptDataError`.
MAX_URL_FILE_BYTES = 16 * 1024**2
MAX_URL_FILE_URLS = 100_000


def _read_urls(path: pathlib.Path) -> list[str]:
    urls = []
    for line in read_bounded_text(path, MAX_URL_FILE_BYTES).splitlines():
        line = line.split("#", 1)[0].strip()
        if line:
            urls.append(line)
            if len(urls) > MAX_URL_FILE_URLS:
                raise CorruptDataError(
                    f"{path.name} lists more than the {MAX_URL_FILE_URLS} URLs clone-many accepts. "
                    "hint: split the file and run clone-many on each part"
                )
    return urls


async def _cmd_clone_many(args: argparse.Namespace, out: TextIO, err: TextIO) -> int:
    try:
        urls = _read_urls(pathlib.Path(args.file))
    except OSError as exc:
        print(f"aiogit: error: cannot read {args.file}: {exc.strerror or exc}", file=err)
        return EXIT_USAGE
    except AiogitError as exc:
        return _report(exc, err)
    if not urls:
        print(f"aiogit: error: no URLs in {args.file}", file=err)
        return EXIT_USAGE
    if args.concurrency < 1:
        print("aiogit: error: --concurrency must be at least 1", file=err)
        return EXIT_USAGE
    results = await ops.parallel_clone(
        urls,
        pathlib.Path(args.dest),
        concurrency=args.concurrency,
        depth=args.depth,
        timeout=args.timeout,
        max_bytes=args.max_bytes,
        require_filter=not args.no_require_filter,
        **_limits(args),  # type: ignore[arg-type]
    )
    failed = 0
    for url in urls:
        result = results.get(url)
        if result is not None and result.success:
            print(f"ok\t{url}\t{result.commit_oid}", file=out)
        else:
            failed += 1
            kind = result.error_kind if result else "error"
            reason = result.error if result else "clone did not complete"
            print(f"FAIL\t{url}\t{kind}\t{reason}", file=out)
    print(f"{len(urls) - failed} of {len(urls)} cloned", file=err)
    return EXIT_PARTIAL if failed else EXIT_OK


def _git_dir_of(repo: str) -> pathlib.Path:
    path = pathlib.Path(repo)
    for candidate in (path / ".git", path):
        if (candidate / "HEAD").is_file() and (candidate / "objects").is_dir():
            return candidate
    raise NotARepositoryError(f"no git repository at {path}")


def _packed_ref(git_dir: pathlib.Path, name: str) -> str | None:
    """Look ``name`` up in ``packed-refs``, where ``git gc`` moves refs that were loose files."""
    packed = git_dir / "packed-refs"
    if not packed.is_file():
        return None
    for line in read_bounded_text(packed, MAX_PACKED_REFS_BYTES).splitlines():
        oid, _, ref = line.partition(" ")
        if ref == name and not line.startswith(("#", "^")):
            return oid
    return None


async def _cmd_info(args: argparse.Namespace, out: TextIO, err: TextIO) -> int:
    try:
        return await _describe(args, out)
    except AiogitError as exc:
        return _report(exc, err)


async def _describe(args: argparse.Namespace, out: TextIO) -> int:
    git_dir = _git_dir_of(args.repo)
    head_text = read_bounded_text(git_dir / "HEAD", MAX_REF_FILE_BYTES).strip()
    branch = head_text.removeprefix("ref: refs/heads/") if head_text.startswith("ref: ") else None
    commit = await WorkingDirectoryChecker(git_dir).get_current_commit()
    if commit is None and branch is not None:
        commit = _packed_ref(git_dir, f"refs/heads/{branch}")
    packs = sorted((git_dir / "objects" / "pack").glob("*.pack"))
    extractor = ObjectExtractor(git_dir)
    objects = await extractor.count_pack_objects() + len(extractor.loose_oids())
    shallow_file = git_dir / "shallow"
    shallow = (
        read_bounded_text(shallow_file, MAX_SHALLOW_BYTES).split() if shallow_file.is_file() else []
    )
    print(f"git dir:  {git_dir}", file=out)
    print(f"branch:   {branch or '(detached)'}", file=out)
    print(f"commit:   {commit or '(none)'}", file=out)
    print(f"objects:  {objects}", file=out)
    print(f"packs:    {len(packs)} ({sum(p.stat().st_size for p in packs):,} bytes)", file=out)
    print(
        f"shallow:  {'yes, ' + str(len(shallow)) + ' boundary commits' if shallow else 'no'}",
        file=out,
    )
    return EXIT_OK


def _git(args: Sequence[str], cwd: pathlib.Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args], cwd=cwd, capture_output=True, text=True, encoding="utf-8", errors="replace"
    )


def _cmd_verify_sync(args: argparse.Namespace, out: TextIO, err: TextIO) -> int:
    try:
        git_dir = _git_dir_of(args.repo)
    except AiogitError as exc:
        return _report(exc, err)
    if shutil.which("git") is None:
        print(
            "aiogit: error: verify compares against the real git binary, which is not on PATH",
            file=err,
        )
        return EXIT_NO_GIT
    root = git_dir.parent if git_dir.name == ".git" else git_dir
    failures: list[str] = []

    fsck = _git(["fsck"], root)
    lines = ((fsck.stdout or "") + (fsck.stderr or "")).splitlines()
    corrupt = [ln for ln in lines if ln.startswith("error:")]
    missing = [ln for ln in lines if ln.startswith("missing ")]
    print(
        f"fsck:    exit={fsck.returncode} corrupt={len(corrupt)} missing={len(missing)}", file=out
    )
    if fsck.returncode != 0 or corrupt or missing:
        failures.append(
            f"git fsck reported {len(corrupt)} corrupt and {len(missing)} missing objects"
        )

    status = _git(["status", "--porcelain"], root)
    changes = len(status.stdout.splitlines())
    print(f"status:  exit={status.returncode} changes={changes}", file=out)
    if status.returncode != 0:
        failures.append("git status failed")

    tracked = _git(["ls-files"], root).stdout.splitlines()
    step = max(1, len(tracked) // max(args.sample, 1))
    sample = tracked[::step][: args.sample]
    absent = mismatched = 0
    for name in sample:
        path = root / name
        if not path.is_file():
            absent += 1
            continue
        body = path.read_bytes()
        oid = hashlib.new(
            read_object_format(git_dir), b"blob %d\x00" % len(body) + body
        ).hexdigest()
        if _git(["cat-file", "-e", oid], root).returncode != 0:
            mismatched += 1
    print(
        f"files:   tracked={len(tracked)} sampled={len(sample)} absent={absent} mismatched={mismatched}",
        file=out,
    )
    if absent or mismatched:
        failures.append("working tree does not match the object database")

    log = _git(["log", "--oneline", "-n", "1"], root)
    print(f"history: exit={log.returncode} {log.stdout.strip()[:70]}", file=out)
    if log.returncode != 0:
        failures.append("git log failed")

    if failures:
        for failure in failures:
            print(f"FAIL: {failure}", file=out)
        return EXIT_VERIFY_FAILED
    print("OK: every check passed", file=out)
    return EXIT_OK


async def _cmd_verify(args: argparse.Namespace, out: TextIO, err: TextIO) -> int:
    return await asyncio.to_thread(_cmd_verify_sync, args, out, err)


_COMMANDS = {
    "ls-remote": _cmd_ls_remote,
    "clone": _cmd_clone,
    "fetch": _cmd_fetch,
    "clone-many": _cmd_clone_many,
    "info": _cmd_info,
    "verify": _cmd_verify,
}


async def run(
    argv: Sequence[str] | None = None, out: TextIO | None = None, err: TextIO | None = None
) -> int:
    """Run one command and return its exit code. ``main`` is this inside ``asyncio.run``."""
    args = build_parser().parse_args(argv)
    return await _COMMANDS[args.command](args, out or sys.stdout, err or sys.stderr)


def main(argv: Sequence[str] | None = None) -> int:
    try:
        return asyncio.run(run(argv))
    except KeyboardInterrupt:
        print("aiogit: interrupted", file=sys.stderr)
        return 130


if __name__ == "__main__":
    sys.exit(main())
