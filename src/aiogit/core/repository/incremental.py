"""What a fetch into an existing repository needs from the repository: the commits it already holds.

:func:`collect_haves` reads the tips of ``refs/remotes`` and ``refs/heads`` and walks back from them, so the
request can say ``have <oid>`` and the server leaves out everything those commits reach. The list is bounded:
a repository with a long history would otherwise send thousands of lines, and the server needs only enough
common ancestors to find the edge of what we hold.
"""

from __future__ import annotations

import fnmatch
import re
import struct
from collections.abc import Sequence
from pathlib import Path

from ...errors import CommitNotFoundError, ConfigurationError, CorruptDataError, FetchError
from .atomic import locked_write_bytes, ref_lock
from .checkout import ObjectExtractor
from .boundedread import MAX_REF_FILE_BYTES, read_bounded_text
from .graph import CommitGraph, read_shallow
from .refs import list_refs

MAX_HAVES = 256

# Remote-tracking refs first: they are what the server last told us, so they are the likeliest common commits.
_HAVE_PREFIXES = ("refs/remotes/", "refs/heads/")


async def collect_haves(git_dir: Path, limit: int = MAX_HAVES) -> list[str]:
    """Commits already in ``git_dir``, tips first then their ancestors newest first, at most ``limit``.

    A ref that points at an object the repository does not hold, or at something that is not a commit (an
    annotated tag), is skipped. A walk that reaches a parent the repository lacks stops there with what it has.
    """
    git_dir = Path(git_dir)
    graph = CommitGraph(git_dir)
    ordered: list[str] = []
    seen: set[str] = set()
    for prefix in _HAVE_PREFIXES:
        for _name, oid in list_refs(git_dir, (prefix,)).items():
            if oid in seen or len(ordered) >= limit:
                continue
            try:
                await graph.commit(oid)
            except (CommitNotFoundError, CorruptDataError):
                continue
            seen.add(oid)
            ordered.append(oid)
    tips = list(ordered)
    if tips and len(ordered) < limit:
        try:
            async for commit in graph.walk(tips, limit=limit):
                if commit.oid not in seen and len(ordered) < limit:
                    seen.add(commit.oid)
                    ordered.append(commit.oid)
        except (CommitNotFoundError, CorruptDataError):
            pass
    return ordered


async def holds_commit_and_tree(git_dir: Path, oid: str) -> bool:
    """True when ``oid`` is a commit in ``git_dir`` and so is its root tree."""
    extractor = ObjectExtractor(Path(git_dir))
    data = await extractor.extract_object(oid)
    if not data:
        return False
    tree = extractor.parse_commit(data)
    return tree is not None and await extractor.extract_object(tree) is not None


async def holds_tip(git_dir: Path, oid: str) -> bool:
    """True when ``oid`` is present and everything a ref at it needs is too.

    A commit needs its root tree; an annotated tag needs the object it points at (followed through nested
    tags); anything else (a tree or blob a tag may name) needs only itself.
    """
    extractor = ObjectExtractor(Path(git_dir))
    for _ in range(20):
        data = await extractor.extract_object(oid)
        if data is None:
            return False
        if data.startswith(b"tree "):
            tree = extractor.parse_commit(data)
            return tree is not None and await extractor.extract_object(tree) is not None
        if data.startswith(b"object "):
            oid = data.split(b"\n", 1)[0][len(b"object ") :].decode("ascii", "replace").strip()
            continue
        return True
    return False


def pack_object_count(pack: bytes) -> int:
    """The object count in a pack's header (0 for anything too short to have one)."""
    if len(pack) < 12 or pack[:4] != b"PACK":
        return 0
    return int(struct.unpack(">I", pack[8:12])[0])


def update_shallow(git_dir: Path, new: list[str], unshallow: list[str]) -> None:
    """Apply the server's shallow-info to ``.git/shallow``: add ``new``, drop ``unshallow``, delete when empty."""
    git_dir = Path(git_dir)
    for oid in new:
        if not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", oid):
            raise CorruptDataError(
                f"{oid[:80]!r} is not an object id and cannot go in .git/shallow"
            )
    current = set(read_shallow(git_dir))
    updated = (current | set(new)) - set(unshallow)
    if updated == current:
        return
    path = git_dir / "shallow"
    if updated:
        locked_write_bytes(path, ("\n".join(sorted(updated)) + "\n").encode("ascii"))
    else:
        with ref_lock(path):
            path.unlink(missing_ok=True)


def current_branch(git_dir: Path) -> str | None:
    """The branch ``HEAD`` names (``refs/heads/`` stripped), or ``None`` when ``HEAD`` is detached or unreadable.

    A ``HEAD`` over 4 KiB is :class:`CorruptDataError`, and is not read.
    """
    try:
        text = read_bounded_text(Path(git_dir) / "HEAD", MAX_REF_FILE_BYTES).strip()
    except OSError:
        return None
    prefix = "ref: refs/heads/"
    return text[len(prefix) :] if text.startswith(prefix) else None


def remote_branch_for(refs: dict[str, str], oid: str, prefer: str | None) -> str | None:
    """The remote branch that points at ``oid``: ``prefer`` if it does, else main, master, else the first by name."""
    names = sorted(
        n[len("refs/heads/") :] for n, v in refs.items() if n.startswith("refs/heads/") and v == oid
    )
    for candidate in (prefer, "main", "master"):
        if candidate in names:
            return candidate
    return names[0] if names else None


_BAD_REF_CHARS = re.compile(r"[\x00-\x20\x7f~^:?*\[\\]")


def valid_ref_name(name: str) -> bool:
    """A ref name git's ``check-ref-format`` would accept, which is also safe to turn into a file path."""
    if not name or name.startswith(("/", "-")) or name.endswith(("/", ".")):
        return False
    if _BAD_REF_CHARS.search(name) or ".." in name or "@{" in name or name == "@":
        return False
    return all(
        part and not part.startswith(".") and not part.endswith(".lock") for part in name.split("/")
    )


def check_remote_name(name: str) -> str:
    """``name`` if it can be the middle of ``refs/remotes/<name>/<branch>``, else :class:`ConfigurationError`."""
    if name.startswith("-") or not valid_ref_name(f"refs/remotes/{name}/x"):
        raise ConfigurationError(
            f"{name!r} is not a usable remote name. hint: use a short name such as 'origin' or 'upstream'"
        )
    return name


def branch_patterns(branches: str | Sequence[str]) -> list[str]:
    """The branch names or globs a ``branches=`` argument stands for (``'*'`` is every branch)."""
    patterns = [branches] if isinstance(branches, str) else list(branches)
    cleaned = [p.removeprefix("refs/heads/") for p in patterns if p]
    if not cleaned:
        raise ConfigurationError(
            "branches names no branch. hint: pass None for the remote HEAD, '*' for every branch, or names"
        )
    return cleaned


def ref_prefixes(patterns: Sequence[str], tags: bool) -> list[str]:
    """The ``ref-prefix`` values that make a server list only the refs ``patterns`` and ``tags`` can match."""
    out: list[str] = []
    for pattern in patterns:
        cut = min((i for i in (pattern.find(c) for c in "*?[") if i >= 0), default=len(pattern))
        out.append("refs/heads/" + pattern[:cut])
    if tags:
        out.append("refs/tags/")
    return list(dict.fromkeys(out))


def select_remote_refs(
    listing: Sequence[tuple[str, str]], patterns: Sequence[str] | None, tags: bool
) -> tuple[dict[str, str], dict[str, str]]:
    """Choose ``(branches, tags)`` from a remote's ``(name, oid)`` listing, each as ``{short name: oid}``.

    ``patterns`` are branch names or globs (``None`` selects no branch). A name without a glob character that
    the remote does not have raises :class:`FetchError`; a glob that matches nothing is just empty. Names that
    could not be written safely as a ref file are dropped.
    """
    heads = {
        n[len("refs/heads/") :]: oid
        for n, oid in listing
        if n.startswith("refs/heads/") and valid_ref_name(n)
    }
    branches: dict[str, str] = {}
    for pattern in patterns or ():
        if not any(c in pattern for c in "*?["):
            if pattern not in heads:
                known = ", ".join(sorted(heads)[:10]) or "none"
                raise FetchError(
                    f"the remote has no branch {pattern!r} (it has: {known}). "
                    "hint: check the spelling, or use a glob such as 'release/*'"
                )
            branches[pattern] = heads[pattern]
            continue
        for name, oid in heads.items():
            if fnmatch.fnmatchcase(name, pattern):
                branches[name] = oid
    chosen_tags: dict[str, str] = {}
    if tags:
        chosen_tags = {
            n[len("refs/tags/") :]: oid
            for n, oid in listing
            if n.startswith("refs/tags/") and not n.endswith("^{}") and valid_ref_name(n)
        }
    return dict(sorted(branches.items())), dict(sorted(chosen_tags.items()))
