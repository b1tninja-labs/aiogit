"""Install a parsed bundle into a repository, and clone through the bundles a server lists.

:func:`apply_bundle` is the local half: it checks that the repository already holds every prerequisite object,
verifies the pack, completes it when it is thin (a bundle's deltas may be based on prerequisite objects, and git
wants a self-contained pack on disk), writes the pack and its index into ``objects/pack`` and then writes the
bundle's refs.

:func:`clone_with_bundle` is the network half: it asks the server for its bundles, downloads them within a byte
budget, applies them, and fetches only what the bundles lacked, telling the server what the bundles already
provided. A server that lists no bundle gets a plain :func:`aiogit.ops.clone`.
"""

from __future__ import annotations

import hashlib
import pathlib
import re
import shutil
import struct
import zlib
from collections.abc import AsyncIterator, Container
from typing import TYPE_CHECKING

from ...errors import (
    AiogitError,
    CorruptDataError,
    EmptyPackError,
    LocalRepositoryError,
    NotARepositoryError,
    ObjectNotFoundError,
    ProtocolError,
    SizeLimitError,
    ThinPackError,
)
from ..objects.format import raw_len, read_object_format
from ..objects.pack import PackIndex
from ..protocol.bundle import (
    Bundle,
    BundleInfo,
    BundleList,
    DeclinedBundle,
    fetch_bundle_or_list,
    list_bundles,
)
from ..protocol.upload_pack import GitProtocolV2Client
from ..transport.guarded import HttpPolicy
from .atomic import locked_write_bytes, ref_lock, sweep_stale_temps
from .fetch import (
    _MAX_INFLATE_RATIO,
    DEFAULT_MAX_INFLATED_BYTES,
    NativePackStore,
    ObjectSet,
    missing_delta_bases,
    pack_checksum,
)
from .packstore import PackStore, StoreFallback
from .streamfetch import fetch_and_save_pack_set, request_pack, spool_threshold

if TYPE_CHECKING:
    from ...auth.credentials import CredentialManager
    from ...ops import NativeGitResult
    from ...progress import ProgressCallback

__all__ = ["BundleFormatError", "BundlePrerequisiteError", "apply_bundle", "clone_with_bundle"]

_TYPE_NUMBER = {b"commit": 1, b"tree": 2, b"blob": 3, b"tag": 4}
_REF_PART = re.compile(r"^[^\x00-\x20\x7f~^:?*\[\\]+$")


class BundleFormatError(ProtocolError):
    """The bundle's objects use another hash algorithm than the repository, so it cannot be applied. A
    :class:`~aiogit.errors.ProtocolError`; ``clone_with_bundle(fallback_to_fetch=True)`` does not paper over it."""


class BundlePrerequisiteError(ObjectNotFoundError):
    """The bundle is incremental and the repository lacks objects it is built on.

    ``missing`` lists the absent object ids. The remedy is to apply the bundle that holds them first (bundles
    listed by a server carry a ``creationToken``: apply in that order) or to fetch the history they belong to.
    """

    kind = "bundle-prerequisite"

    def __init__(self, missing: list[str]) -> None:
        self.missing = list(missing)
        shown = ", ".join(missing[:5]) + (
            f" and {len(missing) - 5} more" if len(missing) > 5 else ""
        )
        super().__init__(
            f"the bundle requires {len(missing)} object(s) this repository does not have: {shown}; "
            "apply the bundle that contains them first, or fetch the earlier history"
        )


# ----------------------------------------------------------------------
# object lookup in the repository
# ----------------------------------------------------------------------


def _pack_oids(pack_dir: pathlib.Path, algo: str | None = None) -> set[str]:
    oids: set[str] = set()
    for idx in pack_dir.glob("pack-*.idx"):
        if idx.with_suffix(".pack").exists():
            oids.update(PackIndex(idx, algo).oids)
    return oids


def _read_loose(
    objects_dir: pathlib.Path,
    oid: str,
    *,
    max_inflated_bytes: int | None = DEFAULT_MAX_INFLATED_BYTES,
) -> tuple[int, bytes] | None:
    """The type number and body of a loose object, or ``None`` when it is absent or not a usable object.

    Inflation stops at the size the object's header declares, so a stream that holds more is unusable, not
    expanded. A header that declares more than the file could inflate to (:class:`CorruptDataError`) or more than
    ``max_inflated_bytes`` (:class:`~aiogit.errors.SizeLimitError`) is refused before anything is inflated.
    """
    path = objects_dir / oid[:2] / oid[2:]
    if not path.is_file():
        return None
    try:
        compressed = path.read_bytes()
        inflater = zlib.decompressobj()
        head = inflater.decompress(compressed, 64)
    except (OSError, zlib.error):
        return None
    nul = head.find(b"\0")
    kind, _, size_text = head[: max(nul, 0)].partition(b" ")
    number = _TYPE_NUMBER.get(kind)
    if nul == -1 or number is None or not size_text.isdigit():
        return None
    declared = int(size_text)
    if declared > len(compressed) * _MAX_INFLATE_RATIO:
        raise CorruptDataError(
            f"the loose object {oid} declares {declared} bytes but its file holds only {len(compressed)}; "
            f"no stream that small inflates to that. hint: remove {path}"
        )
    if max_inflated_bytes is not None and declared > max_inflated_bytes:
        raise SizeLimitError(
            f"the loose object {oid} declares {declared} bytes, over the {max_inflated_bytes} allowed. "
            "hint: pass a larger max_inflated_bytes, or None"
        )
    body = head[nul + 1 :]
    try:
        body += inflater.decompress(inflater.unconsumed_tail, max(declared - len(body), 0) + 1)
    except zlib.error:
        return None
    return (number, body) if len(body) == declared and inflater.eof else None


def _encode_entry(obj_type: int, body: bytes) -> bytes:
    size = len(body)
    first = (obj_type << 4) | (size & 0x0F)
    size >>= 4
    out = bytearray()
    while size:
        out.append(first | 0x80)
        first = size & 0x7F
        size >>= 7
    out.append(first)
    return bytes(out) + zlib.compress(body)


def _complete_thin_pack(
    git_dir: pathlib.Path,
    pack: bytes,
    algo: str | None = None,
    *,
    max_inflated_bytes: int | None = DEFAULT_MAX_INFLATED_BYTES,
) -> bytes:
    """Append the delta bases a pack lacks, taken from the repository, and return the self-contained pack.

    Raises :class:`ObjectNotFoundError` naming the bases the repository cannot supply. ``algo`` is the
    repository's object format; by default it is read from the repository's config.
    ``max_inflated_bytes`` is the per-pack inflation cap applied to the pack and to each of the repository's own
    packs that are read to find a base (:class:`~aiogit.errors.SizeLimitError`).
    """
    algo = algo or read_object_format(git_dir)
    width = raw_len(algo)
    wanted = [
        oid.hex() for oid in missing_delta_bases(pack, algo, max_inflated_bytes=max_inflated_bytes)
    ]
    if not wanted:
        return pack
    objects_dir = git_dir / "objects"
    pack_dir = objects_dir / "pack"
    on_disk = [p for p in sorted(pack_dir.glob("pack-*.pack")) if p.with_suffix(".idx").exists()]
    store: PackStore | None = None
    in_packs: dict[bytes, tuple[int, bytes]] = {}
    if sum(p.stat().st_size for p in on_disk) <= spool_threshold():
        # the repository's packs are small: read whole, as they always were
        existing = [p.read_bytes() for p in on_disk]
        if existing:
            in_packs = ObjectSet.from_packs(
                existing, algo, max_inflated_bytes=max_inflated_bytes
            ).objects
    else:
        # too large to read whole: a base is looked up through the pack indexes, one object at a time
        store = PackStore(pack_dir, algo, max_inflated_bytes=max_inflated_bytes)

    def from_store(oid: str) -> tuple[int, bytes] | None:
        assert store is not None
        try:
            return store.read(oid)
        except StoreFallback as exc:
            raise CorruptDataError(f"a base cannot be read from the repository: {exc}") from exc

    appended = bytearray()
    missing: list[str] = []
    try:
        for oid in wanted:
            found = _read_loose(objects_dir, oid, max_inflated_bytes=max_inflated_bytes)
            if found is None:
                found = from_store(oid) if store is not None else in_packs.get(bytes.fromhex(oid))
            if found is None:
                missing.append(oid)
                continue
            appended += _encode_entry(found[0], found[1])
    finally:
        if store is not None:
            store.close()
    if missing:
        raise ObjectNotFoundError(
            f"the pack is built on {len(missing)} object(s) the repository does not have: "
            + ", ".join(missing[:5])
        )
    count = struct.unpack(">I", pack[8:12])[0] + len(wanted)
    body = pack[:8] + struct.pack(">I", count) + pack[12:-width] + bytes(appended)
    return body + hashlib.new(algo, body).digest()


def _verify_pack(pack: bytes, algo: str = "sha1") -> None:
    width = raw_len(algo)
    if len(pack) < 12 + width or pack[:4] != b"PACK":
        raise CorruptDataError("the bundle's pack is truncated or is not a pack")
    if struct.unpack(">I", pack[4:8])[0] not in (2, 3):
        raise CorruptDataError("the bundle's pack has an unsupported version")
    if pack_checksum(pack, algo) != pack[-width:]:
        raise CorruptDataError(
            "the bundle's pack fails its trailing checksum; it is corrupt or truncated"
        )


def _verify_pack_file(path: pathlib.Path, algo: str = "sha1") -> int:
    """:func:`_verify_pack` for a pack in a file, read a megabyte at a time; returns the object count of its header."""
    width = raw_len(algo)
    size = path.stat().st_size
    with open(path, "rb") as handle:
        head = handle.read(12)
        if size < 12 + width or head[:4] != b"PACK":
            raise CorruptDataError("the bundle's pack is truncated or is not a pack")
        if struct.unpack(">I", head[4:8])[0] not in (2, 3):
            raise CorruptDataError("the bundle's pack has an unsupported version")
        digest = hashlib.new(algo, head)
        remaining = size - width - len(head)
        while remaining > 0:
            chunk = handle.read(min(1 << 20, remaining))
            if not chunk:
                raise CorruptDataError("the bundle's pack is truncated or is not a pack")
            digest.update(chunk)
            remaining -= len(chunk)
        trailer = handle.read(width)
    if digest.digest() != trailer:
        raise CorruptDataError(
            "the bundle's pack fails its trailing checksum; it is corrupt or truncated"
        )
    return int(struct.unpack(">I", head[8:12])[0])


class _RepoObjects:
    """Which objects a repository has, asked of its pack indexes and its loose files; it is never listed."""

    def __init__(self, git_dir: pathlib.Path, algo: str) -> None:
        self.objects_dir = git_dir / "objects"
        self.algo = algo
        self._indexes: list[PackIndex] = []
        self.refresh()

    def refresh(self) -> None:
        pack_dir = self.objects_dir / "pack"
        self._indexes = (
            [
                PackIndex(idx, self.algo)
                for idx in sorted(pack_dir.glob("pack-*.idx"))
                if idx.with_suffix(".pack").exists()
            ]
            if pack_dir.is_dir()
            else []
        )

    def __contains__(self, oid: object) -> bool:
        if not isinstance(oid, str):
            return False
        return (
            any(oid in index.oids for index in self._indexes)
            or (self.objects_dir / oid[:2] / oid[2:]).is_file()
        )


def _repo_object_format(git_dir: pathlib.Path) -> str:
    """The repository's hash algorithm: ``extensions.objectformat`` from its config, else ``sha1``."""
    return read_object_format(git_dir)


def _ref_path(git_dir: pathlib.Path, name: str, remote_name: str | None) -> pathlib.Path | None:
    """Where a bundle ref lands, or ``None`` for a ref this installer does not write (HEAD, notes, ...)."""
    for prefix in ("refs/heads/", "refs/tags/"):
        if name.startswith(prefix):
            rest = name[len(prefix) :]
            break
    else:
        return None
    parts = rest.split("/")
    if not all(
        _REF_PART.match(p)
        and p not in (".", "..")
        and not p.endswith((".lock", "."))
        and ".." not in p
        for p in parts
    ):
        raise CorruptDataError(f"the bundle names a ref that is not a valid ref name: {name!r}")
    if remote_name is not None and prefix == "refs/heads/":
        if not _REF_PART.match(remote_name) or remote_name in (".", ".."):
            raise ValueError(f"not a valid remote name: {remote_name!r}")
        return git_dir.joinpath("refs", "remotes", remote_name, *parts)
    return git_dir.joinpath("refs", prefix.split("/")[1], *parts)


# ----------------------------------------------------------------------
# apply
# ----------------------------------------------------------------------


def apply_bundle(
    git_dir: pathlib.Path | str,
    bundle: Bundle,
    *,
    remote_name: str | None = None,
    object_format: str | None = None,
    max_inflated_bytes: int | None = DEFAULT_MAX_INFLATED_BYTES,
    consume: bool = False,
) -> dict[str, str]:
    """Install ``bundle`` into the repository at ``git_dir`` and return the refs written (name as written -> oid).

    The order is: every prerequisite must already be present (loose or packed) or
    :class:`BundlePrerequisiteError` is raised and nothing is written; the pack's checksum must match
    (:class:`~aiogit.errors.CorruptDataError` otherwise); a thin pack is completed from the repository's own
    objects; the pack and its index are written; every ref's object must be in the repository after indexing
    (the pack files are removed again if one is not); only then are refs written. Branches go to
    ``refs/heads/<name>``, or to ``refs/remotes/<remote_name>/<name>`` when ``remote_name`` is given; tags go to
    ``refs/tags/``. Other refs (``HEAD``, notes) are not written.

    A bundle whose ``@object-format`` differs from the repository's hash algorithm is refused with
    :class:`~aiogit.errors.ProtocolError` before anything is written. The repository's algorithm is
    ``object_format`` when given, else ``extensions.objectformat`` in its config, else ``sha1``.

    ``max_inflated_bytes`` is the per-pack cap on the bytes a pack inflates to and its deltas reconstruct, applied
    to the bundle's pack and to the repository's packs read to complete a thin one; off by default
    (:class:`~aiogit.errors.SizeLimitError` past it, before anything is written).

    **A pack in a file.** A bundle whose pack is a file (``bundle.pack_path``: :func:`~aiogit.fetch_bundle` with
    ``spool_threshold``, or :func:`~aiogit.parse_bundle_file`) is never read into memory: the trailing checksum is
    verified a megabyte at a time and the pack is indexed in one pass, completed from the repository's own objects when it
    is thin, as :meth:`~aiogit.core.repository.fetch.NativePackStore.save_file` does. The file is copied into the
    repository, or with ``consume=True`` moved there (a rename when the volume is the same) and gone from where it was.
    A thin pack whose bases the repository lacks is :class:`~aiogit.errors.ObjectNotFoundError`, as for one in memory.
    """
    git_dir = pathlib.Path(git_dir)
    objects_dir = git_dir / "objects"
    if not objects_dir.is_dir():
        raise NotARepositoryError(f"{git_dir} has no objects directory; it is not a git directory")
    pack_dir = objects_dir / "pack"
    sweep_stale_temps(git_dir)

    repo_format = object_format or _repo_object_format(git_dir)
    if bundle.object_format != repo_format:
        raise BundleFormatError(
            f"the bundle's objects are {bundle.object_format} but the repository uses {repo_format}; "
            "a bundle of the other hash algorithm cannot be applied; fetch from the server instead"
        )

    have = _RepoObjects(git_dir, repo_format)
    missing = [oid for oid in bundle.prerequisites if oid not in have]
    if missing:
        raise BundlePrerequisiteError(missing)

    targets = {name: _ref_path(git_dir, name, remote_name) for name in bundle.refs}

    pack: bytes | None = None
    if bundle.pack_path is not None:
        count = _verify_pack_file(bundle.pack_path, repo_format)
    else:
        _verify_pack(bundle.pack_data, repo_format)
        pack = _complete_thin_pack(
            git_dir, bundle.pack_data, repo_format, max_inflated_bytes=max_inflated_bytes
        )
        count = struct.unpack(">I", pack[8:12])[0]

    before = set(pack_dir.glob("pack-*")) if pack_dir.is_dir() else set()
    pack_path: pathlib.Path | None = None
    idx_path: pathlib.Path | None = None
    try:
        # a bundle may carry no new object (its refs name objects the repository holds): there is no pack to index
        if count:
            store = NativePackStore(pack_dir, repo_format, max_inflated_bytes=max_inflated_bytes)
            if pack is not None:
                pack_path, idx_path = store.save(pack)
            else:
                assert bundle.pack_path is not None
                try:
                    pack_path, idx_path = store.save_file(
                        bundle.pack_path, move=consume, fix_thin=True
                    )
                except ThinPackError as exc:
                    raise ObjectNotFoundError(
                        f"the pack is built on {len(exc.missing) or 'some'} object(s) the repository does not have: "
                        + ", ".join(exc.missing[:5])
                    ) from exc
            have.refresh()
        absent = [oid for oid in bundle.refs.values() if oid not in have]
        if absent:
            raise CorruptDataError(
                f"the bundle names {len(absent)} ref tip(s) that its pack does not contain: "
                + ", ".join(absent[:5])
            )
    except BaseException:
        # remove only what this call wrote: a pack with the same name may predate it
        for written_path in (pack_path, idx_path):
            if written_path is not None and written_path not in before:
                written_path.unlink(missing_ok=True)
        raise

    written: dict[str, str] = {}
    for name, path in targets.items():
        if path is None:
            continue
        locked_write_bytes(path, bundle.refs[name].encode("ascii") + b"\n")
        written[str(path.relative_to(git_dir).as_posix())] = bundle.refs[name]
    return written


# ----------------------------------------------------------------------
# clone
# ----------------------------------------------------------------------


def _creation_key(index_and_info: tuple[int, BundleInfo]) -> tuple[int, int]:
    index, info = index_and_info
    token = info.extra.get("creationToken", "")
    return (int(token) if token.isdigit() else index, index)


_MAX_LIST_DEPTH = 1  # a list named by the server may name one more list; that one must name bundles


class _Budget:
    """What is left of ``max_bytes`` across every download of one clone."""

    def __init__(self, limit: int | None) -> None:
        self.remaining = limit

    def spend(self, used: int) -> None:
        if self.remaining is not None:
            self.remaining = max(self.remaining - used, 0)


async def _walk_bundles(
    infos: list[BundleInfo],
    settings: dict[str, str],
    budget: _Budget,
    *,
    timeout: int,
    token: str | None,
    repo_url: str,
    max_bundle_bytes: int | None = None,
    policy: HttpPolicy | None = None,
    depth: int = 0,
    path: frozenset[str] = frozenset(),
    spool_dir: pathlib.Path | None = None,
) -> AsyncIterator[Bundle]:
    """Yield the bundles ``infos`` lead to, in the order to apply them, following bundle lists.

    ``mode=all`` (the default) yields every entry in ``creationToken`` order (else listed order); ``mode=any``
    yields one: the newest entry if its bundle has no prerequisites, else the first. An entry that turns out to be a
    list is expanded in place with its own settings, to a nesting of one list inside a list; deeper nesting and a
    list that names an ancestor are refused.
    """
    ordered = [info for _, info in sorted(enumerate(infos), key=_creation_key)]
    any_mode = settings.get("mode", "all") != "all"
    if any_mode and len(ordered) > 1:
        candidates = [ordered[-1], ordered[0]]
    else:
        candidates = ordered[:1] if any_mode else ordered
    for position, info in enumerate(candidates):
        if info.uri in path:
            raise ProtocolError(
                f"the bundle lists form a cycle at {info.uri}; the server's bundle-uri answer is not usable",
                url=info.uri,
            )
        probe = any_mode and len(candidates) > 1 and position == 0
        got = await fetch_bundle_or_list(
            info.uri,
            max_bytes=budget.remaining,
            timeout=timeout,
            token=token,
            repo_url=repo_url,
            self_contained_only=probe,
            max_bundle_bytes=max_bundle_bytes,
            policy=policy,
            spool_threshold=None if spool_dir is None else spool_threshold(),
            temp_dir=spool_dir,
        )
        budget.spend(got.received_bytes)
        if isinstance(got, DeclinedBundle):
            continue  # the newest bundle is incremental: fall back to the first
        if isinstance(got, BundleList):
            if depth >= _MAX_LIST_DEPTH + 1:
                raise ProtocolError(
                    f"{info.uri} is a bundle list nested deeper than one level; refusing to follow it",
                    url=info.uri,
                )
            async for bundle in _walk_bundles(
                got.bundles,
                got.settings,
                budget,
                timeout=timeout,
                token=token,
                repo_url=repo_url,
                max_bundle_bytes=max_bundle_bytes,
                policy=policy,
                depth=depth + 1,
                path=path | {info.uri},
                spool_dir=spool_dir,
            ):
                yield bundle
        else:
            yield got
        if any_mode:
            return


async def _server_branches(
    client: GitProtocolV2Client, advertised: dict[str, str]
) -> dict[str, str]:
    """The server's branches (``refs/heads/*``) and their current tips: ``ls-refs`` when the server has it, else
    the branches of the ref advertisement already read."""
    try:
        listed = {
            ref.name: ref.oid
            for ref in await client.ls_refs(["refs/heads/"], peel=False, symrefs=False)
        }
    except ProtocolError:
        listed = advertised
    return {n: o for n, o in listed.items() if n.startswith("refs/heads/")}


def _update_remote_branches(
    git_dir: pathlib.Path, branches: dict[str, str], held: Container[str]
) -> None:
    """Point ``refs/remotes/origin/<branch>`` at the server's tip for every branch it advertises.

    A branch whose tip is not in the repository is skipped rather than left dangling. Remote-tracking refs the
    bundles wrote for a branch the server no longer has are removed, as ``fetch --prune`` would.
    """
    from ... import ops

    remote_dir = git_dir / "refs" / "remotes" / "origin"
    kept: set[pathlib.Path] = set()
    for name, oid in branches.items():
        path = _ref_path(git_dir, name, "origin")
        if path is None or oid not in held:
            continue
        ops._write_ref(path, oid)
        kept.add(path)
    for stale in remote_dir.rglob("*"):
        if stale.is_file() and stale not in kept:
            with ref_lock(stale):
                stale.unlink(missing_ok=True)


async def clone_with_bundle(
    repo_url: str,
    dest: pathlib.Path,
    timeout: int = 300,
    checkout: bool = True,
    on_progress: ProgressCallback | None = None,
    *,
    token: str | None = None,
    auto_resolve_token: bool = True,
    max_bytes: int | None = None,
    require_filter: bool = True,
    max_bundle_bytes: int | None = None,
    policy: HttpPolicy | None = None,
    fallback_to_fetch: bool = False,
    credentials: CredentialManager | None = None,
    max_inflated_bytes: int | None = DEFAULT_MAX_INFLATED_BYTES,
) -> NativeGitResult:
    """Clone ``repo_url`` into ``dest``, downloading the bundles the server lists instead of a full pack.

    With ``bundle.mode=all`` every listed bundle is downloaded in creation order (``creationToken``, else listing
    order); with ``any``, one. ``max_bytes`` bounds all downloads together (bundle lists, bundles, then the
    incremental fetch), counted exactly from the bytes received: past it the result fails with
    :class:`~aiogit.errors.SizeLimitError`. ``max_bundle_bytes`` bounds each bundle separately; a ``Content-Length``
    above the remaining budget or above it refuses the download before its body is read. What the bundles lack is fetched with their tips as ``have`` lines. A server that does not
    advertise ``bundle-uri`` or lists none gets a plain :func:`aiogit.ops.clone`.

    ``max_inflated_bytes`` is the per-pack inflation cap of :func:`apply_bundle`, of the incremental fetch and of
    the fill rounds; off by default.

    ``credentials`` is the :class:`~aiogit.auth.credentials.CredentialManager` that resolves the token (once); it is
    not consulted when ``token`` is given.

    ``policy`` is the :class:`~aiogit.core.transport.guarded.HttpPolicy` of the requests to the repository and, with
    cross-host redirects always allowed, of the bundle downloads (see :func:`~aiogit.fetch_bundle`).

    A bundle that cannot be downloaded or applied fails the clone with the error, as before. With
    ``fallback_to_fetch=True``, as git treats a failed bundle as an optimisation failure, the bundles applied so far
    are discarded and the clone is done by :func:`aiogit.ops.clone`, but only when ``dest`` did not exist before
    this call (an existing directory is never emptied: the clone fails with the bundle's error). A size limit
    (``max_bytes``, ``max_bundle_bytes``, the decoded-size cap) and a bundle of another hash algorithm than the
    server's (:class:`BundleFormatError`) are never papered over: they fail the clone either way.
    """
    from ... import ops  # a module-level import would be circular
    from ...progress import ProgressTracker

    token = ops._resolve_token(repo_url, token, auto_resolve_token, credentials)

    async def plain() -> NativeGitResult:
        return await ops.clone(
            repo_url,
            dest,
            timeout=timeout,
            checkout=checkout,
            on_progress=on_progress,
            token=token,
            auto_resolve_token=False,
            max_bytes=max_bytes,
            require_filter=require_filter,
            max_inflated_bytes=max_inflated_bytes,
            policy=policy,
        )

    client = GitProtocolV2Client(
        repo_url, timeout=timeout, token=token, require_filter=require_filter, policy=policy
    )
    try:
        listed = await list_bundles(client)
    except AiogitError:
        return await plain()
    if not listed.bundles:
        return await plain()

    tracker = ProgressTracker(on_progress, url=repo_url)
    try:
        refs = await ops.ls_remote_or_raise(
            repo_url, timeout, token=token, auto_resolve_token=False, policy=policy
        )
        tracker.discovered(len(refs))
        branch, head_oid = ops._pick_branch(refs)
        if not head_oid:
            return ops._failure(AiogitError("no HEAD ref in the advertisement"), url=repo_url)

        server_format = await client.object_format()
        created = not dest.exists()
        git_dir = await ops._init_repo_layout(dest, repo_url, object_format=server_format)
        budget = _Budget(max_bytes)
        filters: set[str] = set()
        tips: set[str] = set()
        applied = 0
        try:
            async for bundle in _walk_bundles(
                listed.bundles,
                listed.settings,
                budget,
                timeout=timeout,
                token=token,
                repo_url=repo_url,
                max_bundle_bytes=max_bundle_bytes,
                policy=policy,
                spool_dir=git_dir / "objects" / "pack",
            ):
                try:
                    written = apply_bundle(
                        git_dir,
                        bundle,
                        remote_name="origin",
                        object_format=server_format,
                        max_inflated_bytes=max_inflated_bytes,
                        consume=True,
                    )
                finally:
                    bundle.close()
                if bundle.filter:
                    filters.add(bundle.filter)
                tips.update(written.values())
                tips.update(bundle.refs.values())
                applied += 1
        except (AiogitError, OSError) as caught:
            # a write that failed (disk full, permission) is a local failure like any other bundle failure
            exc = (
                caught
                if isinstance(caught, AiogitError)
                else LocalRepositoryError(
                    f"cannot write the bundle into {git_dir}: {caught}", cause=caught
                )
            )
            if not (
                fallback_to_fetch
                and created
                and not isinstance(exc, SizeLimitError | BundleFormatError)
            ):
                if exc is caught:
                    raise
                raise exc from caught
            shutil.rmtree(dest, ignore_errors=True)  # only what this call created
            return await plain()
        if not applied:
            return await plain()
        remaining = budget.remaining

        pack_dir = git_dir / "objects" / "pack"
        branches = await _server_branches(client, refs)
        held = _RepoObjects(git_dir, server_format)
        wanted = sorted(oid for oid in {head_oid, *branches.values()} if oid not in held)
        if wanted:
            fetcher = GitProtocolV2Client(
                repo_url,
                timeout=timeout,
                progress=tracker,
                token=token,
                max_bytes=remaining,
                require_filter=require_filter,
                policy=policy,
            )
            try:
                got = await request_pack(fetcher, wanted, pack_dir=pack_dir, have_oids=sorted(tips))
                try:
                    store = NativePackStore(pack_dir, max_inflated_bytes=max_inflated_bytes)
                    if got.pack_path is None:
                        with got.open() as handle:
                            extra = _complete_thin_pack(
                                git_dir, handle.read(), max_inflated_bytes=max_inflated_bytes
                            )
                        store.save(extra)
                    else:
                        try:
                            store.save_file(got.pack_path, move=True, fix_thin=True)
                        except ThinPackError as exc:
                            raise ObjectNotFoundError(
                                "the pack is built on object(s) the repository does not have: "
                                + ", ".join(exc.missing[:5])
                            ) from exc
                finally:
                    got.close()
            except (EmptyPackError, ObjectNotFoundError):
                # the server's answer cannot be completed from what we hold: take the whole history instead
                # fetched whole first, written, and only then are the old packs dropped: removing them
                # before the new ones are on disk leaves refs naming objects that no pack holds
                old_packs = {*pack_dir.glob("pack-*.idx"), *pack_dir.glob("pack-*.pack")}
                async with GitProtocolV2Client(
                    repo_url,
                    timeout=timeout,
                    progress=tracker,
                    token=token,
                    max_bytes=remaining,
                    require_filter=require_filter,
                    policy=policy,
                ) as whole:
                    landed = await fetch_and_save_pack_set(
                        whole,
                        git_dir,
                        wanted,
                        progress=tracker,
                        max_inflated_bytes=max_inflated_bytes,
                    )
                kept = {path for pair in landed.paths for path in pair}
                for old in sorted(old_packs - kept, key=lambda path: path.suffix != ".idx"):
                    old.unlink(missing_ok=True)

        _update_remote_branches(git_dir, branches, _RepoObjects(git_dir, server_format))
        pack_files = sorted(pack_dir.glob("pack-*.pack"))
        pack_size = sum(path.stat().st_size for path in pack_files)
        # packs that fit in memory go to the fill as they always did; larger ones are read through their indexes
        held_packs = (
            [path.read_bytes() for path in pack_files] if pack_size <= spool_threshold() else None
        )
        ops._write_ref(git_dir / "refs" / "heads" / branch, head_oid)
        ops._write_ref(git_dir / "refs" / "remotes" / "origin" / branch, head_oid)
        ops._write_ref(git_dir / "HEAD", f"ref: refs/heads/{branch}")

        object_count = PackStore(pack_dir, server_format).count()
        if checkout:
            object_count = await ops._fill_missing_and_checkout(
                repo_url,
                git_dir,
                head_oid,
                dest,
                held_packs,
                timeout,
                progress=tracker,
                max_bytes=remaining,
                require_filter=require_filter,
                token=token,
                max_inflated_bytes=max_inflated_bytes,
                policy=policy,
            )
        tracker.done(object_count)
        note = ""
        if filters:
            seen = ", ".join(sorted(filters))
            note = f"; the bundles were made with filter {seen}, so the objects they omit " + (
                "were fetched from the server during checkout"
                if checkout
                else "stay missing until a checkout fetches them"
            )
        return ops.NativeGitResult(
            success=True,
            output=f"cloned {repo_url} to {dest} through {applied} bundle(s)" + note,
            error="",
            returncode=0,
            commit_oid=head_oid,
            pack_size=pack_size,
            object_count=object_count,
        )
    except Exception as exc:
        return ops._failure(exc, url=repo_url)
