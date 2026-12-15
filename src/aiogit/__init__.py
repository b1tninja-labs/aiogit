"""aiogit: async git over the wire protocols - no git subprocess."""

# Core - Git Protocol (Universal)
from .core.repository.checkout import (
    ObjectExtractor,
    TreeEntry,
    WorkingDirectoryChecker,
    write_index,
)
from .core.repository.fetch import (
    NativePackStore,
    build_pack_index,
    fetch_pack,
    fetch_pack_set,
    missing_delta_bases,
    pack_checksum,
)
from .core.objects.pack import PackFile, PackIndex, PackObject
from .core.protocol.pkt_line import PktLineReader, PktLineResult, PktLineWriter
from .core.protocol.upload_pack import FetchResult, GitProtocolV2Client
from .core.transport.http import GitHTTPClient

# Errors
from .errors import (
    AiogitError,
    CommitNotFoundError,
    ConfigurationError,
    ConnectionError_,
    CorruptDataError,
    EmptyPackError,
    FetchError,
    NotARepositoryError,
    ObjectNotFoundError,
    ProtocolError,
    RepositoryNotFound,
    ServerError,
    ServerSideError,
    ThinPackError,
    TimeoutError_,
    TransportError,
    UnsupportedSchemeError,
    translate,
)

# High-Level API
from .ops import (
    NativeGitResult,
    blobless_clone,
    checkout,
    checkout_or_raise,
    clone,
    clone_or_raise,
    fetch,
    fetch_or_raise,
    ls_remote,
    ls_remote_or_raise,
    parallel_clone,
    parallel_ls_remote,
    shallow_clone,
)
from .progress import (
    PHASE_CHECKOUT,
    PHASE_DISCOVER,
    PHASE_DONE,
    PHASE_FETCH,
    PHASE_FILL,
    Progress,
    ProgressCallback,
    ProgressTracker,
)

# Authentication
from .auth.credentials import (
    CredentialConfig,
    CredentialManager,
    CredentialSource,
    EnvVarSource,
    GhCliSource,
    KeyringSource,
    get_auth_info,
    check_gh_available,
    get_default_manager,
    get_token_for_url,
    resolve_github_token,
    resolve_token,
    resolve_token_for_url,
)

__version__ = "0.2.0"

__all__ = [
    # Ref discovery
    "ls_remote",
    "ls_remote_or_raise",
    "parallel_ls_remote",
    # Clone / fetch
    "clone",
    "clone_or_raise",
    "fetch",
    "fetch_or_raise",
    "shallow_clone",
    "blobless_clone",
    "checkout",
    "checkout_or_raise",
    "parallel_clone",
    "fetch_pack",
    "fetch_pack_set",
    "missing_delta_bases",
    "NativeGitResult",
    # Errors
    "AiogitError",
    "ConfigurationError",
    "UnsupportedSchemeError",
    "TransportError",
    "ConnectionError_",
    "TimeoutError_",
    "ProtocolError",
    "ServerError",
    "RepositoryNotFound",
    "FetchError",
    "EmptyPackError",
    "ThinPackError",
    "ServerSideError",
    "ObjectNotFoundError",
    "CommitNotFoundError",
    "NotARepositoryError",
    "CorruptDataError",
    "translate",
    # Progress
    "Progress",
    "ProgressCallback",
    "ProgressTracker",
    "PHASE_DISCOVER",
    "PHASE_FETCH",
    "PHASE_FILL",
    "PHASE_CHECKOUT",
    "PHASE_DONE",
    # Protocol plumbing
    "GitProtocolV2Client",
    "GitHTTPClient",
    "FetchResult",
    "NativePackStore",
    "build_pack_index",
    "PktLineReader",
    "PktLineResult",
    "PktLineWriter",
    # Objects
    "ObjectExtractor",
    "TreeEntry",
    "WorkingDirectoryChecker",
    "write_index",
    "pack_checksum",
    "PackFile",
    "PackIndex",
    "PackObject",
    # Authentication
    "CredentialManager",
    "CredentialConfig",
    "CredentialSource",
    "EnvVarSource",
    "GhCliSource",
    "KeyringSource",
    "resolve_token",
    "resolve_token_for_url",
    "get_default_manager",
    # Backward compatibility (deprecated)
    "resolve_github_token",
    "get_token_for_url",
    "check_gh_available",
    "get_auth_info",
]
