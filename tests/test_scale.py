"""Scale properties: what must hold when a pack or an index is large, checked on small synthetic data."""

from __future__ import annotations

import hashlib
from pathlib import Path

from aiogit.core.objects.pack import PackIndex
from aiogit.core.repository.fetch import _encode_idx


def _row(i: int, offset: int) -> tuple[bytes, int, int]:
    return hashlib.sha1(b"%d" % i).digest(), i, offset


def test_an_index_writer_puts_every_offset_from_2_gib_up_in_the_large_table(tmp_path: Path) -> None:
    # 2**33 has bit 31 clear, so testing that bit (instead of the value) tried to pack it into 4 bytes and crashed
    offsets = [12, 2**31 - 1, 2**31, 2**32 - 1, 2**32, 2**33, 2**33 + 2**31, 2**40]
    rows = sorted(_row(i, off) for i, off in enumerate(offsets))
    path = tmp_path / "pack-x.idx"
    path.write_bytes(_encode_idx(rows, b"\0" * 40))
    index = PackIndex(path, "sha1")
    assert [(bytes.fromhex(o), index.get_offset(o)) for o in index.oids] == [
        (name, off) for name, _crc, off in rows
    ]
    assert index.large_offsets == [off for _name, _crc, off in rows if off >= 2**31]
