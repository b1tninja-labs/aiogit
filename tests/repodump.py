"""What a repository holds, as plain data, so two ways of making it can be compared.

``dump`` reads refs, every object (packed or loose, by name, as type and body) and the working tree. It does not look
at how objects are stored: a blob that is loose in one repository and in a pack in the other is the same blob.
"""

from __future__ import annotations

import shutil
import subprocess
import zlib
from pathlib import Path

from aiogit.core.objects.format import read_object_format
from aiogit.core.objects.pack import PackIndex
from aiogit.core.repository.packstore import PackStore


def refs(git_dir: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    for path in sorted((git_dir / "refs").rglob("*")):
        if path.is_file():
            out[path.relative_to(git_dir).as_posix()] = path.read_text().strip()
    for name in ("HEAD", "shallow", "FETCH_HEAD"):
        if (git_dir / name).is_file():
            out[name] = (git_dir / name).read_text()
    return out


def objects(git_dir: Path) -> dict[str, tuple[int, bytes]]:
    """Every object of the repository: hex name -> (type number, body)."""
    objects_dir = git_dir / "objects"
    found: dict[str, tuple[int, bytes]] = {}
    algo = read_object_format(git_dir)
    store = PackStore(objects_dir / "pack", algo)
    for idx in sorted((objects_dir / "pack").glob("pack-*.idx")):
        for oid in PackIndex(idx, algo).oids:
            read = store.read(oid)
            assert read is not None, oid
            found[oid] = read
    store.close()
    kinds = {b"commit": 1, b"tree": 2, b"blob": 3, b"tag": 4}
    for directory in objects_dir.iterdir():
        if len(directory.name) != 2:
            continue
        for path in directory.iterdir():
            raw = zlib.decompress(path.read_bytes())
            head, _, body = raw.partition(b"\0")
            found[directory.name + path.name] = (kinds[head.split()[0]], body)
    return found


def worktree(dest: Path) -> dict[str, bytes]:
    return {
        p.relative_to(dest).as_posix(): p.read_bytes()
        for p in sorted(dest.rglob("*"))
        if p.is_file() and ".git" not in p.relative_to(dest).parts
    }


def dump(dest: Path) -> dict[str, object]:
    git_dir = dest / ".git"
    return {"refs": refs(git_dir), "objects": objects(git_dir), "worktree": worktree(dest)}


def pack_leftovers(git_dir: Path) -> list[str]:
    """Names in the pack directory that are not a finished ``pack-*.pack`` / ``.idx`` pair."""
    pack_dir = git_dir / "objects" / "pack"
    names = {p.name for p in pack_dir.iterdir()}
    odd = sorted(n for n in names if not (n.startswith("pack-") and n.endswith((".pack", ".idx"))))
    for n in names:
        if n.startswith("pack-") and n.endswith(".pack") and n[:-5] + ".idx" not in names:
            odd.append(n)
    return odd


def fsck(git_dir: Path) -> None:
    """``git fsck --full`` accepts the repository (nothing is checked when git is not installed)."""
    if shutil.which("git") is None:
        return
    out = subprocess.run(
        ["git", f"--git-dir={git_dir}", "fsck", "--full"], capture_output=True, text=True
    )
    assert out.returncode == 0, out.stdout + out.stderr
