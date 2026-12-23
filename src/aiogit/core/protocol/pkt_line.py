"""Git pkt-line protocol implementation.

The pkt-line format is the fundamental wire format for git protocols:

    <4-byte hex length><payload>

The length includes the 4 header bytes, and three length values are reserved
for packets with no payload:

    0000  flush           -- end of a section (or the whole message)
    0001  delimiter       -- separates sections within one response (v2)
    0002  response-end    -- end of a response on stateless connections

Because a flush only ends a *section*, callers need to tell "section ended"
apart from "stream is over". ``PktLineResult`` makes that explicit.
"""

from __future__ import annotations

import asyncio
from enum import Enum

from ...errors import CorruptDataError

FLUSH_PKT = b"0000"
DELIM_PKT = b"0001"
RESPONSE_END_PKT = b"0002"

# Git's documented maximum: the length prefix may be up to 0xfff4, i.e. a
# pkt-line may be at most 65520 bytes *including* its 4-byte header.
MAX_pkt_LINE = 65520
MAX_pkt_PAYLOAD = MAX_pkt_LINE - 4  # 65516 payload bytes


_HEX = frozenset(b"0123456789abcdefABCDEF")


def _is_hex4(header: bytes) -> bool:
    """True when ``header`` is exactly four hex digits (``int(..., 16)`` alone also takes ``0x``, signs, blanks)."""
    return len(header) == 4 and all(b in _HEX for b in header)


class PktLineResult(Enum):
    """Why a pkt-line read stopped producing payload."""

    DATA = "data"  # a normal packet; ``last_payload`` holds the body
    DELIMITER = "delim"  # 0001 delimiter; no payload
    FLUSH = "flush"  # 0000 flush; section boundary
    EOF = "eof"  # stream exhausted


class PktLineReader:
    """Read pkt-line formatted data from an async stream.

    Works with any object exposing ``async readexactly(n)`` -- notably
    ``asyncio.StreamReader`` and ``asyncio_http.BodyStream``.
    """

    def __init__(self, reader):
        self.reader = reader
        self._eof = False
        self.last_payload: bytes = b""

    async def read(self) -> PktLineResult:
        """Read the next packet, classifying what was found.

        After the call, ``last_payload`` holds the payload when the result is
        ``PktLineResult.DATA``.
        """
        self.last_payload = b""

        if self._eof:
            return PktLineResult.EOF

        try:
            header = await self.reader.readexactly(4)
        except asyncio.IncompleteReadError as exc:
            self._eof = True
            if exc.partial:
                raise CorruptDataError(
                    f"truncated pkt-line header: {len(exc.partial)} of 4 bytes before the stream ended"
                ) from None
            return PktLineResult.EOF
        except ValueError:
            self._eof = True
            return PktLineResult.EOF

        if header == FLUSH_PKT:
            return PktLineResult.FLUSH

        if header == DELIM_PKT:
            return PktLineResult.DELIMITER

        if header == RESPONSE_END_PKT:
            self._eof = True
            return PktLineResult.EOF

        if not _is_hex4(header):
            self._eof = True
            raise CorruptDataError(f"invalid pkt-line length prefix: {header!r}")
        length = int(header, 16)

        if length < 4 or length > MAX_pkt_LINE:
            raise CorruptDataError(f"invalid pkt-line length: {length}")

        if length == 4:
            # An empty payload packet; nothing more to read.
            return PktLineResult.DATA

        try:
            self.last_payload = await self.reader.readexactly(length - 4)
        except asyncio.IncompleteReadError as exc:
            self._eof = True
            raise CorruptDataError(
                f"truncated pkt-line: {len(exc.partial)} of {length - 4} payload bytes "
                "before the stream ended"
            ) from None
        return PktLineResult.DATA

    async def read_pkt_line(self) -> bytes | None:
        """Read one payload, or None when a packet has no payload.

        Convenience wrapper for callers that do not care about the
        delimiter/flush/eof distinction.
        """
        result = await self.read()
        if result is PktLineResult.DATA:
            return self.last_payload
        return None

    async def read_section(self, stop_on_flush: bool = True) -> list[bytes]:
        """Read packets until a flush (or EOF), skipping delimiters."""
        payloads: list[bytes] = []
        while True:
            result = await self.read()
            if result is PktLineResult.DELIMITER:
                continue
            if result is PktLineResult.DATA:
                payloads.append(self.last_payload)
                continue
            if result is PktLineResult.FLUSH:
                if stop_on_flush:
                    return payloads
                continue
            return payloads  # EOF

    async def read_until_flush(self) -> list[bytes]:
        """Alias of :meth:`read_section` kept for backwards compatibility."""
        return await self.read_section(stop_on_flush=True)


class PktLineWriter:
    """Write pkt-line formatted data to an async stream."""

    def __init__(self, writer: asyncio.StreamWriter):
        self.writer = writer

    async def write_pkt_line(self, data: bytes) -> None:
        """Write one pkt-line."""
        if len(data) > MAX_pkt_PAYLOAD:
            raise CorruptDataError(f"data too large for pkt-line: {len(data)}")

        # Length includes the 4-byte header
        length = len(data) + 4
        header = f"{length:04x}".encode()
        self.writer.write(header + data)
        await self.writer.drain()

    async def write_flush(self) -> None:
        """Write a flush-pkt."""
        self.writer.write(FLUSH_PKT)
        await self.writer.drain()

    async def write_delim(self) -> None:
        """Write a delimiter-pkt."""
        self.writer.write(DELIM_PKT)
        await self.writer.drain()


def encode_pkt(payload: bytes) -> bytes:
    """Encode a single pkt-line as bytes (for building request bodies)."""
    if len(payload) > MAX_pkt_PAYLOAD:
        raise CorruptDataError(f"payload too large for one pkt-line: {len(payload)}")
    return f"{len(payload) + 4:04x}".encode() + payload
