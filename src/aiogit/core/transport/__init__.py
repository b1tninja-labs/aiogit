"""Transport layer for git protocols.

Handles communication with git servers over different transports:
- HTTP/HTTPS: git smart HTTP protocol
- SSH: git over SSH (future, via aiossh)
- git://: native git protocol (future)
"""
