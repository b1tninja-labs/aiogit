"""The root scripts and the examples still import against the current API.

``--help`` runs each one without touching a network; ``--loopback`` runs the ones that can against the
test suite's local server. ``publish.py`` is only asked for ``--help``: building needs the network.
"""

from __future__ import annotations

import os
import pathlib
import shutil
import subprocess
import sys

import pytest

ROOT = pathlib.Path(__file__).resolve().parent.parent
SCRIPTS = ["publish.py", "verify_large.py", "verify_progress.py", "verify_with_git.py"]


def _run(args: list[str], tmp_path: pathlib.Path) -> subprocess.CompletedProcess[str]:
    env = {
        **os.environ,
        "HOME": str(tmp_path),
        "USERPROFILE": str(tmp_path),
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "1",
        "HTTPS_PROXY": "http://127.0.0.1:9",
        "HTTP_PROXY": "http://127.0.0.1:9",
        "PYTHONPATH": "",
    }
    for var in ("GH_TOKEN", "GITHUB_TOKEN"):
        env.pop(var, None)
    return subprocess.run(
        [sys.executable, *args],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=120,
        stdin=subprocess.DEVNULL,
    )


@pytest.mark.parametrize("script", SCRIPTS)
def test_help_runs_without_a_network(script: str, tmp_path: pathlib.Path) -> None:
    done = _run([str(ROOT / script), "--help"], tmp_path)
    assert done.returncode == 0, done.stderr
    assert "usage:" in done.stdout
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize(
    "args",
    [["verify_progress.py", "--loopback", "dest"], ["examples/offline_clone.py"]],
)
def test_loopback_runs(args: list[str], tmp_path: pathlib.Path) -> None:
    done = _run([str(ROOT / args[0]), *args[1:]], tmp_path)
    assert done.returncode == 0, done.stdout + done.stderr


@pytest.mark.skipif(shutil.which("git") is None, reason="needs the git binary to verify against")
@pytest.mark.parametrize("script", ["verify_with_git.py", "verify_large.py"])
def test_loopback_clone_is_accepted_by_real_git(script: str, tmp_path: pathlib.Path) -> None:
    done = _run([str(ROOT / script), "--loopback"], tmp_path)
    assert done.returncode == 0, done.stdout + done.stderr
