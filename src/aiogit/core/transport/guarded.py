"""A guarded HTTP request: bounded redirects, bounded decompression, and the timeouts that were asked for.

A general HTTP client follows redirects to any host, decompresses a ``Content-Encoding`` body without a bound
and, with only a total timeout, lets a server hold a connection for the whole of it. :func:`guarded_request`
does the redirects itself so each hop can be judged, decodes the body incrementally and counts the decoded
bytes, and passes a per-read timeout through when one is given.
"""

from __future__ import annotations

import asyncio
import base64
import zlib
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any
from urllib.parse import urljoin, urlparse, urlsplit

import asyncio_http

from ...errors import ProtocolError, SizeLimitError

_REDIRECTS = frozenset({301, 302, 303, 307, 308})
_DEFAULT_PORTS = {"http": 80, "https": 443}
_STEP = 64 * 1024


def authorization(url: str, token: str) -> str:
    """The ``Authorization`` value that sends ``token`` to ``url``.

    github.com answers ``Bearer`` on its git endpoints with 401; it takes the token as a Basic password.
    """
    if (urlsplit(url).hostname or "") == "github.com":
        return "Basic " + base64.b64encode(f"x-access-token:{token}".encode()).decode("ascii")
    return f"Bearer {token}"


@dataclass(frozen=True)
class HttpPolicy:
    """What a client tolerates from a server's HTTP behaviour. The defaults are the safe ones.

    ``max_redirects`` is the number of redirects followed before :class:`ProtocolError`. A redirect to another
    host or port is refused unless ``allow_cross_host_redirects``, and one from ``https`` to ``http`` is refused
    unless ``allow_insecure_redirects``; the ``Authorization`` header is never sent to a different host or port,
    whatever these say. ``max_decoded_bytes`` caps a ``gzip`` or ``deflate`` body after decoding, raising
    :class:`SizeLimitError` (``None`` removes the cap). ``read_timeout`` is the longest the connection may be
    silent, in seconds, on top of the client's total timeout.
    """

    max_redirects: int = 5
    allow_cross_host_redirects: bool = False
    allow_insecure_redirects: bool = False
    max_decoded_bytes: int | None = 2 * 1024**3
    read_timeout: float | None = None


def _same_origin(a: str, b: str) -> bool:
    """Same host and port; ``http`` to ``https`` on the default ports of each counts as the same."""
    pa, pb = urlparse(a), urlparse(b)
    if (pa.hostname or "").lower() != (pb.hostname or "").lower():
        return False
    if pa.scheme != pb.scheme and pa.port is None and pb.port is None:
        return True
    return (pa.port or _DEFAULT_PORTS.get(pa.scheme)) == (pb.port or _DEFAULT_PORTS.get(pb.scheme))


class _DecodedBody:
    """The decoded stream of a ``gzip`` or ``deflate`` body, with ``readexactly`` and ``read``.

    Decodes at most one step beyond what the caller asked for, so a body that inflates a thousandfold is
    never held in memory, and raises :class:`SizeLimitError` when the decoded total passes the cap.
    """

    def __init__(self, raw: Any, encoding: str, cap: int | None, url: str) -> None:
        self._raw = raw
        self._cap = cap
        self._url = url
        self._decoder: Any = None
        self._wbits = zlib.MAX_WBITS | 16 if encoding in ("gzip", "x-gzip") else None
        self._buf = bytearray()
        self._tail = b""
        self._total = 0
        self._eof = False

    def _decode(self, data: bytes) -> bytes:
        if self._decoder is None:
            wbits = self._wbits
            if wbits is None:
                # "deflate" is zlib-wrapped by the RFC but sent raw by some servers.
                zlib_wrapped = (
                    len(data) >= 2 and (data[0] & 0x0F) == 8 and (data[0] * 256 + data[1]) % 31 == 0
                )
                wbits = zlib.MAX_WBITS if zlib_wrapped else -zlib.MAX_WBITS
            self._decoder = zlib.decompressobj(wbits)
        try:
            out = self._decoder.decompress(data, _STEP)
        except zlib.error as exc:
            raise ProtocolError(
                f"the response body is not valid compressed data: {exc}", url=self._url
            ) from exc
        self._tail = self._decoder.unconsumed_tail
        self._total += len(out)
        if self._cap is not None and self._total > self._cap:
            raise SizeLimitError(
                f"the response body inflated past {self._cap} bytes; raise HttpPolicy.max_decoded_bytes "
                "if the server is trusted to send that much",
                url=self._url,
            )
        return out

    async def _fill(self, want: int) -> None:
        while len(self._buf) < want and not self._eof:
            if self._tail:
                self._buf += self._decode(self._tail)
                continue
            chunk = await self._raw.readany()
            if not chunk:
                self._eof = True
                if self._decoder is not None:
                    if not self._decoder.eof:
                        raise ProtocolError(
                            "the compressed response body was cut short", url=self._url
                        )
                    self._buf += self._decoder.flush()
                break
            self._buf += self._decode(chunk)

    async def readexactly(self, n: int) -> bytes:
        await self._fill(n)
        if len(self._buf) < n:
            partial = bytes(self._buf)
            self._buf.clear()
            raise asyncio.IncompleteReadError(partial, n)
        out = bytes(self._buf[:n])
        del self._buf[:n]
        return out

    async def read(self, n: int = -1) -> bytes:
        if n < 0:
            while not self._eof:
                await self._fill(len(self._buf) + _STEP)
            n = len(self._buf)
        else:
            await self._fill(n)
        out = bytes(self._buf[:n])
        del self._buf[:n]
        return out


class GuardedResponse:
    """The parts of a response the clients use: ``status``, ``headers``, ``url``, ``content`` and ``text()``."""

    def __init__(self, resp: asyncio_http.StreamResponse, policy: HttpPolicy) -> None:
        self.status = resp.status
        self.headers: Mapping[str, str] = resp.headers
        self.url = resp.url
        encoding = resp.headers.get("Content-Encoding", "").strip().lower()
        self.content: Any
        if encoding in ("", "identity"):
            self.content = resp.content
        elif encoding in ("gzip", "x-gzip", "deflate"):
            self.content = _DecodedBody(resp.content, encoding, policy.max_decoded_bytes, self.url)
        else:
            raise ProtocolError(f"unsupported Content-Encoding {encoding!r}", url=self.url)

    async def text(self, limit: int = _STEP) -> str:
        """The start of the body (at most ``limit`` bytes), decoded leniently; for error messages."""
        data = await self.content.read(limit)
        return bytes(data).decode(errors="replace")


def _strip_auth(headers: dict[str, str]) -> dict[str, str]:
    return {k: v for k, v in headers.items() if k.lower() != "authorization"}


@asynccontextmanager
async def guarded_request(
    session: asyncio_http.Session,
    method: str,
    url: str,
    *,
    headers: Mapping[str, str],
    timeout: float,
    params: Mapping[str, str] | None = None,
    data: bytes | None = None,
    policy: HttpPolicy | None = None,
) -> AsyncIterator[GuardedResponse]:
    """``session.request`` with ``policy`` applied. Raises :class:`ProtocolError` for a refused redirect and
    :class:`SizeLimitError` for a body that inflates past the cap; timeouts surface as the ``asyncio``
    timeouts for :func:`aiogit.errors.translate`."""
    policy = policy or HttpPolicy()
    current_headers = {"Accept-Encoding": "gzip, deflate", **headers}
    current_url, current_method, current_data, current_params = url, method, data, params
    hops = 0
    while True:
        async with session.request(
            current_method,
            current_url,
            params=current_params,
            data=current_data,
            headers=current_headers,
            timeout=timeout,
            read_timeout=policy.read_timeout,
        ) as resp:
            if resp.status not in _REDIRECTS:
                yield GuardedResponse(resp, policy)
                return
            location = resp.headers.get("Location")
            if not location:
                raise ProtocolError(
                    f"HTTP {resp.status} without a Location header", url=current_url
                )
            target = urljoin(resp.url, location)
            status = resp.status
        # The response is released; judge the hop before following it.
        hops += 1
        if hops > policy.max_redirects:
            raise ProtocolError(
                f"more than {policy.max_redirects} redirects; raise HttpPolicy.max_redirects if that is expected",
                url=url,
            )
        scheme = urlparse(target).scheme
        if scheme not in ("http", "https"):
            raise ProtocolError(
                f"redirected to a {scheme or 'schemeless'!r} URL, which is not followed", url=url
            )
        if (
            urlparse(current_url).scheme == "https"
            and scheme == "http"
            and not policy.allow_insecure_redirects
        ):
            raise ProtocolError(
                f"redirected from https to http ({target}); set HttpPolicy.allow_insecure_redirects to allow it",
                url=url,
            )
        if not _same_origin(target, current_url):
            if not policy.allow_cross_host_redirects:
                raise ProtocolError(
                    f"redirected to another host ({target}); set HttpPolicy.allow_cross_host_redirects to allow it",
                    url=url,
                )
            current_headers = _strip_auth(current_headers)
        if status == 303:
            current_method, current_data = "GET", None
            current_headers = {
                k: v
                for k, v in current_headers.items()
                if k.lower() not in ("content-type", "content-length")
            }
        current_url, current_params = target, None
