"""Git protocol v2 client for upload-pack (fetch/clone).

Modern git servers -- GitHub included -- advertise protocol v2 in the
``info/refs`` capability advertisement. They will still *accept* a
protocol-v1 ``want``/``done`` POST to ``git-upload-pack``, but they answer
with HTTP 200 and an empty body. That failure mode looks exactly like a
server-side problem, so it is worth stating plainly: **a v1 request against a
v2 server returns nothing.** Always send v2.

v2 flow over HTTP:

  request (POST git-upload-pack, ``Git-Protocol: version=2``)::

      command=fetch\\n
      agent=...\\n
      object-format=sha1\\n
      0001                      <- delimiter ends the capability list
      thin-pack / no-progress / include-tag / ofs-delta
      deepen <n>\\n              <- optional, for shallow
      filter <spec>\\n           <- optional, for partial clones
      want <oid>\\n
      done\\n
      0000                      <- flush

    The capability list after the delimiter and the ordering of the arguments
    are both load-bearing; see ``_encode_request``.

  response (sections separated by delimiters)::

      shallow-info\\n
      shallow <oid>\\n
      0001
      packfile\\n
      <side-band-64k multiplexed pack bytes>
      0000
"""

from __future__ import annotations

import contextlib
import hashlib
import io
import os
import re
import secrets
import tempfile
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import BinaryIO, Protocol, Self
from urllib.parse import urlparse

import asyncio_http

from ...errors import (
    ConfigurationError,
    CorruptDataError,
    EmptyPackError,
    FetchError,
    FilterNotSupportedError,
    LocalRepositoryError,
    ProtocolError,
    RepositoryNotFound,
    ServerError,
    ServerSideError,
    SizeLimitError,
    translate,
)
from ...progress import PHASE_FETCH, ProgressTracker
from ..objects.format import DEFAULT_FORMAT, check_format
from ..transport.guarded import HttpPolicy, authorization, guarded_request
from .pkt_line import (
    FLUSH_PKT,
    PktLineReader,
    PktLineResult,
    encode_pkt,
)

AGENT = "aiogit/0.4"

_OID_RE = re.compile(r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$")

# Ceilings that apply when the caller sets none. Each is a keyword argument where it is used; ``None`` lifts it.
#
# The pack one fetch buffers: no default ceiling, since packs of tens of gigabytes are legitimate. A caller who
# wants one sets ``max_bytes`` (all fetches of the client) or ``max_pack_bytes`` (one fetch).
DEFAULT_MAX_PACK_BYTES: int | None = None
# How much of a pack ``fetch_to_file`` keeps in memory before it moves to a temporary file on disk.
DEFAULT_SPOOL_THRESHOLD = 64 * 1024**2
# What ``ls_refs`` accepts: refs, bytes of the whole answer, and bytes of one line (pkt-lines are 65516 at most).
DEFAULT_MAX_LS_REFS = 1_000_000
DEFAULT_MAX_LS_REFS_BYTES = 256 * 1024**2
DEFAULT_MAX_REF_LINE_BYTES = 16 * 1024
# Lines in one section of a fetch response that is not the pack (shallow-info, wanted-refs, acknowledgments).
MAX_SECTION_LINES = 1_000_000


def _checked_oid(oid: str, where: str) -> str:
    """``oid`` if it is a full hex object id, else :class:`ProtocolError`: a server's answer is not trusted."""
    if not _OID_RE.match(oid):
        raise ProtocolError(f"the server sent {oid[:80]!r} where {where} needs an object id")
    return oid


# Server capabilities this client implements, sent after the 0001 delimiter.
#
# ``ofs-delta`` matters most: it lets the server encode deltas as offsets into
# the pack it is sending, which keeps every base inside that one pack. Without
# it the server uses REF_DELTA and assumes the client already holds the bases,
# producing a thin pack we cannot finish indexing.
_SUPPORTED_SERVER_CAPS = [
    b"thin-pack\n",
    b"no-progress\n",
    b"include-tag\n",
    b"ofs-delta\n",
]


def _status_error(status: int, url: str, detail: str = "") -> Exception:
    """Map an HTTP error status onto the aiogit hierarchy.

    GitHub answers a request for a repository that does not exist — or exists
    but is private — with ``401``, not ``404``. Both mean "not available to us",
    so they collapse to :class:`RepositoryNotFound`; reporting 401 as a
    credentials problem would send a caller looking for a token when the
    repository simply is not there.
    """
    if status in (401, 403, 404):
        return RepositoryNotFound(detail or "repository not available", url=url, status=status)
    if status >= 500:
        return ServerError(detail or "server error", url=url, status=status)
    return ServerError(detail or f"HTTP {status}", url=url, status=status)


@dataclass
class FetchResult:
    """Result of a protocol-v2 fetch."""

    pack_data: bytes = b""
    shallow_oids: list[str] = field(default_factory=list)
    unshallow_oids: list[str] = field(default_factory=list)
    wanted_refs: dict[str, str] = field(default_factory=dict)
    server_agent: str = ""
    acknowledged: bool = False

    @property
    def ok(self) -> bool:
        return bool(self.pack_data)


class _PackSink(Protocol):
    """Where the pack bytes of one fetch response go: side-band channel 1, in the order they arrive."""

    ended_by_flush: bool

    @property
    def size(self) -> int:
        """Pack bytes written since :meth:`begin`."""

    def begin(self) -> None:
        """A ``packfile`` section starts. Anything an earlier section wrote is discarded."""

    def write(self, data: bytes) -> None: ...

    def buffered(self) -> bytes:
        """The whole pack, for a sink that holds it in memory."""


class _MemorySink:
    """The pack in a ``bytearray``: what :meth:`GitProtocolV2Client.fetch` has always done."""

    def __init__(self) -> None:
        self._pack = bytearray()
        self.ended_by_flush = False

    @property
    def size(self) -> int:
        return len(self._pack)

    def begin(self) -> None:
        self._pack = bytearray()

    def write(self, data: bytes) -> None:
        self._pack.extend(data)

    def buffered(self) -> bytes:
        return bytes(self._pack)


# What the section parsers fill in; :class:`FetchFileResult` joins it with the file-writing fetch.


@dataclass
class FetchFileResult:
    """Result of :meth:`GitProtocolV2Client.fetch_to_file`: the non-pack fields of :class:`FetchResult` and a
    pack that was written out as it arrived rather than held as ``bytes``.

    ``pack_path`` is the file the pack is in: the ``dest`` path the caller gave, or a temporary file this client
    created. It is ``None`` when the pack is not in a file of its own: a ``dest`` stream the caller supplied, or a
    pack that stayed under ``spool_threshold`` and is still in memory. :meth:`open` reads the pack in every case
    but the caller's own stream. ``pack_size`` counts the bytes, trailer included, and ``pack_checksum`` is the
    hex digest the pack ends with, which was checked against the bytes as they arrived.

    A temporary file is deleted by :meth:`close` (or leaving a ``with`` block); a file at a ``dest`` the caller
    named is never deleted. Nothing deletes the temporary file for a caller who does neither.
    """

    shallow_oids: list[str] = field(default_factory=list)
    unshallow_oids: list[str] = field(default_factory=list)
    wanted_refs: dict[str, str] = field(default_factory=dict)
    server_agent: str = ""
    acknowledged: bool = False
    pack_path: Path | None = None
    pack_size: int = 0
    pack_checksum: str = ""
    _memory: bytes | None = field(default=None, repr=False)
    _owned: bool = field(default=False, repr=False)

    @property
    def ok(self) -> bool:
        return self.pack_size > 0

    @property
    def is_temporary(self) -> bool:
        """Whether :meth:`close` will delete ``pack_path``."""
        return self._owned and self.pack_path is not None

    def open(self) -> BinaryIO:
        """The pack, opened for reading at its start. The caller closes it."""
        if self.pack_path is not None:
            return open(self.pack_path, "rb")
        if self._memory is not None:
            return io.BytesIO(self._memory)
        raise ConfigurationError(
            "the pack was written to a stream the caller supplied, which this result cannot reopen"
        )

    def close(self) -> None:
        """Delete the temporary file this client created, if any, and drop an in-memory pack. Safe to repeat."""
        self._memory = None
        if self._owned and self.pack_path is not None:
            with contextlib.suppress(FileNotFoundError):
                self.pack_path.unlink()
            self._owned = False

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()


_Sections = FetchResult | FetchFileResult


class _FileSink:
    """The pack written out as it arrives, its trailing checksum computed on the way.

    ``dest`` is a path (written through a ``.tmp`` file beside it and renamed into place when the pack
    checks out), a binary stream (written to, never closed or removed) or ``None`` (memory up to
    ``spool_threshold`` bytes, then a temporary file). The last ``hash_len`` bytes of a pack are its checksum, so
    they are held back from the hash until it is known they are not the last.
    """

    def __init__(
        self,
        dest: str | os.PathLike[str] | BinaryIO | None,
        *,
        algo: str,
        spool_threshold: int,
        temp_dir: str | os.PathLike[str] | None,
        url: str,
    ) -> None:
        self._algo = check_format(algo)
        self._hash_len = hashlib.new(self._algo).digest_size
        self._url = url
        self._threshold = spool_threshold
        self._temp_dir = temp_dir
        self._stream: BinaryIO | None = None
        self._final: Path | None = None
        if dest is None or hasattr(dest, "write"):
            self._caller_stream: BinaryIO | None = dest  # type: ignore[assignment]
        else:
            self._caller_stream = None
            self._final = Path(os.fspath(dest))  # type: ignore[arg-type]
        self._memory: io.BytesIO | None = io.BytesIO() if dest is None else None
        self._part: Path | None = None
        self.ended_by_flush = False
        self._reset_counters()

    def _reset_counters(self) -> None:
        self._hasher = hashlib.new(self._algo)
        self._tail = b""
        self._size = 0

    @property
    def size(self) -> int:
        return self._size

    def buffered(self) -> bytes:
        raise NotImplementedError("a file sink does not hold the pack in memory")

    def begin(self) -> None:
        if self._size:
            raise ProtocolError("the server sent more than one packfile section", url=self._url)

    def _open_file(self) -> BinaryIO:
        try:
            if self._final is not None:
                self._part = self._final.with_name(
                    f".{self._final.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp"
                )
                self._stream = open(self._part, "wb")  # noqa: SIM115 - the object owns the file and closes it
            else:
                # named as the temporary files of ``atomic`` are, so that a run that was killed leaves
                # something sweep_stale_temps removes
                where = Path(self._temp_dir or tempfile.gettempdir())
                self._part = where / f".aiogit-pack.{os.getpid()}.{secrets.token_hex(4)}.tmp"
                self._stream = open(self._part, "xb")  # noqa: SIM115 - the object owns the file and closes it
        except OSError as exc:
            self._part = None
            raise self._local(exc, self._final or self._temp_dir or tempfile.gettempdir()) from exc
        return self._stream  # type: ignore[return-value]

    @staticmethod
    def _local(exc: OSError, where: object) -> LocalRepositoryError:
        return LocalRepositoryError(
            f"could not write the pack at {where}: {exc}. hint: check that the directory exists and has room",
            cause=exc,
        )

    def write(self, data: bytes) -> None:
        try:
            self._write(data)
        except OSError as exc:
            raise self._local(exc, self._part or self._final or "the destination") from exc

    def _write(self, data: bytes) -> None:
        window = self._tail + data
        if len(window) > self._hash_len:
            self._hasher.update(memoryview(window)[: -self._hash_len])
            self._tail = bytes(window[-self._hash_len :])
        else:
            self._tail = window
        if self._memory is not None:
            if self._size + len(data) <= self._threshold:
                self._memory.write(data)
            else:
                handle = self._open_file()
                handle.write(self._memory.getvalue())
                handle.write(data)
                self._memory = None
        elif self._caller_stream is not None:
            self._caller_stream.write(data)
        else:
            (self._stream or self._open_file()).write(data)
        self._size += len(data)

    def finish(self, result: FetchFileResult) -> None:
        """Check the checksum and fill the pack fields of ``result``; raises :class:`CorruptDataError`."""
        if self._size < 12 + self._hash_len:
            raise CorruptDataError(
                f"the pack is {self._size} bytes, too short to hold a header and its checksum; "
                "the transfer may have been cut short",
                url=self._url,
            )
        if self._hasher.digest() != self._tail:
            cut = (
                ""
                if self.ended_by_flush
                else " (the response ended without closing the pack section)"
            )
            raise CorruptDataError(
                f"the pack's trailing checksum does not match its bytes{cut}; "
                "the transfer was damaged or cut short",
                url=self._url,
            )
        result.pack_size = self._size
        result.pack_checksum = self._tail.hex()
        if self._memory is not None:
            result._memory = self._memory.getvalue()
        elif self._caller_stream is not None:
            self._caller_stream.flush()
        else:
            assert self._stream is not None and self._part is not None
            try:
                self._stream.close()
            except OSError as exc:
                raise self._local(exc, self._part) from exc
            self._stream = None
            if self._final is not None:
                try:
                    os.replace(self._part, self._final)
                except OSError as exc:
                    raise self._local(exc, self._final) from exc
                result.pack_path = self._final
            else:
                result.pack_path = self._part
                result._owned = True
            self._part = None

    def abort(self) -> None:
        """Remove what was written, except to a stream the caller supplied (which is left as it is)."""
        stream, part = self._stream, self._part
        self._stream = self._part = None
        if stream is not None:
            with contextlib.suppress(OSError):
                stream.close()
        if part is not None:
            with contextlib.suppress(OSError):
                part.unlink()


@dataclass(frozen=True)
class RemoteRef:
    """One ref from a protocol-v2 ``ls-refs`` answer.

    ``peeled`` is the object an annotated tag finally points at (the ``peeled:`` attribute); it is ``None`` for
    every other ref. ``symref_target`` is set on a symbolic ref such as ``HEAD``.
    """

    name: str
    oid: str
    peeled: str | None = None
    symref_target: str | None = None


class GitProtocolV2Client:
    """Minimal protocol-v2 upload-pack client."""

    def __init__(
        self,
        repo_url: str,
        timeout: int = 300,
        progress: ProgressTracker | None = None,
        *,
        token: str | None = None,
        max_bytes: int | None = None,
        require_filter: bool = True,
        session: asyncio_http.Session | None = None,
        policy: HttpPolicy | None = None,
        max_pack_bytes: int | None = DEFAULT_MAX_PACK_BYTES,
    ):
        """``policy`` sets the redirect, decompression and read-timeout limits (:class:`HttpPolicy`).
        ``max_bytes`` caps the pack data this client receives over all its fetches (side-band channel 1;
        exceeding it raises :class:`SizeLimitError` mid-stream). ``require_filter`` makes a filtered fetch
        against a server that does not advertise ``filter`` raise :class:`FilterNotSupportedError` before
        anything is requested; ``False`` keeps the old behaviour of dropping the filter and fetching in full.

        ``session`` shares a caller-owned :class:`asyncio_http.Session` across this client's requests (the
        caller closes it). Without one, ``async with client:`` opens a session for the block and closes it; with
        neither, each request opens and closes its own, as before. The capability advertisement is fetched once
        per client and reused by every later fetch.

        ``max_pack_bytes`` is the most one fetch buffers as pack data, besides ``max_bytes`` (which counts all
        the client's fetches). Off by default: a pack may be tens of gigabytes. Going over it raises
        :class:`SizeLimitError`."""
        self.policy = policy or HttpPolicy()
        self._session = session
        self.max_pack_bytes = max_pack_bytes
        self._owns_session = False
        self._caps: dict[str, str] | None = None
        self.max_bytes = max_bytes
        self.require_filter = require_filter
        self.received = 0
        self.repo_url = repo_url.rstrip("/")
        self.timeout = timeout
        self._parsed = urlparse(self.repo_url)
        # Optional; None means no reporting, which costs nothing.
        self.progress = progress
        # Which phase byte events are labelled with. Set to PHASE_FILL when this
        # client is reused for the blob-fill step, so its events are not
        # misreported as the initial fetch.
        self.phase = PHASE_FETCH
        # Optional GitHub personal access token for private repositories.
        self.token = token

    async def __aenter__(self) -> Self:
        if self._session is None:
            self._session = asyncio_http.Session()
            self._owns_session = True
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        if self._owns_session and self._session is not None:
            await self._session.close()
            self._session = None
            self._owns_session = False

    @asynccontextmanager
    async def _use_session(self) -> AsyncIterator[asyncio_http.Session]:
        """The shared session if there is one, else a fresh one for this request alone."""
        if self._session is not None:
            yield self._session
            return
        async with asyncio_http.Session() as session:
            yield session

    def _base_path(self) -> str:
        path = self._parsed.path
        if not path.endswith(".git"):
            path += ".git"
        return path

    def _info_refs_url(self) -> str:
        return f"{self._parsed.scheme}://{self._parsed.netloc}{self._base_path()}/info/refs"

    def _upload_pack_url(self) -> str:
        return f"{self._parsed.scheme}://{self._parsed.netloc}{self._base_path()}/git-upload-pack"

    def _auth_headers(self) -> dict[str, str]:
        """Build authorization headers if a token is present."""
        if self.token:
            return {"Authorization": authorization(self._info_refs_url(), self.token)}
        return {}

    async def object_format(self) -> str:
        """The hash algorithm of the server's repository (``object-format`` capability): ``sha1`` or ``sha256``."""
        return (await self.discover_capabilities()).get("object-format") or "sha1"

    async def discover_capabilities(self) -> dict[str, str]:
        """Read the v2 capability advertisement from ``info/refs``.

        Returns a mapping of capability key to value (``""`` when key-only).
        """
        if self._caps is not None:
            return dict(self._caps)
        url = self._info_refs_url()
        try:
            async with self._use_session() as session:
                headers = {
                    "Git-Protocol": "version=2",
                    "User-Agent": AGENT,
                    **self._auth_headers(),
                }
                async with guarded_request(
                    session,
                    "GET",
                    url,
                    params={"service": "git-upload-pack"},
                    headers=headers,
                    timeout=self.timeout,
                    policy=self.policy,
                ) as resp:
                    if resp.status != 200:
                        raise _status_error(resp.status, url)

                    reader = PktLineReader(resp.content)
                    caps: dict[str, str] = {}
                    while True:
                        result = await reader.read()
                        if result is PktLineResult.DATA:
                            text = reader.last_payload.decode(errors="replace").strip()
                            if not text or text.startswith("#"):
                                continue
                            if text.startswith("version "):
                                continue
                            if "=" in text:
                                key, value = text.split("=", 1)
                                caps[key] = value
                            else:
                                caps[text] = ""
                        elif result is PktLineResult.EOF:
                            break
                        # FLUSH and DELIMITER carry no capability text; keep
                        # going until the stream ends.

                    self._caps = caps
                    return dict(caps)
        except FetchError:
            raise
        except Exception as exc:
            # asyncio_http and asyncio raise their own error types; translate them so
            # callers can catch AiogitError and get a message. A bare
            # asyncio.TimeoutError str()s to the empty string, which is how a
            # timed-out clone once reported a completely blank failure.
            raise translate(exc, url=url) from exc

    def _encode_request(
        self,
        want_oids: list[str],
        have_oids: list[str] | None = None,
        deepen: int | None = None,
        deepen_since: int | None = None,
        filter_spec: str | None = None,
        want_refs: list[str] | None = None,
        server_caps: dict[str, str] | None = None,
        shallow_oids: list[str] | None = None,
    ) -> bytes:
        """Build a v2 ``fetch`` command request body."""
        server_caps = server_caps or {}
        fetch_features = server_caps.get("fetch", "")

        body = bytearray()

        # --- command + client capabilities ---
        body += encode_pkt(b"command=fetch\n")
        body += encode_pkt(f"agent={AGENT}\n".encode())
        # Echo the server's object format. GitHub's SHA-256 repositories reject a
        # fetch that does not name the format: the server answers 200 with an empty
        # body ("mismatched algorithms: client sha1; server sha256" in git's trace),
        # which reads as an empty repository. Verified against
        # BilibiliSponsorBlock/server_list, a SHA-256 repo whose 64-hex OIDs the
        # advertisement itself gives away.
        object_format = server_caps.get("object-format", "")
        if object_format:
            body += encode_pkt(f"object-format={object_format}\n".encode())

        # Delimiter terminates the *client* capability list.
        body += b"0001"

        # --- server capabilities we support ---
        #
        # This list is not optional. GitHub reads it to decide how to pack:
        # without ``ofs-delta`` it will not emit OFS_DELTA entries, and falls
        # back to REF_DELTA against objects it then withholds -- which arrives
        # as a thin pack whose bases cannot be reconstructed. Verified by
        # tracing ``git clone --depth 1`` against git/git: git sends exactly
        # these four and gets a single self-contained pack.
        for cap in _SUPPORTED_SERVER_CAPS:
            body += encode_pkt(cap)

        # --- command-specific arguments ---
        #
        # Order matters. The server parses these as a stream, and a
        # ``deepen`` that arrives after the ``want`` lines is applied too late
        # to shape the pack it decides to send. Tracing ``git clone --depth 1``
        # shows deepen and filter emitted first, then the wants.
        # The commits this client holds as shallow boundaries, so the server does not assume their parents are
        # here. Only sent to a server that advertises ``shallow``, as git does.
        if shallow_oids and "shallow" in fetch_features.split():
            for oid in shallow_oids:
                body += encode_pkt(f"shallow {oid}\n".encode())
        if deepen:
            body += encode_pkt(f"deepen {deepen}\n".encode())
        if deepen_since:
            body += encode_pkt(f"deepen-since {deepen_since}\n".encode())
        if filter_spec and "filter" in fetch_features:
            body += encode_pkt(f"filter {filter_spec}\n".encode())

        for ref in want_refs or []:
            body += encode_pkt(f"want-ref {ref}\n".encode())

        for oid in want_oids:
            body += encode_pkt(f"want {oid}\n".encode())

        for oid in have_oids or []:
            body += encode_pkt(f"have {oid}\n".encode())

        body += encode_pkt(b"done\n")
        body += FLUSH_PKT

        return bytes(body)

    async def ls_refs(
        self,
        ref_prefixes: Sequence[str] = (),
        *,
        peel: bool = True,
        symrefs: bool = True,
        max_refs: int | None = DEFAULT_MAX_LS_REFS,
        max_response_bytes: int | None = DEFAULT_MAX_LS_REFS_BYTES,
        max_line_bytes: int | None = DEFAULT_MAX_REF_LINE_BYTES,
    ) -> list[RemoteRef]:
        """Run the v2 ``ls-refs`` command: the refs whose names start with one of ``ref_prefixes``.

        With no prefixes every ref is listed. ``peel`` asks for the object an annotated tag points at and
        ``symrefs`` for the target of symbolic refs. Raises :class:`ProtocolError` when the server does not
        advertise ``ls-refs``.

        The answer is bounded: more than ``max_refs`` refs, more than ``max_response_bytes`` of lines in all, or
        one line over ``max_line_bytes`` raises :class:`SizeLimitError` while reading, not after. ``None`` lifts
        a bound.
        """
        server_caps = await self.discover_capabilities()
        if "ls-refs" not in server_caps:
            raise ProtocolError(
                "the server does not advertise the protocol-v2 'ls-refs' command", url=self.repo_url
            )

        body = bytearray()
        body += encode_pkt(b"command=ls-refs\n")
        body += encode_pkt(f"agent={AGENT}\n".encode())
        object_format = server_caps.get("object-format", "")
        if object_format:
            body += encode_pkt(f"object-format={object_format}\n".encode())
        body += b"0001"
        if peel:
            body += encode_pkt(b"peel\n")
        if symrefs:
            body += encode_pkt(b"symrefs\n")
        for prefix in ref_prefixes:
            body += encode_pkt(f"ref-prefix {prefix}\n".encode())
        body += FLUSH_PKT

        url = self._upload_pack_url()
        refs: list[RemoteRef] = []
        try:
            async with self._use_session() as session:
                headers = {
                    "Content-Type": "application/x-git-upload-pack-request",
                    "Accept": "application/x-git-upload-pack-result",
                    "Git-Protocol": "version=2",
                    "User-Agent": AGENT,
                    **self._auth_headers(),
                }
                async with guarded_request(
                    session,
                    "POST",
                    url,
                    data=bytes(body),
                    headers=headers,
                    timeout=self.timeout,
                    policy=self.policy,
                ) as resp:
                    if resp.status != 200:
                        text = await resp.text()
                        raise _status_error(resp.status, url, text[:200])
                    reader = PktLineReader(resp.content)
                    total = 0
                    while True:
                        res = await reader.read()
                        if res is not PktLineResult.DATA:
                            if res is PktLineResult.DELIMITER:
                                continue
                            break
                        size = len(reader.last_payload)
                        total += size
                        if max_line_bytes is not None and size > max_line_bytes:
                            raise SizeLimitError(
                                f"an ls-refs line is {size} bytes, over the {max_line_bytes} allowed",
                                url=self.repo_url,
                            )
                        if max_response_bytes is not None and total > max_response_bytes:
                            raise SizeLimitError(
                                f"the ls-refs answer is over the {max_response_bytes} bytes allowed",
                                url=self.repo_url,
                            )
                        if max_refs is not None and len(refs) >= max_refs:
                            raise SizeLimitError(
                                f"the ls-refs answer lists more than the {max_refs} refs allowed",
                                url=self.repo_url,
                            )
                        line = reader.last_payload.decode(errors="replace").strip()
                        if line.startswith("ERR "):
                            raise ServerSideError(line[4:], url=self.repo_url)
                        parsed = _parse_ls_refs_line(line)
                        if parsed is not None:
                            refs.append(parsed)
        except FetchError:
            raise
        except Exception as exc:
            raise translate(exc, url=url) from exc
        return refs

    async def fetch(
        self,
        want_oids: list[str],
        have_oids: list[str] | None = None,
        deepen: int | None = None,
        deepen_since: int | None = None,
        filter_spec: str | None = None,
        want_refs: list[str] | None = None,
        max_bytes: int | None = None,
        shallow_oids: list[str] | None = None,
    ) -> FetchResult:
        """Run a v2 fetch and return the pack plus shallow info.

        Raises :class:`FilterNotSupportedError` before the request when ``filter_spec`` is set, the server's
        ``fetch`` features lack ``filter`` and ``require_filter`` is on. ``max_bytes``, if given, replaces the
        client's limit; pack bytes already received by this client count against it. ``shallow_oids`` are the
        commits the local repository holds as shallow boundaries (``.git/shallow``); they are sent as ``shallow``
        lines when the server advertises that feature.
        """
        result = FetchResult()
        sink = _MemorySink()
        await self._run_fetch(
            result,
            sink,
            want_oids,
            have_oids,
            deepen,
            deepen_since,
            filter_spec,
            want_refs,
            max_bytes,
            shallow_oids,
        )
        result.pack_data = sink.buffered()
        if not result.pack_data:
            raise EmptyPackError(
                "server returned no pack data; the repository may be empty",
                url=self._upload_pack_url(),
            )

        return result

    async def fetch_to_file(
        self,
        want_oids: list[str],
        have_oids: list[str] | None = None,
        dest: str | os.PathLike[str] | BinaryIO | None = None,
        *,
        deepen: int | None = None,
        deepen_since: int | None = None,
        filter_spec: str | None = None,
        want_refs: list[str] | None = None,
        max_bytes: int | None = None,
        shallow_oids: list[str] | None = None,
        spool_threshold: int = DEFAULT_SPOOL_THRESHOLD,
        temp_dir: str | os.PathLike[str] | None = None,
    ) -> FetchFileResult:
        """:meth:`fetch`, but the pack is written out as it arrives instead of returned as ``bytes``.

        The request, the sections other than the pack, ``max_bytes``, ``max_pack_bytes`` and progress are as in
        :meth:`fetch`. The pack never sits in memory beyond ``spool_threshold`` bytes (and not at all when
        ``dest`` names somewhere to put it), so a 25 GiB pack costs what a 25 GiB file costs.

        ``dest`` is where the pack goes. A path: written beside it as a ``.tmp`` file and renamed into place
        once the pack checks out; an existing file there is replaced only then. A binary stream: written to,
        left open, and, if the fetch fails, left holding the partial bytes (it cannot be unwritten). ``None``:
        kept in memory up to ``spool_threshold`` bytes (``0`` means always a file), then a temporary file in
        ``temp_dir`` (the system's by default), which :meth:`FetchFileResult.close` deletes.

        The pack's trailing checksum (SHA-1 or SHA-256 as the server's object format says) is computed while
        the bytes arrive and checked against the last bytes: a mismatch, or a pack too short to hold a header and
        a checksum, raises :class:`CorruptDataError`. Any failure, :class:`SizeLimitError` included, and a
        cancelled task, removes the partial file. A pack of 32 bytes with no objects is a pack, as in
        :meth:`fetch`; no pack bytes at all is :class:`EmptyPackError`.
        """
        if spool_threshold < 0:
            raise ConfigurationError("spool_threshold must be 0 or more")
        algo = await self.object_format()
        url = self._upload_pack_url()
        sink = _FileSink(
            dest,
            algo=algo or DEFAULT_FORMAT,
            spool_threshold=spool_threshold,
            temp_dir=temp_dir,
            url=url,
        )
        result = FetchFileResult()
        try:
            await self._run_fetch(
                result,
                sink,
                want_oids,
                have_oids,
                deepen,
                deepen_since,
                filter_spec,
                want_refs,
                max_bytes,
                shallow_oids,
            )
            if not sink.size:
                raise EmptyPackError(
                    "server returned no pack data; the repository may be empty",
                    url=url,
                )
            sink.finish(result)
        except BaseException:
            # BaseException: a cancelled task must not leave its partial file behind either.
            sink.abort()
            raise
        return result

    async def _run_fetch(
        self,
        result: _Sections,
        sink: _PackSink,
        want_oids: list[str],
        have_oids: list[str] | None,
        deepen: int | None,
        deepen_since: int | None,
        filter_spec: str | None,
        want_refs: list[str] | None,
        max_bytes: int | None,
        shallow_oids: list[str] | None,
    ) -> None:
        """Send one ``fetch`` request and parse the answer into ``result`` (the non-pack sections) and ``sink``
        (the pack bytes). The one place a fetch request is made, whether the pack is buffered or written out."""
        if max_bytes is not None:
            self.max_bytes = max_bytes
        server_caps = await self.discover_capabilities()
        if (
            filter_spec
            and self.require_filter
            and "filter" not in server_caps.get("fetch", "").split()
        ):
            raise FilterNotSupportedError(
                f"the server does not advertise the 'filter' fetch feature, so {filter_spec!r} cannot be applied",
                url=self.repo_url,
            )

        body = self._encode_request(
            want_oids=want_oids,
            have_oids=have_oids,
            deepen=deepen,
            deepen_since=deepen_since,
            filter_spec=filter_spec,
            want_refs=want_refs,
            server_caps=server_caps,
            shallow_oids=shallow_oids,
        )

        result.server_agent = server_caps.get("agent", "")
        url = self._upload_pack_url()

        try:
            async with self._use_session() as session:
                headers = {
                    "Content-Type": "application/x-git-upload-pack-request",
                    "Accept": "application/x-git-upload-pack-result",
                    "Git-Protocol": "version=2",
                    "User-Agent": AGENT,
                    **self._auth_headers(),
                }
                async with guarded_request(
                    session,
                    "POST",
                    url,
                    data=body,
                    headers=headers,
                    timeout=self.timeout,
                    policy=self.policy,
                ) as resp:
                    if resp.status != 200:
                        text = await resp.text()
                        raise _status_error(resp.status, url, text[:200])

                    if self.progress is not None:
                        self.progress.fetch_started(len(want_oids))

                    reader = PktLineReader(resp.content)
                    await self._read_response(reader, result, sink)
        except FetchError:
            raise
        except Exception as exc:
            raise translate(exc, url=url) from exc

    async def _read_response(
        self, reader: PktLineReader, result: _Sections, sink: _PackSink | None = None
    ) -> None:
        """Parse the v2 response, which is a sequence of sections.

        The shallow-info, wanted-refs and acknowledgments sections fill ``result``; the pack bytes go to
        ``sink``. Without one the pack is buffered and, for a :class:`FetchResult`, left in ``pack_data``.
        """
        buffered = sink is None
        if sink is None:
            sink = _MemorySink()
        await self._read_sections(reader, result, sink)
        if buffered and isinstance(result, FetchResult):
            result.pack_data = sink.buffered()

    async def _read_sections(
        self, reader: PktLineReader, result: _Sections, sink: _PackSink
    ) -> None:
        while True:
            res = await reader.read()

            if res is PktLineResult.EOF:
                return

            if res is not PktLineResult.DATA:
                # FLUSH / DELIMITER are section plumbing; skip and continue.
                continue

            header = reader.last_payload.decode(errors="replace").strip()

            if header == "shallow-info":
                await self._read_shallow_info(reader, result)
            elif header == "wanted-refs":
                await self._read_wanted_refs(reader, result)
            elif header == "acknowledgments":
                await self._read_acknowledgments(reader, result)
            elif header.startswith("packfile"):
                await self._read_pack_into(reader, sink)
            elif header.startswith("ERR "):
                raise ServerSideError(header[4:], url=self.repo_url)

    def _count_line(self, lines: int, section: str) -> int:
        """``lines`` plus one, or :class:`SizeLimitError` when a section runs past :data:`MAX_SECTION_LINES`."""
        if lines >= MAX_SECTION_LINES:
            raise SizeLimitError(
                f"the {section} section has more than the {MAX_SECTION_LINES} lines allowed",
                url=self.repo_url,
            )
        return lines + 1

    async def _read_shallow_info(self, reader: PktLineReader, result: _Sections) -> None:
        """Read shallow/unshallow lines until the section ends.

        The section is terminated by a delimiter (0001) or a flush (0000);
        stop on either, otherwise we would swallow the next section.
        """
        lines = 0
        while True:
            res = await reader.read()
            if res is PktLineResult.DATA:
                lines = self._count_line(lines, "shallow-info")
                text = reader.last_payload.decode(errors="replace").strip()
                if text.startswith("shallow "):
                    result.shallow_oids.append(_checked_oid(text[8:].strip(), "a shallow line"))
                elif text.startswith("unshallow "):
                    result.unshallow_oids.append(
                        _checked_oid(text[10:].strip(), "an unshallow line")
                    )
            elif res in (PktLineResult.DELIMITER, PktLineResult.FLUSH, PktLineResult.EOF):
                return

    async def _read_wanted_refs(self, reader: PktLineReader, result: _Sections) -> None:
        lines = 0
        while True:
            res = await reader.read()
            if res is PktLineResult.DATA:
                lines = self._count_line(lines, "wanted-refs")
                text = reader.last_payload.decode(errors="replace").strip()
                parts = text.split(" ", 1)
                if len(parts) == 2:
                    result.wanted_refs[parts[1]] = _checked_oid(parts[0], "a wanted-refs line")
            elif res in (PktLineResult.DELIMITER, PktLineResult.FLUSH, PktLineResult.EOF):
                return

    async def _read_acknowledgments(self, reader: PktLineReader, result: _Sections) -> None:
        lines = 0
        while True:
            res = await reader.read()
            if res is PktLineResult.DATA:
                lines = self._count_line(lines, "acknowledgments")
                text = reader.last_payload.decode(errors="replace").strip()
                if text == "ready":
                    result.acknowledged = True
                    return
                if text.startswith("ACK "):
                    result.acknowledged = True
                elif text.startswith("NAK"):
                    return
            elif res in (PktLineResult.DELIMITER, PktLineResult.FLUSH, PktLineResult.EOF):
                return

    async def _read_packfile(self, reader: PktLineReader, result: FetchResult) -> None:
        """Read one packfile section into ``result.pack_data`` (the buffered form)."""
        sink = _MemorySink()
        await self._read_pack_into(reader, sink)
        result.pack_data = sink.buffered()

    async def _read_pack_into(self, reader: PktLineReader, sink: _PackSink) -> None:
        """Read the side-band-64k multiplexed packfile stream.

        The pack section ends at the next flush packet. Progress messages
        (channel 2) can be interleaved with pack data (channel 1) at any
        point, including after the pack bytes, so keep reading until flush/EOF.
        """
        sink.begin()
        while True:
            res = await reader.read()

            if res is PktLineResult.EOF:
                sink.ended_by_flush = False
                break

            if res is PktLineResult.FLUSH:
                # End of the packfile section.
                sink.ended_by_flush = True
                break

            if res is PktLineResult.DELIMITER:
                # Not expected inside the pack section; keep going.
                continue

            payload = reader.last_payload
            if not payload:
                continue

            channel = payload[0]
            data = payload[1:]

            if channel == 1:
                self.received += len(data)
                if self.max_bytes is not None and self.received > self.max_bytes:
                    raise SizeLimitError(
                        f"the server sent more than the {self.max_bytes} bytes allowed; the transfer was aborted",
                        url=self.repo_url,
                    )
                if self.max_pack_bytes is not None and sink.size + len(data) > self.max_pack_bytes:
                    raise SizeLimitError(
                        f"the pack is larger than the {self.max_pack_bytes} bytes one fetch may buffer; "
                        "the transfer was aborted. hint: raise max_pack_bytes, or pass None",
                        url=self.repo_url,
                    )
                sink.write(data)
                if self.progress is not None:
                    # Chunks arrive at about 8 KiB, which is the resolution the
                    # wire actually offers; reporting finer would be theatre.
                    self.progress.pack_received(len(data), phase=self.phase)
            elif channel == 2:
                # The server's own progress channel. Nothing arrives while we
                # advertise ``no-progress``, which we do; if a server sends
                # anyway, surface it rather than discarding it silently.
                if self.progress is not None:
                    self.progress.emit(
                        self.phase,
                        data.decode(errors="replace").strip(),
                    )
            elif channel == 3:
                raise ServerSideError(data.decode(errors="replace"), url=self.repo_url)


def _parse_ls_refs_line(line: str) -> RemoteRef | None:
    """``<oid> <name> [symref-target:<ref>] [peeled:<oid>]``, or ``None`` for a line that is not a ref."""
    parts = line.split(" ")
    if len(parts) < 2 or parts[0] in ("unborn",):
        return None
    _checked_oid(parts[0], "an ls-refs line")
    peeled = symref = None
    for attr in parts[2:]:
        if attr.startswith("peeled:"):
            peeled = _checked_oid(attr[len("peeled:") :], "a peeled: attribute")
        elif attr.startswith("symref-target:"):
            symref = attr[len("symref-target:") :]
    return RemoteRef(name=parts[1], oid=parts[0], peeled=peeled, symref_target=symref)
