"""Test pack file parser."""

import pytest
from pathlib import Path
from aiogit.pack import PackFile, PackIndex


def test_pack_index_parsing():
    """Test parsing a pack index file."""
    # This test requires a real pack file
    # Skip if no test data available
    test_data = Path(__file__).parent / "data" / "test.pack"
    if not test_data.exists():
        pytest.skip("Test pack file not available")

    idx_file = test_data.with_suffix('.idx')
    index = PackIndex(idx_file)

    assert len(index) > 0
    assert len(index.oids) == len(index)
    assert len(index.fanout) == 256


def test_pack_file_parsing():
    """Test parsing a pack file."""
    test_data = Path(__file__).parent / "data" / "test.pack"
    if not test_data.exists():
        pytest.skip("Test pack file not available")

    pack = PackFile(test_data)

    assert pack.version == 2
    assert pack.num_objects > 0
    assert pack._data[:4] == b'PACK'