"""Tests for git object extraction and checkout."""

import tempfile
from pathlib import Path

import pytest

from aiogit.core.repository.checkout import ObjectExtractor, WorkingDirectoryChecker


@pytest.mark.asyncio
async def test_object_extractor_init():
    """Test ObjectExtractor initialization."""
    with tempfile.TemporaryDirectory() as tmpdir:
        git_dir = Path(tmpdir) / ".git"
        git_dir.mkdir()

        extractor = ObjectExtractor(git_dir)
        assert extractor.git_dir == git_dir
        assert extractor.objects_dir == git_dir / "objects"
        assert extractor.pack_dir == git_dir / "objects" / "pack"


@pytest.mark.asyncio
async def test_working_directory_checker_init():
    """Test WorkingDirectoryChecker initialization."""
    with tempfile.TemporaryDirectory() as tmpdir:
        git_dir = Path(tmpdir) / ".git"
        git_dir.mkdir()

        checker = WorkingDirectoryChecker(git_dir)
        assert checker.git_dir == git_dir
        assert checker.repo_root == git_dir.parent


@pytest.mark.asyncio
async def test_working_directory_checker_get_current_commit():
    """Test getting current commit from HEAD."""
    with tempfile.TemporaryDirectory() as tmpdir:
        git_dir = Path(tmpdir) / ".git"
        git_dir.mkdir()

        # Create HEAD file with direct OID
        head_file = git_dir / "HEAD"
        test_oid = "abc123def456"
        head_file.write_text(f"{test_oid}\n")

        checker = WorkingDirectoryChecker(git_dir)
        commit = await checker.get_current_commit()
        assert commit == test_oid


@pytest.mark.asyncio
async def test_working_directory_checker_get_current_commit_ref():
    """Test getting current commit from HEAD with ref."""
    with tempfile.TemporaryDirectory() as tmpdir:
        git_dir = Path(tmpdir) / ".git"
        git_dir.mkdir()

        # Create HEAD file with ref
        head_file = git_dir / "HEAD"
        head_file.write_text("ref: refs/heads/master\n")

        # Create the ref file
        refs_dir = git_dir / "refs" / "heads"
        refs_dir.mkdir(parents=True)
        test_oid = "def456abc123"
        ref_file = refs_dir / "master"
        ref_file.write_text(f"{test_oid}\n")

        checker = WorkingDirectoryChecker(git_dir)
        commit = await checker.get_current_commit()
        assert commit == test_oid


@pytest.mark.asyncio
async def test_working_directory_checker_set_current_commit():
    """Test setting current commit in HEAD."""
    with tempfile.TemporaryDirectory() as tmpdir:
        git_dir = Path(tmpdir) / ".git"
        git_dir.mkdir()

        checker = WorkingDirectoryChecker(git_dir)
        test_oid = "abc123def456"

        await checker.set_current_commit(test_oid)

        head_file = git_dir / "HEAD"
        assert head_file.exists()
        assert head_file.read_text().strip() == test_oid


@pytest.mark.asyncio
async def test_parse_commit():
    """Test parsing commit object."""
    with tempfile.TemporaryDirectory() as tmpdir:
        git_dir = Path(tmpdir) / ".git"
        git_dir.mkdir()

        extractor = ObjectExtractor(git_dir)

        # Create a simple commit object
        tree_oid = "abc123def456789"
        commit_data = f"""tree {tree_oid}
author Test User <test@example.com> 1234567890 +0000
committer Test User <test@example.com> 1234567890 +0000

Test commit
"""

        parsed_tree = extractor.parse_commit(commit_data.encode())
        assert parsed_tree == tree_oid


@pytest.mark.asyncio
async def test_parse_tree():
    """Test parsing tree object."""
    with tempfile.TemporaryDirectory() as tmpdir:
        git_dir = Path(tmpdir) / ".git"
        git_dir.mkdir()

        extractor = ObjectExtractor(git_dir)

        # Create a simple tree object with two files
        # Format: <mode> <name>\0<20-byte binary SHA-1>

        # File 1: README.md (mode 100644)
        file1_sha = bytes.fromhex("abc123def4567890000000000000000000000000")  # 20 bytes
        file1_entry = b"100644 README.md" + b"\0" + file1_sha

        # File 2: src (mode 040000 - directory)
        file2_sha = bytes.fromhex("def456abc1237890000000000000000000000000")  # 20 bytes
        file2_entry = b"040000 src" + b"\0" + file2_sha

        tree_data = file1_entry + file2_entry

        entries = extractor.parse_tree(tree_data)

        # parse_tree returns a list of TreeEntry objects
        entry_names = [e.name for e in entries]
        assert "README.md" in entry_names
        assert "src" in entry_names

        # Check the modes
        readme_entry = next(e for e in entries if e.name == "README.md")
        src_entry = next(e for e in entries if e.name == "src")
        assert readme_entry.mode == 0o100644
        assert src_entry.mode == 0o040000
