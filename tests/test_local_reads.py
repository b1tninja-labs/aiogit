"""The local files that were still read without a limit: ``.git/config``, ``.git/index``, the repository's own
packs and loose objects, and ``clone-many``'s URL file. Over a limit is :class:`CorruptDataError`, and nothing
past the limit is read or inflated.
"""

from __future__ import annotations

import hashlib
import io
import pathlib
import struct
import zlib

import pytest
from packfab import pack_of
from test_bundle_apply import _bundle, _entry, _git_dir, _oid, _pack

from aiogit import SizeLimitError, apply_bundle, cli, parse_bundle
from aiogit.core.objects.format import read_object_format
from aiogit.core.repository import bundle_apply, checkout
from aiogit.core.repository.checkout import ObjectExtractor, read_index
from aiogit.errors import CorruptDataError


def _put_pack(git_dir: pathlib.Path, data: bytes, name: str = "pack-1") -> None:
    pack_dir = git_dir / "objects" / "pack"
    (pack_dir / f"{name}.pack").write_bytes(data)
    (pack_dir / f"{name}.idx").write_bytes(b"")


async def _run(*argv: str) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    return await cli.run(list(argv), out, err), out.getvalue(), err.getvalue()


# --------------------------------------------------------------------------
# .git/config
# --------------------------------------------------------------------------


def test_a_config_over_its_limit_is_corrupt_not_read(tmp_path: pathlib.Path) -> None:
    git_dir = _git_dir(tmp_path)
    (git_dir / "config").write_bytes(b"#" * (16 * 1024**2 + 1))
    with pytest.raises(CorruptDataError, match="config"):
        read_object_format(git_dir)
    (git_dir / "config").write_bytes(b"[extensions]\n\tobjectformat = sha256\n")
    assert read_object_format(git_dir) == "sha256"
    (git_dir / "config").unlink()
    assert read_object_format(git_dir) == "sha1"


# --------------------------------------------------------------------------
# .git/index
# --------------------------------------------------------------------------


def _index(count: int, body: bytes = b"") -> bytes:
    data = b"DIRC" + struct.pack(">II", 2, count) + body
    return data + hashlib.sha1(data).digest()


def _entries(names: list[str]) -> bytes:
    body = b""
    for name in names:
        raw = name.encode()
        entry = bytes(24) + struct.pack(">I", 0o100644) + bytes(12) + bytes.fromhex("8" * 40)
        entry += struct.pack(">H", len(raw)) + raw + b"\0"
        body += entry + bytes(-len(entry) % 8)
    return body


def test_an_index_over_its_size_or_entry_limit_is_corrupt(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    git_dir = _git_dir(tmp_path)
    (git_dir / "index").write_bytes(_index(3, _entries(["a", "b", "c"])))
    assert sorted(read_index(git_dir) or {}) == ["a", "b", "c"]
    monkeypatch.setattr(checkout, "MAX_INDEX_ENTRIES", 2)
    with pytest.raises(CorruptDataError, match="claims 3 entries"):
        read_index(git_dir)
    monkeypatch.undo()
    (git_dir / "index").write_bytes(_index(10_000_001))
    assert read_index(git_dir) is None, "a count the file cannot hold is a truncated index"
    (git_dir / "index").write_bytes(_index(0))
    assert read_index(git_dir) == {}
    monkeypatch.setattr(checkout, "MAX_INDEX_BYTES", 20)
    with pytest.raises(CorruptDataError, match=r"\.git/index"):
        read_index(git_dir)


def test_a_missing_or_unreadable_index_is_still_none(tmp_path: pathlib.Path) -> None:
    git_dir = _git_dir(tmp_path)
    assert read_index(git_dir) is None
    (git_dir / "index").write_bytes(b"garbage")
    assert read_index(git_dir) is None


# --------------------------------------------------------------------------
# the repository's own packs and loose objects
# --------------------------------------------------------------------------


async def test_an_extractor_refuses_a_pack_entry_that_lies_about_its_size(
    tmp_path: pathlib.Path,
) -> None:
    git_dir = _git_dir(tmp_path)
    _put_pack(git_dir, _pack([_entry(3, 10**12, b"tiny")]))
    with pytest.raises(CorruptDataError, match="declares"):
        await ObjectExtractor(git_dir).list_objects()


async def test_an_extractor_takes_a_cap_and_has_none_by_default(tmp_path: pathlib.Path) -> None:
    git_dir = _git_dir(tmp_path)
    blobs = [("blob", b"x" * 1000), ("blob", b"y" * 1000)]
    _put_pack(git_dir, pack_of(blobs))
    assert len(await ObjectExtractor(git_dir).list_objects()) == 2
    assert ObjectExtractor(git_dir).max_inflated_bytes is None
    with pytest.raises(SizeLimitError):
        await ObjectExtractor(git_dir, max_inflated_bytes=1500).list_objects()


async def test_an_extractor_refuses_a_loose_object_that_lies_about_its_size(
    tmp_path: pathlib.Path,
) -> None:
    git_dir = _git_dir(tmp_path)
    oid = "ab" + "c" * 38
    path = git_dir / "objects" / "ab" / ("c" * 38)
    path.parent.mkdir()
    path.write_bytes(zlib.compress(b"blob 1000000000000\0tiny"))
    with pytest.raises(CorruptDataError, match="declares"):
        await ObjectExtractor(git_dir).extract_object(oid)
    path.write_bytes(zlib.compress(b"blob 4\0tiny"))
    assert await ObjectExtractor(git_dir).extract_object(oid) == b"tiny"
    with pytest.raises(SizeLimitError):
        await ObjectExtractor(git_dir, max_inflated_bytes=3).extract_object(oid)


def test_the_bundle_installer_refuses_a_loose_base_that_lies_about_its_size(
    tmp_path: pathlib.Path,
) -> None:
    git_dir = _git_dir(tmp_path)
    base = b"0123456789" * 3
    raw = b"blob 1000000000000\0tiny"
    base_oid = hashlib.sha1(b"blob " + str(len(base)).encode() + b"\0" + base).hexdigest()
    path = git_dir / "objects" / base_oid[:2] / base_oid[2:]
    path.parent.mkdir()
    path.write_bytes(zlib.compress(raw))
    delta = bytes([len(base), len(base) + 4, 0x90, len(base), 4]) + b"more"
    pack = _pack([_entry(7, len(delta), delta, prefix=bytes.fromhex(base_oid))])
    bundle = _bundle({"refs/heads/main": _oid(b"blob", base + b"more")}, pack, [base_oid])
    with pytest.raises(CorruptDataError, match="declares"):
        apply_bundle(git_dir, parse_bundle(bundle))
    assert not list((git_dir / "objects" / "pack").iterdir())


def test_read_loose_keeps_answering_none_for_what_is_not_an_object(tmp_path: pathlib.Path) -> None:
    git_dir = _git_dir(tmp_path)
    objects = git_dir / "objects"
    oid = "dd" + "e" * 38
    assert bundle_apply._read_loose(objects, oid) is None
    path = objects / "dd" / ("e" * 38)
    path.parent.mkdir()
    for raw in (b"not zlib", zlib.compress(b"blob x\0body"), zlib.compress(b"tag 4\0abcd")[:-3]):
        path.write_bytes(raw)
        assert bundle_apply._read_loose(objects, oid) is None
    path.write_bytes(zlib.compress(b"blob 4\0abcd"))
    assert bundle_apply._read_loose(objects, oid) == (3, b"abcd")
    path.write_bytes(zlib.compress(b"blob 2\0abcd"))
    assert bundle_apply._read_loose(objects, oid) is None, (
        "a body past its declared size is unusable"
    )


# --------------------------------------------------------------------------
# clone-many's URL file
# --------------------------------------------------------------------------


async def test_a_url_file_over_its_size_or_line_limit_is_refused(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    urls = tmp_path / "u.txt"
    urls.write_text("http://x/a.git\nhttp://x/b.git\nhttp://x/c.git\n", encoding="utf-8")
    dest = str(tmp_path / "d")
    monkeypatch.setattr(cli, "MAX_URL_FILE_URLS", 2)
    code, _, err = await _run("clone-many", str(urls), "--dest", dest)
    assert code != 0
    assert "more than the 2 URLs" in err
    monkeypatch.setattr(cli, "MAX_URL_FILE_URLS", 100_000)
    monkeypatch.setattr(cli, "MAX_URL_FILE_BYTES", 10)
    code, _, err = await _run("clone-many", str(urls), "--dest", dest)
    assert code != 0 and "u.txt" in err and "10 bytes" in err
