"""What a fetch into an existing repository needs from the repository: the commits it already holds.

:func:`collect_haves` reads the tips of ``refs/remotes`` and ``refs/heads`` and walks back from them, so the
request can say ``have <oid>`` and the server leaves out everything those commits reach. The list is bounded:
a repository with a long history would otherwise send thousands of lines, and the server needs only enough
common ancestors to find the edge of what we hold.
"""

from __future__ import annotations

import struct
from pathlib import Path

from ...errors import CommitNotFoundError, CorruptDataError
from .checkout import ObjectExtractor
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


def pack_object_count(pack: bytes) -> int:
    """The object count in a pack's header (0 for anything too short to have one)."""
    if len(pack) < 12 or pack[:4] != b"PACK":
        return 0
    return int(struct.unpack(">I", pack[8:12])[0])


def update_shallow(git_dir: Path, new: list[str], unshallow: list[str]) -> None:
    """Apply the server's shallow-info to ``.git/shallow``: add ``new``, drop ``unshallow``, delete when empty."""
    git_dir = Path(git_dir)
    current = set(read_shallow(git_dir))
    updated = (current | set(new)) - set(unshallow)
    if updated == current:
        return
    path = git_dir / "shallow"
    if updated:
        path.write_bytes(("\n".join(sorted(updated)) + "\n").encode("ascii"))
    else:
        path.unlink(missing_ok=True)


def current_branch(git_dir: Path) -> str | None:
    """The branch ``HEAD`` names (``refs/heads/`` stripped), or ``None`` when ``HEAD`` is detached or unreadable."""
    try:
        text = (Path(git_dir) / "HEAD").read_text(encoding="utf-8", errors="replace").strip()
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
