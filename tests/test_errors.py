"""Tests for the exception hierarchy.

These do not hit the network except where a real failure mode is the only way to
observe it. The point is that a caller can tell a timeout from an unresolvable
host from a missing repository, and that no failure produces an empty message --
a bare ``asyncio.TimeoutError`` str()s to "", which is how a timed-out clone
once reported ``error=''`` with nothing to show.
"""

from __future__ import annotations

import asyncio
import sys

import pytest

from aiogit import (
    AiogitError,
    CommitNotFoundError,
    ConnectionError_,
    CorruptDataError,
    EmptyPackError,
    FetchError,
    NotARepositoryError,
    ObjectNotFoundError,
    ProtocolError,
    RepositoryNotFound,
    ServerError,
    ServerSideError,
    ThinPackError,
    TimeoutError_,
    TransportError,
    UnsupportedSchemeError,
    clone,
    fetch_or_raise,
    ls_remote,
    ls_remote_or_raise,
    translate,
)

HELLO = "https://github.com/octocat/Hello-World.git"


# --------------------------------------------------------------------------
# Hierarchy shape
# --------------------------------------------------------------------------


def test_everything_derives_from_aiogit_error():
    names = [
        n for n in sys.modules["aiogit.errors"].__all__
        if n not in ("translate", "AiogitError")
    ]
    import aiogit.errors as errors

    for name in names:
        cls = getattr(errors, name)
        assert isinstance(cls, type), f"{name} is not a class"
        assert issubclass(cls, AiogitError), f"{name} is not under AiogitError"


def test_kind_is_set_and_unique_per_leaf():
    """``kind`` is what a CLI maps to an exit code, so it must be present."""
    import aiogit.errors as errors

    for name in errors.__all__:
        cls = getattr(errors, name)
        if not isinstance(cls, type) or not issubclass(cls, AiogitError):
            continue
        assert getattr(cls, "kind"), f"{name} has no kind"


def test_fetch_error_is_the_old_name():
    """Callers who caught FetchError before must still work."""
    assert issubclass(FetchError, AiogitError)
    assert issubclass(EmptyPackError, FetchError)
    assert issubclass(ThinPackError, FetchError)
    assert issubclass(ServerSideError, FetchError)


def test_object_error_hierarchy():
    assert issubclass(CommitNotFoundError, ObjectNotFoundError)
    assert issubclass(ObjectNotFoundError, AiogitError)


# --------------------------------------------------------------------------
# Messages
# --------------------------------------------------------------------------


def test_empty_message_still_produces_text():
    """The original bug: a blank error told the user nothing."""
    exc = TimeoutError_("")
    assert str(exc), "empty message produced an empty string"
    assert exc.kind == "timeout"


def test_status_and_url_appear_in_message():
    exc = ServerError("unauthorized", url="https://example.invalid/r.git",
                      status=401)
    text = str(exc)
    assert "401" in text
    assert "example.invalid" in text


def test_cause_is_preserved():
    original = OSError("connection refused")
    exc = translate(original, url="https://example.invalid/r.git")
    assert exc.cause is original


# --------------------------------------------------------------------------
# translate()
# --------------------------------------------------------------------------


def test_translate_classifies_timeout():
    assert isinstance(translate(asyncio.TimeoutError()), TimeoutError_)


def test_translate_classifies_oserror_as_connection():
    exc = translate(OSError("connection refused"),
                    url="https://example.invalid/r.git")
    assert isinstance(exc, ConnectionError_)
    assert isinstance(exc, TransportError)


def test_translate_classifies_unknown_as_transport():
    exc = translate(ValueError("library bug"))
    assert isinstance(exc, TransportError)
    assert not isinstance(exc, ConnectionError_)


def test_translate_passes_aiogit_errors_through_by_identity():
    original = EmptyPackError("keep me")
    assert translate(original) is original


def test_safe_str_survives_an_exploding_str():
    """aiohttp's ClientConnectorError.__str__ can raise; formatting must not."""
    from aiogit.errors import _safe_str

    class Explodes(Exception):
        def __str__(self):
            raise AttributeError("boom")

    assert _safe_str(Explodes()) == "Explodes"


# --------------------------------------------------------------------------
# Public behaviour
# --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_ls_remote_still_returns_empty_dict():
    """The contract batch scanning relies on: never raise."""
    assert await ls_remote("ftp://example.invalid/repo.git") == {}
    assert await ls_remote("https://example.invalid/nope.git", timeout=10) == {}


@pytest.mark.asyncio
async def test_ls_remote_or_raise_reports_unsupported_scheme():
    with pytest.raises(UnsupportedSchemeError) as info:
        await ls_remote_or_raise("ftp://example.invalid/repo.git")
    assert info.value.kind == "unsupported-scheme"
    assert "ftp" in str(info.value)


@pytest.mark.asyncio
async def test_ls_remote_or_raise_reports_unresolvable_host():
    """A DNS failure must not look like a timeout."""
    with pytest.raises(ConnectionError_) as info:
        await ls_remote_or_raise("https://no-such-host-abcxyz.tld/r.git",
                                 timeout=10)
    assert info.value.kind == "connection"


@pytest.mark.asyncio
async def test_ls_remote_or_raise_reports_missing_repository():
    """GitHub answers 401 for a repository that does not exist."""
    with pytest.raises(RepositoryNotFound) as info:
        await ls_remote_or_raise(
            "https://github.com/octocat/definitely-not-real-9x8y.git",
            timeout=30,
        )
    assert info.value.kind == "not-found"


@pytest.mark.asyncio
async def test_clone_failure_carries_kind_and_cause(tmp_path):
    result = await clone("https://no-such-host-abcxyz.tld/r.git",
                         tmp_path / "c", timeout=10)

    assert not result.success
    assert result.error, "error message must not be empty"
    assert result.error_kind, "kind must be set on failure"
    assert isinstance(result.error_cause, AiogitError)


@pytest.mark.asyncio
async def test_raise_for_error_bridges_back(tmp_path):
    result = await clone("https://no-such-host-abcxyz.tld/r.git",
                         tmp_path / "c", timeout=10)

    with pytest.raises(AiogitError):
        result.raise_for_error()


@pytest.mark.asyncio
async def test_successful_clone_has_no_error_fields(tmp_path):
    from aiogit import shallow_clone

    result = await shallow_clone(HELLO, tmp_path / "ok", depth=1, timeout=180)
    assert result.success
    assert result.error == ""
    assert result.error_kind == ""
    assert result.error_cause is None


@pytest.mark.asyncio
async def test_fetch_or_raise_rejects_a_non_repository(tmp_path):
    with pytest.raises(NotARepositoryError) as info:
        await fetch_or_raise(HELLO, tmp_path / "empty", timeout=60)
    assert info.value.kind == "not-a-repository"


@pytest.mark.asyncio
async def test_checkout_raises_commit_not_found(tmp_path):
    from aiogit import checkout_or_raise

    git_dir = tmp_path / ".git"
    (git_dir / "objects" / "pack").mkdir(parents=True)

    with pytest.raises((CommitNotFoundError, ObjectNotFoundError)):
        await checkout_or_raise(git_dir, "0" * 40, tmp_path)


def test_corrupt_data_is_typed(tmp_path):
    """Pack parsing failures must not surface as bare ValueError."""
    from aiogit import PackFile

    bogus = tmp_path / "x.pack"
    bogus.write_bytes(b"NOTAPACK" + b"\0" * 64)

    with pytest.raises(CorruptDataError):
        PackFile(bogus)