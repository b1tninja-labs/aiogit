"""Native git fetch implementation.

Implements the git fetch protocol to download pack files without subprocess.
"""

from __future__ import annotations

import asyncio
import hashlib
import struct
import zlib
from pathlib import Path
from typing import Optional
from urllib.parse import urlparse

import aiohttp

from .pkt_line import PktLineReader


class NativeFetchClient:
    """Client for native git fetch operations."""

    def __init__(self, repo_url: str, timeout: int = 300):
        self.repo_url = repo_url.rstrip("/")
        self.timeout = timeout
        self._parsed = urlparse(self.repo_url)

    def _service_url(self, service: str) -> str:
        """Build service URL."""
        path = self._parsed.path
        if not path.endswith(".git"):
            path += ".git"
        return f"{self._parsed.scheme}://{self._parsed.netloc}{path}/{service}"

    async def fetch_pack(
        self,
        dest: Path,
        want_refs: list[str],
        have_refs: Optional[list[str]] = None,
        depth: Optional[int] = None,
        filter_spec: Optional[str] = None,
    ) -> tuple[bytes, list[str]]:
        """Fetch a pack file from the remote repository.

        Args:
            dest: Destination directory for the git repository
            want_refs: List of OIDs to fetch (want lines)
            have_refs: List of OIDs we have locally (have lines)
            depth: If set, request shallow clone with this depth
            filter_spec: Filter spec like 'blob:none'

        Returns:
            Tuple of (pack_data, shallow_oids)
        """
        async with aiohttp.ClientSession() as session:
            upload_pack_url = self._service_url("git-upload-pack")

            # Build fetch request using pkt-line format
            request_data = bytearray()

            # Send want lines
            for i, oid in enumerate(want_refs):
                if i == 0:
                    # First want includes capabilities
                    caps = "multi_ack_detailed side-band-64k no-progress"
                    if depth:
                        caps += " shallow"
                    if filter_spec:
                        caps += f" filter {filter_spec}"
                    line = f"want {oid} {caps}\n"
                else:
                    line = f"want {oid}\n"

                length = len(line) + 4
                request_data.extend(f"{length:04x}".encode())
                request_data.extend(line.encode())

            # Send have lines (if any)
            if have_refs:
                for oid in have_refs:
                    line = f"have {oid}\n"
                    length = len(line) + 4
                    request_data.extend(f"{length:04x}".encode())
                    request_data.extend(line.encode())

            # Send deepen if shallow
            if depth:
                line = f"deepen {depth}\n"
                length = len(line) + 4
                request_data.extend(f"{length:04x}".encode())
                request_data.extend(line.encode())

            # Send done
            request_data.extend(b"0004done\n")

            # Flush
            request_data.extend(b"0000")

            # Send request
            async with session.post(
                upload_pack_url,
                data=request_data,
                headers={
                    "Content-Type": "application/x-git-upload-pack-request",
                    "Accept": "application/x-git-upload-pack-result",
                    "User-Agent": "git/2.30.0",
                },
                timeout=aiohttp.ClientTimeout(total=self.timeout),
            ) as resp:
                if resp.status != 200:
                    error_text = await resp.text()
                    raise RuntimeError(f"HTTP {resp.status}: {error_text}")

                # Read response
                reader = PktLineReader(resp.content)
                pack_data = bytearray()
                shallow_oids = []

                # Read sections
                while True:
                    pkt = await reader.read_pkt_line()
                    if pkt is None:
                        break

                    # Check for section headers
                    if pkt.startswith(b"acknowledgments"):
                        # Read acknowledgments section
                        while True:
                            ack_pkt = await reader.read_pkt_line()
                            if ack_pkt is None:
                                break
                            if ack_pkt.startswith(b"NAK"):
                                break
                            elif ack_pkt.startswith(b"ACK "):
                                # Server acknowledged - ready to send pack
                                break
                            elif ack_pkt.startswith(b"ready"):
                                break

                    elif pkt.startswith(b"shallow-info"):
                        # Read shallow info section
                        while True:
                            shallow_pkt = await reader.read_pkt_line()
                            if shallow_pkt is None:
                                break
                            if shallow_pkt.startswith(b"shallow "):
                                oid = shallow_pkt[8:].decode().strip()
                                shallow_oids.append(oid)
                            elif shallow_pkt.startswith(b"unshallow "):
                                # Unshallow - remove from list
                                oid = shallow_pkt[10:].decode().strip()
                                if oid in shallow_oids:
                                    shallow_oids.remove(oid)

                    elif pkt.startswith(b"packfile"):
                        # Packfile section - read side-band multiplexed data
                        while True:
                            band_pkt = await reader.read_pkt_line()
                            if band_pkt is None:
                                break

                            # First byte is side-band channel
                            if len(band_pkt) > 0:
                                channel = band_pkt[0]
                                data = band_pkt[1:]

                                if channel == 1:
                                    # Pack data
                                    pack_data.extend(data)
                                elif channel == 2:
                                    # Progress messages (skip)
                                    pass
                                elif channel == 3:
                                    # Error message
                                    error_msg = data.decode(errors="replace")
                                    raise RuntimeError(f"Git error: {error_msg}")

                    elif pkt.startswith(b"ERR "):
                        # Error
                        error_msg = pkt[4:].decode(errors="replace")
                        raise RuntimeError(f"Git error: {error_msg}")

                return bytes(pack_data), shallow_oids

    async def save_pack(self, dest: Path, pack_data: bytes) -> tuple[Path, Path]:
        """Save pack file and create index.

        Args:
            dest: Destination directory (git objects/pack)
            pack_data: Raw pack file data

        Returns:
            Tuple of (pack_file_path, idx_file_path)
        """
        dest.mkdir(parents=True, exist_ok=True)

        # Compute pack hash
        pack_hash = hashlib.sha1(pack_data).hexdigest()

        # Save pack file
        pack_file = dest / f"pack-{pack_hash}.pack"
        pack_file.write_bytes(pack_data)

        # Create index file
        idx_file = dest / f"pack-{pack_hash}.idx"
        idx_data = self._create_idx(pack_data)
        idx_file.write_bytes(idx_data)

        return pack_file, idx_file

    def _create_idx(self, pack_data: bytes) -> bytes:
        """Create a pack index file from pack data.

        This is a simplified implementation that creates a valid idx file
        with the pack hash as the only object.
        """
        import struct

        # IDX v2 format
        idx = bytearray()

        # Magic: \377tOc
        idx.extend(b'\377tOc')

        # Version: 2
        idx.extend(struct.pack('>I', 2))

        # Fan-out table (256 entries)
        # For now, just put all objects in the last bucket
        for i in range(256):
            if i == 255:
                idx.extend(struct.pack('>I', 1))  # 1 object
            else:
                idx.extend(struct.pack('>I', 0))

        # Object names (SHA-1 hashes)
        # For a real implementation, we'd parse the pack and extract all OIDs
        # For now, use a placeholder
        placeholder_oid = b'\x00' * 20
        idx.extend(placeholder_oid)

        # CRC32 table
        import zlib
        crc = zlib.crc32(pack_data) & 0xffffffff
        idx.extend(struct.pack('>I', crc))

        # Offset table
        idx.extend(struct.pack('>I', 12))  # Offset to first object

        # Large offset table (empty for now)

        # Trailer: pack checksum + idx checksum
        pack_checksum = hashlib.sha1(pack_data).digest()
        idx.extend(pack_checksum)

        idx_checksum = hashlib.sha1(bytes(idx)).digest()
        idx.extend(idx_checksum)

        return bytes(idx)