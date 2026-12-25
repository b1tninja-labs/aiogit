"""Git object extraction, index writing, and working directory checkout.

Reading a tree and writing blobs to disk is only half of a checkout. The
other half is the *index* (``.git/index``): git's status and diff machinery
read it to decide what is tracked. Without it a clone leaves every file
reported as both deleted (per HEAD) and untracked (per the empty index),
so :func:`write_index` is part of the checkout path rather than a nicety.
"""

from __future__ import annotations

import contextlib
import hashlib
import os
import re
import stat
import struct
import zlib
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Self

from ...errors import (
    CommitNotFoundError,
    CorruptDataError,
    SizeLimitError,
    WorktreeConflictError,
)
from ..objects.format import (
    ALGORITHMS,
    DEFAULT_FORMAT,
    empty_blob_oid,
    format_of_hex,
    hex_len,
    raw_len,
    read_object_format,
    require_same_format,
)
from .atomic import atomic_symlink, atomic_write_bytes, locked_write_bytes
from .boundedread import MAX_INDEX_BYTES, MAX_INDEX_ENTRIES, read_bounded_bytes
from .fetch import _MAX_INFLATE_RATIO, DEFAULT_MAX_INFLATED_BYTES, ObjectSet
from .packstore import PackStore, StoreFallback

# Git tree modes.
#
# Compare these numerically, not as strings. Git writes a tree's mode as
# ``40000`` (five digits) in a tree object, while the index and documentation
# use the six-digit ``040000``. A string comparison against either spelling
# misses the other, which silently classifies directories as blobs and puts
# them in the index -- where git's parser then rejects the entry.
MODE_BLOB = 0o100644
MODE_EXEC = 0o100755
MODE_SYMLINK = 0o120000
MODE_TREE = 0o040000
MODE_SUBMODULE = 0o160000

# Modes that are files for index purposes (not trees, not gitlinks).
_FILE_MODES = {MODE_BLOB, MODE_EXEC, MODE_SYMLINK}

# The empty blob. Git never stores it -- it synthesises the object from this
# well-known digest -- so a tree may reference it with no pack containing it.
# Treating it as missing leaves files absent from the working tree.
EMPTY_BLOB_OID = "e69de29bb2d1d6434b8b5ae96ce6502e1be9d9c4"
# The same object in a SHA-256 repository.
EMPTY_BLOB_OID_SHA256 = empty_blob_oid("sha256")

# A tree nested deeper than this, or holding more entries than this once every subtree is counted, is refused.
# Real repositories stay far below both; a hostile one can reach either with a few small objects, because a loose
# object is not checked against its name and one tree may be named by many entries.
MAX_TREE_DEPTH = 256
MAX_TREE_ENTRIES = 2_000_000


def _safe_component(name: str) -> bool:
    """False for a path component that would leave the working tree or reach into ``.git`` when written."""
    if name in ("", ".", "..") or "\0" in name or "/" in name:
        return False
    if os.name == "nt" and ("\\" in name or ":" in name):
        return False
    return name.rstrip(". ").casefold() != ".git"


_OID_RE = re.compile(r"^(?:[0-9a-fA-F]{40}|[0-9a-fA-F]{64})$")
_HEX_RE = re.compile(r"^[0-9a-fA-F]+$")


@dataclass
class TreeEntry:
    """One entry of a tree object.

    ``mode`` is the octal mode as an integer, so that ``0o40000`` compares
    equal regardless of how many leading zeros a caller writes.
    """

    name: str
    mode: int
    oid: str

    @property
    def is_tree(self) -> bool:
        return self.mode == MODE_TREE

    @property
    def is_submodule(self) -> bool:
        return self.mode == MODE_SUBMODULE

    @property
    def is_symlink(self) -> bool:
        return self.mode == MODE_SYMLINK

    @property
    def is_executable(self) -> bool:
        return self.mode == MODE_EXEC

    @property
    def is_blob(self) -> bool:
        return self.mode in (MODE_BLOB, MODE_EXEC)


class ObjectExtractor:
    """Extract git objects from pack files and lay out a working tree.

    The repository's object format (``extensions.objectformat`` in its config, else ``sha1``) sets the size of
    the object ids in trees and packs; pass ``algo`` to override it.

    An object is read out of the repository's packs through the pack's ``.idx``: the entry and the deltas it hangs
    from are inflated, the pack file is mapped (not read) for as long as that takes, and a bounded cache keeps the
    bases just rebuilt. Nothing else in the pack is touched, so a commit costs a commit in a pack of any size. A pack
    whose index cannot be read, or an entry that does not check out against its name, is read the old way instead:
    every pack whole, resolved in memory (:class:`ObjectSet`), which is also how :meth:`extract_all_objects` and
    :meth:`list_objects` read. ``max_inflated_bytes`` caps the bytes a pack inflates to and its deltas reconstruct
    in that whole read (:meth:`ObjectSet.from_packs`), and the size of any one entry or rebuilt object in the
    one-at-a-time read; it is ``None``, off, because a repository this library cloned may legitimately hold packs of
    tens of gigabytes, and a caller who reads a repository it did not make should set it. Whatever it is, a pack
    entry that declares more bytes than its remaining compressed bytes could ever inflate to, and a loose object that
    does the same, are :class:`~aiogit.errors.CorruptDataError` before anything is inflated.

    No pack stays mapped once a method returns, so a pack can be replaced or deleted (a mapped file cannot be on
    Windows). :meth:`hold`, or ``with extractor:``, keeps them mapped across many reads, and :meth:`close` ends it.
    """

    def __init__(
        self,
        git_dir: Path,
        algo: str | None = None,
        *,
        max_inflated_bytes: int | None = DEFAULT_MAX_INFLATED_BYTES,
    ):
        self.git_dir = git_dir
        self.max_inflated_bytes = max_inflated_bytes
        self.algo = algo or read_object_format(git_dir)
        self.objects_dir = git_dir / "objects"
        self._objects_str = str(self.objects_dir)
        self.pack_dir = self.objects_dir / "pack"
        # Resolved object tables, built on first use and reused: resolving a
        # pack's delta chains is expensive, and a checkout asks for thousands
        # of objects.
        self._pack_cache: list[ObjectSet] | None = None
        self._store = PackStore(self.pack_dir, self.algo, max_inflated_bytes=max_inflated_bytes)

        # Hex OIDs the working tree needed but no pack could supply. Populated
        # during checkout so a caller can fetch them and check out again.
        self.missing_blobs: set[str] = set()

    # ------------------------------------------------------------------
    # Object access
    # ------------------------------------------------------------------

    def _loose_object(self, oid: str) -> bytes | None:
        """Read a loose (non-pack) object, if present.

        A loose object is a zlib stream holding ``<type> <length>\\0<body>``, so
        the header has to be stripped before the body is returned. Returning the
        decompressed stream whole would put a literal ``blob 1234\\0`` at the
        start of every checked-out file.
        """
        # opened directly: asking whether it exists first costs a second system call, and with the pack lookup
        # now cheap that call was the largest part of reading a packed object
        path = os.path.join(self._objects_str, oid[:2], oid[2:])
        try:
            with open(path, "rb") as handle:
                raw = handle.read()
        except OSError:
            return None
        lie: CorruptDataError | SizeLimitError | None = None
        try:
            # The header names the body's size, so inflate the header first and then no more than that: a
            # deflate bomb stored as a loose object stops at what it declares.
            inflater = zlib.decompressobj()
            head = inflater.decompress(raw, 64)
            # Split at the first NUL: everything before it is "<type> <length>".
            nul = head.find(b"\0")
            if nul == -1:
                return head if inflater.eof else None
            declared = int(head[:nul].split(b" ")[1])
            if declared > len(raw) * _MAX_INFLATE_RATIO:
                lie = CorruptDataError(
                    f"the loose object {oid} declares {declared} bytes but its file holds only {len(raw)}; "
                    f"no stream that small inflates to that. hint: remove {path}"
                )
            elif self.max_inflated_bytes is not None and declared > self.max_inflated_bytes:
                lie = SizeLimitError(
                    f"the loose object {oid} declares {declared} bytes, over the {self.max_inflated_bytes} "
                    "allowed. hint: pass a larger max_inflated_bytes, or None"
                )
            if lie is None:
                body = head[nul + 1 :]
                body += inflater.decompress(
                    inflater.unconsumed_tail, max(declared - len(body), 0) + 1
                )
        except Exception:
            return None
        if lie is not None:
            raise lie
        return body if len(body) <= declared else None

    def _pack_sets(self) -> list[ObjectSet]:
        """Resolved object tables, one per pack, cached after first use.

        Reading an object out of a pack is not the same as reading it: most
        entries are deltas, and a delta's payload is not the object. The pack
        module returns the stored bytes verbatim, which would put raw delta
        instructions on disk as if they were file contents. So we resolve
        through :class:`ObjectSet`, which reconstructs every object from its
        base chain.
        """
        if self._pack_cache is not None:
            return self._pack_cache

        packs: list[bytes] = []
        for pack_file in sorted(self.pack_dir.glob("pack-*.pack")):
            if not pack_file.with_suffix(".idx").exists():
                continue
            try:
                packs.append(pack_file.read_bytes())
            except OSError:
                continue

        if not packs:
            self._pack_cache = []
            return self._pack_cache

        merged = ObjectSet.from_packs(packs, self.algo, max_inflated_bytes=self.max_inflated_bytes)
        self._pack_cache = [merged]
        return self._pack_cache

    @contextlib.contextmanager
    def hold(self) -> Iterator[ObjectExtractor]:
        """Keep the packs mapped for the block, so many reads do not each map and unmap them."""
        self._store.hold()
        try:
            yield self
        finally:
            self._store.release()

    def __enter__(self) -> Self:
        self._store.hold()
        return self

    def __exit__(self, *exc: object) -> None:
        self._store.release()

    def close(self) -> None:
        """Unmap every pack and drop what was cached. The extractor stays usable."""
        self._store.close()

    def pack_oids_with_prefix(self, prefix: str) -> list[str]:
        """Hex names in the repository's packs that start with ``prefix``, read from the indexes when they can be."""
        if self._store.usable:
            return list(self._store.oids_with_prefix(prefix))
        return [
            key.hex()
            for object_set in self._pack_sets()
            for key in object_set.objects
            if key.hex().startswith(prefix)
        ]

    def _pack_object(self, oid: str) -> bytes | None:
        """Read a resolved object from whichever pack contains it."""
        try:
            found = self._store.read(oid)
        except StoreFallback:
            pass
        else:
            return None if found is None else found[1]
        for object_set in self._pack_sets():
            found = object_set.objects.get(bytes.fromhex(oid))
            if found is not None:
                return found[1]
        return None

    async def extract_object(self, oid: str) -> bytes | None:
        """Return the body of ``oid`` with deltas applied, or None.

        The result is the object's true content: for a delta entry that means
        the reconstructed bytes, not the delta.
        """
        # The empty blob is never stored. Git synthesises it on demand, and its
        # digest is a fixed constant, so a repository can legitimately reference
        # it without any pack containing it.
        if oid == empty_blob_oid(self.algo):
            return b""
        if not _OID_RE.match(oid):
            return None

        data = self._loose_object(oid)
        if data is not None:
            return data
        return self._pack_object(oid)

    async def list_objects(self) -> dict[str, bytes]:
        """Return every object reachable from the stored packs.

        Keys are OIDs; values are raw (uncompressed) object bodies.
        """
        return await self.extract_all_objects()

    async def count_pack_objects(self) -> int:
        """How many distinct objects the repository's packs hold: ``len(await list_objects())`` without the objects.

        Counted from the pack indexes (a name in two packs once), so no entry is inflated. A pack whose index
        cannot be read is counted by reading the packs whole, as :meth:`list_objects` does.
        """
        if not self._store.usable:
            return len(await self.extract_all_objects())
        return self._store.count()

    async def extract_all_objects(self) -> dict[str, bytes]:
        """Extract every object from every pack, with deltas applied."""
        objects: dict[str, bytes] = {}

        for object_set in self._pack_sets():
            for oid, (_obj_type, body) in object_set.objects.items():
                objects[oid.hex()] = body

        return objects

    def loose_oids(self) -> list[str]:
        """Hex OIDs of the loose objects stored in this repository."""
        out: list[str] = []
        base = self.objects_dir
        if not base.is_dir():
            return out

        for prefix in base.iterdir():
            if not prefix.is_dir() or len(prefix.name) != 2:
                continue
            if prefix.name in ("pack", "info"):
                continue
            for body in prefix.iterdir():
                if body.is_file() and len(body.name) == hex_len(self.algo) - 2:
                    out.append(prefix.name + body.name)

        return out

    # ------------------------------------------------------------------
    # Tree / commit parsing
    # ------------------------------------------------------------------

    def parse_tree(self, data: bytes) -> list[TreeEntry]:
        """Parse a tree object into its entries, in on-disk order."""
        entries: list[TreeEntry] = []
        pos = 0

        while pos < len(data):
            null = data.find(b"\0", pos)
            if null == -1:
                break
            header = data[pos:null].decode("utf-8", errors="replace")
            pos = null + 1

            width = raw_len(self.algo)
            oid_bytes = data[pos : pos + width]
            pos += width
            if len(oid_bytes) != width:
                break

            parts = header.split(" ", 1)
            if len(parts) != 2:
                continue
            mode_text, name = parts
            try:
                mode = int(mode_text, 8)
            except ValueError:
                continue
            entries.append(TreeEntry(name=name, mode=mode, oid=oid_bytes.hex()))

        return entries

    async def extract_tree(self, tree_oid: str) -> list[TreeEntry]:
        """Parse the tree with OID ``tree_oid``."""
        data = await self.extract_object(tree_oid)
        if not data:
            return []
        return self.parse_tree(data)

    def parse_commit(self, data: bytes) -> str | None:
        """Return the tree OID named by a commit object."""
        # The header ends at the first blank line; the message may contain
        # anything, so only scan the header.
        header = data.split(b"\n\n", 1)[0]
        for line in header.split(b"\n"):
            if line.startswith(b"tree "):
                tree = line[5:].decode("ascii", "replace").strip()
                if not _HEX_RE.match(tree):
                    raise CorruptDataError(
                        f"commit names {tree[:80]!r} as its tree, which is not an object id"
                    )
                return tree
        return None

    # ------------------------------------------------------------------
    # Checkout
    # ------------------------------------------------------------------

    async def checkout_commit(self, commit_oid: str, dest: Path) -> list[TreeEntry]:
        """Make ``dest`` and ``.git/index`` match ``commit_oid`` exactly.

        What the repository tracked before is read from the existing index. A tracked file the commit no longer
        has is deleted, and so is a directory that deleting it leaves empty. Nothing is touched when that would
        lose work: an untracked file that a checked-out path would overwrite, or a tracked file with local
        modifications that the checkout would overwrite or delete, raises :class:`WorktreeConflictError`
        naming the paths, before any file is written. A file the commit shares unchanged with the index is
        left alone, so local edits to it survive.

        Returns the entries of the commit's tree (directories included, each named by its full path), so
        callers can report what landed.
        """
        if len(commit_oid) in (hex_len(a) for a in ALGORITHMS):
            require_same_format(self.algo, format_of_hex(commit_oid), what=f"commit {commit_oid}")
        with self.hold():
            return await self._checkout_commit(commit_oid, dest)

    async def _checkout_commit(self, commit_oid: str, dest: Path) -> list[TreeEntry]:
        commit_data = await self.extract_object(commit_oid)
        if not commit_data:
            raise CommitNotFoundError(f"commit {commit_oid} not found")

        tree_oid = self.parse_commit(commit_data)
        if not tree_oid:
            raise CorruptDataError("commit object has no tree line")

        entries: list[TreeEntry] = []
        await self._collect_tree(tree_oid, "", entries)

        new = {e.name: e for e in entries if not e.is_tree}
        old = read_index(self.git_dir) or {}
        removals = _plan_removals(dest, old, new)
        _refuse_conflicts(dest, old, new, removals)

        keep = _keep_paths(new)  # once: it names every directory of the new tree
        for rel in sorted(removals):
            _remove_tracked(dest, rel, old[rel], keep=keep)

        for rel, entry in sorted(new.items()):
            await self._write_entry(dest, rel, entry, old.get(rel))

        # Blobs, symlinks and gitlinks belong in the index. Trees do not: a
        # directory is implicit in the paths of its contents, and writing a tree
        # entry makes git's parser fail with "unknown index entry format".
        #
        # A gitlink (mode 160000) is indexed like any other entry -- it records
        # the commit of another repository, and git reports the path as deleted
        # if the entry is missing even though the directory exists on disk.
        #
        # The index is written even when it is empty: a commit that removes every
        # file must not leave the old entries behind.
        write_index(self.git_dir, list(new.values()))

        return entries

    async def _collect_tree(
        self,
        tree_oid: str,
        prefix: str,
        out: list[TreeEntry],
        above: tuple[str, ...] = (),
        memo: dict[str, list[TreeEntry]] | None = None,
    ) -> None:
        """Every entry under a tree, each named by its full path from the root.

        ``memo`` keeps each tree's parsed entries, so a tree that many entries name is read from disk once.
        """
        if memo is None:
            memo = {}
        if tree_oid in above:
            raise CorruptDataError(f"tree {tree_oid} contains itself")
        if len(above) >= MAX_TREE_DEPTH:
            raise CorruptDataError(
                f"trees are nested more than {MAX_TREE_DEPTH} deep at {prefix!r}"
            )
        if tree_oid not in memo:
            memo[tree_oid] = await self.extract_tree(tree_oid)
        for entry in memo[tree_oid]:
            if not _safe_component(entry.name):
                raise CorruptDataError(
                    f"tree {tree_oid} has an entry named {entry.name!r}, which cannot be checked out"
                )
            rel = f"{prefix}{entry.name}" if prefix else entry.name
            out.append(_with_path(entry, rel))
            if len(out) > MAX_TREE_ENTRIES:
                raise CorruptDataError(f"the tree holds more than {MAX_TREE_ENTRIES} entries")
            if entry.is_tree:
                await self._collect_tree(entry.oid, rel + "/", out, (*above, tree_oid), memo)

    async def _write_entry(
        self, dest: Path, rel: str, entry: TreeEntry, before: TreeEntry | None
    ) -> None:
        """Put one entry on disk, unless the index already had it and the file is there."""
        path = dest / rel

        if entry.is_tree:
            path.mkdir(parents=True, exist_ok=True)
            return

        if entry.is_submodule:
            # A gitlink records a commit of another repository. Without
            # fetching that repo there is no content to write, but the path
            # must still exist as a directory: git tracks gitlinks by
            # creating an empty directory, and reports the entry as deleted
            # otherwise.
            path.mkdir(parents=True, exist_ok=True)
            return

        if (
            before is not None
            and before.oid == entry.oid
            and before.mode == entry.mode
            and (path.is_symlink() or path.exists())
        ):
            return

        blob = await self.extract_object(entry.oid)
        if blob is None:
            # A blob:none filter clone omits blob bodies, and a shallow
            # pack can reference blobs the server never sent. Either way
            # there is nothing to write, but the entry is still indexed and
            # the caller needs to know so it can fetch the object.
            self.missing_blobs.add(entry.oid)
            return

        if entry.is_symlink:
            # The blob body is the link target.
            _write_symlink(path, _decode_path(blob))
            return

        # Written beside the target and renamed over it (which also replaces a symlink rather than following
        # it), with the mode set first: the file is never half-written, nor briefly without its executable bit.
        atomic_write_bytes(
            path,
            blob,
            fsync=False,
            before_replace=lambda tmp: _set_executable(tmp, entry.is_executable),
        )

    # Back-compat alias for callers expecting the old dict-shaped helper.
    async def extract_tree_dict(self, tree_oid: str) -> dict[str, tuple[str, str]]:
        """Return a tree as a name -> (mode, oid) mapping.

        The mode is formatted the way a tree object spells it, for callers
        that expect the historical string form.
        """
        return {
            e.name: (format(e.mode, "o").zfill(6), e.oid) for e in await self.extract_tree(tree_oid)
        }


def _with_path(entry: TreeEntry, path: str) -> TreeEntry:
    """Return a copy of ``entry`` whose name is its full path from the root."""
    return TreeEntry(name=path, mode=entry.mode, oid=entry.oid)


def _decode_path(data: bytes) -> str:
    """Decode a symlink target, which is raw bytes on every platform."""
    return data.decode("utf-8", errors="surrogateescape")


def _write_symlink(path: Path, target: str) -> None:
    """Create a symlink, falling back to a plain file if the OS refuses."""
    if not atomic_symlink(path, target):
        # Windows without developer mode, or a filesystem without symlinks.
        # Record the target as text so the content is not silently lost.
        atomic_write_bytes(path, target.encode("utf-8", errors="surrogateescape"), fsync=False)


def _set_executable(path: Path, executable: bool) -> None:
    """Set or clear the executable bits where the platform has them."""
    bits = stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH
    try:
        mode = path.stat().st_mode
        if executable:
            path.chmod(mode | bits)
        elif os.name != "nt" and mode & bits:
            path.chmod(mode & ~bits)
    except OSError:
        pass


def _blob_oid(data: bytes, like: str) -> str:
    """The object id git gives a blob with this content, in the hash algorithm ``like`` is written in."""
    algo = "sha1" if len(like) == 40 else "sha256"
    return hashlib.new(algo, b"blob %d\0" % len(data) + data).hexdigest()


def _worktree_matches(path: Path, oid: str) -> bool:
    """True when the file or symlink at ``path`` has the content blob ``oid`` names."""
    try:
        if path.is_symlink():
            data = os.readlink(path).encode("utf-8", errors="surrogateescape")
        elif path.is_file():
            data = path.read_bytes()
        else:
            return False
    except OSError:
        return False
    return (
        oid in (EMPTY_BLOB_OID, EMPTY_BLOB_OID_SHA256) and not data or _blob_oid(data, oid) == oid
    )


def _kind(path: Path) -> str | None:
    """``"link"``, ``"file"`` or ``"dir"`` for what is at ``path`` (not following a link), ``None`` for nothing else."""
    try:
        mode = os.lstat(path).st_mode
    except OSError:
        return None
    if stat.S_ISLNK(mode):
        return "link"
    if stat.S_ISREG(mode):
        return "file"
    if stat.S_ISDIR(mode):
        return "dir"
    return None


def _ancestors(rel: str) -> list[str]:
    parts = rel.split("/")
    return ["/".join(parts[:i]) for i in range(1, len(parts))]


def _keep_paths(new: dict[str, TreeEntry]) -> set[str]:
    """Directories the target commit still needs (every ancestor of one of its paths)."""
    keep: set[str] = set()
    for rel, entry in new.items():
        keep.update(_ancestors(rel))
        if entry.is_submodule:
            keep.add(rel)
    return keep


def _plan_removals(dest: Path, old: dict[str, TreeEntry], new: dict[str, TreeEntry]) -> set[str]:
    """Tracked paths the target commit drops, or replaces with something of another kind."""
    out: set[str] = set()
    for rel, before in old.items():
        after = new.get(rel)
        if after is None or after.is_submodule != before.is_submodule:
            out.add(rel)
    return out


def _refuse_conflicts(
    dest: Path, old: dict[str, TreeEntry], new: dict[str, TreeEntry], removals: set[str]
) -> None:
    """Raise :class:`WorktreeConflictError` if the checkout would lose an untracked or modified file."""
    modified: set[str] = set()
    untracked: set[str] = set()

    for rel in removals:
        gone = old[rel]
        if gone.is_submodule:
            continue
        path = dest / rel
        if (path.is_symlink() or path.is_file()) and not _worktree_matches(path, gone.oid):
            modified.add(rel)

    # each parent directory is looked at once, however many of its files are checked out
    looked_at: set[str] = set()
    for rel, entry in new.items():
        if entry.is_submodule:
            continue
        before = old.get(rel)
        if before is not None and before.oid == entry.oid and before.mode == entry.mode:
            continue
        path = dest / rel
        for parent in _ancestors(rel):
            if parent in looked_at:
                continue
            looked_at.add(parent)
            if _kind(dest / parent) in ("link", "file") and parent not in removals:
                (modified if parent in old else untracked).add(parent)
        # one lstat says whether there is a link, a file, a directory or nothing at the path
        kind = _kind(path)
        if kind in ("link", "file"):
            if _worktree_matches(path, entry.oid):
                continue
            if before is not None and not before.is_submodule:
                if _worktree_matches(path, before.oid):
                    continue
                modified.add(rel)
            else:
                untracked.add(rel)
        elif kind == "dir":
            # A directory becomes a file: whatever is inside has to be going away too.
            for inner in path.rglob("*"):
                if inner.is_dir() and not inner.is_symlink():
                    continue
                name = inner.relative_to(dest).as_posix()
                if name not in removals:
                    (modified if name in old else untracked).add(name)

    if not modified and not untracked:
        return
    lines = []
    if untracked:
        lines.append(
            "untracked files that the checkout would overwrite or remove: " + _names(untracked)
        )
    if modified:
        lines.append(
            "files with local modifications that the checkout would overwrite or remove: "
            + _names(modified)
        )
    raise WorktreeConflictError(
        "; ".join(lines)
        + ". hint: commit, move or delete those paths, then check out again; nothing was changed"
    )


def _names(paths: set[str], limit: int = 20) -> str:
    ordered = sorted(paths)
    shown = ", ".join(repr(p) for p in ordered[:limit])
    return shown + (f" and {len(ordered) - limit} more" if len(ordered) > limit else "")


def _remove_tracked(dest: Path, rel: str, before: TreeEntry, keep: set[str]) -> None:
    """Delete one tracked path, then each parent directory it leaves empty (never ``dest`` itself)."""
    path = dest / rel
    try:
        if before.is_submodule:
            path.rmdir()  # a gitlink directory with anything inside is left alone
        elif path.is_symlink() or path.is_file():
            path.unlink()
    except OSError:
        return
    parent = rel
    while "/" in parent:
        parent = parent.rsplit("/", 1)[0]
        if parent in keep:
            return
        try:
            (dest / parent).rmdir()
        except OSError:
            return


# ----------------------------------------------------------------------
# Index writing
# ----------------------------------------------------------------------


def _posix_mode(tree_mode: int) -> int:
    """Convert a git tree mode to the mode stored in the index.

    The index records a mode git can recognise, because it reads this field back
    to decide how to treat the entry: zero makes it abort with "unsupported
    ce_mode", and a mode that does not match the tree makes git report the path
    as deleted.

    A gitlink keeps the tree mode verbatim -- ``160000`` -- rather than being
    rewritten as a directory. Verified against git 2.54, which indexes
    ``sha1collisiondetection`` in git/git as ``160000``.
    """
    if tree_mode == MODE_SYMLINK:
        return 0o120000
    if tree_mode == MODE_SUBMODULE:
        return MODE_SUBMODULE
    if tree_mode == MODE_TREE:
        return 0o040000
    # Regular file or executable: the file-type bits for a plain file.
    return 0o100000 | (tree_mode & 0o7777)


def _index_flags(entry: TreeEntry, path_len: int) -> int:
    """Build the 16-bit ce_flags word for an index entry.

    Layout (git's Documentation/technical/index-format):

    * bits  0-11: for a stage-0 entry, the path length -- but only when it is
      0xFFF or less. Bit 12 of this field being part of the length means a
      path of exactly 0xFFF sets bit 12 too, which is how git signals
      "the path is long".
    * bits 12-13: stage (0 = fully merged)
    * bit  14: extended flags follow (a 2-byte count)

    Getting this wrong is not cosmetic. A constant mode-based value happens to
    be right for paths near 11 characters and wrong for every other length, so
    git reads the path length as garbage and desyncs its entry walk -- reported
    as "unknown index entry format". Verified empirically against git 2.54:
    ``a.c`` -> 0x0003, ``a/b.c`` -> 0x0005, ``dir0/file0.c`` -> 0x000c.

    Bit 2 (0x0004) is set when the path length needs the extended form, which
    git does for paths of 0x1000 bytes or more.
    """
    # Stage 0, and the path length in the low bits.
    flags = path_len & 0x0FFF

    if path_len >= 0x0FFF:
        # Signal that extended flags follow.
        flags |= 1 << 12

    return flags


def _index_posix_mode(tree_mode: int) -> int:
    """Alias kept for readability at the call site."""
    return _posix_mode(tree_mode)


def _encode_extended_flags(entry: TreeEntry, path_len: int) -> bytes:
    """Return the 2-byte extended-flags block, or b"" if not needed.

    Only paths of 0x1000 bytes or more use it, and the sole flag defined there
    is "skip worktree". We never set it, so a long path still needs the two
    zero bytes to keep the entry layout valid.
    """
    if path_len >= 0x1000:
        return b"\x00\x00"
    return b""


def write_index(git_dir: Path, entries: Iterable[TreeEntry], algo: str | None = None) -> Path:
    """Write ``.git/index`` describing ``entries``.

    Object ids and the trailing checksum are in the repository's object format: ``algo``, else
    ``extensions.objectformat`` from ``git_dir/config``, else ``sha1``.

    Uses index version 2: the format git has written by default for many
    years and one that every supported git can read. Entries must be sorted
    by name (with tree prefixes ordered as git sorts them) or git will
    report the index as corrupt.
    """
    algo = algo or read_object_format(git_dir)
    ordered = _sort_entries(entries)

    body = bytearray()
    for entry in ordered:
        body.extend(_encode_index_entry(entry, algo))

    # The DIRC header is exactly 12 bytes: signature, version, entry count.
    # (The "expanded" timestamp is a v3 addition; adding it here shifts every
    # entry by four bytes and git rejects the index.)
    header = b"DIRC" + struct.pack(">II", 2, len(ordered))
    index = bytes(header + body)

    checksum = hashlib.new(algo, index).digest()

    path = git_dir / "index"
    locked_write_bytes(path, index + checksum)
    return path


def _sort_entries(entries: Iterable[TreeEntry]) -> list[TreeEntry]:
    """Sort index entries the way git does: by full path, byte-wise.

    Git looks index entries up with a binary search over the *whole path*, not
    over a bare name, so a mis-ordered entry desyncs that search and git then
    reads a field from the wrong offset -- reported as "unknown index entry
    format". Paths are compared as raw bytes, with directory entries given a
    trailing '/' so that ``a/`` sorts after ``a.txt``.

    Entries here are blobs and symlinks, so their paths carry no directory
    separators of their own; nested files arrive already flattened to their
    full relative path by the checkout walker.
    """

    def key(entry: TreeEntry) -> bytes:
        return entry.name.encode("utf-8", errors="surrogateescape")

    return sorted(entries, key=key)


def _encode_index_entry(entry: TreeEntry, algo: str = DEFAULT_FORMAT) -> bytes:
    """Encode one index entry (version 2 layout, no extended flags)."""
    path = entry.name.encode("utf-8", errors="surrogateescape")
    path_len = len(path)
    if path_len >= 0xFFFF:
        raise CorruptDataError(f"path too long for index v2: {entry.name!r}")

    flags = _index_flags(entry, path_len)
    extended = _encode_extended_flags(entry, path_len)

    # stat data is zeroed; git re-stats the file on demand and treats zeros
    # as "unknown", which is safe for a freshly written index.
    ctime_s = 0
    ctime_ns = 0
    mtime_s = 0
    mtime_ns = 0

    # The mode field holds the full POSIX mode. Git reads it back to decide
    # how to treat the entry, and aborts with "unsupported ce_mode: 0" if it
    # is zero, so it must carry the real mode derived from the tree mode.
    out = bytearray()
    out.extend(struct.pack(">II", ctime_s, ctime_ns))
    out.extend(struct.pack(">II", mtime_s, mtime_ns))
    out.extend(struct.pack(">I", 0))  # dev
    out.extend(struct.pack(">I", 0))  # ino
    out.extend(struct.pack(">I", _posix_mode(entry.mode)))
    out.extend(struct.pack(">I", 0))  # uid
    out.extend(struct.pack(">I", 0))  # gid
    out.extend(struct.pack(">I", 0))  # size (git re-reads blobs on demand)
    raw = bytes.fromhex(entry.oid)
    if len(raw) != raw_len(algo):
        raise CorruptDataError(
            f"{entry.name!r} has a {len(raw)}-byte object id but the repository uses {algo}"
        )
    out.extend(raw)
    out.extend(struct.pack(">H", flags))
    out.extend(extended)

    # Path plus a single NUL, then padding so the entry is a multiple of 8
    # bytes. The fixed prefix is 62 bytes for SHA-1 (ten 4-byte stat fields, the
    # 20-byte OID and the 2-byte flags; 74 for SHA-256's 32-byte OID), plus any extended-flags bytes.
    out.extend(path)
    out.extend(b"\0")

    entry_len = 42 + len(raw) + len(extended) + path_len + 1
    pad = (8 - (entry_len % 8)) % 8
    out.extend(b"\0" * pad)

    return bytes(out)


def read_index(git_dir: Path, algo: str | None = None) -> dict[str, TreeEntry] | None:
    """The entries of ``.git/index`` as ``{path: entry}``, or ``None`` when there is no usable index.

    Reads version 2 and 3 (what :func:`write_index` and git write by default), with the object ids of the
    repository's object format (``algo``, else ``extensions.objectformat`` in its config, else ``sha1``). A
    version-4 index, a bad checksum or a truncated file gives ``None``: the caller
    then knows nothing about what was tracked and removes nothing. Extensions are skipped.
    """
    algo = algo or read_object_format(git_dir)
    width = raw_len(algo)
    try:
        data = read_bounded_bytes(Path(git_dir) / "index", MAX_INDEX_BYTES, what=".git/index")
    except OSError:
        return None
    if (
        len(data) < 12 + width
        or data[:4] != b"DIRC"
        or hashlib.new(algo, data[:-width]).digest() != data[-width:]
    ):
        return None
    version, count = struct.unpack(">II", data[4:12])
    if version not in (2, 3):
        return None
    # A count the file is too short to hold is a truncated index (``None``, below); only an index that really
    # holds more entries than the limit is refused.
    if count > MAX_INDEX_ENTRIES and count * (42 + width + 6) <= len(data):
        raise CorruptDataError(
            f".git/index claims {count} entries, over the {MAX_INDEX_ENTRIES} it may hold, so it was not read. "
            "hint: the index is not a usable git file; check or remove it"
        )
    out: dict[str, TreeEntry] = {}
    pos = 12
    end = len(data) - width
    fixed = 42 + width
    for _ in range(count):
        if pos + fixed > end:
            return None
        mode = struct.unpack(">I", data[pos + 24 : pos + 28])[0]
        oid = data[pos + 40 : pos + 40 + width].hex()
        flags = struct.unpack(">H", data[pos + 40 + width : pos + fixed])[0]
        cursor = pos + fixed
        if version >= 3 and flags & 0x4000:
            cursor += 2
        nul = data.find(b"\0", cursor, end)
        if nul == -1:
            return None
        name = data[cursor:nul].decode("utf-8", errors="surrogateescape")
        if not all(_safe_component(part) for part in name.split("/")):
            return None
        kind = mode & 0o170000
        if kind == 0o120000:
            tree_mode = MODE_SYMLINK
        elif kind == 0o160000:
            tree_mode = MODE_SUBMODULE
        else:
            tree_mode = MODE_EXEC if mode & 0o111 else MODE_BLOB
        out.setdefault(name, TreeEntry(name=name, mode=tree_mode, oid=oid))
        pos = pos + (
            (
                fixed
                + (cursor - pos - fixed)
                + len(name.encode("utf-8", errors="surrogateescape"))
                + 8
            )
            & ~7
        )
    return out


_MAX_REF_FILE = 4096
_MAX_SYMREF_DEPTH = 5


class WorkingDirectoryChecker:
    """Inspect the state of a working directory."""

    def __init__(self, git_dir: Path):
        self.git_dir = git_dir
        self.repo_root = git_dir.parent

    async def get_current_commit(self) -> str | None:
        """Return the OID HEAD points at, resolving symbolic refs.

        ``None`` when HEAD, or the ref it names, does not exist (or is not a file). A HEAD or ref file that is
        not UTF-8, is larger than 4 KiB, holds a NUL, or names a symbolic target that is not a plain ``refs/``
        path inside the git directory (absolute, containing ``..``, ``.`` or empty components, a backslash or a
        NUL) is :class:`CorruptDataError`, so a crafted repository cannot make this read a file outside it.
        """
        content = self._read_small(self.git_dir / "HEAD")
        for _ in range(_MAX_SYMREF_DEPTH):
            if content is None:
                return None
            if not content.startswith("ref:"):
                return content
            target = self._checked_ref_target(content[4:].strip())
            content = self._read_small(self.git_dir / target)
        raise CorruptDataError(f"symbolic refs nest more than {_MAX_SYMREF_DEPTH} deep from HEAD")

    @staticmethod
    def _read_small(path: Path) -> str | None:
        """The first line of a small UTF-8 file, stripped; ``None`` if it is not a regular file."""
        try:
            if not path.is_file():
                return None
            with path.open("rb") as handle:
                raw = handle.read(_MAX_REF_FILE + 1)
        except OSError:
            return None
        if len(raw) > _MAX_REF_FILE:
            raise CorruptDataError(
                f"{path.name} is larger than {_MAX_REF_FILE} bytes; not a ref file"
            )
        if b"\0" in raw:
            raise CorruptDataError(f"{path.name} contains a NUL byte")
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise CorruptDataError(f"{path.name} is not valid UTF-8") from exc
        lines = text.strip().splitlines()
        return lines[0].strip() if lines else None

    def _checked_ref_target(self, target: str) -> str:
        parts = target.split("/")
        if (
            not target.startswith("refs/")
            or "\0" in target
            or "\\" in target
            or any(part in ("", ".", "..") for part in parts)
        ):
            raise CorruptDataError(
                f"HEAD names a symbolic ref that is not a plain refs/ path: {target!r}"
            )
        root = self.git_dir.resolve()
        if not (root / target).resolve().is_relative_to(root):
            raise CorruptDataError(f"symbolic ref {target!r} resolves outside the git directory")
        return target

    async def set_current_commit(self, oid: str) -> None:
        """Point HEAD directly at ``oid`` (detached HEAD)."""
        locked_write_bytes(self.git_dir / "HEAD", oid.encode("ascii") + b"\n")

    async def is_clean(self) -> bool:
        """Whether HEAD resolves to a commit.

        This is a shallow check: it does not compare the index against the
        working tree, because that would require re-implementing git's
        status algorithm. Use ``git status`` for the real answer.
        """
        return await self.get_current_commit() is not None
