"""Exception hierarchy for aiogit.

Before this module, failures surfaced as four unrelated types: ``ValueError``
from the pack and index parsers, ``RuntimeError`` from the HTTP layer,
``FetchError`` from the protocol client, and bare ``aiohttp`` errors. Two
consequences followed:

* A caller could not tell a timeout from a bad URL. ``asyncio`` raises
  ``TimeoutError``, whose ``str()`` is the empty string, so a failed clone
  reported ``error=''`` with no explanation at all.
* ``ops`` caught ``Exception`` to build a result object, which flattened every
  one of those into a string.

Everything aiogit raises now derives from :class:`AiogitError`. Subclasses
carry the detail a CLI needs to pick an exit code and print something useful,
so the information survives the trip from the wire to the caller.

Design notes
------------

``FetchError`` is kept as a name and as a base class, because it is exported
and because "the server did not give us what we asked for" is a real category.
It now derives from :class:`AiogitError` rather than ``RuntimeError``.

``ls_remote`` deliberately still returns ``{}`` for unreachable repositories:
that behaviour is asserted by tests and is convenient for batch scanning.
:func:`ls_remote_or_raise` is the variant that raises, for callers who need to
know *why* it failed.
"""

from __future__ import annotations

from collections.abc import Sequence


class AiogitError(Exception):
    """Base class for every error aiogit raises.

    Catching this catches everything the library raises deliberately. It does
    not catch ``asyncio.CancelledError``, which is not an ``Exception``
    subclass and should never be swallowed.
    """

    #: A short, stable identifier suitable for logging and for mapping to an
    #: exit code. Not part of the message, which is for humans.
    kind: str = "error"

    def __init__(
        self,
        message: str = "",
        *,
        url: str | None = None,
        status: int | None = None,
        cause: BaseException | None = None,
    ) -> None:
        # Keep the message non-empty even when the underlying exception had
        # none. asyncio.TimeoutError str()s to the empty string, which is how a
        # timed-out clone once reported a completely blank error.
        super().__init__(message or self.kind)
        self.message = message or self.kind
        self.url = url
        self.status = status
        # The original exception, for callers who want the traceback without
        # importing aiohttp or asyncio themselves.
        self.cause = cause

    def __str__(self) -> str:
        parts = [self.message]
        if self.status is not None:
            parts.append(f"(HTTP {self.status})")
        if self.url:
            parts.append(f"[{self.url}]")
        return " ".join(parts)


# ----------------------------------------------------------------------
# Configuration / input
# ----------------------------------------------------------------------


class ConfigurationError(AiogitError):
    """The request itself is invalid, before anything is sent.

    Covers a malformed URL, or arguments the caller cannot have meant.
    """

    kind = "configuration"


class UnsupportedSchemeError(ConfigurationError):
    """The URL scheme is not something aiogit can fetch.

    Only ``http`` and ``https`` are implemented. ``git://`` and SSH are not.
    """

    kind = "unsupported-scheme"


# ----------------------------------------------------------------------
# Transport
# ----------------------------------------------------------------------


class TransportError(AiogitError):
    """The network failed, or the server was unreachable.

    Carries ``cause`` (inherited from :class:`AiogitError`) so the original
    ``OSError`` or ``aiohttp`` exception is still available for a traceback,
    without forcing callers to import aiohttp.
    """

    kind = "transport"


class ConnectionError_(TransportError):
    """Could not establish a connection: DNS failure, refused, or reset."""

    kind = "connection"


class TimeoutError_(TransportError):
    """The operation exceeded its timeout.

    Named with a trailing underscore because ``TimeoutError`` is a builtin;
    shadowing it here would make ``except TimeoutError`` mean two different
    things depending on what a module imported.
    """

    kind = "timeout"


# ----------------------------------------------------------------------
# Server responses
# ----------------------------------------------------------------------


class ProtocolError(AiogitError):
    """The server spoke a protocol aiogit could not parse."""

    kind = "protocol"


class ServerError(AiogitError):
    """The server returned an HTTP error status.

    ``status`` holds the code. Note that GitHub answers a request for a
    repository that does not exist, or exists but is private, with ``401``
    rather than ``404``. Treat both as "not available to us" instead of mapping
    401 to "bad credentials" alone.
    """

    kind = "server"


class RepositoryNotFound(AiogitError):
    """The repository could not be fetched: missing, private, or no access.

    Raised when the server reports the refs are unusable rather than when the
    transport failed. GitHub's ``401`` for a nonexistent repository is folded
    in here, because from a caller's point the outcome is the same.
    """

    kind = "not-found"


# ----------------------------------------------------------------------
# Fetch
# ----------------------------------------------------------------------


class FetchError(AiogitError):
    """A protocol-v2 fetch failed, or returned unusable data.

    Kept as a public name. Previously derived from ``RuntimeError``; now from
    :class:`AiogitError`, so one ``except`` covers the library.
    """

    kind = "fetch"


class EmptyPackError(FetchError):
    """The server sent no pack data."""

    kind = "empty-pack"


class ThinPackError(FetchError):
    """A pack entry's base could not be reconstructed.

    Raised when a delta's base is genuinely absent. A thin fetch normally has
    its bases chased automatically; this means that did not succeed.
    """

    kind = "thin-pack"

    def __init__(
        self,
        message: str = "",
        *,
        missing: Sequence[str] = (),
        held_commits: Sequence[str] = (),
        url: str | None = None,
        status: int | None = None,
        cause: BaseException | None = None,
    ) -> None:
        super().__init__(message, url=url, status=status, cause=cause)
        #: hex names of the bases the pack needs and neither it nor the repository holds (when known)
        self.missing: list[str] = list(missing)
        #: hex names of the commits the pack does hold, so a request for the bases can say what is here
        self.held_commits: list[str] = list(held_commits)


class FilterNotSupportedError(AiogitError):
    """A partial-clone filter was requested but the server does not advertise ``filter``.

    Raised before any pack is requested. Without this the filter is dropped and the server sends the whole
    pack, which is how a ``blob:none`` fetch of a large repository once transferred every blob. Pass
    ``require_filter=False`` to accept the unfiltered pack on purpose.

    Not a :class:`FetchError`, so callers that skip a failed chunk do not skip this one.
    """

    kind = "filter-unsupported"


class SizeLimitError(AiogitError):
    """More pack bytes arrived than the caller's ``max_bytes`` allows (or a pack inflates past ``max_inflated_bytes``).

    The second case is a pack that is small on the wire but inflates, or whose deltas reconstruct, to more than
    the caller's ``max_inflated_bytes``; nothing of it is returned or stored.

    Raised as soon as the running total of side-band pack data passes the limit, so a transfer stops near the
    limit instead of finishing and being measured afterwards. Not a :class:`FetchError`, so a loop that skips
    a failed chunk does not carry on past a spent budget.
    """

    kind = "size-limit"


class ServerSideError(FetchError):
    """The server reported an error mid-fetch.

    Covers both the ``ERR`` response section and a side-band channel-3 message.
    """

    kind = "server-error"


# ----------------------------------------------------------------------
# Objects and repositories
# ----------------------------------------------------------------------


class ObjectNotFoundError(AiogitError):
    """An object the repository needs is not present."""

    kind = "object-not-found"


class CommitNotFoundError(ObjectNotFoundError):
    """The commit to check out is not in any pack."""

    kind = "commit-not-found"


class NotARepositoryError(AiogitError):
    """The path does not contain a git repository.

    Used for a directory with no ``.git``.
    """

    kind = "not-a-repository"


class CorruptDataError(AiogitError):
    """Stored data does not parse: a pack, index, or loose object."""

    kind = "corrupt-data"


class LocalRepositoryError(AiogitError):
    """The local repository or its files could not be written: a rename refused, a disk write that failed.

    The message names the file and says what to try. Never raised for a failure of the network.
    """

    kind = "local-repository"


class WorktreeConflictError(AiogitError):
    """A checkout would overwrite or delete a file the repository does not track, or one with local edits.

    The message names the paths. Nothing was written or removed when this is raised.
    """

    kind = "worktree-conflict"


def _safe_str(exc: BaseException) -> str:
    """``str(exc)`` that cannot itself raise.

    aiohttp's ``ClientConnectorError.__str__`` reaches into its connection key
    and raises ``AttributeError`` when the key was built from something other
    than a real connector. A translation layer that dies while formatting the
    message it is meant to report would hide the original failure entirely, so
    fall back to the type name instead.
    """
    try:
        return str(exc)
    except Exception:
        return type(exc).__name__


def translate(exc: BaseException, *, url: str | None = None) -> AiogitError:
    """Wrap an arbitrary exception in the aiogit hierarchy.

    Used at the boundaries where a library exception escapes into aiogit's API:
    ``aiohttp`` transport errors, ``asyncio`` timeouts, and socket-level
    ``OSError``. Anything already an :class:`AiogitError` passes through.

    This exists so that ``except AiogitError`` is genuinely exhaustive without
    every call site enumerating aiohttp's exception tree.
    """
    if isinstance(exc, AiogitError):
        return exc

    import asyncio

    # Timeout first. On 3.11+ asyncio.TimeoutError *is* the builtin
    # TimeoutError, which is an OSError subclass, so testing OSError first
    # would swallow timeouts into the connection branch.
    if isinstance(exc, asyncio.TimeoutError):
        return TimeoutError_("timed out", url=url, cause=exc)

    # aiohttp's own connection errors. Checked before the generic OSError
    # branch so that a DNS failure is named as such rather than reported as a
    # bare "connection failed".
    try:
        import aiohttp

        if isinstance(exc, aiohttp.ClientConnectorDNSError):
            return ConnectionError_("could not resolve host", url=url, cause=exc)
        if isinstance(exc, aiohttp.ClientConnectorSSLError):
            return ConnectionError_("TLS handshake failed", url=url, cause=exc)
        if isinstance(exc, aiohttp.ClientConnectionError):
            return ConnectionError_(_safe_str(exc) or "connection failed", url=url, cause=exc)
        if isinstance(exc, aiohttp.ClientResponseError):
            return ServerError(
                _safe_str(exc) or "server returned an error",
                url=url,
                status=getattr(exc, "status", None),
                cause=exc,
            )
    except ImportError:
        pass

    if isinstance(exc, OSError):
        # Carries whatever the OS said rather than a guess.
        return ConnectionError_(_safe_str(exc) or "connection failed", url=url, cause=exc)

    return TransportError(_safe_str(exc) or "transport failure", url=url, cause=exc)


__all__ = [
    "AiogitError",
    "CommitNotFoundError",
    "ConfigurationError",
    "ConnectionError_",
    "CorruptDataError",
    "EmptyPackError",
    "FetchError",
    "LocalRepositoryError",
    "NotARepositoryError",
    "ObjectNotFoundError",
    "ProtocolError",
    "RepositoryNotFound",
    "ServerError",
    "ServerSideError",
    "ThinPackError",
    "TimeoutError_",
    "TransportError",
    "UnsupportedSchemeError",
    "translate",
]
