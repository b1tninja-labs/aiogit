"""ls_remote, clone and progress against a loopback server: no network, no real host.

Run from a source checkout with the dev extras installed::

    pip install -e ".[dev]"
    python examples/offline_clone.py

The server is the one the test suite uses (``tests/conftest.py``), serving ``octocat/Hello-World``. The same
calls against ``https://github.com/octocat/Hello-World.git`` need the network; see ``examples/README.md``.
"""

from __future__ import annotations

import asyncio
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from _loopback import serve  # noqa: E402

from aiogit import clone, ls_remote  # noqa: E402


async def main() -> int:
    async with serve() as server:
        url = server.url("octocat/Hello-World")

        refs = await ls_remote(url)
        print(f"{len(refs)} refs")
        for ref, oid in sorted(refs.items()):
            print(f"  {ref}: {oid[:8]}")

        with tempfile.TemporaryDirectory() as tmp:
            result = await clone(
                url,
                Path(tmp) / "clone",
                depth=1,
                on_progress=lambda event: print(f"  [{event.phase}] {event.detail}"),
            )
            if not result.success:
                print(f"failed: {result.error}")
                return 1
            print(f"cloned {result.commit_oid[:8]}: {result.object_count} objects, {result.pack_size:,} bytes")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
