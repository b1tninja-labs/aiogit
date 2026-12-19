"""What counts as a token, and the same answer from every source and from random input.

The random cases use fixed seeds, so a failure repeats; the seed is in the test id.
"""

from __future__ import annotations

import os
import random
import subprocess
import sys
import types
from typing import Any

import pytest
from authsandbox import Sandbox, auth_sandbox  # noqa: F401

from aiogit.auth.base import CredentialSource, normalize_token
from aiogit.auth.credentials import CredentialConfig, CredentialManager
from aiogit.auth.sources import gh_cli
from aiogit.auth.sources.env import EnvVarSource
from aiogit.auth.sources.gh_cli import GhCliSource
from aiogit.auth.sources.keyring import KeyringSource

SEEDS = list(range(8))


def _is_token(value: object) -> bool:
    return isinstance(value, str) and value != "" and all("!" <= ch <= "~" for ch in value)


def _junk(rng: random.Random) -> object:
    kind = rng.randrange(8)
    if kind == 0:
        return rng.choice([None, 0, 1, b"tok", ["tok"], {"a": 1}, 1.5, True])
    alphabet = rng.choice(
        [
            "abcXYZ019_-.",
            "ab \t\r\n\x00\x0b\x0c\x1b\x7f\x85\u00a0\u2028",
            "\u00e9\u4e2d\U0001f600\ufffd\ud800",
            "".join(chr(c) for c in range(0, 300)),
        ]
    )
    length = rng.choice([0, 1, 2, 5, 40, 4000])
    return "".join(rng.choice(alphabet) for _ in range(length))


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("ghp_abc123", "ghp_abc123"),
        ("  ghp_abc123\n", "ghp_abc123"),
        ("", None),
        ("   \n", None),
        ("two words", None),
        ("line1\nline2", None),
        ("tok\x00", None),
        ("tok\r\nX-Injected: 1", None),
        ("t\u00f6k", None),
        ("tok\x7f", None),
        (None, None),
        (b"tok", None),
        (42, None),
    ],
)
def test_normalize_token(value: object, expected: str | None) -> None:
    assert normalize_token(value) == expected


@pytest.mark.parametrize("seed", SEEDS)
def test_normalize_token_never_raises_and_only_returns_header_safe_text(seed: int) -> None:
    rng = random.Random(seed)
    for _ in range(300):
        value = _junk(rng)
        token = normalize_token(value)
        assert token is None or _is_token(token)
        if token is not None:
            assert isinstance(value, str) and value.strip() == token


@pytest.mark.parametrize("seed", SEEDS)
def test_env_source_returns_none_or_a_clean_token(
    seed: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    rng = random.Random(seed)
    for _ in range(100):
        value = _junk(rng)
        # A plain dict, because os.environ itself refuses a NUL or a non-string.
        monkeypatch.setattr(os, "environ", {"GH_TOKEN": value, "GITHUB_TOKEN": _junk(rng)})
        token = EnvVarSource().get_token("github.com")
        assert token is None or _is_token(token)


def test_env_source_skips_a_malformed_variable_for_the_next_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GH_TOKEN", "  \n")
    monkeypatch.setenv("GITHUB_TOKEN", "good\n")
    assert EnvVarSource().get_token() == "good"


@pytest.mark.parametrize("seed", SEEDS)
def test_gh_cli_source_returns_none_or_a_clean_token_for_any_output(
    seed: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    rng = random.Random(seed)

    def run(argv: Any, **kwargs: Any) -> Any:
        out = _junk(rng)
        return subprocess.CompletedProcess(
            argv,
            rng.choice([0, 0, 1, 2, 127, -9]),
            stdout=out if isinstance(out, str) else "",
            stderr="",
        )

    monkeypatch.setattr(gh_cli.subprocess, "run", run)
    source = GhCliSource()
    for _ in range(200):
        token = source.get_token("github.com")
        assert token is None or _is_token(token)


@pytest.mark.parametrize("seed", SEEDS)
def test_keyring_source_returns_none_or_a_clean_token_for_any_answer(
    seed: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    rng = random.Random(seed)

    def get_password(service: str, user: str) -> object:
        if rng.randrange(4) == 0:
            raise rng.choice([RuntimeError("locked"), OSError("no backend"), ValueError("x")])
        return _junk(rng)

    fake = types.ModuleType("keyring")
    fake.get_password = get_password  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "keyring", fake)
    source = KeyringSource()
    for _ in range(200):
        token = source.get_token("github.com")
        assert token is None or _is_token(token)


class _Junk(CredentialSource):
    """A custom source that answers anything, or raises anything, as a badly written one would."""

    def __init__(self, rng: random.Random) -> None:
        self.rng = rng

    def get_token(self, hostname: str = "github.com") -> str | None:
        if self.rng.randrange(3) == 0:
            raise self.rng.choice([RuntimeError("x"), KeyError("k"), OSError("o"), TypeError("t")])
        return _junk(self.rng)  # type: ignore[return-value]

    def is_available(self) -> bool:
        if self.rng.randrange(6) == 0:
            raise RuntimeError("availability check failed")
        return True


@pytest.mark.parametrize("seed", SEEDS)
def test_the_manager_never_raises_and_only_returns_a_clean_token(
    seed: int,
    auth_sandbox: Sandbox,  # noqa: F811
) -> None:
    rng = random.Random(seed)
    manager = CredentialManager(
        CredentialConfig(sources=[_Junk(rng), _Junk(rng), "env"], cache_tokens=rng.random() < 0.5)
    )
    for _ in range(200):
        hostname = rng.choice(
            ["github.com", "ghe.example:8443", "", "a\x00b", "h" * 5000, "\u00e9"]
        )
        token = manager.get_token(hostname)
        assert token is None or _is_token(token)
        assert (token is None) == (manager.last_source is None)
        manager.get_available_sources()
        manager.get_source_info()
        if rng.random() < 0.1:
            manager.clear_cache()


def test_a_source_whose_availability_check_raises_is_skipped() -> None:
    class Broken(CredentialSource):
        def get_token(self, hostname: str = "github.com") -> str | None:
            return "never"

        def is_available(self) -> bool:
            raise RuntimeError("boom")

    class Fine(CredentialSource):
        def get_token(self, hostname: str = "github.com") -> str | None:
            return "fine"

    manager = CredentialManager(CredentialConfig(sources=[Broken(), Fine()]))
    assert manager.get_token() == "fine"
    assert manager.get_available_sources() == ["Fine"]
    assert manager.get_source_info() == {"Broken": False, "Fine": True}
