"""``GhCliSource`` against a missing, failing, hanging or hostile ``gh``.

Nothing here runs the real ``gh``: ``PATH`` is an empty temporary directory, a fake ``gh`` is a script in it
(POSIX only), and the rest replace ``subprocess.run`` in the source's module.
"""

from __future__ import annotations

import subprocess
import time
from typing import Any

import pytest
from authsandbox import IS_POSIX, Sandbox, auth_sandbox  # noqa: F401

from aiogit.auth.credentials import CredentialConfig, CredentialManager
from aiogit.auth.sources import gh_cli
from aiogit.auth.sources.gh_cli import GhCliSource

posix_only = pytest.mark.skipif(not IS_POSIX, reason="a fake gh needs an executable script")


def test_a_missing_gh_is_unavailable_and_gives_no_token(auth_sandbox: Sandbox) -> None:  # noqa: F811
    source = GhCliSource()
    assert source.is_available() is False
    assert source.get_token("github.com") is None


def test_a_hostname_the_os_refuses_in_an_environment_gives_none(auth_sandbox: Sandbox) -> None:  # noqa: F811
    assert GhCliSource().get_token("a\x00b") is None


@pytest.mark.parametrize(
    "error",
    [
        PermissionError("not executable"),
        OSError(8, "Exec format error"),
        ValueError("embedded null byte"),
        UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid start byte"),
        subprocess.TimeoutExpired(["gh"], 1),
        subprocess.SubprocessError("boom"),
    ],
)
def test_a_failure_to_run_gh_degrades_to_none(
    error: Exception, monkeypatch: pytest.MonkeyPatch
) -> None:
    def run(*args: Any, **kwargs: Any) -> Any:
        raise error

    monkeypatch.setattr(gh_cli.subprocess, "run", run)
    source = GhCliSource()
    assert source.get_token("github.com") is None
    assert source.is_available() is False


def test_gh_is_run_with_an_argument_list_a_timeout_and_a_closed_stdin(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[tuple[Any, dict[str, Any]]] = []

    def run(*args: Any, **kwargs: Any) -> Any:
        seen.append((args[0], kwargs))
        return subprocess.CompletedProcess(args[0], 0, stdout="tok\n", stderr="")

    monkeypatch.setattr(gh_cli.subprocess, "run", run)
    source = GhCliSource(timeout=7)
    assert source.get_token("ghe.example") == "tok"
    assert source.is_available()
    assert len(seen) == 2
    for argv, kwargs in seen:
        assert isinstance(argv, list) and argv[0] == "gh"
        assert not kwargs.get("shell")
        assert kwargs["stdin"] is subprocess.DEVNULL
        assert kwargs["timeout"] > 0
    assert seen[0][1]["timeout"] == 7
    assert seen[0][1]["env"]["GH_HOST"] == "ghe.example"


@posix_only
def test_a_fake_gh_that_prints_a_token(auth_sandbox: Sandbox) -> None:  # noqa: F811
    auth_sandbox.fake_gh('[ "$GH_HOST" = ghe.example ] || exit 3\necho fake-token\n')
    source = GhCliSource()
    assert source.is_available()
    assert source.get_token("ghe.example") == "fake-token"
    assert source.get_token("github.com") is None


@posix_only
def test_a_fake_gh_that_fails_gives_none_and_its_stderr_is_not_kept(auth_sandbox: Sandbox) -> None:  # noqa: F811
    auth_sandbox.fake_gh("echo 'secret-in-stderr' >&2\nexit 1\n")
    manager = CredentialManager(CredentialConfig(sources=["gh_cli"]))
    assert manager.get_token() is None
    assert manager.last_source is None


@posix_only
def test_a_fake_gh_that_hangs_is_cut_off_by_the_timeout(auth_sandbox: Sandbox) -> None:  # noqa: F811
    auth_sandbox.fake_gh("exec sleep 30\n")
    source = GhCliSource(timeout=1)
    started = time.monotonic()
    assert source.get_token() is None
    assert time.monotonic() - started < 10


@posix_only
def test_a_fake_gh_that_reads_stdin_does_not_wait_for_a_person(auth_sandbox: Sandbox) -> None:  # noqa: F811
    auth_sandbox.fake_gh("cat >/dev/null\necho never-prompted\n")
    started = time.monotonic()
    assert GhCliSource(timeout=5).get_token() == "never-prompted"
    assert time.monotonic() - started < 5


@posix_only
def test_a_fake_gh_that_is_not_executable_degrades(auth_sandbox: Sandbox) -> None:  # noqa: F811
    path = auth_sandbox.fake_gh("echo nope\n")
    path.chmod(0o644)
    source = GhCliSource()
    assert source.get_token() is None
    assert source.is_available() is False


@posix_only
def test_a_fake_gh_that_prints_binary_garbage_gives_none(auth_sandbox: Sandbox) -> None:  # noqa: F811
    auth_sandbox.fake_gh("printf '\\377\\376\\000\\n'\n")
    assert GhCliSource().get_token() is None
