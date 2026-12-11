"""HTTP smart protocol client for git.

Implements the HTTP-based git smart protocol (for https:// and http:// URLs).
"""

from __future__ import annotations

import asyncio
from typing import Optional
from urllib.parse import urlparse

import aiohttp
from .pkt_line import PktLineReader


class GitHTTPClient:
    """Async HTTP client for git smart protocol."""

    def __init__(self, repo_url: str, timeout: int = 60):
        self.repo_url = repo_url.rstrip("/")
        self.timeout = timeout
        self._parsed = urlparse(self.repo_url)

    def _info_refs_url(self) -> str:
        """Build info/refs URL."""
        path = self._parsed.path
        if not path.endswith(".git"):
            path += ".git"
        return f"{self._parsed.scheme}://{self._parsed.netloc}{path}/info/refs"

    async def ls_refs(self) -> dict[str, str]:
        """List remote refs using HTTP smart protocol v1.

        Protocol v1 is simpler: GET info/refs returns ref advertisement directly.
        """
        url = self._info_refs_url()

        async with aiohttp.ClientSession() as session:
            async with session.get(
                url,
                params={"service": "git-upload-pack"},
                headers={
                    "User-Agent": "aiogit/0.1",
                },
                timeout=aiohttp.ClientTimeout(total=self.timeout),
            ) as resp:
                if resp.status != 200:
                    raise RuntimeError(f"HTTP {resp.status}: {await resp.text()}")

                # Read response as pkt-line (protocol v1 format)
                reader = PktLineReader(resp.content)
                refs = {}

                # First line is a comment: # service=git-upload-pack
                first_pkt = await reader.read_pkt_line()
                if first_pkt and not first_pkt.startswith(b"#"):
                    raise RuntimeError(f"Unexpected first packet: {first_pkt}")

                # Flush packet
                await reader.read_pkt_line()

                # Now read refs
                # Format: <sha> <refname>\0<capabilities>
                while True:
                    pkt = await reader.read_pkt_line()
                    if pkt is None:
                        break

                    # Parse ref line
                    # Split on NUL to get ref name and capabilities
                    if b"\0" in pkt:
                        ref_part, caps = pkt.split(b"\0", 1)
                    else:
                        ref_part = pkt

                    # Split sha and ref name
                    if b" " in ref_part:
                        sha, ref = ref_part.split(b" ", 1)
                        sha = sha.decode()
                        ref = ref.decode().strip()  # Remove trailing newline

                        # Skip capabilities like multi_ack, side-band-64k, etc.
                        if not ref.startswith("capability[]="):
                            refs[ref] = sha

                return refs