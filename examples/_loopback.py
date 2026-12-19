"""A loopback git server for the examples and scripts that can run without a network.

It reuses the fixture the test suite serves from (``tests/conftest.py``), so it needs a source checkout with
``pip install -e ".[dev]"`` (pytest and aiohttp), not just the installed package. It serves
``octocat/Hello-World`` (two commits), ``octocat/Spoon-Knife`` (one) and ``multi/refs`` (branches and tags).
Anything else is answered 401, as GitHub answers a repository that is missing or private.

    async with serve() as server:
        url = server.url("octocat/Hello-World")     # http://127.0.0.1:<port>/octocat/Hello-World.git
"""

from __future__ import annotations

import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

# Run from a checkout without installing: the package lives in src/.
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))


@asynccontextmanager
async def serve() -> AsyncIterator["FakeGitServer"]:  # noqa: F821
    tests = str(ROOT / "tests")
    if tests not in sys.path:
        sys.path.insert(0, tests)
    try:
        import conftest  # the test suite's fixture module
        from aiohttp import web
        from aiohttp.test_utils import TestServer
    except ImportError as exc:  # pragma: no cover - depends on the environment
        raise SystemExit(
            f"the loopback server needs a source checkout with the dev extras ({exc}); "
            'run: pip install -e ".[dev]"'
        ) from exc

    fake = conftest.FakeGitServer(
        repos={
            "octocat/Hello-World": conftest.build_hello_world(),
            "octocat/Spoon-Knife": conftest.build_single_commit(b"Spoon-Knife\n"),
            "multi/refs": conftest.build_multi_ref(),
        }
    )
    app = web.Application()
    app.router.add_route("*", "/{tail:.*}", fake.handle)
    server = TestServer(app)
    await server.start_server()
    fake.host, fake.port = str(server.host), server.port
    try:
        yield fake
    finally:
        await server.close()
