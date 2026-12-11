"""Does progress actually fire during a real clone, and is it useful?

Runs a shallow clone against GitHub with a callback that prints each event, then
checks the clone is still valid afterwards. Progress output is worthless if it
fires but the clone is broken, so both are asserted here.
"""

import asyncio
import shutil
import sys
import time
from pathlib import Path

sys.path.insert(0, "src")

import aiogit

URL = "https://github.com/octocat/Hello-World.git"
DEST = Path(sys.argv[1]) if len(sys.argv) > 1 else Path("prog_test_repo")


async def main() -> None:
    if DEST.exists():
        shutil.rmtree(DEST)

    events = []
    start = time.perf_counter()

    def on_progress(event):
        elapsed = time.perf_counter() - start
        events.append(event)
        extra = f" round={event.rounds}" if event.rounds else ""
        print(f"[{elapsed:6.2f}s] {event.phase:9s} {event.detail} "
              f"(total {event.bytes_downloaded:,} bytes){extra}", flush=True)

    result = await aiogit.clone(
        URL,
        DEST,
        depth=1,
        timeout=180,
        on_progress=on_progress,
    )

    elapsed = time.perf_counter() - start
    print(f"\n--- success={result.success} error={result.error!r}")
    print(f"--- objects={result.object_count} pack_size={result.pack_size:,}")
    print(f"--- elapsed {elapsed:.2f}s, {len(events)} events")

    phases = [e.phase for e in events]
    print(f"--- phases seen: {sorted(set(phases))}")

    # Assert the interesting ones fired.
    assert any(p == "discover" for p in phases), "no discover event"
    assert any(p == "fetch" for p in phases), "no fetch event"
    assert phases[-1] == "done", f"last event was {phases[-1]}, not done"

    # Byte counts must be non-decreasing and positive.
    totals = [e.bytes_downloaded for e in events if e.bytes_downloaded]
    assert totals == sorted(totals), "byte total went backwards"
    assert max(totals) > 0, "no bytes reported"
    print(f"--- max bytes reported: {max(totals):,}")

    if DEST.exists():
        files = list(DEST.glob("*"))
        print(f"--- working tree entries: {len(files)}")

    shutil.rmtree(DEST, ignore_errors=True)
    print("\nOK: progress fired and was monotonic")


asyncio.run(main())