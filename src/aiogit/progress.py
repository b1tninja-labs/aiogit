"""Progress reporting for long-running operations.

A shallow clone of a large repository is not one request. ``fetch_pack_set``
chases missing delta bases in rounds of :data:`~aiogit.fetch._FOLLOW_UP_BATCH`
wants, up to ``max_rounds`` of them, and ``_fill_missing_and_checkout`` then
runs up to six more rounds fetching blobs the trees referenced but the pack
omitted. Against git/git that is on the order of a hundred round trips, each
waiting on a server, with nothing to show for it.

Two things were measured before designing this, rather than assumed:

* Pack data arrives in side-band packets of about **8192 bytes**. That is the
  natural granularity for a byte-count callback; finer reporting is not
  available from the wire.
* Side-band **channel 2** (the server's own progress channel) carries nothing,
  because we advertise ``no-progress``. So the server cannot tell us how far
  along it is, and a percentage is not honestly available.

That is why :class:`Progress` reports *events* and a byte total, not a
percentage. A ``total`` is included only when the length is genuinely known,
which for a pack stream it is not -- the pack arrives compressed, and its
uncompressed size is unknown until it is complete.

Usage::

    from aiogit import clone

    def on_progress(event):
        print(f"{event.phase}: {event.detail}")

    await clone(url, dest, on_progress=on_progress)

The callback is called synchronously and must not block. It is invoked from the
coroutine driving the operation, so a slow handler slows the clone; keep it to
printing or counter updates.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field

# Phases a clone passes through, in order. They are strings rather than an enum
# so that a callback written against an older aiogit does not break when a phase
# is added, and so that a CLI can print them without importing anything.
PHASE_DISCOVER = "discover"  # reading the ref advertisement
PHASE_FETCH = "fetch"  # one upload-pack request
PHASE_FILL = "fill"  # fetching blobs the pack omitted
PHASE_CHECKOUT = "checkout"  # writing the working tree
PHASE_DONE = "done"  # finished


@dataclass
class Progress:
    """One progress event.

    ``bytes_downloaded`` is cumulative across the whole operation, so a caller
    can print a total without tracking it themselves. ``pack_bytes`` and
    ``rounds`` are per-phase and are only set where they are meaningful.
    """

    phase: str
    detail: str = ""
    bytes_downloaded: int = 0
    rounds: int = 0
    #: Set when a value is genuinely known; never a guess. For a pack stream the
    #: total is unknown until the stream ends, so this stays None.
    total: int | None = None
    extras: dict[str, int] = field(default_factory=dict)


ProgressCallback = Callable[[Progress], None]


class ProgressTracker:
    """Accumulates byte counts and dispatches to an optional callback.

    Passing ``None`` is the default, so every progress call is free when nobody
    is listening. The tracker also keeps the running total even with no callback,
    which makes it usable as instrumentation in tests.
    """

    def __init__(
        self,
        callback: ProgressCallback | None = None,
        url: str | None = None,
    ) -> None:
        self.callback = callback
        self.url = url
        self.bytes_downloaded = 0

    def add_bytes(self, count: int) -> None:
        """Record received pack bytes without emitting an event."""
        self.bytes_downloaded += count

    def emit(self, phase: str, detail: str = "", **kwargs) -> None:
        """Send one event to the callback, if there is one."""
        if self.callback is None:
            return
        try:
            rounds = int(kwargs.pop("rounds", 0))
            total = kwargs.pop("total", None)
            event = Progress(
                phase=phase,
                detail=detail or phase,
                bytes_downloaded=self.bytes_downloaded,
                rounds=rounds,
                total=total,
                # refs, pack_bytes, missing, objects: per-event counts with no field of their own.
                extras={key: int(value) for key, value in kwargs.items()},
            )
            self.callback(event)
        except Exception:
            # A progress callback is decoration. Letting an exception in the
            # handler abort a clone that is otherwise working correctly would be
            # a worse failure than having no progress output at all.
            pass

    # ------------------------------------------------------------------
    # Convenience
    # ------------------------------------------------------------------

    def discovered(self, ref_count: int) -> None:
        self.emit(PHASE_DISCOVER, f"found {ref_count} refs", refs=ref_count)

    def fetch_started(self, want_count: int) -> None:
        self.emit(PHASE_FETCH, f"requesting {want_count} objects", rounds=1)

    def fetch_received(self, size: int) -> None:
        self.add_bytes(size)
        self.emit(PHASE_FETCH, f"received {size:,} bytes", pack_bytes=size)

    def fill_started(self, missing: int) -> None:
        self.emit(PHASE_FILL, f"fetching {missing} missing objects", missing=missing)

    def fill_received(self, size: int) -> None:
        self.add_bytes(size)
        self.emit(PHASE_FILL, f"received {size:,} bytes", pack_bytes=size)

    def pack_received(self, size: int, phase: str = PHASE_FETCH) -> None:
        """Record received pack bytes and emit an event for ``phase``.

        The protocol client calls this, because that is where packets arrive.
        ``phase`` is a parameter rather than client state because one client can
        serve both the initial fetch and the fill step, and each should be
        labelled correctly at the point of use.
        """
        self.add_bytes(size)
        self.emit(phase, f"received {size:,} bytes", pack_bytes=size)

    def checkout_started(self) -> None:
        self.emit(PHASE_CHECKOUT, "writing working tree")

    def done(self, object_count: int) -> None:
        self.emit(PHASE_DONE, f"{object_count} objects available", objects=object_count)
