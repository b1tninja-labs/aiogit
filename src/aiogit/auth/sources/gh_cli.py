"""GitHub CLI credential source.

Resolves tokens from the GitHub CLI (gh auth token).
"""

from __future__ import annotations

import logging
import os
import signal
import subprocess
import sys
from collections.abc import Mapping, Sequence

from ..base import CredentialSource, normalize_token

_log = logging.getLogger(__name__)

# gh usually answers in well under a second, but has been seen to take 10 on a loaded machine.
_TIMEOUT = 30


def _warn_slow(timeout: float) -> None:
    _log.warning(
        "gh did not answer within %s seconds; continuing without its token. Set GH_TOKEN to skip gh.",
        timeout,
    )


def _kill_tree(proc: subprocess.Popen[bytes]) -> None:
    """Kill ``proc`` and everything it started.

    ``subprocess.run`` kills only its direct child on a timeout, and then waits for the pipes to close: a
    grandchild that inherited them (a wrapper script, an auth helper ``gh`` spawned) outlives the timeout and
    holds the caller until it exits. On Windows ``taskkill /T /F`` takes the tree; elsewhere the process was
    started as a session leader, so its process group is the tree.
    """
    try:
        if sys.platform == "win32":
            subprocess.run(
                ["taskkill", "/T", "/F", "/PID", str(proc.pid)],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=10,
                check=False,
            )
        else:
            os.killpg(proc.pid, signal.SIGKILL)
    except (OSError, subprocess.SubprocessError):
        pass
    try:
        proc.kill()
    except OSError:
        pass


def _run_gh(
    argv: Sequence[str], *, env: Mapping[str, str], timeout: float
) -> subprocess.CompletedProcess[str]:
    """Run ``argv`` (never through a shell, stdin closed) and return its output decoded as UTF-8 (bytes that are not become U+FFFD, which no token may hold).

    Past ``timeout`` the whole process tree is killed and :class:`subprocess.TimeoutExpired` is raised, with
    the pipes closed, even when a descendant still held them.
    """
    proc: subprocess.Popen[bytes] = subprocess.Popen(
        list(argv),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=dict(env),
        start_new_session=sys.platform != "win32",
    )
    try:
        out, _ = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        _kill_tree(proc)
        try:
            proc.communicate(timeout=2)
        except subprocess.TimeoutExpired:
            pass  # a descendant outside the tree still holds a pipe: abandon the pipes, not the caller
        for pipe in (proc.stdout, proc.stderr):
            if pipe is not None:
                try:
                    pipe.close()
                except OSError:
                    pass
        raise
    except BaseException:
        _kill_tree(proc)
        raise
    return subprocess.CompletedProcess(
        list(argv), proc.returncode, out.decode("utf-8", errors="replace"), ""
    )


class GhCliSource(CredentialSource):
    """Resolve tokens from GitHub CLI (gh auth token).

    Calls the gh CLI to retrieve tokens. Handles token refresh automatically.
    """

    def __init__(self, timeout: int = _TIMEOUT):
        self.timeout = timeout
        self._gh_available: bool | None = None

    @property
    def name(self) -> str:
        return "GitHub CLI"

    def get_token(self, hostname: str = "github.com") -> str | None:
        # An argument list, never a shell, and a closed stdin so a prompt cannot wait for a person.
        # OSError covers a missing or non-executable gh; ValueError covers a hostname the OS refuses
        # in an environment (an embedded NUL) and output that is not UTF-8.
        try:
            result = _run_gh(
                ["gh", "auth", "token"],
                timeout=self.timeout,
                env={**os.environ, "GH_HOST": hostname},
            )
        except subprocess.TimeoutExpired:
            _warn_slow(self.timeout)
            return None
        except (subprocess.SubprocessError, OSError, ValueError):
            return None
        if result.returncode != 0:
            return None
        return normalize_token(result.stdout)

    def is_available(self) -> bool:
        """Check if gh is installed."""
        if self._gh_available is None:
            try:
                _run_gh(["gh", "--version"], timeout=self.timeout, env=os.environ)
                self._gh_available = True
            except subprocess.TimeoutExpired:
                _warn_slow(self.timeout)
                return False  # not remembered: slow is not the same as missing
            except (subprocess.SubprocessError, OSError, ValueError):
                self._gh_available = False
        return self._gh_available


__all__ = ["GhCliSource"]
