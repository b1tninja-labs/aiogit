"""aiogit: async git over the wire protocols - no git subprocess."""

# Core - Git Protocol (Universal)
# Authentication
from .auth.credentials import (
    CredentialConfig,
    CredentialManager,
    CredentialSource,
    EnvVarSource,
    GhCliSource,
    KeyringSource,
    check_gh_available,
    get_auth_info,
    get_default_manager,
    get_token_for_url,
    resolve_github_token,
    resolve_token,
    resolve_token_for_url,
)
from .core.objects.pack import PackFile, PackIndex, PackObject
from .core.protocol.pkt_line import PktLineReader, PktLineResult, PktLineWriter
from .core.protocol.upload_pack import (
    FetchFileResult,
    FetchResult,
    GitProtocolV2Client,
    RemoteRef,
)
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
from .core.protocol.bundle import (
    Bundle,
    BundleInfo,
    BundleList,
    fetch_bundle,
    fetch_bundle_list,
    list_bundles,
    parse_bundle,
    parse_bundle_file,
)
from .core.repository.bundle_apply import (
    BundlePrerequisiteError,
    apply_bundle,
    clone_with_bundle,
)
from .core.transport.http import GitHTTPClient
from .log import Commit, rev_list
from .core.repository.refs import resolve_rev

# Errors
from .errors import (
    AiogitError,
    CommitNotFoundError,
    ConfigurationError,
    ConnectionError_,
    CorruptDataError,
    EmptyPackError,
    FetchError,
    FilterNotSupportedError,
    LocalRepositoryError,
    NotARepositoryError,
    ObjectNotFoundError,
    ProtocolError,
    RepositoryNotFound,
    ServerError,
    ServerSideError,
    SizeLimitError,
    ThinPackError,
    TimeoutError_,
    TransportError,
    UnsupportedSchemeError,
    WorktreeConflictError,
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

__version__ = "0.3.0"

__all__ = [
    "Bundle",
    "BundleInfo",
    "BundleList",
    "BundlePrerequisiteError",
    "apply_bundle",
    "clone_with_bundle",
    "fetch_bundle",
    "fetch_bundle_list",
    "list_bundles",
    "parse_bundle",
    "parse_bundle_file",
    "PHASE_CHECKOUT",
    "PHASE_DISCOVER",
    "PHASE_DONE",
    "PHASE_FETCH",
    "PHASE_FILL",
    # Errors
    "AiogitError",
    "CommitNotFoundError",
    "ConfigurationError",
    "ConnectionError_",
    "CorruptDataError",
    "CredentialConfig",
    # Authentication
    "CredentialManager",
    "CredentialSource",
    "EmptyPackError",
    "EnvVarSource",
    "FetchError",
    "FilterNotSupportedError",
    "FetchFileResult",
    "FetchResult",
    "GhCliSource",
    "GitHTTPClient",
    # Protocol plumbing
    "GitProtocolV2Client",
    "RemoteRef",
    "KeyringSource",
    "NativeGitResult",
    "NativePackStore",
    "LocalRepositoryError",
    "NotARepositoryError",
    # Objects
    "ObjectExtractor",
    "ObjectNotFoundError",
    "PackFile",
    "PackIndex",
    "PackObject",
    "PktLineReader",
    "PktLineResult",
    "PktLineWriter",
    # Progress
    "Progress",
    "ProgressCallback",
    "ProgressTracker",
    "ProtocolError",
    "RepositoryNotFound",
    "ServerError",
    "ServerSideError",
    "SizeLimitError",
    "ThinPackError",
    "TimeoutError_",
    "TransportError",
    "TreeEntry",
    "UnsupportedSchemeError",
    "WorktreeConflictError",
    "WorkingDirectoryChecker",
    "blobless_clone",
    "build_pack_index",
    "check_gh_available",
    "checkout",
    "checkout_or_raise",
    # Clone / fetch
    "clone",
    "clone_or_raise",
    "fetch",
    "fetch_or_raise",
    "fetch_pack",
    "fetch_pack_set",
    "get_auth_info",
    "get_default_manager",
    "get_token_for_url",
    # Ref discovery
    "ls_remote",
    "ls_remote_or_raise",
    "missing_delta_bases",
    "pack_checksum",
    "parallel_clone",
    "parallel_ls_remote",
    # Backward compatibility (deprecated)
    "resolve_github_token",
    "resolve_token",
    "resolve_token_for_url",
    "shallow_clone",
    "translate",
    "write_index",
    "Commit",
    "rev_list",
    "resolve_rev",
]
