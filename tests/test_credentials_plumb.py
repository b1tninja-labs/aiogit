"""One configured credential manager serves a whole operation, and an explicit token never reaches a source."""

from __future__ import annotations

import pathlib

import pytest
from authsandbox import Sandbox, auth_sandbox  # noqa: F401

from aiogit import (
    CredentialConfig,
    CredentialManager,
    CredentialSource,
    blobless_clone,
    clone,
    clone_or_raise,
    fetch,
    fetch_or_raise,
    ls_remote,
    ls_remote_or_raise,
    parallel_clone,
)

NAME = "octocat/Hello-World"
SOURCE_TOKEN = "from-source"


class CountingSource(CredentialSource):
    def __init__(self) -> None:
        self.availability_checks = 0
        self.lookups: list[str] = []

    @property
    def name(self) -> str:
        return "counting"

    def is_available(self) -> bool:
        self.availability_checks += 1
        return True

    def get_token(self, hostname: str = "github.com") -> str | None:
        self.lookups.append(hostname)
        return SOURCE_TOKEN


@pytest.fixture
def source() -> CountingSource:
    return CountingSource()


@pytest.fixture
def manager(source: CountingSource) -> CredentialManager:
    return CredentialManager(CredentialConfig(sources=[source], cache_tokens=False))


def _bearers(git_server) -> set[str]:  # noqa: ANN001
    return {r.authorization for r in git_server.requests}


@pytest.mark.parametrize("entry", [ls_remote, ls_remote_or_raise])
async def test_ls_remote_uses_the_given_manager(
    entry,  # noqa: ANN001
    git_server,  # noqa: ANN001
    auth_sandbox: Sandbox,  # noqa: F811
    source: CountingSource,
    manager: CredentialManager,
) -> None:
    refs = await entry(git_server.url(NAME), 30, credentials=manager)
    assert "HEAD" in refs
    assert len(source.lookups) == 1
    assert _bearers(git_server) == {f"Bearer {SOURCE_TOKEN}"}


@pytest.mark.parametrize("entry", [clone, clone_or_raise])
async def test_clone_resolves_once_through_the_given_manager(
    entry,  # noqa: ANN001
    git_server,  # noqa: ANN001
    auth_sandbox: Sandbox,  # noqa: F811
    source: CountingSource,
    manager: CredentialManager,
    tmp_path: pathlib.Path,
) -> None:
    result = await entry(
        git_server.url("withheld/blobs"), tmp_path / "w", depth=1, timeout=60, credentials=manager
    )
    assert result.success, result.error
    assert len(source.lookups) == 1, "once per operation, not once per request"
    assert _bearers(git_server) == {f"Bearer {SOURCE_TOKEN}"}


async def test_blobless_clone_uses_the_given_manager(
    git_server,  # noqa: ANN001
    auth_sandbox: Sandbox,  # noqa: F811
    source: CountingSource,
    manager: CredentialManager,
    tmp_path: pathlib.Path,
) -> None:
    await blobless_clone(git_server.url(NAME), tmp_path / "b", timeout=60, credentials=manager)
    assert len(source.lookups) == 1
    assert _bearers(git_server) <= {f"Bearer {SOURCE_TOKEN}"}


@pytest.mark.parametrize("entry", [fetch, fetch_or_raise])
async def test_fetch_resolves_once_through_the_given_manager(
    entry,  # noqa: ANN001
    git_server,  # noqa: ANN001
    auth_sandbox: Sandbox,  # noqa: F811
    source: CountingSource,
    manager: CredentialManager,
    tmp_path: pathlib.Path,
) -> None:
    assert (await clone(git_server.url(NAME), tmp_path / "w", token="x", timeout=60)).success
    git_server.requests.clear()
    result = await entry(git_server.url(NAME), tmp_path / "w", timeout=60, credentials=manager)
    assert result.success, result.error
    assert len(source.lookups) == 1
    assert _bearers(git_server) == {f"Bearer {SOURCE_TOKEN}"}


@pytest.mark.parametrize("entry", [clone, clone_or_raise, fetch, fetch_or_raise])
async def test_an_explicit_token_never_reaches_a_source(
    entry,  # noqa: ANN001
    git_server,  # noqa: ANN001
    auth_sandbox: Sandbox,  # noqa: F811
    source: CountingSource,
    manager: CredentialManager,
    tmp_path: pathlib.Path,
) -> None:
    dest = tmp_path / "w"
    if entry in (fetch, fetch_or_raise):
        assert (await clone(git_server.url(NAME), dest, token="x", timeout=60)).success
    result = await entry(git_server.url(NAME), dest, token="mine", timeout=60, credentials=manager)
    assert result.success, result.error
    assert (source.lookups, source.availability_checks) == ([], 0)


async def test_parallel_clone_resolves_once_per_host(
    git_server,  # noqa: ANN001
    auth_sandbox: Sandbox,  # noqa: F811
    source: CountingSource,
    manager: CredentialManager,
    tmp_path: pathlib.Path,
) -> None:
    repos = [
        git_server.url(NAME),
        git_server.url("octocat/Spoon-Knife"),
        git_server.url("multi/refs"),
    ]
    results = await parallel_clone(repos, tmp_path, concurrency=3, timeout=60, credentials=manager)
    assert all(r.success for r in results.values()), {k: v.error for k, v in results.items()}
    assert len(source.lookups) == 1
    assert _bearers(git_server) == {f"Bearer {SOURCE_TOKEN}"}
