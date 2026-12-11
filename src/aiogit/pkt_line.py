"""Git pkt-line protocol implementation.

The pkt-line format is the fundamental wire format for git protocols:
- 4-byte hex length prefix (includes itself)
- Special packets: 0000 (flush), 0001 (delimiter), 0002 (response-end)
- Actual data follows the length prefix
"""

from __future__ import annotations

import asyncio
from typing import Optional

FLUSH_PKT = b"0000"
DELIM_PKT = b"0001"
RESPONSE_END_PKT = b"0002"
MAX_pkt_LINE = 65516  # 65520 - 4 (header)


class PktLineReader:
    """Read pkt-line formatted data from an async stream."""

    def __init__(self, reader: asyncio.StreamReader):
        self.reader = reader

    async def read_pkt_line(self) -> Optional[bytes]:
        """Read one pkt-line. Returns None on flush-pkt or EOF."""
        header = await self.reader.readexactly(4)
        if header == FLUSH_PKT:
            return None

        # Parse hex length (includes the 4-byte header)
        length = int(header, 16)
        if length == 0:
            return None  # Special empty packet

        if length < 4 or length > MAX_pkt_LINE:
            raise ValueError(f"Invalid pkt-line length: {length}")

        # Read the rest of the packet (including header)
        data = header + await self.reader.readexactly(length - 4)

        # Return just the payload (without header)
        return data[4:]

    async def read_until_flush(self) -> list[bytes]:
        """Read pkt-lines until flush-pkt."""
        lines = []
        while True:
            line = await self.read_pkt_line()
            if line is None:
                break
            lines.append(line)
        return lines


class PktLineWriter:
    """Write pkt-line formatted data to an async stream."""

    def __init__(self, writer: asyncio.StreamWriter):
        self.writer = writer

    async def write_pkt_line(self, data: bytes) -> None:
        """Write one pkt-line."""
        if len(data) > MAX_pkt_LINE - 4:
            raise ValueError(f"Data too large for pkt-line: {len(data)}")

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