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

__version__ = "0.1.0"

__all__ = [
    "GitOperation",
    "blobless_clone",
    "cleanup_temp_dirs",
    "fetch_updates",
    "inspect_repo",
    "ls_remote",
    "parallel_ls_remote",
    "parallel_shallow_clone",
    "shallow_clone",
]