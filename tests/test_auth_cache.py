"""The token cache: per host, cleared on request, and expired after ``cache_ttl`` seconds."""

from __future__ import annotations

import pytest

from aiogit.auth import credentials
from aiogit.auth.base import CredentialSource
from aiogit.auth.credentials import CredentialConfig, CredentialManager


class Counting(CredentialSource):
    def __init__(self) -> None:
        self.calls: list[str] = []

    def get_token(self, hostname: str = "github.com") -> str | None:
        self.calls.append(hostname)
        return f"tok{len(self.calls)}"


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    now = [1000.0]
    monkeypatch.setattr(credentials.time, "monotonic", lambda: now[0])
    return now


def test_a_token_is_cached_per_host() -> None:
    source = Counting()
    manager = CredentialManager(CredentialConfig(sources=[source]))
    assert manager.get_token("a") == "tok1"
    assert manager.get_token("a") == "tok1"
    assert manager.last_source == "cache"
    assert manager.get_token("b") == "tok2"
    assert source.calls == ["a", "b"]


def test_clear_cache_forces_a_new_lookup() -> None:
    source = Counting()
    manager = CredentialManager(CredentialConfig(sources=[source]))
    manager.get_token()
    manager.clear_cache()
    assert manager.get_token() == "tok2"


def test_without_caching_every_call_asks_the_source() -> None:
    source = Counting()
    manager = CredentialManager(CredentialConfig(sources=[source], cache_tokens=False))
    assert [manager.get_token(), manager.get_token()] == ["tok1", "tok2"]


def test_cache_ttl_expires_a_cached_token(clock: list[float]) -> None:
    source = Counting()
    manager = CredentialManager(CredentialConfig(sources=[source], cache_ttl=60))
    assert manager.get_token() == "tok1"
    clock[0] += 59
    assert manager.get_token() == "tok1"
    assert manager.last_source == "cache"
    clock[0] += 1
    assert manager.get_token() == "tok2"
    assert manager.last_source == source.name


def test_cache_ttl_zero_never_expires(clock: list[float]) -> None:
    manager = CredentialManager(CredentialConfig(sources=[Counting()], cache_ttl=0))
    manager.get_token()
    clock[0] += 10**9
    assert manager.get_token() == "tok1"
