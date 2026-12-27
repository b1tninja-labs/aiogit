"""High-level git operations, spoken over the wire protocols directly.

No ``git`` subprocess is involved anywhere:

* ref discovery   -> ``info/refs`` (HTTP smart protocol)
* object download -> ``git-upload-pack`` (protocol v2)
* pack handling   -> :mod:`aiogit.fetch` / :mod:`aiogit.pack`
* working tree    -> :mod:`aiogit.checkout`

These functions were previously prefixed ``native_``, to distinguish them from
a subprocess-based implementation that no longer exists.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import pathlib
from collections.abc import Sequence
from dataclasses import dataclass, field
from urllib.parse import urlparse

import asyncio_http

from .auth.credentials import CredentialManager
from .core.objects.format import check_format, read_object_format, require_same_format
from .core.protocol.upload_pack import (
    DEFAULT_MAX_LS_REFS,
    DEFAULT_MAX_LS_REFS_BYTES,
    DEFAULT_MAX_PACK_BYTES,
    DEFAULT_MAX_REF_LINE_BYTES,
    GitProtocolV2Client,
)
from .core.repository.atomic import (
    atomic_write_bytes,
    locked_write_bytes,
    ref_lock,
    sweep_stale_temps,
)
from .core.repository.boundedread import MAX_TAG_RECORD_BYTES, read_bounded_text
from .core.repository.bundle_apply import _complete_thin_pack
from .core.repository.checkout import ObjectExtractor
from .core.repository.fetch import (
    DEFAULT_MAX_INFLATED_BYTES,
    NativePackStore,
    missing_delta_bases,
    store_loose_objects,
)
from .core.repository.graph import CommitGraph, read_shallow
from .core.repository.incremental import (
    branch_patterns,
    check_remote_name,
    collect_haves,
    current_branch,
    holds_tip,
    ref_prefixes,
    remote_branch_for,
    select_remote_refs,
    update_shallow,
)
from .core.repository.refs import delete_ref, list_refs
from .core.repository.streamfetch import (
    fetch_and_save_pack_set,
    header_count,
    install,
    iter_blob_packs,
    request_pack,
    spool_threshold,
)
from .core.transport.guarded import HttpPolicy
from .core.transport.http import GitHTTPClient
from .errors import (
    AiogitError,
    CommitNotFoundError,
    CorruptDataError,
    EmptyPackError,
    FetchError,
    NotARepositoryError,
    ObjectNotFoundError,
    ServerError,
    ThinPackError,
    UnsupportedSchemeError,
    translate,
)
from .progress import (
    PHASE_FILL,
    ProgressCallback,
    ProgressTracker,
)

# small fill packs are written as loose objects together, up to about this many bytes at a time
_LOOSE_BATCH_BYTES = 16 * 1024**2


@dataclass
class NativeGitResult:
    """Result of a git operation.

    Kept under its original name for compatibility; the ``Native`` prefix is
    vestigial, as is the ``native_`` prefix on the functions that return it.

    On failure, :attr`error` holds the message of the :class`AiogitError` that
    was caught and :attr`error_kind` its :attr`AiogitError.kind` -- a short
    stable string such as ``"timeout"`` or ``"not-found"``. That lets a caller,
    or a CLI, branch on the cause without parsing prose. The exception itself is
    kept on :attr`error_cause` for anyone who needs the traceback.

    The result-object form exists so batch callers do not have to wrap every
    call in ``try``. Use the ``_or_raise`` variants when you would rather have
    the exception.
    """

    success: bool
    output: str
    error: str
    returncode: int
    # Populated on success for clone/fetch/checkout operations.
    commit_oid: str = ""
    pack_size: int = 0
    object_count: int = 0
    # Populated on failure. ``error_kind`` is a stable short string; see the
    # ``kind`` attribute on :class`aiogit.errors.AiogitError`.
    error_kind: str = ""
    error_cause: AiogitError | None = None
    # Set by fetch when the repository already held everything the remote's HEAD reaches: nothing was
    # downloaded and no working tree file was touched.
    up_to_date: bool = False
    # Set by clone and fetch: every ref that was written or moved, as ``{ref name: new oid}`` (remote-tracking
    # branches and tags; the local branch too when a clone or a fast-forward moved it).
    refs_updated: dict[str, str] = field(default_factory=dict)
    # Set by fetch: tags that were not moved because the repository already has that name at another object
    # (a tag is never overwritten), as ``{ref name: oid the remote has}``.
    refs_rejected: dict[str, str] = field(default_factory=dict)
    # Set by clone and fetch when ``prune`` was asked for: the refs that were removed because the remote no
    # longer has them (``refs/remotes/<remote_name>/<branch>``, and with ``tags`` the tags that came from it).
    pruned: list[str] = field(default_factory=list)

    def raise_for_error(self) -> None:
        """Re-raise the caught exception, if there was one.

        Bridges the two styles: catch :class:`AiogitError` around a call that
        returns a result object.
        """
        if self.error_cause is not None:
            raise self.error_cause


def _failure(exc: BaseException, url: str | None = None) -> NativeGitResult:
    """Build a failed result from any exception, keeping its cause.

    Non-aiogit exceptions are translated first, so ``error`` is never the empty
    string. A bare ``asyncio.TimeoutError`` str()s to nothing, which is how a
    timed-out clone once reported ``error=''`` with no explanation.
    """
    if isinstance(exc, AiogitError):
        err = exc
        if url and not err.url:
            err.url = url
    else:
        err = translate(exc, url=url)

    return NativeGitResult(
        success=False,
        output="",
        error=str(err),
        returncode=1,
        error_kind=err.kind,
        error_cause=err,
    )


async def ls_remote(
    repo_url: str,
    timeout: int = 60,
    *,
    policy: HttpPolicy | None = None,
    credentials: CredentialManager | None = None,
    max_refs: int | None = DEFAULT_MAX_LS_REFS,
    max_response_bytes: int | None = DEFAULT_MAX_LS_REFS_BYTES,
    max_line_bytes: int | None = DEFAULT_MAX_REF_LINE_BYTES,
) -> dict[str, str]:
    """List remote refs over the HTTP smart protocol.

    Args:
        repo_url: Repository URL (``https://`` or ``http://``).
        timeout: Total timeout in seconds.
        policy: Redirect, decompression and read-timeout limits (:class:`HttpPolicy`); the defaults refuse a
            redirect to another host.
        credentials: The :class:`CredentialManager` that resolves the token; a default one when omitted.
        max_refs, max_response_bytes, max_line_bytes: Bounds on the advertisement, as for
            :func:`ls_remote_or_raise`.

    Returns:
        Mapping of ref name to object ID.

    Never raises for a remote-side problem: an unreachable host, an unsupported
    scheme and a missing repository all yield ``{}``, because batch scanning
    wants to skip a bad URL rather than abort. That also means ``{}`` is
    ambiguous, so use :func:`ls_remote_or_raise` when the caller needs to know
    *why*.
    """
    try:
        return await ls_remote_or_raise(
            repo_url,
            timeout=timeout,
            policy=policy,
            credentials=credentials,
            max_refs=max_refs,
            max_response_bytes=max_response_bytes,
            max_line_bytes=max_line_bytes,
        )
    except AiogitError:
        return {}


async def ls_remote_or_raise(
    repo_url: str,
    timeout: int = 60,
    *,
    token: str | None = None,
    auto_resolve_token: bool = True,
    policy: HttpPolicy | None = None,
    credentials: CredentialManager | None = None,
    max_refs: int | None = DEFAULT_MAX_LS_REFS,
    max_response_bytes: int | None = DEFAULT_MAX_LS_REFS_BYTES,
    max_line_bytes: int | None = DEFAULT_MAX_REF_LINE_BYTES,
) -> dict[str, str]:
    """Like :func:`ls_remote`, but raises :class:`AiogitError` on failure.

    Args:
        repo_url: Repository URL (``https://`` or ``http://``).
        timeout: Total timeout in seconds.
        token: Optional GitHub personal access token for private repositories.
            When provided, sent in ``Authorization``: as a Basic password to github.com, else as ``Bearer``.
        auto_resolve_token: If True (default), automatically resolve a token
            from available sources (env vars, gh CLI, keyring) when token is None.
        policy: Redirect, decompression and read-timeout limits (:class:`HttpPolicy`).
        credentials: The :class:`CredentialManager` that resolves the token (so a custom
            :class:`CredentialConfig` applies); a default one when omitted. Not consulted when ``token`` is given.
        max_refs: The most refs the advertisement may hold (default 1,000,000); ``None`` lifts it.
        max_response_bytes: The most bytes of ref lines in all (default 256 MiB); ``None`` lifts it.
        max_line_bytes: The longest single ref line (default 16 KiB); ``None`` lifts it.
            :class:`SizeLimitError` past any of them, while reading.

    Raises:
        UnsupportedSchemeError: The scheme is not http or https.
        AiogitError: The host was unreachable, timed out, or the repository is
            not available.
    """
    parsed = urlparse(repo_url)
    if parsed.scheme not in ("http", "https"):
        raise UnsupportedSchemeError(
            f"scheme {parsed.scheme!r} is not supported; only http and https",
            url=repo_url,
        )

    # Auto-resolve token if not provided and auto-resolution is enabled
    token = _resolve_token(repo_url, token, auto_resolve_token, credentials)

    try:
        client = GitHTTPClient(repo_url, timeout, token=token, policy=policy)
        return await client.ls_refs(
            max_refs=max_refs, max_response_bytes=max_response_bytes, max_line_bytes=max_line_bytes
        )
    except AiogitError as exc:
        if not exc.url:
            exc.url = repo_url
        raise
    except Exception as exc:
        # http_client still raises bare RuntimeError for a non-200; translate
        # so callers see the hierarchy rather than an library-shaped surprise.
        raise translate(exc, url=repo_url) from exc


def _resolve_token(
    repo_url: str,
    token: str | None,
    auto_resolve_token: bool,
    credentials: CredentialManager | None = None,
) -> str | None:
    """The token every request of one operation carries: the explicit one, else the resolved one.

    Resolved once, so that discovery, the pack requests and the fill rounds cannot disagree about whether
    (or as whom) they are authenticated. The token is only ever sent to the host of ``repo_url``. An explicit
    ``token`` never touches a credential source (no ``gh`` is spawned); ``credentials`` replaces the default
    manager, and with it the configured sources, for the one lookup.
    """
    if token is None and auto_resolve_token:
        return (credentials or CredentialManager()).get_token_for_url(repo_url)
    return token


async def _init_repo_layout(
    dest: pathlib.Path,
    repo_url: str,
    remote_name: str = "origin",
    *,
    object_format: str = "sha1",
) -> pathlib.Path:
    """Create the directory structure of a git repository.

    ``object_format`` is the hash algorithm of the remote's repository. A ``sha256`` repository is recorded
    as git records it: ``core.repositoryformatversion = 1`` and ``extensions.objectformat = sha256``.
    """
    check_format(object_format)
    dest.mkdir(parents=True, exist_ok=True)
    git_dir = dest / ".git"
    sweep_stale_temps(git_dir)  # what a killed earlier run left, if dest already held a repository
    git_dir.mkdir(exist_ok=True)

    (git_dir / "objects" / "pack").mkdir(parents=True, exist_ok=True)
    (git_dir / "objects" / "info").mkdir(parents=True, exist_ok=True)
    (git_dir / "refs" / "heads").mkdir(parents=True, exist_ok=True)
    (git_dir / "refs" / "tags").mkdir(parents=True, exist_ok=True)
    (git_dir / "refs" / "remotes" / remote_name).mkdir(parents=True, exist_ok=True)

    # filemode reflects what the filesystem can actually represent. On Windows
    # there is no executable bit, so claiming true makes git report every
    # 100755 file as modified even though the content matches exactly.
    filemode = "false" if os.name == "nt" else "true"

    sha256 = object_format == "sha256"
    locked_write_bytes(
        git_dir / "config",
        (
            "[core]\n"
            f"\trepositoryformatversion = {1 if sha256 else 0}\n"
            f"\tfilemode = {filemode}\n"
            "\tbare = false\n"
            "\tlogallrefupdates = true\n"
            "\tsymlinks = false\n"
            f'[remote "{remote_name}"]\n'
            f"\turl = {repo_url}\n"
            f"\tfetch = +refs/heads/*:refs/remotes/{remote_name}/*\n"
            + ("[extensions]\n\tobjectformat = sha256\n" if sha256 else "")
        ).encode(),
    )
    _write_ref(git_dir / "HEAD", "ref: refs/heads/master")

    return git_dir


def _write_ref(path: pathlib.Path, value: str) -> None:
    """Write a git ref file: the value plus exactly one trailing LF.

    Written as bytes so that no platform translates the newline, and using
    a parent-directory mkdir so that refs/remotes/origin/<branch> works.
    """
    locked_write_bytes(path, value.encode("ascii") + b"\n")


def _pick_branch(refs: dict[str, str]) -> tuple[str, str]:
    """Choose a branch and its OID, preferring main/master over HEAD."""
    for candidate in ("refs/heads/main", "refs/heads/master"):
        if candidate in refs:
            return candidate.rsplit("/", 1)[-1], refs[candidate]

    head = refs.get("HEAD")
    if head:
        return "master", head

    return "", ""


async def _fill_missing_and_checkout(
    repo_url: str,
    git_dir: pathlib.Path,
    commit_oid: str,
    dest: pathlib.Path,
    packs: list[bytes] | None,
    timeout: int,
    filter_spec: str | None = None,
    rounds: int = 6,
    progress: ProgressTracker | None = None,
    max_bytes: int | None = None,
    require_filter: bool = True,
    session: asyncio_http.Session | None = None,
    client: GitProtocolV2Client | None = None,
    token: str | None = None,
    saved: bool = False,
    max_pack_bytes: int | None = DEFAULT_MAX_PACK_BYTES,
    max_inflated_bytes: int | None = DEFAULT_MAX_INFLATED_BYTES,
    policy: HttpPolicy | None = None,
) -> int:
    """Check out a commit, fetching any objects the server never sent.

    ``saved`` says ``packs`` are already in the repository (the caller wrote them before any ref). ``packs`` is
    ``None`` when they were too large to be held, which also means they are saved: the checkout reads the
    repository's packs through their indexes, one object at a time, and what the rounds fetch is stored without
    a pack ever being held whole (see :func:`_fill_round`).

    A shallow pack can reference blobs it omits: verified against git/git,
    where 58 blobs were absent from the pack while fetching each by OID
    returned it. Left alone, that silently leaves files missing from the
    working tree.

    Each round checks out what we have, notes what was missing, fetches exactly
    those, and rewrites the whole pack set. Rewriting rather than appending
    matters: several index files that each claim a subset of the objects make
    git report those objects as corrupt, because one index resolves a delta
    another does not.

    ``max_bytes`` is what the fill rounds may still receive, in all (see :func:`clone`); each round's fetch is
    given what the earlier rounds left. With ``client``, every round runs over that client instead: it keeps
    its advertisement (no second ``info/refs`` GET per round) and its byte total, which already counts what
    the first fetch received, so ``max_bytes``, ``max_pack_bytes`` and ``policy`` are not consulted. Without one,
    ``token`` is sent with each round. ``max_inflated_bytes`` bounds what each pack stored here inflates to.

    Returns the number of objects available after the final round.
    """
    spent = 0
    pack_dir = git_dir / "objects" / "pack"
    store = NativePackStore(pack_dir, max_inflated_bytes=max_inflated_bytes)
    if packs is None:
        saved = True
    elif not saved:
        store.save(packs[0], extra_packs=packs[1:])

    if progress is not None:
        progress.checkout_started()

    for round_no in range(1, rounds + 1):
        extractor = ObjectExtractor(git_dir, max_inflated_bytes=max_inflated_bytes)
        await extractor.checkout_commit(commit_oid, dest)

        if not extractor.missing_blobs:
            return await extractor.count_pack_objects()

        if progress is not None:
            progress.emit(
                PHASE_FILL,
                f"round {round_no}: {len(extractor.missing_blobs)} blobs still "
                f"missing after checkout",
                rounds=round_no,
            )

        received, stored = await _fill_round(
            repo_url,
            git_dir,
            store,
            extractor.missing_blobs,
            packs,
            timeout=timeout,
            filter_spec=filter_spec,
            progress=progress,
            max_bytes=None if max_bytes is None else max(max_bytes - spent, 0),
            require_filter=require_filter,
            session=session,
            client=client,
            token=token,
            max_pack_bytes=max_pack_bytes,
            max_inflated_bytes=max_inflated_bytes,
            policy=policy,
        )
        spent += received
        if received == 0 and stored == 0:
            break

    extractor = ObjectExtractor(git_dir, max_inflated_bytes=max_inflated_bytes)
    return await extractor.count_pack_objects()


async def _fill_round(
    repo_url: str,
    git_dir: pathlib.Path,
    store: NativePackStore,
    needed: set[str],
    packs: list[bytes] | None,
    *,
    timeout: int,
    filter_spec: str | None,
    progress: ProgressTracker | None,
    max_bytes: int | None,
    require_filter: bool,
    session: asyncio_http.Session | None,
    client: GitProtocolV2Client | None,
    token: str | None,
    max_pack_bytes: int | None,
    max_inflated_bytes: int | None,
    policy: HttpPolicy | None,
) -> tuple[int, int]:
    """Fetch the objects of ``needed`` the server never sent and store them; ``(bytes received, objects stored)``.

    Each batch of the request comes back as a pack. One that is small (in memory) is written as loose objects, the
    ones that were asked for and only those, as a pack that small has always been: no index of its own, so a repository
    that asks for many blobs does not end up with a pack for every batch. One that is a file is indexed and installed
    as a pack, so a blob fill of gigabytes never holds a pack. ``packs`` are the repository's packs when they were small
    enough to be held (a delta of a small pack may lean on them); ``None`` when they were not.
    """
    if client is None:
        client = GitProtocolV2Client(
            repo_url,
            timeout=timeout,
            progress=progress,
            token=token,
            max_bytes=max_bytes,
            require_filter=require_filter,
            session=session,
            max_pack_bytes=max_pack_bytes,
            policy=policy,
        )
    received = stored = 0
    held: list[bytes] = []
    held_bytes = 0

    def write_held() -> int:
        nonlocal held, held_bytes
        if not held:
            return 0
        count = store_loose_objects(
            git_dir / "objects",
            held,
            only=needed,
            alongside=packs,
            max_inflated_bytes=max_inflated_bytes,
        )
        held, held_bytes = [], 0
        return count

    async for got in iter_blob_packs(
        client,
        needed,
        lambda _oid: False,  # what the checkout could not read is not here
        pack_dir=store.pack_dir,
        filter_spec=filter_spec,
        progress=progress,
    ):
        with got:
            received += got.pack_size
            if got.pack_path is None:
                with got.open() as handle:
                    held.append(handle.read())
                held_bytes += got.pack_size
                if held_bytes > min(spool_threshold(), _LOOSE_BATCH_BYTES):
                    stored += write_held()
            else:
                objects = header_count(got)
                install(store, got)
                stored += objects
    stored += write_held()
    return received, stored


def _clear_pack_dir(git_dir: pathlib.Path) -> None:
    """Remove every pack and index, so a rewrite leaves no stale pairs."""
    pack_dir = git_dir / "objects" / "pack"
    for pattern in ("*.pack", "*.idx"):
        for path in pack_dir.glob(pattern):
            try:
                path.unlink()
            except OSError:
                pass


@dataclass
class _RefPlan:
    """The refs one clone or fetch will write: what to ask for and where each tip lands."""

    wants: list[str]
    branches: dict[str, str]  # remote branch name -> tip
    tags: dict[str, str]  # tag name -> oid the tag ref holds (the tag object when annotated)
    primary_branch: str | None  # the branch the result and the working tree follow
    primary_oid: str


def _prefer_branch(names: Sequence[str]) -> str:
    for candidate in ("main", "master"):
        if candidate in names:
            return candidate
    return min(names)


async def _select_refs(
    client: GitProtocolV2Client, patterns: list[str] | None, tags: bool
) -> tuple[dict[str, str], dict[str, str]]:
    """Ask the remote (``ls-refs`` with ``ref-prefix``) for the branches ``patterns`` name and, if wanted, tags."""
    listing = await client.ls_refs(ref_prefixes(patterns or [], tags))
    return select_remote_refs([(r.name, r.oid) for r in listing], patterns, tags)


def _unique(oids: Sequence[str]) -> list[str]:
    return list(dict.fromkeys(oids))


async def _plan_clone_refs(
    client: GitProtocolV2Client,
    refs: dict[str, str],
    branch: str,
    head_oid: str,
    branches: str | Sequence[str] | None,
    tags: bool,
) -> _RefPlan:
    """The refs a clone writes. With neither ``branches`` nor ``tags`` that is the picked HEAD branch alone."""
    patterns = None if branches is None else branch_patterns(branches)
    if patterns is None and not tags:
        return _RefPlan([head_oid], {branch: head_oid}, {}, branch, head_oid)
    chosen_branches, chosen_tags = await _select_refs(client, patterns, tags)
    if patterns is None:
        chosen_branches = {branch: head_oid, **chosen_branches}
    elif not chosen_branches:
        raise FetchError(
            f"no branch on the remote matches {patterns}. hint: list them with 'aiogit ls-remote'",
            url=client.repo_url,
        )
    primary = branch if branch in chosen_branches else _prefer_branch(list(chosen_branches))
    wants = _unique(
        ([head_oid] if patterns is None else [])
        + list(chosen_branches.values())
        + list(chosen_tags.values())
    )
    return _RefPlan(wants, chosen_branches, chosen_tags, primary, chosen_branches[primary])


def _tag_record_path(git_dir: pathlib.Path, remote_name: str) -> pathlib.Path:
    return git_dir / "aiogit" / "remote-tags" / remote_name


def _read_tag_record(git_dir: pathlib.Path, remote_name: str) -> dict[str, str]:
    """The tags fetched from ``remote_name`` and not since touched: ``{refs/tags/<tag>: oid it was written at}``.

    A tag ref carries no record of where it came from, so ``prune`` could not tell the remote's tags from the
    ones a person made. This file, written when a fetch or clone stores tags, is that record.
    """
    try:
        text = read_bounded_text(_tag_record_path(git_dir, remote_name), MAX_TAG_RECORD_BYTES)
    except OSError:
        return {}
    out: dict[str, str] = {}
    for line in text.splitlines():
        oid, _, ref = line.partition(" ")
        if oid and ref.startswith("refs/tags/"):
            out[ref] = oid
    return out


def _write_tag_record(git_dir: pathlib.Path, remote_name: str, record: dict[str, str]) -> None:
    path = _tag_record_path(git_dir, remote_name)
    if not record:
        path.unlink(missing_ok=True)
        return
    atomic_write_bytes(
        path, "".join(f"{oid} {ref}\n" for ref, oid in sorted(record.items())).encode()
    )


def _tag_record_lock(
    git_dir: pathlib.Path, remote_name: str
) -> contextlib.AbstractContextManager[None]:
    """Hold ``<record>.lock`` (git's lock protocol) across a whole read-modify-write of the tag record.

    Two processes fetching into one repository would otherwise each read the record, add their tags and write
    it back, the second write losing the first's tags. A lock that is already held raises :class:`LockHeldError`
    naming it; nothing is changed then.
    """
    return ref_lock(_tag_record_path(git_dir, remote_name))


def _record_tags(
    git_dir: pathlib.Path, remote_name: str, written: dict[str, str], before: dict[str, str]
) -> None:
    """Remember tags this fetch wrote, unless the repository already had the name (it may be a person's own)."""
    with _tag_record_lock(git_dir, remote_name):
        record = _read_tag_record(git_dir, remote_name)
        changed = False
        for ref, oid in written.items():
            if (ref not in before or ref in record) and record.get(ref) != oid:
                record[ref] = oid
                changed = True
        if changed:
            _write_tag_record(git_dir, remote_name, record)


def _refuse_empty_prune(
    git_dir: pathlib.Path,
    remote_name: str,
    advertised: dict[str, str],
    url: str,
    tags: bool = False,
) -> None:
    """Refuse to prune against an advertisement with no branches while remote-tracking branches exist.

    A server that answers with nothing (a failing proxy, a repository mid-migration, a truncated reply) would
    otherwise have every ``refs/remotes/<remote_name>/*`` branch deleted as "no longer advertised". With ``tags``
    the same holds for the tags a fetch recorded from this remote (see :func:`_read_tag_record`): an advertisement
    with neither branches nor tags would delete them all. A server that still has branches but no tags is not
    refused: dropping every tag is something a remote can do.
    """
    if any(name.startswith("refs/heads/") for name in advertised):
        return
    prefix = f"refs/remotes/{remote_name}/"
    local = [ref for ref in list_refs(git_dir, (prefix,)) if ref != f"{prefix}HEAD"]
    if local:
        raise ServerError(
            f"the server advertised no branches, so prune would delete all {len(local)} remote-tracking "
            f"branches of {remote_name!r}; nothing was changed. If the remote really is empty, pass "
            "prune_empty=True, or fetch without prune",
            url=url,
        )
    if tags and not any(name.startswith("refs/tags/") for name in advertised):
        recorded = _read_tag_record(git_dir, remote_name)
        if recorded:
            raise ServerError(
                f"the server advertised no branches and no tags, so prune would delete all {len(recorded)} "
                f"tags fetched from {remote_name!r}; nothing was changed. If the remote really is empty, "
                "pass prune_empty=True, or fetch without prune",
                url=url,
            )


def _prune_remote_refs(
    git_dir: pathlib.Path, remote_name: str, advertised: dict[str, str], tags: bool
) -> list[str]:
    """Remove what the remote no longer has; return the removed ref names, sorted.

    ``refs/remotes/<remote_name>/<branch>`` goes when ``refs/heads/<branch>`` is not in ``advertised`` (the
    remote's whole ref advertisement, not only the branches this fetch asked for). The symbolic
    ``refs/remotes/<remote_name>/HEAD`` is left. With ``tags``, a tag goes when it was fetched from this remote
    (see :func:`_read_tag_record`), the remote no longer has it and it still has the object it was fetched at;
    a tag a person made, moved or re-pointed is never removed. Local branches are never touched.
    """
    pruned: list[str] = []
    prefix = f"refs/remotes/{remote_name}/"
    for ref in list_refs(git_dir, (prefix,)):
        branch = ref[len(prefix) :]
        if branch == "HEAD" or f"refs/heads/{branch}" in advertised:
            continue
        if delete_ref(git_dir, ref, keep_dir=prefix.rstrip("/")):
            pruned.append(ref)
    if tags:
        with _tag_record_lock(git_dir, remote_name):
            record = _read_tag_record(git_dir, remote_name)
            local = list_refs(git_dir, ("refs/tags/",))
            for ref, oid in list(record.items()):
                if ref in advertised:
                    continue
                if local.get(ref) == oid and delete_ref(git_dir, ref):
                    pruned.append(ref)
                del record[ref]
            _write_tag_record(git_dir, remote_name, record)
    return sorted(pruned)


def _write_clone_refs(git_dir: pathlib.Path, remote_name: str, plan: _RefPlan) -> dict[str, str]:
    """Write the local branch, ``HEAD``, the remote-tracking branches and the tags of a clone."""
    updated: dict[str, str] = {}
    primary = str(plan.primary_branch)
    _write_ref(git_dir / "refs" / "heads" / primary, plan.primary_oid)
    updated[f"refs/heads/{primary}"] = plan.primary_oid
    for name, oid in plan.branches.items():
        ref = f"refs/remotes/{remote_name}/{name}"
        _write_ref(git_dir / ref, oid)
        updated[ref] = oid
    for name, oid in plan.tags.items():
        ref = f"refs/tags/{name}"
        _write_ref(git_dir / ref, oid)
        updated[ref] = oid
    _write_ref(git_dir / "HEAD", f"ref: refs/heads/{primary}")
    return updated


async def clone(
    repo_url: str,
    dest: pathlib.Path,
    timeout: int = 300,
    depth: int | None = None,
    filter_spec: str | None = None,
    checkout: bool = True,
    on_progress: ProgressCallback | None = None,
    *,
    token: str | None = None,
    auto_resolve_token: bool = True,
    max_bytes: int | None = None,
    require_filter: bool = True,
    remote_name: str = "origin",
    branches: str | Sequence[str] | None = None,
    tags: bool = False,
    prune: bool = False,
    prune_empty: bool = False,
    max_pack_bytes: int | None = DEFAULT_MAX_PACK_BYTES,
    max_inflated_bytes: int | None = DEFAULT_MAX_INFLATED_BYTES,
    policy: HttpPolicy | None = None,
    credentials: CredentialManager | None = None,
) -> NativeGitResult:
    """Clone a repository: fetch a pack, write the working tree.

    Args:
        repo_url: Repository URL (``https://`` or ``http://``).
        dest: Directory to clone into.
        timeout: Total timeout in seconds.
        depth: If set, request a shallow history of this depth.
        filter_spec: Partial-clone filter, e.g. ``"blob:none"``.
        checkout: Whether to materialise the working tree.
        on_progress: Optional callback receiving :class:`~aiogit.progress.Progress`
            events. Called synchronously; must not block. A clone of a large
            repository makes on the order of a hundred round trips, so without
            this it can look hung for a long time.
        token: Optional GitHub personal access token for private repositories.
            When provided, sent in ``Authorization``: as a Basic password to github.com, else as ``Bearer``. The token
            needs ``repo`` scope (or ``public_repo`` for public repos only).
        auto_resolve_token: If True (default), automatically resolve a token
            from available sources (env vars, gh CLI, keyring) when token is None.
        remote_name: The name the remote-tracking refs live under (``refs/remotes/<remote_name>/<branch>``).
        branches: ``None`` (default) fetches the remote HEAD's branch only; ``'*'`` or a list of branch names
            and globs fetches those branches. The branch the working tree follows is the HEAD branch when it
            is among them, else ``main``, ``master`` or the first by name.
        tags: Also fetch every tag (annotated tags with their tag objects) into ``refs/tags``.
        prune: Remove ``refs/remotes/<remote_name>/*`` refs the remote does not have, as :func:`fetch_or_raise`
            does. Only matters when ``dest`` already holds remote-tracking refs from an earlier clone; the
            removed refs are in ``NativeGitResult.pruned``.
        prune_empty: With ``prune``, a server that advertises no branches (and, with ``tags``, no tags) while
            ``dest`` holds remote-tracking branches (or recorded tags) of ``remote_name`` is refused, so a failing
            server cannot empty them; ``True`` allows it, as for :func:`fetch_or_raise`.
        max_pack_bytes: The most one fetch request buffers as pack data; off by default (a pack may be tens of
            gigabytes). :class:`SizeLimitError` past it. ``max_bytes`` is the total over the whole clone.
        max_inflated_bytes: Per pack, the most it may inflate to and, separately, its deltas reconstruct;
            off by default. :class:`SizeLimitError` past it, before the memory is spent.
        policy: Redirect, decompression and read-timeout limits (:class:`HttpPolicy`) for every request.
        credentials: The :class:`CredentialManager` that resolves the token, once per operation, so a custom
            :class:`CredentialConfig` applies; a default one when omitted. Never consulted when ``token`` is given.

    Returns:
        :class:`NativeGitResult` describing what happened. On failure,
        :attr`NativeGitResult.error_kind` names the cause.

    Raises:
        AiogitError: never by default. Use :func:`clone_or_raise` for that.
    """
    tracker = ProgressTracker(on_progress, url=repo_url)

    # Resolved once: the same token goes to ls-remote, the pack requests and the fill rounds.
    token = _resolve_token(repo_url, token, auto_resolve_token, credentials)

    try:
        check_remote_name(remote_name)
        refs = await ls_remote_or_raise(
            repo_url, timeout, token=token, auto_resolve_token=False, policy=policy
        )
        if prune and not prune_empty:
            _refuse_empty_prune(dest / ".git", remote_name, refs, repo_url, tags)
    except AiogitError as exc:
        return _failure(exc, url=repo_url)

    tracker.discovered(len(refs))

    # One connection for the whole clone: the fetch rounds and the blob-fill rounds share it.
    session = asyncio_http.Session()
    # One client too: its cached advertisement saves an info/refs GET per fill round, and its byte total
    # makes max_bytes the budget for the whole clone.
    client = GitProtocolV2Client(
        repo_url,
        timeout=timeout,
        progress=tracker,
        token=token,
        max_bytes=max_bytes,
        require_filter=require_filter,
        session=session,
        max_pack_bytes=max_pack_bytes,
        policy=policy,
    )
    try:
        branch, head_oid = _pick_branch(refs)
        if not head_oid and branches is None:
            return _failure(AiogitError("no HEAD ref in the advertisement"), url=repo_url)

        plan = await _plan_clone_refs(client, refs, branch, head_oid, branches, tags)
        head_oid = plan.primary_oid
        git_dir = await _init_repo_layout(
            dest, repo_url, remote_name, object_format=await client.object_format()
        )

        # A shallow fetch of a large repository comes back thin: the server
        # sends deltas whose bases it withholds, in several packs. Chase those
        # bases and index the whole set together.
        # The packs are stored as they arrive (a small one held in memory, a large one written to a file and
        # indexed from it), objects first and then everything that names them: a clone interrupted here leaves no
        # ref and no shallow file that points at objects which are not on disk.
        landed = await fetch_and_save_pack_set(
            client,
            git_dir,
            plan.wants,
            depth=depth,
            filter_spec=filter_spec,
            progress=tracker,
            max_inflated_bytes=max_inflated_bytes,
        )
        result = landed.result
        if result.shallow_oids:
            locked_write_bytes(
                git_dir / "shallow", ("\n".join(result.shallow_oids) + "\n").encode()
            )

        # Ref files hold a bare OID followed by a single LF. git warns on a
        # missing LF, and on any trailing content after it -- so write bytes
        # directly rather than text, which would translate \n on Windows.
        pruned = _prune_remote_refs(git_dir, remote_name, refs, tags) if prune else []
        updated = _write_clone_refs(git_dir, remote_name, plan)
        if tags:
            _record_tags(
                git_dir, remote_name, {f"refs/tags/{n}": o for n, o in plan.tags.items()}, {}
            )

        # Writing the packs happens inside the fill step, which owns the pack
        # directory so that every rewrite leaves one coherent set.
        object_count = 0
        if checkout:
            object_count = await _fill_missing_and_checkout(
                repo_url,
                git_dir,
                head_oid,
                dest,
                landed.packs,
                timeout,
                filter_spec,
                progress=tracker,
                session=session,
                max_pack_bytes=max_pack_bytes,
                max_inflated_bytes=max_inflated_bytes,
                policy=policy,
                client=client,
                token=token,
                saved=True,
            )

        tracker.done(object_count)

        return NativeGitResult(
            success=True,
            output=f"cloned {repo_url} to {dest}",
            error="",
            returncode=0,
            commit_oid=head_oid,
            pack_size=landed.pack_size,
            object_count=object_count,
            refs_updated=updated,
            pruned=pruned,
        )

    except AiogitError as exc:
        return _failure(exc, url=repo_url)
    except Exception as exc:
        return _failure(exc, url=repo_url)
    finally:
        await session.close()


async def clone_or_raise(
    repo_url: str,
    dest: pathlib.Path,
    timeout: int = 300,
    depth: int | None = None,
    filter_spec: str | None = None,
    checkout: bool = True,
    on_progress: ProgressCallback | None = None,
    *,
    token: str | None = None,
    auto_resolve_token: bool = True,
    max_bytes: int | None = None,
    require_filter: bool = True,
    remote_name: str = "origin",
    branches: str | Sequence[str] | None = None,
    tags: bool = False,
    prune: bool = False,
    prune_empty: bool = False,
    max_pack_bytes: int | None = DEFAULT_MAX_PACK_BYTES,
    max_inflated_bytes: int | None = DEFAULT_MAX_INFLATED_BYTES,
    policy: HttpPolicy | None = None,
    credentials: CredentialManager | None = None,
) -> NativeGitResult:
    """Like :func:`clone`, but raises :class:`AiogitError` instead.

    Use this from a CLI or any caller that wants to distinguish a timeout from a
    missing repository, rather than parsing ``error``.

    Args:
        repo_url: Repository URL (``https://`` or ``http://``).
        dest: Directory to clone into.
        timeout: Total timeout in seconds.
        depth: If set, request a shallow history of this depth.
        filter_spec: Partial-clone filter, e.g. ``"blob:none"``.
        checkout: Whether to materialise the working tree.
        on_progress: Optional callback receiving progress events.
        token: Optional GitHub personal access token for private repositories.
        auto_resolve_token: If True (default), automatically resolve a token
            from available sources when token is None.
        max_bytes: Abort with :class:`SizeLimitError` once more than this many pack bytes have arrived in
            all, counting every request of the clone.
        require_filter: If True (default), a ``filter_spec`` the server does not advertise raises
            :class:`FilterNotSupportedError` before any pack is requested; False fetches in full instead.
        remote_name, branches, tags, prune, prune_empty: As for :func:`clone`.
        max_pack_bytes, max_inflated_bytes, policy: As for :func:`clone`.

    Raises:
        AiogitError: On any failure.
    """
    check_remote_name(remote_name)
    tracker = ProgressTracker(on_progress, url=repo_url)

    # Resolved once: the same token goes to ls-remote, the pack requests and the fill rounds.
    token = _resolve_token(repo_url, token, auto_resolve_token, credentials)

    refs = await ls_remote_or_raise(
        repo_url, timeout, token=token, auto_resolve_token=False, policy=policy
    )
    tracker.discovered(len(refs))
    if prune and not prune_empty:
        _refuse_empty_prune(dest / ".git", remote_name, refs, repo_url, tags)

    branch, head_oid = _pick_branch(refs)
    if not head_oid and branches is None:
        raise AiogitError("no HEAD ref in the advertisement", url=repo_url)

    async with asyncio_http.Session() as session:
        client = GitProtocolV2Client(
            repo_url,
            timeout=timeout,
            progress=tracker,
            token=token,
            max_bytes=max_bytes,
            require_filter=require_filter,
            session=session,
            max_pack_bytes=max_pack_bytes,
            policy=policy,
        )
        plan = await _plan_clone_refs(client, refs, branch, head_oid, branches, tags)
        head_oid = plan.primary_oid
        git_dir = await _init_repo_layout(
            dest, repo_url, remote_name, object_format=await client.object_format()
        )
        # The packs are stored as they arrive (a small one held in memory, a large one written to a file and
        # indexed from it), objects first and then everything that names them: a clone interrupted here leaves no
        # ref and no shallow file that points at objects which are not on disk.
        landed = await fetch_and_save_pack_set(
            client,
            git_dir,
            plan.wants,
            depth=depth,
            filter_spec=filter_spec,
            progress=tracker,
            max_inflated_bytes=max_inflated_bytes,
        )
        result = landed.result
        if result.shallow_oids:
            locked_write_bytes(
                git_dir / "shallow", ("\n".join(result.shallow_oids) + "\n").encode()
            )

        pruned = _prune_remote_refs(git_dir, remote_name, refs, tags) if prune else []
        updated = _write_clone_refs(git_dir, remote_name, plan)
        if tags:
            _record_tags(
                git_dir, remote_name, {f"refs/tags/{n}": o for n, o in plan.tags.items()}, {}
            )

        object_count = 0
        if checkout:
            object_count = await _fill_missing_and_checkout(
                repo_url,
                git_dir,
                head_oid,
                dest,
                landed.packs,
                timeout,
                filter_spec,
                progress=tracker,
                session=session,
                max_pack_bytes=max_pack_bytes,
                max_inflated_bytes=max_inflated_bytes,
                policy=policy,
                client=client,
                token=token,
                saved=True,
            )

    tracker.done(object_count)

    return NativeGitResult(
        success=True,
        output=f"cloned {repo_url} to {dest}",
        error="",
        returncode=0,
        commit_oid=head_oid,
        pack_size=landed.pack_size,
        object_count=object_count,
        refs_updated=updated,
        pruned=pruned,
    )


async def fetch(
    repo_url: str,
    dest: pathlib.Path,
    timeout: int = 300,
    depth: int | None = None,
    checkout: bool = True,
    on_progress: ProgressCallback | None = None,
    *,
    token: str | None = None,
    auto_resolve_token: bool = True,
    max_bytes: int | None = None,
    require_filter: bool = True,
    filter_spec: str | None = None,
    remote_name: str = "origin",
    branches: str | Sequence[str] | None = None,
    tags: bool = False,
    prune: bool = False,
    prune_empty: bool = False,
    max_pack_bytes: int | None = DEFAULT_MAX_PACK_BYTES,
    max_inflated_bytes: int | None = DEFAULT_MAX_INFLATED_BYTES,
    policy: HttpPolicy | None = None,
    credentials: CredentialManager | None = None,
) -> NativeGitResult:
    """Fetch the remote HEAD (or the ``branches`` and ``tags`` asked for) into an existing repository.

    See :func:`fetch_or_raise` for the raising variant.

    Args:
        repo_url: Repository URL (``https://`` or ``http://``).
        dest: Directory containing the repository.
        timeout: Total timeout in seconds.
        depth: If set, request a shallow history of this depth.
        checkout: Whether to materialise the working tree.
        on_progress: Optional callback receiving progress events.
        token: Optional GitHub personal access token for private repositories.
        auto_resolve_token: If True (default), automatically resolve a token
            from available sources when token is None.
        max_bytes: Abort with :class:`SizeLimitError` once more than this many pack bytes have arrived.
        require_filter: Raise :class:`FilterNotSupportedError` instead of dropping an unadvertised filter.
        remote_name, branches, tags, prune: See :func:`fetch_or_raise`.
        max_pack_bytes, max_inflated_bytes, policy, credentials: See :func:`fetch_or_raise`.
    """
    try:
        git_dir = dest / ".git"
        if not git_dir.exists():
            return _failure(NotARepositoryError("not a git repository"))

        return await fetch_or_raise(
            repo_url,
            dest,
            timeout,
            depth,
            checkout,
            on_progress=on_progress,
            token=token,
            auto_resolve_token=auto_resolve_token,
            max_bytes=max_bytes,
            require_filter=require_filter,
            filter_spec=filter_spec,
            remote_name=remote_name,
            branches=branches,
            tags=tags,
            prune=prune,
            prune_empty=prune_empty,
            max_pack_bytes=max_pack_bytes,
            max_inflated_bytes=max_inflated_bytes,
            policy=policy,
            credentials=credentials,
        )

    except AiogitError as exc:
        return _failure(exc, url=repo_url)
    except Exception as exc:
        return _failure(exc, url=repo_url)


async def fetch_or_raise(
    repo_url: str,
    dest: pathlib.Path,
    timeout: int = 300,
    depth: int | None = None,
    checkout: bool = True,
    on_progress: ProgressCallback | None = None,
    *,
    token: str | None = None,
    auto_resolve_token: bool = True,
    max_bytes: int | None = None,
    require_filter: bool = True,
    filter_spec: str | None = None,
    remote_name: str = "origin",
    branches: str | Sequence[str] | None = None,
    tags: bool = False,
    prune: bool = False,
    prune_empty: bool = False,
    max_pack_bytes: int | None = DEFAULT_MAX_PACK_BYTES,
    max_inflated_bytes: int | None = DEFAULT_MAX_INFLATED_BYTES,
    policy: HttpPolicy | None = None,
    credentials: CredentialManager | None = None,
) -> NativeGitResult:
    """Like :func:`fetch`, but raises :class:`AiogitError` instead.

    The request names the commits the repository already holds (the tips of ``refs/remotes`` and
    ``refs/heads``, and up to 255 of their newest ancestors) as ``have`` lines, so only the objects the
    repository lacks come back. The pack is thin, and is completed from the objects already on disk before it
    is indexed. A repository that already holds the remote's HEAD sends no pack request at all and the result
    has ``up_to_date`` set.

    Refs move only after the pack is indexed and the new tip (its commit and root tree) is readable:
    ``refs/remotes/origin/<branch>`` and ``FETCH_HEAD`` always, and the local branch only when it is the
    branch ``HEAD`` names, has the remote branch's name and the new tip descends from it (a fast-forward, or
    an unborn branch). The working tree is written only in that case. A diverged or detached ``HEAD`` keeps
    its refs and files, and the fetched objects stay in the repository. ``.git/shallow`` is sent as
    ``shallow`` lines and updated from the server's answer.

    Args:
        repo_url: Repository URL (``https://`` or ``http://``).
        dest: Directory containing the repository.
        timeout: Total timeout in seconds.
        depth: If set, request a shallow history of this depth.
        checkout: Whether to materialise the working tree.
        on_progress: Optional callback receiving progress events.
        token: Optional GitHub personal access token for private repositories.
        auto_resolve_token: If True (default), automatically resolve a token
            from available sources when token is None. The one resolved token goes to every request.
        max_bytes: Abort with :class:`SizeLimitError` once more than this many pack bytes have arrived.
        require_filter: Raise :class:`FilterNotSupportedError` instead of dropping an unadvertised filter.
        filter_spec: Partial-clone filter for the new objects, e.g. ``"blob:none"``.
        remote_name: The remote the refs are recorded under: ``refs/remotes/<remote_name>/<branch>``. The
            repository's configuration is not touched.
        branches: ``None`` (default) fetches the remote HEAD only, as before. ``'*'`` fetches every branch; a
            list of names and globs (``['main', 'release/*']``) fetches the branches that match. A plain name the
            remote lacks raises :class:`FetchError`; a glob that matches nothing is not an error. The tips are
            learnt with one protocol-v2 ``ls-refs`` request (``ref-prefix``), asked for in one ``fetch`` request
            with the ``have`` lines, and each ``refs/remotes/<remote_name>/<branch>`` moves only once every tip
            is readable. The local branch still fast-forwards only when it is the one ``HEAD`` names and the
            remote has it among the fetched branches.
        tags: ``True`` also fetches every tag into ``refs/tags/<tag>``. An annotated tag is followed to its
            commit and the tag object is stored. A tag the repository already has at another object is left as
            it is and reported in ``refs_rejected``; ``refs_updated`` lists every ref that was written.
        prune: ``True`` first removes the ``refs/remotes/<remote_name>/<branch>`` refs whose branch the remote no
            longer advertises (whatever ``branches`` selects; ``refs/remotes/<remote_name>/HEAD`` stays), and with
            ``tags`` the tags that an earlier fetch with ``tags`` stored from this remote and the remote has since
            dropped. Local branches, other remotes and tags a person made or moved are never touched, and nothing is
            pruned when the fetch fails. The refs removed are listed in ``NativeGitResult.pruned``.
        prune_empty: With ``prune``, a server that advertises no branches while remote-tracking branches exist is
            refused (:class:`ServerError`, nothing changed) instead of having them all deleted; so, with ``tags``,
            is one that advertises neither branches nor tags while fetched tags are on record. ``True`` allows it.
        max_pack_bytes: The most one fetch request buffers as pack data; off by default (a pack may be tens of
            gigabytes). :class:`SizeLimitError` past it. ``max_bytes`` is the total over the whole fetch.
        max_inflated_bytes: Per pack, the most it may inflate to and, separately, its deltas reconstruct (checked
            before the pack is completed and indexed, and for the packs of the blob fill); off by default.
            :class:`SizeLimitError` past it.
        policy: Redirect, decompression and read-timeout limits (:class:`HttpPolicy`) for every request.
        credentials: The :class:`CredentialManager` that resolves the token, once per operation, so a custom
            :class:`CredentialConfig` applies; a default one when omitted. Never consulted when ``token`` is given.

    Returns:
        The result; ``pack_size`` is the bytes received and ``object_count`` the objects that arrived (the
        pack's own, plus any blobs fetched to fill the checkout), not the repository's total.

    Raises:
        NotARepositoryError: ``dest`` has no ``.git``.
        AiogitError: anything else that went wrong.
    """
    check_remote_name(remote_name)
    tracker = ProgressTracker(on_progress, url=repo_url)

    git_dir = dest / ".git"
    if not git_dir.exists():
        raise NotARepositoryError("not a git repository")
    sweep_stale_temps(git_dir)

    patterns = None if branches is None else branch_patterns(branches)
    token = _resolve_token(repo_url, token, auto_resolve_token, credentials)
    refs = await ls_remote_or_raise(
        repo_url, timeout, token=token, auto_resolve_token=False, policy=policy
    )
    tracker.discovered(len(refs))
    if prune and not prune_empty:
        _refuse_empty_prune(git_dir, remote_name, refs, repo_url, tags)

    head_oid = refs.get("HEAD", "")
    if not head_oid and patterns is None:
        raise AiogitError("no HEAD ref in the advertisement", url=repo_url)

    local_branch = current_branch(git_dir)

    pack_size = 0
    object_count = 0
    fetched = False
    refs_updated: dict[str, str] = {}
    refs_rejected: dict[str, str] = {}
    async with asyncio_http.Session() as session:
        client = GitProtocolV2Client(
            repo_url,
            timeout=timeout,
            progress=tracker,
            token=token,
            max_bytes=max_bytes,
            require_filter=require_filter,
            session=session,
            max_pack_bytes=max_pack_bytes,
            policy=policy,
        )
        # One repository has one hash algorithm for good: refuse a server of the other before anything moves.
        require_same_format(
            read_object_format(git_dir),
            await client.object_format(),
            what=f"the server at {repo_url}",
        )
        if patterns is None and not tags:
            # The remote HEAD alone, as always: one tip, and the branch it is (if any) names the tracking ref.
            branch = remote_branch_for(refs, head_oid, local_branch)
            chosen_branches = {branch: head_oid} if branch is not None else {}
            chosen_tags: dict[str, str] = {}
            wants = [head_oid]
        else:
            chosen_branches, chosen_tags = await _select_refs(client, patterns, tags)
            if patterns is None:
                branch = remote_branch_for(refs, head_oid, local_branch)
                if branch is not None:
                    chosen_branches = {branch: head_oid, **chosen_branches}
            wants = _unique(
                ([head_oid] if patterns is None else [])
                + list(chosen_branches.values())
                + list(chosen_tags.values())
            )

        # The tip the result reports and the working tree follows: the checked-out branch's counterpart if it
        # was fetched, else the remote HEAD, else the first branch by name.
        if patterns is None:
            primary_branch, primary_oid = remote_branch_for(refs, head_oid, local_branch), head_oid
        elif local_branch in chosen_branches:
            primary_branch, primary_oid = local_branch, chosen_branches[str(local_branch)]
        elif chosen_branches:
            primary_branch = _prefer_branch(list(chosen_branches))
            primary_oid = chosen_branches[primary_branch]
        else:
            primary_branch, primary_oid = None, (wants[0] if wants else "")

        missing = [oid for oid in wants if not await holds_tip(git_dir, oid)]
        if missing:
            pack_size, object_count = await _fetch_new_objects(
                client, git_dir, missing, depth, filter_spec, max_inflated_bytes
            )
            fetched = True
            for oid in missing:
                if not await holds_tip(git_dir, oid):
                    raise FetchError(
                        f"the fetch finished but {oid} (or an object it needs) is not in the repository; "
                        "no ref was changed",
                        url=repo_url,
                    )

        # From here every object the new tips need is on disk: prune what the remote dropped (first, so that a
        # branch turned into a directory, or the reverse, does not stand in the way of the new ref), then move
        # the refs.
        pruned = _prune_remote_refs(git_dir, remote_name, refs, tags) if prune else []
        for name, oid in chosen_branches.items():
            ref = f"refs/remotes/{remote_name}/{name}"
            _write_ref(git_dir / ref, oid)
            refs_updated[ref] = oid
        existing_tags = list_refs(git_dir, ("refs/tags/",))
        for name, oid in chosen_tags.items():
            ref = f"refs/tags/{name}"
            if existing_tags.get(ref, oid) != oid:
                refs_rejected[ref] = oid
                continue
            _write_ref(git_dir / ref, oid)
            refs_updated[ref] = oid
        if tags:
            _record_tags(
                git_dir,
                remote_name,
                {r: o for r, o in refs_updated.items() if r.startswith("refs/tags/")},
                existing_tags,
            )
        if wants:
            _write_fetch_head(
                git_dir, primary_oid, primary_branch, repo_url, chosen_branches, chosen_tags
            )

        moved = await _can_advance_local_branch(git_dir, local_branch, primary_branch, primary_oid)
        if checkout and moved:
            if tracker.callback is not None:
                tracker.checkout_started()
            # The working tree goes first: a checkout that would lose local work raises before the branch moves.
            object_count += await _checkout_filling(
                git_dir, dest, primary_oid, repo_url, client, tracker, timeout, max_inflated_bytes
            )
        if moved:
            _write_ref(git_dir / "refs" / "heads" / str(local_branch), primary_oid)
            refs_updated[f"refs/heads/{local_branch}"] = primary_oid

    up_to_date = not fetched
    tracker.done(object_count)

    return NativeGitResult(
        success=True,
        output=f"{repo_url} is already up to date" if up_to_date else f"fetched {repo_url}",
        error="",
        returncode=0,
        commit_oid=primary_oid,
        pack_size=pack_size,
        object_count=object_count,
        up_to_date=up_to_date,
        refs_updated=refs_updated,
        refs_rejected=refs_rejected,
        pruned=pruned,
    )


def _write_fetch_head(
    git_dir: pathlib.Path,
    oid: str,
    branch: str | None,
    repo_url: str,
    branches: dict[str, str] | None = None,
    tags: dict[str, str] | None = None,
) -> None:
    """``FETCH_HEAD`` as git writes it: the merge candidate first, the other fetched refs marked not-for-merge.

    With one ref this is the single line it always was: oid, a blank not-for-merge column, description.
    """
    what = f"branch '{branch}' of {repo_url}" if branch else repo_url
    lines = [f"{oid}\t\t{what}\n"]
    for name, tip in (branches or {}).items():
        if name != branch:
            lines.append(f"{tip}\tnot-for-merge\tbranch '{name}' of {repo_url}\n")
    for name, tip in (tags or {}).items():
        lines.append(f"{tip}\tnot-for-merge\ttag '{name}' of {repo_url}\n")
    atomic_write_bytes(git_dir / "FETCH_HEAD", "".join(lines).encode())


async def _fetch_new_objects(
    client: GitProtocolV2Client,
    git_dir: pathlib.Path,
    want_oids: list[str],
    depth: int | None,
    filter_spec: str | None,
    max_inflated_bytes: int | None = DEFAULT_MAX_INFLATED_BYTES,
) -> tuple[int, int]:
    """Request ``want_oids`` in one go, telling the server what ``git_dir`` holds, and index what comes back.

    Returns ``(bytes received, objects received)``. A thin pack is completed from the repository's own
    objects. When that cannot be done (a base is not here) or a server answers nothing to a request that had
    ``have`` lines, the whole history of ``want_oids`` is fetched instead, as a clone would, and indexed beside
    what is already stored.
    """
    haves = await collect_haves(git_dir)
    shallow = sorted(read_shallow(git_dir))
    pack_dir = git_dir / "objects" / "pack"
    received_before = client.received
    result = None
    got = None
    try:
        got = await request_pack(
            client,
            want_oids,
            pack_dir=pack_dir,
            have_oids=haves,
            deepen=depth,
            filter_spec=filter_spec,
            shallow_oids=shallow,
        )
        result = got
        count = header_count(got)
        if count and got.pack_path is not None:
            # a pack too large to hold: indexed from its file, completed from the repository if it is thin
            try:
                NativePackStore(pack_dir, max_inflated_bytes=max_inflated_bytes).save_file(
                    got.pack_path, move=True, fix_thin=True
                )
            except ThinPackError:
                result = None
        elif count:
            with got.open() as handle:
                data = handle.read()
            if max_inflated_bytes is not None:
                # the thin pack is completed (and so resolved) before the store sees it: bound it first
                missing_delta_bases(
                    data,
                    read_object_format(git_dir),
                    max_inflated_bytes=max_inflated_bytes,
                )
            NativePackStore(pack_dir, max_inflated_bytes=max_inflated_bytes).save(
                _complete_thin_pack(git_dir, data)
            )
    except EmptyPackError:
        if not haves:
            raise
        result = None
    except ObjectNotFoundError:
        result = None
    finally:
        if got is not None:
            got.close()

    if result is None:
        landed = await fetch_and_save_pack_set(
            client,
            git_dir,
            want_oids,
            depth=depth,
            filter_spec=filter_spec,
            progress=client.progress,
            max_inflated_bytes=max_inflated_bytes,
        )
        result = landed.result
        count = landed.object_count

    update_shallow(git_dir, result.shallow_oids, result.unshallow_oids)
    return client.received - received_before, count


async def _is_ancestor(git_dir: pathlib.Path, ancestor: str, descendant: str) -> bool:
    graph = CommitGraph(git_dir)
    try:
        async for commit in graph.walk([descendant]):
            if commit.oid == ancestor:
                return True
    except (CommitNotFoundError, CorruptDataError):
        return False
    return False


async def _can_advance_local_branch(
    git_dir: pathlib.Path, local_branch: str | None, remote_branch: str | None, head_oid: str
) -> bool:
    """True when the checked-out branch should move to ``head_oid``: a fast-forward, or an unborn branch."""
    if local_branch is None or local_branch != remote_branch:
        return False
    ref = f"refs/heads/{local_branch}"
    current = list_refs(git_dir, ("refs/heads/",)).get(ref)
    if current == head_oid:
        return False
    return current is None or await _is_ancestor(git_dir, current, head_oid)


async def _checkout_filling(
    git_dir: pathlib.Path,
    dest: pathlib.Path,
    commit_oid: str,
    repo_url: str,
    client: GitProtocolV2Client,
    tracker: ProgressTracker,
    timeout: int,
    max_inflated_bytes: int | None = DEFAULT_MAX_INFLATED_BYTES,
    rounds: int = 6,
) -> int:
    fetched = 0
    store = NativePackStore(git_dir / "objects" / "pack", max_inflated_bytes=max_inflated_bytes)
    for _ in range(rounds):
        extractor = ObjectExtractor(git_dir, max_inflated_bytes=max_inflated_bytes)
        await extractor.checkout_commit(commit_oid, dest)
        if not extractor.missing_blobs:
            break
        received, stored = await _fill_round(
            repo_url,
            git_dir,
            store,
            extractor.missing_blobs,
            None,
            timeout=timeout,
            filter_spec=None,
            progress=tracker,
            max_bytes=None,
            require_filter=True,
            session=None,
            client=client,
            token=None,
            max_pack_bytes=DEFAULT_MAX_PACK_BYTES,
            max_inflated_bytes=max_inflated_bytes,
            policy=None,
        )
        if not received:
            break
        fetched += stored
    return fetched


async def shallow_clone(
    repo_url: str,
    dest: pathlib.Path,
    depth: int = 1,
    timeout: int = 300,
    *,
    max_pack_bytes: int | None = DEFAULT_MAX_PACK_BYTES,
    max_inflated_bytes: int | None = DEFAULT_MAX_INFLATED_BYTES,
    policy: HttpPolicy | None = None,
) -> NativeGitResult:
    """Clone only the most recent ``depth`` commits.

    ``max_pack_bytes``, ``max_inflated_bytes`` and ``policy`` are those of :func:`clone`.
    """
    return await clone(
        repo_url,
        dest,
        timeout=timeout,
        depth=depth,
        max_pack_bytes=max_pack_bytes,
        max_inflated_bytes=max_inflated_bytes,
        policy=policy,
    )


async def blobless_clone(
    repo_url: str,
    dest: pathlib.Path,
    timeout: int = 300,
    *,
    max_bytes: int | None = None,
    require_filter: bool = True,
    max_pack_bytes: int | None = DEFAULT_MAX_PACK_BYTES,
    max_inflated_bytes: int | None = DEFAULT_MAX_INFLATED_BYTES,
    policy: HttpPolicy | None = None,
    credentials: CredentialManager | None = None,
) -> NativeGitResult:
    """Clone commits and trees without file contents (``blob:none``).

    Useful for triage: history and structure are present, file bodies are
    not. The server must advertise the ``filter`` capability.
    """
    return await clone(
        repo_url,
        dest,
        timeout=timeout,
        filter_spec="blob:none",
        checkout=False,
        max_bytes=max_bytes,
        require_filter=require_filter,
        max_pack_bytes=max_pack_bytes,
        max_inflated_bytes=max_inflated_bytes,
        policy=policy,
        credentials=credentials,
    )


async def checkout(
    git_dir: pathlib.Path,
    commit_oid: str,
    dest: pathlib.Path,
) -> NativeGitResult:
    """Materialise ``commit_oid`` into ``dest`` from stored packs.

    See :func:`checkout_or_raise` for the raising variant.
    """
    try:
        return await checkout_or_raise(git_dir, commit_oid, dest)
    except AiogitError as exc:
        return _failure(exc)
    except Exception as exc:
        return _failure(exc)


async def checkout_or_raise(
    git_dir: pathlib.Path,
    commit_oid: str,
    dest: pathlib.Path,
) -> NativeGitResult:
    """Like :func:`checkout`, but raises :class:`AiogitError` instead.

    Raises:
        NotARepositoryError: ``git_dir`` is not a git directory.
        CommitNotFoundError: the commit is not in any pack.
    """
    if not git_dir.exists():
        raise NotARepositoryError(f"no such git directory: {git_dir}")

    extractor = ObjectExtractor(git_dir)
    await extractor.checkout_commit(commit_oid, dest)
    count = await extractor.count_pack_objects()
    return NativeGitResult(
        success=True,
        output=f"checked out {commit_oid}",
        error="",
        returncode=0,
        commit_oid=commit_oid,
        object_count=count,
    )


async def parallel_ls_remote(
    repos: list[str],
    concurrency: int = 10,
    timeout: int = 60,
) -> dict[str, dict[str, str]]:
    """Run :func:`ls_remote` over many repos concurrently."""
    semaphore = asyncio.Semaphore(concurrency)

    async def _ls(url: str) -> tuple[str, dict[str, str]]:
        async with semaphore:
            return url, await ls_remote(url, timeout)

    results = await asyncio.gather(*[_ls(url) for url in repos], return_exceptions=True)

    output: dict[str, dict[str, str]] = {}
    for result in results:
        if isinstance(result, BaseException):
            continue
        url, refs = result
        output[url] = refs

    return output


def _host_key(repo_url: str) -> str:
    """The host a token is for: the netloc after any userinfo, lower-cased."""
    try:
        netloc = urlparse(repo_url).netloc
    except ValueError:
        return ""
    return netloc.rpartition("@")[2].lower()


async def parallel_clone(
    repos: list[str],
    dest_dir: pathlib.Path,
    concurrency: int = 5,
    depth: int = 1,
    timeout: int = 300,
    *,
    max_bytes: int | None = None,
    require_filter: bool = True,
    max_pack_bytes: int | None = DEFAULT_MAX_PACK_BYTES,
    max_inflated_bytes: int | None = DEFAULT_MAX_INFLATED_BYTES,
    policy: HttpPolicy | None = None,
    credentials: CredentialManager | None = None,
) -> dict[str, NativeGitResult]:
    """Clone many repositories concurrently.

    ``max_bytes``, ``require_filter``, ``max_pack_bytes``, ``max_inflated_bytes`` and ``policy`` apply to each
    repository on its own, as they do to :func:`clone`.

    A token is resolved once per distinct host (through ``credentials`` when given), before any clone starts,
    not once per repository: a hundred repositories on one host cost one lookup, and no ``gh`` process each.
    """
    semaphore = asyncio.Semaphore(concurrency)
    manager = credentials or CredentialManager()
    tokens: dict[str, str | None] = {}
    for repo in repos:
        host = _host_key(repo)
        if host not in tokens:
            tokens[host] = manager.get_token_for_url(repo)

    async def _clone(repo: str) -> tuple[str, NativeGitResult]:
        async with semaphore:
            name = repo.rstrip("/").rsplit("/", 1)[-1]
            name = name.removesuffix(".git")
            dest = dest_dir / name
            result = await clone(
                repo,
                dest,
                timeout=timeout,
                depth=depth,
                max_bytes=max_bytes,
                require_filter=require_filter,
                max_pack_bytes=max_pack_bytes,
                max_inflated_bytes=max_inflated_bytes,
                policy=policy,
                token=tokens[_host_key(repo)],
                auto_resolve_token=False,
            )
            return repo, result

    results = await asyncio.gather(*[_clone(repo) for repo in repos], return_exceptions=True)

    output: dict[str, NativeGitResult] = {}
    for result in results:
        if isinstance(result, BaseException):
            continue
        repo, op = result
        output[repo] = op

    return output
