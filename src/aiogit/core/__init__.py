"""Core git protocol implementation.

This package implements the git wire protocols independently of any
platform-specific features. It works with any git server (GitHub, GitLab,
Gitea, self-hosted).

Layers:
- transport: HTTP, SSH, git:// transports
- protocol: pkt-line, upload-pack, receive-pack
- objects: pack files, loose objects, index
- repository: clone, fetch, checkout, refs
"""
