from __future__ import annotations

import base64

import pytest

from aiogit.core.transport.guarded import authorization


def test_github_takes_the_token_as_a_basic_password() -> None:
    value = authorization("https://GitHub.com/o/r.git/info/refs", "t0k")
    scheme, _, encoded = value.partition(" ")
    assert scheme == "Basic"
    assert base64.b64decode(encoded) == b"x-access-token:t0k"


@pytest.mark.parametrize(
    "url",
    [
        "https://example.com/o/r.git",
        "https://github.com.example.com/o/r.git",
        "https://github.com@example.com/o/r.git",
        "http://127.0.0.1:8080/r.git",
    ],
)
def test_other_hosts_still_get_bearer(url: str) -> None:
    assert authorization(url, "t0k") == "Bearer t0k"
