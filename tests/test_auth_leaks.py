"""A token never appears in an exception message, a ``repr``, a log record, the progress output or stdout.

The sentinel is set as ``GH_TOKEN`` (auto-resolved) or passed explicitly, then every error path reachable
from the credential code and from a clone against the loopback fixture is walked and everything it produced
is searched for it.
"""

from __future__ import annotations

import logging
import pathlib

import pytest
from authsandbox import Sandbox, auth_sandbox  # noqa: F401

from aiogit import clone, clone_or_raise, ls_remote_or_raise
from aiogit.auth.base import CredentialSource
from aiogit.auth.credentials import CredentialConfig, CredentialManager, resolve_token
from aiogit.errors import AiogitError

SECRET = "ghp_SENTINEL0123456789abcdefghijklmnop"


def _chain(exc: BaseException | None) -> list[BaseException]:
    seen: list[BaseException] = []
    while exc is not None and exc not in seen:
        seen.append(exc)
        exc = exc.__cause__ or exc.__context__
    return seen


def _assert_clean(*texts: object) -> None:
    for text in texts:
        assert SECRET not in str(text)
        assert SECRET not in repr(text)


def _assert_exception_clean(exc: BaseException) -> None:
    for link in _chain(exc):
        _assert_clean(link, link.args, getattr(link, "message", ""), getattr(link, "url", ""))


class Leaky(CredentialSource):
    """A source that fails with the token in its own message, as a careless one would."""

    def get_token(self, hostname: str = "github.com") -> str | None:
        raise RuntimeError(f"vault said {SECRET}")

    def is_available(self) -> bool:
        raise RuntimeError(f"probe saw {SECRET}")


def test_a_failing_source_is_silent_and_the_manager_holds_no_text_of_it(
    auth_sandbox: Sandbox,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("GH_TOKEN", SECRET)
    caplog.set_level(logging.DEBUG)
    config = CredentialConfig(sources=[Leaky(), "env", "gh_cli", "keyring"])
    manager = CredentialManager(config)
    assert manager.get_token() == SECRET
    manager.get_token_for_url(f"https://u:{SECRET}@github.com/o/r")
    manager.get_available_sources()
    manager.get_source_info()
    resolve_token()
    out = capsys.readouterr()
    assert SECRET not in out.out + out.err
    assert SECRET not in caplog.text
    for obj in (manager, config, manager.config, *manager._sources):
        _assert_clean(repr(obj), str(obj))
    assert SECRET not in str(manager.last_source)
    assert SECRET not in repr(manager.get_source_info())


def test_the_configuration_error_for_a_bad_source_does_not_hold_the_token() -> None:
    with pytest.raises(AiogitError) as info:
        CredentialManager(CredentialConfig(sources=[{"token": SECRET}]))  # type: ignore[list-item]
    _assert_exception_clean(info.value)


async def test_a_clone_that_is_refused_does_not_echo_the_token(
    git_server,  # noqa: ANN001
    tmp_path: pathlib.Path,
    caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str],
) -> None:
    caplog.set_level(logging.DEBUG)
    progress: list[object] = []
    url = git_server.url("nobody/nothing")

    result = await clone(url, tmp_path / "a", token=SECRET, timeout=30, on_progress=progress.append)
    assert not result.success
    _assert_clean(result.error, result.output, result.error_kind)
    if result.error_cause is not None:
        _assert_exception_clean(result.error_cause)

    with pytest.raises(AiogitError) as info:
        await clone_or_raise(url, tmp_path / "b", token=SECRET, timeout=30)
    _assert_exception_clean(info.value)

    with pytest.raises(AiogitError) as info:
        await ls_remote_or_raise(url, token=SECRET, timeout=30)
    _assert_exception_clean(info.value)

    out = capsys.readouterr()
    assert SECRET not in out.out + out.err
    assert SECRET not in caplog.text
    _assert_clean(*progress)
    # The server did see it on the wire: the point of the test is that nothing else did.
    assert any(r.authorization == f"Bearer {SECRET}" for r in git_server.requests)


async def test_an_auto_resolved_token_is_not_echoed_when_the_host_is_unreachable(
    unused_loopback_url: str,
    tmp_path: pathlib.Path,
    auth_sandbox: Sandbox,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("GH_TOKEN", SECRET)
    caplog.set_level(logging.DEBUG)
    progress: list[object] = []
    result = await clone(
        unused_loopback_url, tmp_path / "c", timeout=10, on_progress=progress.append
    )
    assert not result.success
    _assert_clean(result.error, result.output)
    if result.error_cause is not None:
        _assert_exception_clean(result.error_cause)
    with pytest.raises(AiogitError) as info:
        await ls_remote_or_raise(unused_loopback_url, timeout=10)
    _assert_exception_clean(info.value)
    out = capsys.readouterr()
    assert SECRET not in out.out + out.err
    assert SECRET not in caplog.text
    _assert_clean(*progress)


def test_the_credential_code_reads_no_files_and_starts_no_shell() -> None:
    """The sources are the environment, ``gh`` and the keyring: no ``hosts.yml``, ``.netrc`` or other file is
    opened, so there is no symlink to follow; and no subprocess is run through a shell."""
    import aiogit.auth

    root = pathlib.Path(aiogit.auth.__file__).parent
    sources = sorted(root.rglob("*.py"))
    assert len(sources) >= 6
    for path in sources:
        text = path.read_text(encoding="utf-8")
        for needle in (
            "shell=True",
            "os.system",
            "os.popen",
            "open(",
            "read_text",
            "Path(",
            "netrc",
        ):
            assert needle not in text.replace("`open(`", "").replace("Popen(", ""), (
                f"{path.name} contains {needle}"
            )
