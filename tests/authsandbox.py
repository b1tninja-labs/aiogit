"""A sandbox for the credential tests: no real token, no real ``gh``, no real keyring is ever consulted.

``PATH`` points at an empty directory and every place a tool looks for configuration (``HOME``, the XDG
directories, ``GH_CONFIG_DIR``, the Windows profile) points inside ``tmp_path``. A test that wants a ``gh``
puts a fake one in ``sandbox.bin``; POSIX only, because ``CreateProcess`` runs only ``.exe`` files.
"""

from __future__ import annotations

import os
import pathlib
import stat
import sys
from dataclasses import dataclass

import pytest

IS_POSIX = sys.platform != "win32"

_TOKEN_VARS = ("GH_TOKEN", "GITHUB_TOKEN", "GH_ENTERPRISE_TOKEN", "GITHUB_ENTERPRISE_TOKEN")


@dataclass
class Sandbox:
    root: pathlib.Path
    bin: pathlib.Path

    def fake_gh(self, script: str) -> pathlib.Path:
        """Install ``gh`` as a ``/bin/sh`` script. Use ``exec`` for anything that should hang, so the
        timeout kills the process that holds the pipes."""
        path = self.bin / "gh"
        path.write_text("#!/bin/sh\n" + script)
        path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
        return path


@pytest.fixture
def auth_sandbox(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> Sandbox:
    root = tmp_path / "home"
    binary = tmp_path / "bin"
    root.mkdir()
    binary.mkdir()
    for var in _TOKEN_VARS:
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("PATH", str(binary))
    for var in ("HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA"):
        monkeypatch.setenv(var, str(root))
    for var in ("XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_CACHE_HOME", "GH_CONFIG_DIR"):
        monkeypatch.setenv(var, str(root / var.lower()))
    monkeypatch.delenv("GH_HOST", raising=False)
    assert os.environ["PATH"] == str(binary)
    return Sandbox(root, binary)
