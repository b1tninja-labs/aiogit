"""aiogit: Custom async git implementation using native protocols."""

from .async_git import (
    GitOperation,
    blobless_clone,
    cleanup_temp_dirs,
    fetch_updates,
    inspect_repo,
    ls_remote,
    parallel_ls_remote,
    parallel_shallow_clone,
    shallow_clone,
)
from .native_ops import (
    NativeGitResult,
    native_blobless_clone,
    native_clone,
    native_fetch,
    native_ls_remote,
    native_shallow_clone,
    parallel_native_ls_remote,
)

__version__ = "0.1.0"

__all__ = [
    # Legacy subprocess-based API
    "GitOperation",
    "blobless_clone",
    "cleanup_temp_dirs",
    "fetch_updates",
    "inspect_repo",
    "ls_remote",
    "parallel_ls_remote",
    "parallel_shallow_clone",
    "shallow_clone",
    # Native protocol API (no subprocess)
    "NativeGitResult",
    "native_blobless_clone",
    "native_clone",
    "native_fetch",
    "native_ls_remote",
    "native_shallow_clone",
    "parallel_native_ls_remote",
]