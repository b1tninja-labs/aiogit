"""HTTP smart protocol client for git.

Implements the HTTP-based git smart protocol (for https:// and http:// URLs).
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from urllib.parse import urlparse

import aiohttp

from ...errors import (
    ProtocolError,
    RepositoryNotFound,
    ServerError,
    translate,
)
from ..protocol.pkt_line import PktLineReader
from .guarded import GuardedResponse, HttpPolicy, guarded_request


def _status_error(status: int, url: str, detail: str = "") -> Exception:
    """Map an HTTP error status onto the aiogit hierarchy.

    Mirrors ``protocol_v2._status_error``. GitHub answers a request for a
    repository that does not exist, or exists but is private, with ``401``
    rather than ``404``; both mean "not available to us", so mapping 401 to a
    credentials problem would send a caller looking for a token when the
    repository simply is not there.
    """
    if status in (401, 403, 404):
        return RepositoryNotFound(detail or "repository not available", url=url, status=status)
    return ServerError(detail or f"HTTP {status}", url=url, status=status)


class GitHTTPClient:
    """Async HTTP client for git smart protocol."""

    def __init__(
        self,
        repo_url: str,
        timeout: int = 60,
        *,
        token: str | None = None,
        session: aiohttp.ClientSession | None = None,
        policy: HttpPolicy | None = None,
    ):
        """``session`` shares a caller-owned session; ``async with client:`` opens one for the block; with
        neither, each request opens its own. ``policy`` sets the redirect, decompression and read-timeout limits
        (:class:`HttpPolicy`); the defaults refuse a redirect to another host or from https to http."""
        self.policy = policy or HttpPolicy()
        self._session = session
        self._owns_session = False
        self.repo_url = repo_url.rstrip("/")
        self.timeout = timeout
        self._parsed = urlparse(repo_url)
        # Optional GitHub personal access token for private repositories.
        self.token = token

    async def __aenter__(self) -> GitHTTPClient:
        if self._session is None:
            self._session = aiohttp.ClientSession()
            self._owns_session = True
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        if self._owns_session and self._session is not None:
            await self._session.close()
            self._session = None
            self._owns_session = False

    @asynccontextmanager
    async def _use_session(self) -> AsyncIterator[aiohttp.ClientSession]:
        if self._session is not None:
            yield self._session
            return
        async with aiohttp.ClientSession() as session:
            yield session

    def _auth_headers(self) -> dict[str, str]:
        """Build authorization headers if a token is present."""
        if self.token:
            return {"Authorization": f"Bearer {self.token}"}
        return {}

    def _info_refs_url(self) -> str:
        """Build info/refs URL."""
        path = self._parsed.path
        if not path.endswith(".git"):
            path += ".git"
        return f"{self._parsed.scheme}://{self._parsed.netloc}{path}/info/refs"

    async def ls_refs(self) -> dict[str, str]:
        """List remote refs using HTTP smart protocol v1.

        Protocol v1 is simpler: GET info/refs returns ref advertisement directly.

        Raises:
            RepositoryNotFound: The server refused, or the repo is unavailable.
            ProtocolError: The advertisement did not parse.
            AiogitError: The transport failed, or timed out.
        """
        url = self._info_refs_url()

        try:
            async with self._use_session() as session:
                headers = {
                    "User-Agent": "aiogit/0.3",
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
                        # A rejected token should not lock out a public
                        # repository: retry unauthenticated before declaring
                        # the repository unavailable. GitHub answers a request
                        # carrying an invalid or insufficient token with 401,
                        # even for repositories that are world-readable.
                        if resp.status in (401, 403) and self.token:
                            return await self._ls_refs_anonymous(url)
                        text = await resp.text()
                        raise _status_error(resp.status, url, text[:200])

                    refs = await self._read_refs(resp, url)
                    return refs
        except (ProtocolError, RepositoryNotFound, ServerError):
            raise
        except Exception as exc:
            # aiohttp and asyncio raise their own types; translate so callers
            # can catch AiogitError and get a message. A bare asyncio.TimeoutError
            # str()s to the empty string, which is how a timed-out ls-remote
            # once reported nothing at all.
            raise translate(exc, url=url) from exc

    async def _ls_refs_anonymous(self, url: str) -> dict[str, str]:
        """Retry info/refs without the Authorization header.

        Used when a token was rejected (401/403): a stale or insufficient
        token must not lock out a repository that is world-readable.
        """
        async with (
            self._use_session() as session,
            guarded_request(
                session,
                "GET",
                url,
                params={"service": "git-upload-pack"},
                headers={"User-Agent": "aiogit/0.3"},
                timeout=self.timeout,
                policy=self.policy,
            ) as resp,
        ):
            if resp.status != 200:
                text = await resp.text()
                raise _status_error(resp.status, url, text[:200])
            return await self._read_refs(resp, url, with_token=False)

    async def _read_refs(
        self, resp: GuardedResponse, url: str, with_token: bool = True
    ) -> dict[str, str]:
        """Parse a pkt-line ref advertisement (protocol v1 format)."""
        reader = PktLineReader(resp.content)
        refs: dict[str, str] = {}

        # First line is a comment: # service=git-upload-pack
        first_pkt = await reader.read_pkt_line()
        if first_pkt and not first_pkt.startswith(b"#"):
            raise ProtocolError(f"unexpected first packet: {first_pkt!r}", url=url)

        # Flush packet
        await reader.read_pkt_line()

        # Now read refs
        # Format: <sha> <refname>\0<capabilities>
        while True:
            pkt = await reader.read_pkt_line()
            if pkt is None:
                break

            # Split on NUL to separate ref name from capabilities.
            ref_part: bytes
            if b"\0" in pkt:
                ref_part = pkt.split(b"\0", 1)[0]
            else:
                ref_part = pkt

            if b" " in ref_part:
                sha_bytes, ref_bytes = ref_part.split(b" ", 1)
                sha = sha_bytes.decode()
                ref = ref_bytes.decode().strip()

                # Skip capability[] entries, which are not refs.
                if not ref.startswith("capability[]="):
                    refs[ref] = sha

        return refs
