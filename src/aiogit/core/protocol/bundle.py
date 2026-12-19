"""Protocol-v2 ``bundle-uri``: ask a server where it keeps pre-built bundles, and read one.

A server that advertises ``bundle-uri`` can name bundle files (usually on a CDN) that hold most of its history, so a
clone downloads them instead of making the server build a pack. This module does the two halves a caller needs:

* :func:`list_bundles` sends the ``bundle-uri`` command and returns the advertised :class:`BundleInfo` entries;
* :func:`fetch_bundle` downloads one, bounded by ``max_bytes``, and parses it into refs, prerequisites and the pack.

Nothing here decides *which* bundle to use or applies it to a repository. The credential of the repository host is
sent only to that host: a bundle on another host is fetched without it.
"""

from __future__ import annotations

import re
from collections.abc import AsyncIterator
from dataclasses import dataclass, field, replace
from urllib.parse import ParseResult, urljoin, urlparse

import aiohttp

from ...errors import (
    ProtocolError,
    SizeLimitError,
    UnsupportedSchemeError,
    translate,
)
from ..transport.guarded import GuardedResponse, HttpPolicy, guarded_request
from .pkt_line import FLUSH_PKT, PktLineReader, PktLineResult, encode_pkt
from .upload_pack import AGENT, GitProtocolV2Client

_BUNDLE_V2 = b"# v2 git bundle\n"
_BUNDLE_V3 = b"# v3 git bundle\n"
_CHUNK = 64 * 1024

# Ceilings that apply when the caller sets none; each is a keyword argument where it is used and ``None`` lifts it.
# What a download of a bundle may reach when neither ``max_bytes`` nor ``max_bundle_bytes`` bounds it. A bundle
# carries a pack, which may be tens of gigabytes, so there is no default ceiling: it is opt-in.
DEFAULT_MAX_DOWNLOAD_BYTES: int | None = None
# A bundle list, however it arrived: lines, bytes of text and bytes of one line.
DEFAULT_MAX_LIST_LINES = 2_000_000
DEFAULT_MAX_LIST_TEXT_BYTES = 128 * 1024**2
DEFAULT_MAX_LIST_LINE_BYTES = 16 * 1024
# A bundle's text header (refs, prerequisites and capabilities): lines, and bytes of one line.
DEFAULT_MAX_HEADER_LINES = 1_000_000
DEFAULT_MAX_HEADER_LINE_BYTES = 16 * 1024
_OID_RE = re.compile(r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$")


@dataclass
class BundleInfo:
    """One advertised bundle: its id, where to download it, and any other ``bundle.<id>.<key>`` values."""

    id: str
    uri: str
    extra: dict[str, str] = field(default_factory=dict)


@dataclass
class BundleList:
    """The server's answer: the list-level settings (``version``, ``mode``, ``heuristic``) and the bundles."""

    settings: dict[str, str] = field(default_factory=dict)
    bundles: list[BundleInfo] = field(default_factory=list)
    # the exact size of the list file as downloaded; 0 when parsed from text
    received_bytes: int = 0


@dataclass
class DeclinedBundle:
    """A download stopped after its header because the bundle has prerequisites and only a self-contained one was
    wanted. ``received_bytes`` is what was read before stopping."""

    uri: str
    prerequisites: list[str]
    received_bytes: int = 0


@dataclass
class Bundle:
    """A parsed bundle file."""

    version: int
    capabilities: dict[str, str]
    refs: dict[str, str]  # ref name -> object id
    prerequisites: list[str]  # object ids the receiver must already have
    pack_data: bytes
    # the exact size of the file as downloaded; 0 for a bundle parsed from memory
    received_bytes: int = 0

    @property
    def object_format(self) -> str:
        """The hash algorithm of the bundle's objects (``@object-format``; a v2 bundle is always ``sha1``)."""
        return self.capabilities.get("object-format") or "sha1"

    @property
    def filter(self) -> str | None:
        """The partial-clone filter the bundle was made with (``@filter``, v3), or ``None`` for a full bundle."""
        return self.capabilities.get("filter") or None


def _parse_uri(uri: str) -> ParseResult:
    """``urlparse(uri)``, with the ``ValueError`` it raises for ``http://[::1`` turned into :class:`ProtocolError`."""
    try:
        return urlparse(uri)
    except ValueError as exc:
        raise ProtocolError(f"{uri[:200]!r} is not a usable URI ({exc})", url=uri[:200]) from None


def _bundle_policy(policy: HttpPolicy | None) -> HttpPolicy:
    """The policy a bundle or bundle-list download runs under: ``policy`` (default :class:`HttpPolicy`) with
    cross-host redirects allowed.

    A bundle usually lives on another host than the repository (``git.kernel.org`` advertises ``cdn.kernel.org``),
    and a redirect from a bundle host to its CDN is the same arrangement, so :attr:`HttpPolicy.allow_cross_host_redirects`
    is on whatever the caller's policy says. Everything else in the policy applies: the redirect count, the decoded
    size cap, the read timeout, and no redirect from ``https`` to ``http`` unless ``allow_insecure_redirects``.
    ``Authorization`` is never sent to a host other than the repository's: this module sends it only when the URI is
    on the repository's host, and :func:`guarded_request` drops it on a redirect to any other origin.
    """
    return replace(policy or HttpPolicy(), allow_cross_host_redirects=True)


def _refuse_downgrade(uri: str, repo_url: str | None, policy: HttpPolicy) -> None:
    """Refuse a bundle URI on ``http`` when the repository is on ``https``: an advertised URI may name another host
    but not a weaker transport, unless ``policy.allow_insecure_redirects``."""
    if (
        repo_url
        and not policy.allow_insecure_redirects
        and _parse_uri(repo_url).scheme == "https"
        and _parse_uri(uri).scheme == "http"
    ):
        raise ProtocolError(
            f"the repository is on https but {uri} is on http; set HttpPolicy.allow_insecure_redirects to allow it",
            url=uri,
        )


async def _chunks(resp: GuardedResponse) -> AsyncIterator[bytes]:
    while chunk := await resp.content.read(_CHUNK):
        yield bytes(chunk)


def _check_line(line: str, number: int, max_lines: int | None, max_line_bytes: int | None) -> None:
    if max_lines is not None and number > max_lines:
        raise SizeLimitError(f"the bundle list has more than the {max_lines} lines allowed")
    if max_line_bytes is not None and len(line) > max_line_bytes:
        raise SizeLimitError(
            f"line {number} of the bundle list is {len(line)} characters, over the {max_line_bytes} allowed"
        )


def parse_bundle_list(
    lines: list[str],
    *,
    max_lines: int | None = DEFAULT_MAX_LIST_LINES,
    max_line_bytes: int | None = DEFAULT_MAX_LIST_LINE_BYTES,
) -> BundleList:
    """Turn ``key=value`` lines (``bundle.version=1``, ``bundle.<id>.uri=...``) into a :class:`BundleList`.

    A bundle without a ``uri`` is dropped: there is nothing to download. More than ``max_lines`` lines, or a
    line over ``max_line_bytes``, raises :class:`SizeLimitError`; ``None`` lifts a bound.
    """
    if max_lines is not None and len(lines) > max_lines:
        raise SizeLimitError(f"the bundle list has more than the {max_lines} lines allowed")
    result = BundleList()
    entries: dict[str, BundleInfo] = {}
    order: list[str] = []
    for number, line in enumerate(lines, 1):
        _check_line(line, number, max_lines, max_line_bytes)
        key, sep, value = line.partition("=")
        if not sep or not key.startswith("bundle."):
            continue
        rest = key[len("bundle.") :]
        if "." not in rest:
            result.settings[rest] = value
            continue
        # an id may itself contain dots; the last component is the key
        bundle_id, _, name = rest.rpartition(".")
        entry = entries.get(bundle_id)
        if entry is None:
            entry = entries[bundle_id] = BundleInfo(bundle_id, "")
            order.append(bundle_id)
        if name == "uri":
            entry.uri = value
        else:
            entry.extra[name] = value
    result.bundles = [entries[i] for i in order if entries[i].uri]
    return result


def _bundle_oid(oid: str, line: str) -> str:
    """``oid`` if it is a full hex object id, else :class:`ProtocolError`; a bundle's ids become paths and ref files."""
    if not _OID_RE.match(oid):
        raise ProtocolError(
            f"the bundle header has {line[:80]!r}, which does not start with an object id"
        )
    return oid


def parse_bundle_header(
    data: bytes,
    *,
    max_lines: int | None = DEFAULT_MAX_HEADER_LINES,
    max_line_bytes: int | None = DEFAULT_MAX_HEADER_LINE_BYTES,
) -> tuple[int, dict[str, str], dict[str, str], list[str], int]:
    """Parse a bundle's text header: ``(version, capabilities, refs, prerequisites, offset_of_the_pack)``.

    Raises :class:`ProtocolError` if the signature is not a v2 or v3 bundle or the header never ends. A header of
    more than ``max_lines`` lines (1,000,000 by default; capabilities, prerequisites and refs together) or with a
    line over ``max_line_bytes`` (16 KiB) raises :class:`SizeLimitError`; ``None`` lifts a bound.
    """
    if data.startswith(_BUNDLE_V2):
        version, pos = 2, len(_BUNDLE_V2)
    elif data.startswith(_BUNDLE_V3):
        version, pos = 3, len(_BUNDLE_V3)
    else:
        raise ProtocolError(
            "not a git bundle (no '# v2 git bundle' or '# v3 git bundle' signature)"
        )
    capabilities: dict[str, str] = {}
    refs: dict[str, str] = {}
    prerequisites: list[str] = []
    number = 0
    while True:
        end = data.find(b"\n", pos)
        if end < 0:
            raise ProtocolError("the bundle header is not terminated by a blank line")
        number += 1
        if max_lines is not None and number > max_lines and end > pos:
            raise SizeLimitError(f"the bundle header has more than the {max_lines} lines allowed")
        if max_line_bytes is not None and end - pos > max_line_bytes:
            raise SizeLimitError(
                f"line {number} of the bundle header is {end - pos} bytes, over the {max_line_bytes} allowed"
            )
        line = data[pos:end].decode("utf-8", "replace")
        pos = end + 1
        if line == "":
            return version, capabilities, refs, prerequisites, pos
        if line.startswith("@"):
            key, _, value = line[1:].partition("=")
            capabilities[key] = value
        elif line.startswith("-"):
            prerequisites.append(_bundle_oid(line[1:].split(" ", 1)[0], line))
        else:
            oid, _, name = line.partition(" ")
            refs[name] = _bundle_oid(oid, line)


def parse_bundle(
    data: bytes,
    *,
    max_header_lines: int | None = DEFAULT_MAX_HEADER_LINES,
    max_header_line_bytes: int | None = DEFAULT_MAX_HEADER_LINE_BYTES,
) -> Bundle:
    """Parse a whole bundle file already in memory; the header bounds are those of :func:`parse_bundle_header`."""
    version, capabilities, refs, prerequisites, offset = parse_bundle_header(
        data, max_lines=max_header_lines, max_line_bytes=max_header_line_bytes
    )
    pack = data[offset:]
    if not pack.startswith(b"PACK"):
        raise ProtocolError("the bundle has no pack after its header")
    return Bundle(version, capabilities, refs, prerequisites, pack)


def parse_bundle_list_file(
    text: str,
    base_uri: str,
    *,
    max_text_bytes: int | None = DEFAULT_MAX_LIST_TEXT_BYTES,
    max_lines: int | None = DEFAULT_MAX_LIST_LINES,
    max_line_bytes: int | None = DEFAULT_MAX_LIST_LINE_BYTES,
) -> BundleList:
    """Parse a *bundle list* file (git-config syntax, as served at a ``bundle-uri``) into a :class:`BundleList`.

    ``[bundle]`` holds the list settings (``version``, ``mode``, ``heuristic``); each ``[bundle "<id>"]`` section holds
    a ``uri`` and optional keys such as ``creationToken``. A relative ``uri`` is resolved against ``base_uri``.

    The text is bounded: over ``max_text_bytes`` characters, ``max_lines`` lines, or a line over ``max_line_bytes``
    raises :class:`SizeLimitError` (``None`` lifts a bound).
    """
    if max_text_bytes is not None and len(text) > max_text_bytes:
        raise SizeLimitError(f"the bundle list is larger than the {max_text_bytes} bytes allowed")
    result = BundleList()
    entries: dict[str, BundleInfo] = {}
    order: list[str] = []
    section: str | None = None  # None = outside any section, "" = [bundle], else the id
    for number, raw in enumerate(text.splitlines(), 1):
        _check_line(raw, number, max_lines, max_line_bytes)
        line = raw.strip()
        if not line or line.startswith(("#", ";")):
            continue
        if line.startswith("[") and line.endswith("]"):
            head = line[1:-1].strip()
            if head == "bundle":
                section = ""
            elif (
                head.startswith("bundle ")
                and head[7:].strip().startswith('"')
                and head.endswith('"')
            ):
                section = head[7:].strip()[1:-1]
                if section not in entries:
                    entries[section] = BundleInfo(section, "")
                    order.append(section)
            else:
                section = None
            continue
        key, sep, value = line.partition("=")
        if not sep or section is None:
            continue
        key, value = key.strip(), value.strip().strip('"')
        if section == "":
            result.settings[key] = value
        elif key == "uri":
            try:
                entries[section].uri = urljoin(base_uri, value)
            except ValueError as exc:
                raise ProtocolError(
                    f"the bundle list names {value[:200]!r}, which is not a usable URI ({exc})"
                ) from None
        else:
            entries[section].extra[key] = value
    result.bundles = [entries[i] for i in order if entries[i].uri]
    return result


async def fetch_bundle_list(
    uri: str,
    *,
    max_bytes: int = 1_000_000,
    timeout: int = 60,
    token: str | None = None,
    repo_url: str | None = None,
    policy: HttpPolicy | None = None,
) -> BundleList:
    """Download a bundle list file (small text; capped by ``max_bytes``) and parse it.

    The request runs under ``policy`` with cross-host redirects allowed (see :func:`_bundle_policy`).

    The server's ``bundle-uri`` answer may point at one of these instead of at a bundle. Entries whose ``uri`` is
    itself a list are not followed here; the caller decides.
    """
    parsed = _parse_uri(uri)
    if parsed.scheme not in ("http", "https"):
        raise UnsupportedSchemeError(
            f"bundle list URI scheme {parsed.scheme!r} is not supported", url=uri
        )
    guard = _bundle_policy(policy)
    _refuse_downgrade(uri, repo_url, guard)
    headers = {"User-Agent": AGENT}
    if token and repo_url and urlparse(repo_url).netloc == parsed.netloc:
        headers["Authorization"] = f"Bearer {token}"
    received = bytearray()
    final_uri = uri  # where the body came from, after any redirect
    try:
        async with aiohttp.ClientSession() as session:
            async with guarded_request(
                session, "GET", uri, headers=headers, timeout=timeout, policy=guard
            ) as resp:
                if resp.status != 200:
                    raise ProtocolError(
                        f"the bundle list answered HTTP {resp.status}", url=uri, status=resp.status
                    )
                _refuse_early(resp, max_bytes, uri, "bundle list")
                async for chunk in _chunks(resp):
                    received.extend(chunk)
                    if len(received) > max_bytes:
                        raise SizeLimitError(
                            f"the bundle list is larger than the {max_bytes} bytes allowed; aborted",
                            url=uri,
                        )
                final_uri = resp.url
    except Exception as exc:
        raise translate(exc, url=uri) from exc
    listed = parse_bundle_list_file(received.decode("utf-8", "replace"), final_uri)
    listed.received_bytes = len(received)
    return listed


async def list_bundles(
    client: GitProtocolV2Client,
    *,
    max_lines: int | None = DEFAULT_MAX_LIST_LINES,
    max_response_bytes: int | None = DEFAULT_MAX_LIST_TEXT_BYTES,
    max_line_bytes: int | None = DEFAULT_MAX_LIST_LINE_BYTES,
    policy: HttpPolicy | None = None,
) -> BundleList:
    """Send the ``bundle-uri`` command and return what the server lists.

    The request goes to the repository, so it runs under ``policy`` as given (default: the client's own policy),
    with no cross-host allowance added.

    The answer is read with bounds: more than ``max_lines`` lines, ``max_response_bytes`` bytes in all, or a line
    over ``max_line_bytes`` raises :class:`SizeLimitError` while reading. ``None`` lifts a bound.

    An empty :class:`BundleList` means the server advertises the command but names no bundle. A server that does not
    advertise ``bundle-uri`` at all raises :class:`ProtocolError` before anything is requested.
    """
    caps = await client.discover_capabilities()
    if "bundle-uri" not in caps:
        raise ProtocolError("the server does not advertise bundle-uri", url=client.repo_url)
    body = encode_pkt(b"command=bundle-uri\n") + encode_pkt(f"agent={AGENT}\n".encode())
    if caps.get("object-format") == "sha1":
        body += encode_pkt(b"object-format=sha1\n")
    body += b"0001" + FLUSH_PKT
    url = client._upload_pack_url()
    lines: list[str] = []
    try:
        async with aiohttp.ClientSession() as session:
            headers = {
                "Content-Type": "application/x-git-upload-pack-request",
                "Accept": "application/x-git-upload-pack-result",
                "Git-Protocol": "version=2",
                "User-Agent": AGENT,
                **client._auth_headers(),
            }
            async with guarded_request(
                session,
                "POST",
                url,
                data=body,
                headers=headers,
                timeout=client.timeout,
                policy=policy or client.policy,
            ) as resp:
                if resp.status != 200:
                    raise ProtocolError(
                        f"bundle-uri request answered HTTP {resp.status}",
                        url=url,
                        status=resp.status,
                    )
                reader = PktLineReader(resp.content)
                total = 0
                while True:
                    res = await reader.read()
                    if res is PktLineResult.DATA:
                        total += len(reader.last_payload)
                        if max_response_bytes is not None and total > max_response_bytes:
                            raise SizeLimitError(
                                f"the bundle-uri answer is over the {max_response_bytes} bytes allowed",
                                url=url,
                            )
                        _check_line(
                            reader.last_payload.decode("utf-8", "replace"),
                            len(lines) + 1,
                            max_lines,
                            max_line_bytes,
                        )
                        lines.append(reader.last_payload.decode("utf-8", "replace").rstrip("\n"))
                    elif res in (PktLineResult.FLUSH, PktLineResult.EOF):
                        break
    except Exception as exc:
        raise translate(exc, url=url) from exc
    return parse_bundle_list(lines, max_lines=max_lines, max_line_bytes=max_line_bytes)


async def fetch_bundle(
    uri: str,
    *,
    max_bytes: int | None = None,
    timeout: int = 300,
    token: str | None = None,
    repo_url: str | None = None,
    max_bundle_bytes: int | None = None,
    max_download_bytes: int | None = DEFAULT_MAX_DOWNLOAD_BYTES,
    policy: HttpPolicy | None = None,
) -> Bundle:
    """Download one bundle and parse it. Only ``https`` (or ``http``) URIs are accepted.

    The request runs under ``policy`` with cross-host redirects allowed (see :func:`_bundle_policy`); an ``http``
    URI for an ``https`` ``repo_url`` is refused.

    ``max_bytes`` bounds the download: the stream is aborted with :class:`SizeLimitError` as soon as the bytes
    received pass it. ``max_bundle_bytes`` is a second bound for this one bundle (the smaller of the two applies).
    When the response carries a ``Content-Length`` above the bound, :class:`SizeLimitError` is raised from the
    headers, before any of the body is read. ``token`` is sent only when ``uri`` is on the same host as
    ``repo_url``. The result's ``received_bytes`` is the exact size of the file.
    """
    bound = _tighter(_tighter(max_bytes, max_bundle_bytes), max_download_bytes)
    parsed = _parse_uri(uri)
    if parsed.scheme not in ("http", "https"):
        raise UnsupportedSchemeError(
            f"bundle URI scheme {parsed.scheme!r} is not supported; only http and https", url=uri
        )
    guard = _bundle_policy(policy)
    _refuse_downgrade(uri, repo_url, guard)
    headers = {"User-Agent": AGENT}
    if token and repo_url and urlparse(repo_url).netloc == parsed.netloc:
        headers["Authorization"] = f"Bearer {token}"
    received = bytearray()
    watch = _HeaderWatch()
    try:
        async with aiohttp.ClientSession() as session:
            async with guarded_request(
                session, "GET", uri, headers=headers, timeout=timeout, policy=guard
            ) as resp:
                if resp.status != 200:
                    raise ProtocolError(
                        f"the bundle answered HTTP {resp.status}", url=uri, status=resp.status
                    )
                _refuse_early(resp, bound, uri, "bundle")
                async for chunk in _chunks(resp):
                    received.extend(chunk)
                    if bound is not None and len(received) > bound:
                        raise SizeLimitError(
                            f"the bundle is larger than the {bound} bytes allowed; the download was aborted",
                            url=uri,
                        )
                    watch.feed(received, uri)
    except Exception as exc:
        raise translate(exc, url=uri) from exc
    bundle = parse_bundle(bytes(received))
    bundle.received_bytes = len(received)
    return bundle


class _HeaderWatch:
    """Watches a bundle's text header arrive, so a header line that never ends is refused as it streams.

    ``feed`` is called after each chunk with everything received so far. Until the blank line that ends the header
    is seen, the bytes after the last newline are one unfinished line; past ``max_line_bytes`` the download is
    aborted with :class:`SizeLimitError` instead of buffering the rest of the body. The search resumes where the
    last one stopped, so a header that never ends costs time linear in its size.
    """

    def __init__(self, max_line_bytes: int | None = DEFAULT_MAX_HEADER_LINE_BYTES) -> None:
        self.max_line_bytes = max_line_bytes
        self.done = False
        self.end = -1  # offset of the blank line's first newline, once found
        self._scan_from = 0

    def feed(self, received: bytearray, uri: str) -> bool:
        """``True`` when this call found the end of the header."""
        if self.done:
            return False
        end = received.find(b"\n\n", self._scan_from)
        self._scan_from = max(len(received) - 1, 0)
        if end >= 0:
            self.done, self.end = True, end
            return True
        if self.max_line_bytes is not None:
            unfinished = len(received) - (received.rfind(b"\n") + 1)
            if unfinished > self.max_line_bytes:
                raise SizeLimitError(
                    f"a line of the bundle header is over the {self.max_line_bytes} bytes allowed and has no "
                    "end yet; the download was aborted",
                    url=uri,
                )
        return False


def _tighter(a: int | None, b: int | None) -> int | None:
    return b if a is None else a if b is None else min(a, b)


def _refuse_early(resp: GuardedResponse, limit: int | None, uri: str, what: str) -> None:
    """Raise :class:`SizeLimitError` from the response headers alone when ``Content-Length`` exceeds ``limit``
    (``None``: no bound, nothing is refused)."""
    raw = resp.headers.get("Content-Length", "")
    length = int(raw) if raw.isdigit() else None
    if limit is not None and length is not None and length > limit:
        raise SizeLimitError(
            f"the {what} is larger than the {limit} bytes allowed (its Content-Length is {length}); "
            "the download was aborted before any of it was read",
            url=uri,
        )


def is_bundle_file(head: bytes) -> bool:
    """True if ``head`` (the first bytes of a download) starts a v2 or v3 bundle rather than a bundle list file."""
    return head.startswith((_BUNDLE_V2, _BUNDLE_V3))


async def fetch_bundle_or_list(
    uri: str,
    *,
    max_bytes: int | None = None,
    max_list_bytes: int = 1_000_000,
    timeout: int = 300,
    token: str | None = None,
    repo_url: str | None = None,
    self_contained_only: bool = False,
    max_bundle_bytes: int | None = None,
    max_download_bytes: int | None = DEFAULT_MAX_DOWNLOAD_BYTES,
    policy: HttpPolicy | None = None,
) -> Bundle | BundleList | DeclinedBundle:
    """Download what a ``bundle-uri`` entry points at, which may be a bundle file or a bundle list file.

    The first bytes decide: a bundle starts with ``# v2 git bundle`` or ``# v3 git bundle``, anything else is read
    as a list (and capped at ``max_list_bytes``). ``max_bytes`` bounds either; ``max_bundle_bytes`` bounds a bundle.
    A ``Content-Length`` above those bounds is refused from the headers, before the body is read. With
    ``self_contained_only`` a bundle that has prerequisites is not downloaded further and a
    :class:`DeclinedBundle` is returned. The token goes to the repository's host only. ``received_bytes`` on the
    result is exact. ``max_download_bytes`` (off by default) is a ceiling on a bundle
    when neither ``max_bytes`` nor ``max_bundle_bytes`` is tighter.

    A bundle is bounded only by ``max_bytes``, ``max_bundle_bytes`` and ``max_download_bytes`` (``None`` is no bound)
    and a list file only by ``max_bytes`` and ``max_list_bytes``; before the first bytes say which it is, the
    ``Content-Length`` is refused only when it is over both bounds. The request runs under ``policy`` with
    cross-host redirects allowed (see :func:`_bundle_policy`); an ``http`` URI for an ``https`` ``repo_url`` is
    refused.
    """
    bundle_bound = _tighter(max_bundle_bytes, max_download_bytes)
    parsed = _parse_uri(uri)
    if parsed.scheme not in ("http", "https"):
        raise UnsupportedSchemeError(
            f"bundle URI scheme {parsed.scheme!r} is not supported; only http and https", url=uri
        )
    guard = _bundle_policy(policy)
    _refuse_downgrade(uri, repo_url, guard)
    headers = {"User-Agent": AGENT}
    if token and repo_url and urlparse(repo_url).netloc == parsed.netloc:
        headers["Authorization"] = f"Bearer {token}"
    received = bytearray()
    kind = ""  # "", "bundle" or "list" once sniffed
    watch = _HeaderWatch()
    final_uri = uri  # where the body came from, after any redirect
    try:
        async with aiohttp.ClientSession() as session:
            async with guarded_request(
                session, "GET", uri, headers=headers, timeout=timeout, policy=guard
            ) as resp:
                if resp.status != 200:
                    raise ProtocolError(
                        f"the bundle answered HTTP {resp.status}", url=uri, status=resp.status
                    )
                bundle_limit = _tighter(max_bytes, bundle_bound)
                list_limit = _tighter(max_bytes, max_list_bytes)
                _refuse_early(
                    resp,
                    None
                    if bundle_limit is None or list_limit is None
                    else max(bundle_limit, list_limit),
                    uri,
                    "download",
                )
                async for chunk in _chunks(resp):
                    received.extend(chunk)
                    if not kind and len(received) >= len(_BUNDLE_V2):
                        kind = "bundle" if is_bundle_file(bytes(received)) else "list"
                    if max_bytes is not None and len(received) > max_bytes:
                        raise SizeLimitError(
                            f"the download is larger than the {max_bytes} bytes allowed; it was aborted",
                            url=uri,
                        )
                    if (
                        kind == "bundle"
                        and bundle_bound is not None
                        and len(received) > bundle_bound
                    ):
                        raise SizeLimitError(
                            f"the bundle is larger than the {bundle_bound} bytes allowed per bundle; aborted",
                            url=uri,
                        )
                    if kind == "list" and len(received) > max_list_bytes:
                        raise SizeLimitError(
                            f"the bundle list is larger than the {max_list_bytes} bytes allowed; aborted",
                            url=uri,
                        )
                    if kind == "bundle" and not watch.done:
                        if watch.feed(received, uri) and self_contained_only:
                            prerequisites = parse_bundle_header(bytes(received[: watch.end + 2]))[3]
                            if prerequisites:
                                return DeclinedBundle(uri, prerequisites, len(received))
                final_uri = resp.url
    except Exception as exc:
        raise translate(exc, url=uri) from exc
    if not kind:
        kind = "bundle" if is_bundle_file(bytes(received)) else "list"
    if kind == "bundle":
        bundle = parse_bundle(bytes(received))
        bundle.received_bytes = len(received)
        return bundle
    listed = parse_bundle_list_file(received.decode("utf-8", "replace"), final_uri)
    listed.received_bytes = len(received)
    return listed
