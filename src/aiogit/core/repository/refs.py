"""Revision name resolution over a local ``.git`` directory.

:func:`resolve_rev` turns what a person types (``HEAD``, ``main``, ``v1.0``,
``origin/main``, ``refs/tags/v1.0``, an abbreviated object id) into a full
object id, reading ``HEAD``, loose refs and ``packed-refs`` directly. An
annotated tag is followed to the object it points at, so the answer for a tag
name is a commit, as ``git rev-parse <tag>^{commit}`` would give.

Short names are tried in git's order: the name as given, then ``refs/<name>``,
``refs/tags/<name>``, ``refs/heads/<name>``, ``refs/remotes/<name>`` and
``refs/remotes/<name>/HEAD``. A ref wins over an abbreviated object id of the
same spelling.
"""

from __future__ import annotations

import re
from pathlib import Path

from ...errors import CommitNotFoundError
from .atomic import locked_write_bytes, ref_lock
from .boundedread import MAX_PACKED_REFS_BYTES, MAX_REF_FILE_BYTES, read_bounded_text
from .checkout import ObjectExtractor

_HEX_RE = re.compile(r"^[0-9a-f]+$")
_FULL_RE = re.compile(r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$")
_MIN_ABBREV = 4
_MAX_SYMREF_DEPTH = 10
_MAX_TAG_DEPTH = 20

# git's rev-parse rules, in order; "%s" is the name.
_DWIM_RULES = (
    "{}",
    "refs/{}",
    "refs/tags/{}",
    "refs/heads/{}",
    "refs/remotes/{}",
    "refs/remotes/{}/HEAD",
)


def _not_found(name: str, why: str, hint: str) -> CommitNotFoundError:
    return CommitNotFoundError(f"{why}: {name!r}. hint: {hint}")


def _safe_ref_name(ref: str) -> bool:
    if not ref or ref.startswith("/") or "\\" in ref or "\0" in ref:
        return False
    return ".." not in ref.split("/") and "" not in ref.split("/")


def _read_packed(git_dir: Path) -> dict[str, tuple[str, str | None]]:
    """``packed-refs`` as ``{ref: (oid, peeled_oid_or_None)}``.

    A file over 64 MiB raises :class:`CorruptDataError` unread.
    """
    try:
        text = read_bounded_text(git_dir / "packed-refs", MAX_PACKED_REFS_BYTES)
    except OSError:
        return {}
    out: dict[str, tuple[str, str | None]] = {}
    last: str | None = None
    for line in text.splitlines():
        if not line or line.startswith("#"):
            continue
        if line.startswith("^"):
            if last is not None and _FULL_RE.match(line[1:].strip()):
                out[last] = (out[last][0], line[1:].strip())
            continue
        oid, _, ref = line.partition(" ")
        ref = ref.strip()
        if ref and _FULL_RE.match(oid.strip()):
            out[ref] = (oid.strip(), None)
            last = ref
        else:
            last = None  # garbage: a "^" line after it must not attach to the entry before it
    return out


def _read_ref(
    git_dir: Path,
    ref: str,
    packed: dict[str, tuple[str, str | None]],
    depth: int = 0,
) -> tuple[str, str | None] | None:
    """Value of one ref (symbolic refs followed): ``(oid, peeled_or_None)``."""
    if depth > _MAX_SYMREF_DEPTH:
        raise _not_found(ref, "symbolic ref loop", "check the symbolic refs under .git")
    if ref != "HEAD" and not _safe_ref_name(ref):
        return None
    path = git_dir / ref
    try:
        loose = path.is_file()
    except OSError:  # before 3.14 an over-long name raises instead of answering False
        loose = False
    if loose:
        try:
            content = read_bounded_text(path, MAX_REF_FILE_BYTES).strip()
        except OSError:
            content = ""
        if content.startswith("ref:"):
            return _read_ref(git_dir, content[4:].strip(), packed, depth + 1)
        if _FULL_RE.match(content):
            return content, None
        return None
    return packed.get(ref)


def _unique_prefix(extractor: ObjectExtractor, prefix: str) -> list[str]:
    found: set[str] = set()
    loose = extractor.objects_dir / prefix[:2]
    if loose.is_dir() and len(prefix) >= 2:
        for entry in loose.iterdir():
            full = prefix[:2] + entry.name
            if full.startswith(prefix) and _FULL_RE.match(full):
                found.add(full)
    found.update(extractor.pack_oids_with_prefix(prefix))
    return sorted(found)


def list_refs(git_dir: str | Path, prefixes: tuple[str, ...] = ("refs/",)) -> dict[str, str]:
    """Every ref under ``prefixes`` as ``{name: oid}``, loose refs and ``packed-refs`` together.

    A loose ref wins over a packed one of the same name, as in git. Symbolic refs are followed; an entry that
    does not hold a full object id is left out. Nothing is peeled: the value is what the ref file says.
    """
    git_dir = Path(git_dir)
    packed = _read_packed(git_dir)
    found: dict[str, str] = {
        name: oid for name, (oid, _peeled) in packed.items() if name.startswith(prefixes)
    }
    for prefix in prefixes:
        root = git_dir / prefix.rstrip("/")
        if not root.is_dir():
            continue
        for path in sorted(root.rglob("*")):
            if not path.is_file():
                continue
            name = path.relative_to(git_dir).as_posix()
            if not name.startswith(prefixes) or not _safe_ref_name(name):
                continue
            try:
                value = _read_ref(git_dir, name, packed)
            except CommitNotFoundError:
                continue
            if value is not None:
                found[name] = value[0]
    return found


def delete_ref(git_dir: str | Path, name: str, *, keep_dir: str | None = None) -> bool:
    """Delete ref ``name`` (a full name under ``refs/``): its loose file and its ``packed-refs`` line.

    Directories the deletion leaves empty are removed, except ``refs/`` and its direct children (``refs/heads``,
    ``refs/tags``, ``refs/remotes``) and ``keep_dir`` (a directory such as ``refs/remotes/origin``). Returns
    whether the ref existed.
    A name that is not under ``refs/`` or could climb out of it is refused with ``ValueError``.
    """
    git_dir = Path(git_dir)
    if not name.startswith("refs/") or not _safe_ref_name(name):
        raise ValueError(f"not a ref name that can be deleted: {name!r}")
    existed = False
    path = git_dir / name
    packed_path = git_dir / "packed-refs"
    if name in _read_packed(git_dir):
        existed = True
        kept: list[bytes] = []
        skip_peel = False
        for line in packed_path.read_bytes().splitlines(keepends=True):
            text = line.decode("utf-8", errors="replace").rstrip("\r\n")
            if skip_peel and text.startswith("^"):
                continue
            skip_peel = False
            if text and not text.startswith(("#", "^")) and text.partition(" ")[2].strip() == name:
                skip_peel = True
                continue
            kept.append(line)
        # packed first, as git does: a crash between the two leaves the loose ref, which is still a whole ref
        locked_write_bytes(packed_path, b"".join(kept))
    if path.is_file():
        with ref_lock(path):
            path.unlink(missing_ok=True)
        existed = True
    parent = path.parent
    refs_root = git_dir / "refs"
    kept_dirs = {refs_root, *refs_root.iterdir()} if refs_root.is_dir() else {refs_root}
    if keep_dir:
        kept_dirs.add(git_dir / keep_dir)
    while parent not in kept_dirs and parent.is_dir() and parent.is_relative_to(refs_root):
        try:
            parent.rmdir()
        except OSError:
            break
        parent = parent.parent
    return existed


async def _peel(extractor: ObjectExtractor, oid: str, peeled: str | None) -> str:
    """Follow annotated tag objects from ``oid`` to the first non-tag."""
    for _ in range(_MAX_TAG_DEPTH):
        data = await extractor.extract_object(oid)
        if data is None:
            # Not held locally; packed-refs may still know the answer.
            return peeled or oid
        if not data.startswith(b"object "):
            return oid
        line = data.split(b"\n", 1)[0]
        oid = line[len(b"object ") :].decode("ascii", "replace").strip()
        if not _FULL_RE.match(oid):
            raise _not_found(oid[:80], "a tag names no object", "the tag object is corrupt")
    raise _not_found(oid, "tag chain too deep", "the tag object points at itself or loops")


async def resolve_rev(git_dir: str | Path, name: str) -> str:
    """Resolve ``name`` to a full object id, peeling annotated tags.

    ``name`` is ``HEAD``, a ref (``refs/heads/x``, ``x``, ``origin/x``, a tag),
    a full object id, or a unique abbreviated id of at least four hex digits.
    Raises :class:`CommitNotFoundError`, with a hint, for an unknown name, an
    ambiguous abbreviation, or an unborn ``HEAD``.
    """
    git_dir = Path(git_dir)
    extractor = ObjectExtractor(git_dir)
    packed = _read_packed(git_dir)

    if _FULL_RE.match(name):
        return await _peel(extractor, name, None)

    for rule in _DWIM_RULES:
        ref = rule.format(name)
        if ref != "HEAD" and not ref.startswith("refs/"):
            continue
        value = _read_ref(git_dir, ref, packed)
        if value is not None:
            return await _peel(extractor, value[0], value[1])

    if name == "HEAD":
        raise _not_found(
            name, "HEAD points at a branch with no commits", "make a commit, or name a tip"
        )

    if len(name) >= _MIN_ABBREV and _HEX_RE.match(name):
        matches = _unique_prefix(extractor, name)
        if len(matches) == 1:
            return await _peel(extractor, matches[0], None)
        if len(matches) > 1:
            shown = ", ".join(m[:12] for m in matches[:5])
            raise _not_found(
                name, "ambiguous abbreviated object id", f"matches {shown}; use more digits"
            )
    elif _HEX_RE.match(name):
        raise _not_found(
            name, "unknown revision", f"abbreviated ids need at least {_MIN_ABBREV} hex digits"
        )

    raise _not_found(
        name,
        "unknown revision",
        "use HEAD, a branch or tag name, a full ref such as refs/heads/main, or an object id",
    )


__all__ = ["list_refs", "resolve_rev"]
