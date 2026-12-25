"""The objects in a repository's packs, read one at a time through each pack's index.

:class:`~aiogit.core.repository.fetch.ObjectSet` resolves every entry of every pack and holds every object: the
right thing for indexing a pack that has just arrived, where each object has to be hashed anyway, and the wrong
thing for reading a commit out of a repository that holds a million objects. :class:`PackStore` goes the other way.
It looks a name up in the ``.idx`` (fan-out table and binary search), maps the ``.pack`` while it reads, inflates
that entry and the chain of deltas it hangs from, and keeps only a bounded cache of the objects it just rebuilt.

It trusts nothing it cannot check: a rebuilt object is hashed and must be the object that was asked for. Whenever the
indexes cannot be used (an unreadable ``.idx``) or a read does not check out (:class:`StoreFallback`), the caller
reads the packs the old way, whole, so what a damaged repository answers does not depend on which path read it.
"""

from __future__ import annotations

from collections import OrderedDict
from collections.abc import Iterator
from pathlib import Path

from ...errors import CorruptDataError
from ..objects.format import DEFAULT_FORMAT, hash_object
from ..objects.pack import _OBJ_OFS_DELTA, _TYPE_NAMES, MappedPack, PackIndex, read_entry
from .fetch import _apply_delta

__all__ = ["PackStore", "StoreFallback"]

# Objects rebuilt while resolving delta chains are kept, newest last, until they total this many bytes; an object
# larger than this is not kept. A cache of what was just read, not a limit on what may be read.
_CACHE_BYTES = 64 * 1024**2


class StoreFallback(Exception):
    """A pack read that cannot be trusted: read the packs whole instead."""


class _Pack:
    def __init__(self, path: Path, index: PackIndex) -> None:
        self.path = path
        self.index = index
        self.mapped = MappedPack(path)
        self.kept = False  # whether this store holds the map open for the duration of a hold()


class PackStore:
    """Read objects out of ``pack_dir``'s packs lazily; see the module docstring.

    ``max_inflated_bytes`` bounds one entry's declared size and one rebuilt object (:class:`SizeLimitError`);
    ``None`` lifts it. The packs of a repository this library cloned may hold tens of gigabytes, so it is off by
    default, and the store never reads a pack whole.
    """

    def __init__(
        self,
        pack_dir: Path,
        algo: str = DEFAULT_FORMAT,
        *,
        max_inflated_bytes: int | None = None,
    ) -> None:
        self.pack_dir = pack_dir
        self.algo = algo
        self.max_inflated_bytes = max_inflated_bytes
        self._packs: list[_Pack] | None = None
        self._cache: OrderedDict[tuple[int, int], tuple[int, bytes]] = OrderedDict()
        self._cached_bytes = 0
        self._holds = 0

    # ------------------------------------------------------------------
    # the packs
    # ------------------------------------------------------------------

    def packs(self) -> list[_Pack] | None:
        """The packs that have an index, or ``None`` when any index cannot be read (then use none of them)."""
        if self._packs is not None:
            return self._packs
        found: list[_Pack] = []
        for pack_file in sorted(self.pack_dir.glob("pack-*.pack")):
            idx_file = pack_file.with_suffix(".idx")
            if not idx_file.exists():
                continue
            try:
                found.append(_Pack(pack_file, PackIndex(idx_file, self.algo)))
            except (CorruptDataError, OSError):
                # a pack this store cannot look into is a pack it cannot answer for
                self._packs = None
                return None
        self._packs = found
        return found

    @property
    def usable(self) -> bool:
        return self.packs() is not None

    def find(self, oid: str) -> tuple[int, int] | None:
        """``(pack number, offset)`` of ``oid``, the first pack that holds it, or ``None``."""
        packs = self.packs() or []
        for number, pack in enumerate(packs):
            offset = pack.index.get_offset(oid)
            if offset is not None:
                return number, offset
        return None

    def count(self) -> int:
        """The number of distinct names across the indexes."""
        packs = sorted(self.packs() or [], key=lambda pack: len(pack.index), reverse=True)
        total = 0
        for number, pack in enumerate(packs):
            if number == 0:
                total += len(pack.index)
                continue
            earlier = [other.index for other in packs[:number]]
            total += sum(1 for name in pack.index.oids if not any(name in idx for idx in earlier))
        return total

    def oids_with_prefix(self, prefix: str) -> Iterator[str]:
        """The names in the indexes that start with ``prefix`` (lowercase hex)."""
        for pack in self.packs() or []:
            index = pack.index
            if len(prefix) >= 2:
                try:
                    first = int(prefix[:2], 16)
                except ValueError:
                    return
                low = index.fanout[first - 1] if first else 0
                high = index.fanout[first]
                names: Iterator[str] = (index.oids[i] for i in range(low, high))
            else:
                names = iter(index.oids)
            for name in names:
                if name.startswith(prefix):
                    yield name

    # ------------------------------------------------------------------
    # holding the maps open
    # ------------------------------------------------------------------

    def hold(self) -> None:
        """Keep every pack this store reads mapped until the matching :meth:`release`."""
        self._holds += 1

    def release(self) -> None:
        self._holds -= 1
        if self._holds <= 0:
            self._holds = 0
            for pack in self._packs or ():
                if pack.kept:
                    pack.kept = False
                    pack.mapped.close()

    def close(self) -> None:
        """Unmap every pack and forget what was cached."""
        self._holds = 0
        for pack in self._packs or ():
            pack.kept = False
            pack.mapped.close()
        self._cache.clear()
        self._cached_bytes = 0

    # ------------------------------------------------------------------
    # reading
    # ------------------------------------------------------------------

    def read(self, oid: str) -> tuple[int, bytes] | None:
        """``(type, body)`` of ``oid``, or ``None`` when no pack names it.

        :class:`StoreFallback` when the indexes cannot be used or what was read is not ``oid``;
        :class:`SizeLimitError` past ``max_inflated_bytes``.
        """
        if self.packs() is None:
            raise StoreFallback("a pack index cannot be read")
        where = self.find(oid)
        if where is None:
            return None
        self.hold()  # one map of each pack for the whole chain, not one per entry
        try:
            kind, body = self._resolve(*where)
        except CorruptDataError as exc:
            raise StoreFallback(str(exc)) from exc
        finally:
            self.release()
        if hash_object(self.algo, _TYPE_NAMES[kind], body).hex() != oid:
            raise StoreFallback(f"the entry the index gives for {oid} is another object")
        return kind, body

    def _resolve(self, number: int, offset: int) -> tuple[int, bytes]:
        packs = self._packs or []
        cap = self.max_inflated_bytes
        chain: list[
            tuple[int, int, bytes]
        ] = []  # (pack, offset, delta), nearest the wanted object first
        seen: set[tuple[int, int]] = set()
        while True:
            key = (number, offset)
            cached = self._cache.get(key)
            if cached is not None:
                self._cache.move_to_end(key)
                kind, body = cached
                break
            if key in seen:
                raise CorruptDataError("a chain of deltas loops back on itself")
            seen.add(key)
            pack = packs[number]
            with self._data(pack) as data:
                entry = read_entry(data, offset, self.algo, max_size=cap)
                if entry.obj_type in _TYPE_NAMES:
                    kind, body = entry.obj_type, entry.data
                    self._remember(key, kind, body)
                    break
                if entry.obj_type == _OBJ_OFS_DELTA:
                    base = entry.base_offset
                    if base is None or base < 12 or base >= offset:
                        raise CorruptDataError(
                            f"the delta at offset {offset} names a base that is not before it"
                        )
                    chain.append((number, offset, entry.data))
                    offset = base
                    continue
                if entry.base_oid is None:
                    raise CorruptDataError(f"the entry at offset {offset} has an unknown type")
                chain.append((number, offset, entry.data))
            where = self.find(entry.base_oid.hex())
            if where is None:
                raise StoreFallback("a delta's base is in no pack (a thin pack)")
            number, offset = where
        for at_pack, at_offset, delta in reversed(chain):
            body = _apply_delta(body, delta, max_output=cap)
            self._remember((at_pack, at_offset), kind, body)
        return kind, body

    def _data(self, pack: _Pack) -> _Held:
        return _Held(self, pack)

    def _remember(self, key: tuple[int, int], kind: int, body: bytes) -> None:
        size = len(body)
        if size > _CACHE_BYTES // 4:
            return
        self._cache[key] = (kind, body)
        self._cached_bytes += size
        while self._cached_bytes > _CACHE_BYTES and self._cache:
            _, (_, old) = self._cache.popitem(last=False)
            self._cached_bytes -= len(old)


class _Held:
    """Map a pack for one read, or for the whole of a :meth:`PackStore.hold` if one is open."""

    def __init__(self, store: PackStore, pack: _Pack) -> None:
        self.store = store
        self.pack = pack
        self.transient = False

    def __enter__(self) -> object:
        data = self.pack.mapped.__enter__()
        if self.store._holds > 0 and not self.pack.kept:
            self.pack.kept = True  # one extra hold, dropped by PackStore.release
        else:
            self.transient = True
        return data

    def __exit__(self, *exc: object) -> None:
        if self.transient:
            self.pack.mapped.__exit__(*exc)
