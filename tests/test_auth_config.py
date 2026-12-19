"""A malformed ``CredentialConfig`` is an ``AiogitError`` that names the remedy, never a raw ``ValueError``."""

from __future__ import annotations

import random

import pytest
from authsandbox import Sandbox, auth_sandbox  # noqa: F401

from aiogit.auth.base import CredentialSource
from aiogit.auth.credentials import CredentialConfig, CredentialManager
from aiogit.errors import AiogitError, ConfigurationError


class Secretive:
    def __repr__(self) -> str:
        return "Secretive(token='ghp_SECRET')"


@pytest.mark.parametrize(
    "spec", [123, None, b"env", 1.5, ["env"], {"env": 1}, Secretive(), CredentialSource]
)
def test_an_invalid_source_is_a_configuration_error_that_does_not_echo_it(spec: object) -> None:
    with pytest.raises(ConfigurationError) as info:
        CredentialManager(CredentialConfig(sources=[spec]))  # type: ignore[list-item]
    assert "ghp_SECRET" not in str(info.value)
    assert "CredentialSource instance" in str(info.value)


@pytest.mark.parametrize("seed", range(6))
def test_random_source_lists_are_accepted_or_an_aiogit_error(
    seed: int,
    auth_sandbox: Sandbox,  # noqa: F811
) -> None:
    rng = random.Random(seed)
    pool: list[object] = ["env", "gh_cli", "keyring", "", "unknown", "ENV", 0, None, object(), b"x"]
    for _ in range(100):
        specs = [rng.choice(pool) for _ in range(rng.randrange(0, 5))]
        try:
            manager = CredentialManager(CredentialConfig(sources=specs))  # type: ignore[arg-type]
        except AiogitError:
            continue
        manager.get_available_sources()
