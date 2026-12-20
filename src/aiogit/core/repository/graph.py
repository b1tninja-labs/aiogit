"""Commit graph traversal: the engine behind ``rev-list``.

Commits are read through :class:`ObjectExtractor`, so anything fetched into
``.git`` (loose objects or packs) can be walked without a git subprocess.
:func:`parse_commit_full` is deliberately separate from
``ObjectExtractor.parse_commit``, which returns only the tree that checkout
needs.

Order matches ``git rev-list``'s default: newest committer date first, with
commits of equal date coming out in the order they were discovered. A commit
is never emitted before a child that has been walked, except where clock skew
makes git do the same.
"""

from __future__ import annotations

import heapq
import re
from collections import OrderedDict
from collections.abc import AsyncIterator, Iterable
from dataclasses import dataclass, field
from pathlib import Path

from ...errors import CommitNotFoundError, CorruptDataError
from .boundedread import MAX_SHALLOW_BYTES, read_bounded_text
from .checkout import ObjectExtractor

# How many parsed commits a CommitGraph keeps: the frontier of a walk, not its history.
_CACHE_COMMITS = 16384

_OID_RE = re.compile(r"^[0-9a-f]{40}$|^[0-9a-f]{64}$")
_IDENT_RE = re.compile(r"^(.*?) ?<([^>]*)> ?(-?\d+)(?: ([+-]\d{4}))?\s*$")


@dataclass(frozen=True)
class Signature:
    """An author or committer line: who, and when (seconds since the epoch)."""

    name: str
    email: str
    timestamp: int
    tz: str = "+0000"


@dataclass(frozen=True)
class Commit:
    """A parsed commit object."""

    oid: str
    tree: str
    parents: tuple[str, ...]
    author: Signature | None
    committer: Signature | None
    message: str
    # Set when the commit is a shallow boundary: it has parents in the object
    # data that this repository deliberately does not hold.
    shallow: bool = field(default=False, compare=False)

    @property
    def commit_time(self) -> int:
        return self.committer.timestamp if self.committer else 0


# An identity line is a name, an address and a date. The pattern backtracks, so on a line of many ``<`` it takes
# time quadratic in the line; no real line is this long, and a longer one is read as "no identity".
_MAX_IDENT = 4096
# More digits than a timestamp can have: int() also refuses a string of over 4300 digits with ValueError.
_MAX_TIMESTAMP_DIGITS = 18


def _parse_ident(value: bytes) -> Signature | None:
    if len(value) > _MAX_IDENT:
        return None
    match = _IDENT_RE.match(value.decode("utf-8", "replace"))
    if not match:
        return None
    name, email, ts, tz = match.groups()
    if len(ts.lstrip("-")) > _MAX_TIMESTAMP_DIGITS:
        return None
    return Signature(name, email, int(ts), tz or "+0000")


def parse_commit_full(oid: str, data: bytes) -> Commit:
    """Parse the body of a commit object into a :class:`Commit`.

    Header continuation lines (a leading space, as in ``gpgsig``) belong to the
    preceding header and are skipped. Raises :class:`CorruptDataError` when
    there is no ``tree`` line.
    """
    head, _, body = data.partition(b"\n\n")
    tree: str | None = None
    parents: list[str] = []
    author: Signature | None = None
    committer: Signature | None = None
    for line in head.split(b"\n"):
        if line.startswith(b" "):
            continue
        key, _, value = line.partition(b" ")
        if key == b"tree" and tree is None:
            tree = value.decode("ascii", "replace").strip()
        elif key == b"parent":
            parents.append(value.decode("ascii", "replace").strip())
        elif key == b"author" and author is None:
            author = _parse_ident(value)
        elif key == b"committer" and committer is None:
            committer = _parse_ident(value)
    if not tree:
        raise CorruptDataError(f"commit {oid} has no tree line")
    return Commit(
        oid=oid,
        tree=tree,
        parents=tuple(parents),
        author=author,
        committer=committer,
        message=body.decode("utf-8", "replace"),
    )


def read_shallow(git_dir: Path) -> frozenset[str]:
    """Return the OIDs in ``.git/shallow`` (empty if the file is absent)."""
    path = Path(git_dir) / "shallow"
    try:
        text = read_bounded_text(path, MAX_SHALLOW_BYTES, encoding="ascii")
    except OSError:
        return frozenset()
    return frozenset(line.strip() for line in text.splitlines() if line.strip())


class CommitGraph:
    """Reads and caches commits from one ``.git`` directory."""

    def __init__(self, git_dir: Path):
        self.git_dir = Path(git_dir)
        self.extractor = ObjectExtractor(self.git_dir)
        self.shallow = read_shallow(self.git_dir)
        self._cache: OrderedDict[str, Commit] = OrderedDict()

    async def commit(self, oid: str) -> Commit:
        cached = self._cache.get(oid)
        if cached is not None:
            self._cache.move_to_end(oid)
            return cached
        if not _OID_RE.match(oid):
            raise CommitNotFoundError(
                f"{oid!r} is not a full object id; resolve refs to a full (40 or 64 hex) id first"
            )
        data = await self.extractor.extract_object(oid)
        if data is None:
            raise CommitNotFoundError(f"commit {oid} not found; fetch it into {self.git_dir} first")
        parsed = parse_commit_full(oid, data)
        if oid in self.shallow:
            parsed = Commit(
                oid=parsed.oid,
                tree=parsed.tree,
                parents=(),
                author=parsed.author,
                committer=parsed.committer,
                message=parsed.message,
                shallow=True,
            )
        self._cache[oid] = parsed
        # the commits a walk is about to come back to are the recent ones; a history of millions is not kept whole
        if len(self._cache) > _CACHE_COMMITS:
            self._cache.popitem(last=False)
        return parsed

    async def excluded(self, stop_at: Iterable[str]) -> set[str]:
        """Every commit reachable from ``stop_at`` (the tips included)."""
        seen: set[str] = set()
        stack = list(stop_at)
        with self.extractor.hold():
            while stack:
                oid = stack.pop()
                if oid in seen:
                    continue
                seen.add(oid)
                try:
                    commit = await self.commit(oid)
                except CommitNotFoundError:
                    # An excluded boundary we do not hold cannot hide anything
                    # we could walk to; git tolerates it the same way.
                    continue
                stack.extend(commit.parents)
        return seen

    async def walk(
        self,
        tips: Iterable[str],
        *,
        limit: int | None = None,
        stop_at: Iterable[str] = (),
        first_parent: bool = False,
    ) -> AsyncIterator[Commit]:
        # The packs stay mapped while the walk is suspended between commits; they are let go when it ends, or when
        # a consumer that stops early closes it (``aclose``) or drops it.
        with self.extractor.hold():
            async for commit in self._walk(
                tips, limit=limit, stop_at=stop_at, first_parent=first_parent
            ):
                yield commit

    async def _walk(
        self,
        tips: Iterable[str],
        *,
        limit: int | None,
        stop_at: Iterable[str],
        first_parent: bool,
    ) -> AsyncIterator[Commit]:
        if limit is not None and limit <= 0:
            return
        hidden = await self.excluded(stop_at) if stop_at else set()
        heap: list[tuple[int, int, str]] = []
        queued: set[str] = set()
        counter = 0

        async def push(oid: str) -> None:
            nonlocal counter
            if oid in queued or oid in hidden:
                return
            queued.add(oid)
            commit = await self.commit(oid)
            heapq.heappush(heap, (-commit.commit_time, counter, oid))
            counter += 1

        for tip in tips:
            await push(tip)
        emitted = 0
        while heap:
            _, _, oid = heapq.heappop(heap)
            commit = await self.commit(oid)
            yield commit
            emitted += 1
            if limit is not None and emitted >= limit:
                return
            parents = commit.parents[:1] if first_parent else commit.parents
            for parent in parents:
                await push(parent)


async def walk_commits(
    git_dir: Path,
    tips: Iterable[str],
    *,
    limit: int | None = None,
    stop_at: Iterable[str] = (),
    first_parent: bool = False,
) -> AsyncIterator[Commit]:
    """Walk commits from ``tips`` newest first; see :class:`CommitGraph`."""
    graph = CommitGraph(git_dir)
    async for commit in graph.walk(tips, limit=limit, stop_at=stop_at, first_parent=first_parent):
        yield commit
