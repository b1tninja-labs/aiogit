"""aiogit: async git over the wire protocols - no git subprocess."""

from .checkout import (
    ObjectExtractor,
    TreeEntry,
    WorkingDirectoryChecker,
    write_index,
)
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
from .fetch import (
    NativePackStore,
    build_pack_index,
    fetch_pack,
    fetch_pack_set,
    missing_delta_bases,
    pack_checksum,
)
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
from .pack import PackFile, PackIndex, PackObject
from .pkt_line import PktLineReader, PktLineResult, PktLineWriter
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
from .protocol_v2 import FetchResult, GitProtocolV2Client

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
]