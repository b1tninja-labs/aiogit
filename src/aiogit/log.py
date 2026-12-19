"""``rev-list`` equivalent over a local ``.git`` directory."""

from __future__ import annotations

from collections.abc import AsyncIterator, Iterable
from pathlib import Path

from .core.repository.graph import Commit, walk_commits


async def rev_list(
    git_dir: str | Path,
    tips: str | Iterable[str],
    *,
    limit: int | None = None,
    stop_at: str | Iterable[str] = (),
    first_parent: bool = False,
) -> AsyncIterator[Commit]:
    """Yield commits reachable from ``tips``, newest committer date first.

    ``tips`` and ``stop_at`` are full object ids (one, or an iterable).
    Everything reachable from ``stop_at`` is excluded, like ``git rev-list
    tip ^stop``. ``limit`` caps the number yielded; ``first_parent`` follows
    only each commit's first parent. A ``.git/shallow`` boundary ends the walk
    there without error. A tip that is not in the repository raises
    :class:`~aiogit.errors.CommitNotFoundError`.
    """
    tip_list = [tips] if isinstance(tips, str) else list(tips)
    stop_list = [stop_at] if isinstance(stop_at, str) else list(stop_at)
    async for commit in walk_commits(
        Path(git_dir),
        tip_list,
        limit=limit,
        stop_at=stop_list,
        first_parent=first_parent,
    ):
        yield commit


__all__ = ["Commit", "rev_list"]
