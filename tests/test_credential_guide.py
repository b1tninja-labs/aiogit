"""``CREDENTIAL_MANAGER_GUIDE.md``: every code sample parses, imports names that exist, and the ones that
need nothing external run."""

from __future__ import annotations

import ast
import importlib
import pathlib
import re

import pytest
from authsandbox import Sandbox, auth_sandbox  # noqa: F401

GUIDE = pathlib.Path(__file__).resolve().parent.parent / "CREDENTIAL_MANAGER_GUIDE.md"
BLOCKS = re.findall(r"```python\n(.*?)```", GUIDE.read_text(encoding="utf-8"), flags=re.DOTALL)


def test_the_guide_has_samples() -> None:
    assert len(BLOCKS) > 20


@pytest.mark.parametrize("index", range(len(BLOCKS)))
def test_a_sample_parses_and_its_imports_exist(index: int) -> None:
    tree = ast.parse(BLOCKS[index].replace("await ", "").replace("\n    \n", "\n\n"))
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module and node.module.startswith("aiogit"):
            module = importlib.import_module(node.module)
            for alias in node.names:
                assert hasattr(module, alias.name), f"{node.module} has no {alias.name}"


def test_the_configuration_samples_run(auth_sandbox: Sandbox) -> None:  # noqa: F811
    """The samples that only build a manager and ask it questions, with no ``gh``, keyring or token."""
    ran = 0
    namespace: dict[str, object] = {
        "__name__": "__guide__"
    }  # samples build on the imports before them
    for block in BLOCKS:
        if any(
            word in block
            for word in (
                "hvac",
                "clone(",
                "asyncio",
                "token[:",
                "repos",
                "subprocess",
                "Vault",
                "vault",
            )
        ):
            continue
        if "CredentialManager" not in block or "ConfigFileSource" in block:
            continue
        exec(compile(block, str(GUIDE), "exec"), namespace)  # noqa: S102
        ran += 1
    assert ran >= 10
