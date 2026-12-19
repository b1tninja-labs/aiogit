"""``get_token_for_url`` asks for the host of the URL, not for its userinfo, and survives a malformed URL."""

from __future__ import annotations

import random

import pytest

from aiogit.auth.base import CredentialSource
from aiogit.auth.credentials import CredentialConfig, CredentialManager


class Recorder(CredentialSource):
    def __init__(self) -> None:
        self.asked: list[str] = []

    def get_token(self, hostname: str = "github.com") -> str | None:
        self.asked.append(hostname)
        return None


def _ask(url: str) -> list[str]:
    recorder = Recorder()
    CredentialManager(CredentialConfig(sources=[recorder])).get_token_for_url(url)
    return recorder.asked


@pytest.mark.parametrize(
    ("url", "host"),
    [
        ("https://github.com/o/r.git", "github.com"),
        ("https://ghe.example:8443/o/r", "ghe.example:8443"),
        ("https://user:s3cret@ghe.example/o/r", "ghe.example"),
        ("https://x-access-token:ghs_abc@github.com/o/r", "github.com"),
        ("https://u%40x:p@w@ghe.example/o/r", "ghe.example"),
        ("/just/a/path", "github.com"),
        ("", "github.com"),
    ],
)
def test_the_host_is_looked_up_without_userinfo(url: str, host: str) -> None:
    assert _ask(url) == [host]


@pytest.mark.parametrize("url", ["http://[::1/x", "https://[bad", "http://[::1]:notaport/"])
def test_a_malformed_url_gives_none_without_raising(url: str) -> None:
    manager = CredentialManager(CredentialConfig(sources=[Recorder()]))
    assert manager.get_token_for_url(url) is None


@pytest.mark.parametrize("seed", range(6))
def test_random_urls_never_raise(seed: int) -> None:
    rng = random.Random(seed)
    alphabet = "ab:/@[]%.?#\x00 \t\u00e9\\"
    manager = CredentialManager(CredentialConfig(sources=[Recorder()]))
    for _ in range(300):
        url = rng.choice(["", "http://", "https://"]) + "".join(
            rng.choice(alphabet) for _ in range(rng.randrange(0, 30))
        )
        assert manager.get_token_for_url(url) is None
