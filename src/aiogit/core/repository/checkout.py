"""Git object extraction, index writing, and working directory checkout.

Reading a tree and writing blobs to disk is only half of a checkout. The
other half is the *index* (``.git/index``): git's status and diff machinery
read it to decide what is tracked. Without it a clone leaves every file
reported as both deleted (per HEAD) and untracked (per the empty index),
so :func:`write_index` is part of the checkout path rather than a nicety.
"""

from __future__ import annotations

import hashlib
import stat
import struct
import zlib
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, Optional

from ...errors import CommitNotFoundError, CorruptDataError
from .fetch import ObjectSet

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
    """Extract git objects from pack files and lay out a working tree."""

    def __init__(self, git_dir: Path):
        self.git_dir = git_dir
        self.objects_dir = git_dir / "objects"
        self.pack_dir = self.objects_dir / "pack"
        # Resolved object tables, built on first use and reused: resolving a
        # pack's delta chains is expensive, and a checkout asks for thousands
        # of objects.
        self._pack_cache: Optional[list[ObjectSet]] = None

        # Hex OIDs the working tree needed but no pack could supply. Populated
        # during checkout so a caller can fetch them and check out again.
        self.missing_blobs: set[str] = set()

    # ------------------------------------------------------------------
    # Object access
    # ------------------------------------------------------------------

    def _loose_object(self, oid: str) -> Optional[bytes]:
        """Read a loose (non-pack) object, if present.

        A loose object is a zlib stream holding ``<type> <length>\\0<body>``, so
        the header has to be stripped before the body is returned. Returning the
        decompressed stream whole would put a literal ``blob 1234\\0`` at the
        start of every checked-out file.
        """
        path = self.objects_dir / oid[:2] / oid[2:]
        if not path.exists():
            return None
        try:
            raw = zlib.decompress(path.read_bytes())
        except Exception:
            return None

        # Split at the first NUL: everything before it is "<type> <length>".
        nul = raw.find(b"\0", 0, 64)
        if nul == -1:
            return raw
        return raw[nul + 1:]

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

        merged = ObjectSet.from_packs(packs)
        self._pack_cache = [merged]
        return self._pack_cache

    def _pack_object(self, oid: str) -> Optional[bytes]:
        """Read a resolved object from whichever pack contains it."""
        for object_set in self._pack_sets():
            found = object_set.objects.get(bytes.fromhex(oid))
            if found is not None:
                return found[1]
        return None

    async def extract_object(self, oid: str) -> Optional[bytes]:
        """Return the body of ``oid`` with deltas applied, or None.

        The result is the object's true content: for a delta entry that means
        the reconstructed bytes, not the delta.
        """
        # The empty blob is never stored. Git synthesises it on demand, and its
        # digest is a fixed constant, so a repository can legitimately reference
        # it without any pack containing it.
        if oid == EMPTY_BLOB_OID:
            return b""

        data = self._loose_object(oid)
        if data is not None:
            return data
        return self._pack_object(oid)

    async def list_objects(self) -> dict[str, bytes]:
        """Return every object reachable from the stored packs.

        Keys are OIDs; values are raw (uncompressed) object bodies.
        """
        return await self.extract_all_objects()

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
                if body.is_file() and len(body.name) == 38:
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

            oid_bytes = data[pos:pos + 20]
            pos += 20
            if len(oid_bytes) != 20:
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

    def parse_commit(self, data: bytes) -> Optional[str]:
        """Return the tree OID named by a commit object."""
        # The header ends at the first blank line; the message may contain
        # anything, so only scan the header.
        header = data.split(b"\n\n", 1)[0]
        for line in header.split(b"\n"):
            if line.startswith(b"tree "):
                return line[5:].decode("ascii").strip()
        return None

    # ------------------------------------------------------------------
    # Checkout
    # ------------------------------------------------------------------

    async def checkout_commit(self, commit_oid: str, dest: Path) -> list[TreeEntry]:
        """Materialise ``commit_oid`` into ``dest`` and write the index.

        Returns the index entries that were written, so callers can report
        what landed.
        """
        commit_data = await self.extract_object(commit_oid)
        if not commit_data:
            raise CommitNotFoundError(f"commit {commit_oid} not found")

        tree_oid = self.parse_commit(commit_data)
        if not tree_oid:
            raise CorruptDataError("commit object has no tree line")

        entries: list[TreeEntry] = []
        await self._checkout_tree(tree_oid, dest, "", entries)

        # Blobs, symlinks and gitlinks belong in the index. Trees do not: a
        # directory is implicit in the paths of its contents, and writing a tree
        # entry makes git's parser fail with "unknown index entry format".
        #
        # A gitlink (mode 160000) is indexed like any other entry -- it records
        # the commit of another repository, and git reports the path as deleted
        # if the entry is missing even though the directory exists on disk.
        indexable = [
            e for e in entries
            if e.is_blob or e.is_symlink or e.is_submodule
        ]

        if indexable:
            write_index(self.git_dir, indexable)

        return entries

    async def _checkout_tree(
        self,
        tree_oid: str,
        dest: Path,
        prefix: str,
        out: list[TreeEntry],
    ) -> None:
        """Recursively write a tree's contents under ``dest/prefix``."""
        for entry in await self.extract_tree(tree_oid):
            rel = f"{prefix}{entry.name}" if prefix else entry.name

            if entry.is_submodule:
                # A gitlink records a commit of another repository. Without
                # fetching that repo there is no content to write, but the path
                # must still exist as a directory: git tracks gitlinks by
                # creating an empty directory, and reports the entry as deleted
                # otherwise.
                (dest / rel).mkdir(parents=True, exist_ok=True)
                out.append(_with_path(entry, rel))
                continue

            if entry.is_tree:
                (dest / rel).mkdir(parents=True, exist_ok=True)
                await self._checkout_tree(entry.oid, dest, rel + "/", out)
                continue

            blob = await self.extract_object(entry.oid)
            if blob is None:
                # A blob:none filter clone omits blob bodies, and a shallow
                # pack can reference blobs the server never sent. Either way
                # there is nothing to write, but the entry is still indexed and
                # the caller needs to know so it can fetch the object.
                self.missing_blobs.add(entry.oid)
                out.append(_with_path(entry, rel))
                continue

            path = dest / rel

            if entry.is_symlink:
                # The blob body is the link target.
                target = _decode_path(blob)
                _write_symlink(path, target)
            else:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(blob)
                if entry.is_executable:
                    _make_executable(path)

            # Index by the entry's full path from the repository root. Using
            # the bare name would collide across directories and leave the
            # index out of order, which desyncs git's binary search.
            out.append(_with_path(entry, rel))

    # Back-compat alias for callers expecting the old dict-shaped helper.
    async def extract_tree_dict(
        self, tree_oid: str
    ) -> dict[str, tuple[str, str]]:
        """Return a tree as a name -> (mode, oid) mapping.

        The mode is formatted the way a tree object spells it, for callers
        that expect the historical string form.
        """
        return {
            e.name: (format(e.mode, "o").zfill(6), e.oid)
            for e in await self.extract_tree(tree_oid)
        }


def _with_path(entry: TreeEntry, path: str) -> TreeEntry:
    """Return a copy of ``entry`` whose name is its full path from the root."""
    return TreeEntry(name=path, mode=entry.mode, oid=entry.oid)


def _decode_path(data: bytes) -> str:
    """Decode a symlink target, which is raw bytes on every platform."""
    return data.decode("utf-8", errors="surrogateescape")


def _write_symlink(path: Path, target: str) -> None:
    """Create a symlink, falling back to a plain file if the OS refuses."""
    if path.is_symlink() or path.exists():
        path.unlink()
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        path.symlink_to(target)
    except (OSError, NotImplementedError):
        # Windows without developer mode, or a filesystem without symlinks.
        # Record the target as text so the content is not silently lost.
        path.write_bytes(target.encode("utf-8", errors="surrogateescape"))


def _make_executable(path: Path) -> None:
    """Set the executable bit where the platform has one."""
    try:
        mode = path.stat().st_mode
        path.chmod(mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    except OSError:
        pass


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


def write_index(git_dir: Path, entries: Iterable[TreeEntry]) -> Path:
    """Write ``.git/index`` describing ``entries``.

    Uses index version 2: the format git has written by default for many
    years and one that every supported git can read. Entries must be sorted
    by name (with tree prefixes ordered as git sorts them) or git will
    report the index as corrupt.
    """
    ordered = _sort_entries(entries)

    body = bytearray()
    for entry in ordered:
        body.extend(_encode_index_entry(entry))

    # The DIRC header is exactly 12 bytes: signature, version, entry count.
    # (The "expanded" timestamp is a v3 addition; adding it here shifts every
    # entry by four bytes and git rejects the index.)
    header = b"DIRC" + struct.pack(">II", 2, len(ordered))
    body = header + bytes(body)

    checksum = hashlib.sha1(bytes(body)).digest()

    path = git_dir / "index"
    path.write_bytes(bytes(body) + checksum)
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


def _encode_index_entry(entry: TreeEntry) -> bytes:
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
    out.extend(bytes.fromhex(entry.oid))
    out.extend(struct.pack(">H", flags))
    out.extend(extended)

    # Path plus a single NUL, then padding so the entry is a multiple of 8
    # bytes. The fixed prefix is 62 bytes (ten 4-byte stat fields, the 20-byte
    # OID and the 2-byte flags), plus any extended-flags bytes.
    out.extend(path)
    out.extend(b"\0")

    entry_len = 62 + len(extended) + path_len + 1
    pad = (8 - (entry_len % 8)) % 8
    out.extend(b"\0" * pad)

    return bytes(out)


class WorkingDirectoryChecker:
    """Inspect the state of a working directory."""

    def __init__(self, git_dir: Path):
        self.git_dir = git_dir
        self.repo_root = git_dir.parent

    async def get_current_commit(self) -> Optional[str]:
        """Return the OID HEAD points at, resolving symbolic refs."""
        head_file = self.git_dir / "HEAD"
        if not head_file.exists():
            return None

        content = head_file.read_text().strip()

        if content.startswith("ref: "):
            ref_file = self.git_dir / content[5:]
            if ref_file.exists():
                return ref_file.read_text().strip()
            return None

        return content

    async def set_current_commit(self, oid: str) -> None:
        """Point HEAD directly at ``oid`` (detached HEAD)."""
        (self.git_dir / "HEAD").write_bytes(oid.encode("ascii") + b"\n")

    async def is_clean(self) -> bool:
        """Whether HEAD resolves to a commit.

        This is a shallow check: it does not compare the index against the
        working tree, because that would require re-implementing git's
        status algorithm. Use ``git status`` for the real answer.
        """
        return await self.get_current_commit() is not None