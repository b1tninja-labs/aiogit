"""Native git protocol implementations.

Implements git wire protocols directly without shelling out to git:
- Git protocol (git://) - native git daemon protocol
- HTTP smart protocol - for https:// URLs
"""

from __future__ import annotations

import asyncio
from typing import Optional
from urllib.parse import urlparse

from .pkt_line import PktLineReader, PktLineWriter
from .http_client import GitHTTPClient


class GitProtocolClient:
    """Client for git:// protocol (native git daemon)."""

    def __init__(self, repo_url: str, timeout: int = 60):
        self.repo_url = repo_url
        self.timeout = timeout
        self._parsed = urlparse(repo_url)

    async def ls_refs(self) -> dict[str, str]:
        """List remote refs using git:// protocol."""
        host = self._parsed.hostname or "github.com"
        port = self._parsed.port or 9418

        # Connect to git daemon
        reader, writer = await asyncio.wait_for(
            asyncio.open_connection(host, port),
            timeout=self.timeout,
        )

        try:
            pkt_writer = PktLineWriter(writer)
            pkt_reader = PktLineReader(reader)

            # Extract repo path from URL
            # git://github.com/user/repo.git -> /user/repo.git
            path = self._parsed.path.lstrip("/")

            # Send request: git-upload-pack /path\0host=...\0
            # For protocol v2, add version=2\0
            request = f"git-upload-pack /{path}\0host={host}\0version=2\0"
            await pkt_writer.write_pkt_line(request.encode())

            # Read response
            refs = {}

            # Read version and capabilities
            while True:
                pkt = await pkt_reader.read_pkt_line()
                if pkt is None:
                    break

                # Skip version line
                if pkt.startswith(b"version 2"):
                    continue

                # Parse ref advertisement
                if b"\t" in pkt:
                    parts = pkt.split(b"\t")
                    if len(parts) >= 2:
                        sha = parts[0].decode()
                        ref = parts[1].decode()
                        refs[ref] = sha

            return refs

        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except Exception:
                pass


async def native_ls_remote(repo_url: str, timeout: int = 60) -> dict[str, str]:
    """List remote refs using native git protocols (no subprocess).

    Supports:
    - git:// URLs (native git daemon protocol)
    - https:// and http:// URLs (HTTP smart protocol)
    """
    parsed = urlparse(repo_url)

    if parsed.scheme == "git":
        client = GitProtocolClient(repo_url, timeout)
        return await client.ls_refs()

    elif parsed.scheme in ("http", "https"):
        client = GitHTTPClient(repo_url, timeout)
        return await client.ls_refs()

    else:
        raise ValueError(f"Unsupported URL scheme: {parsed.scheme}")