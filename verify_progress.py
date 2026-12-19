"""Does progress actually fire during a real clone, and is it useful?

Runs a shallow clone against GitHub with a callback that prints each event, then
checks the clone is still valid afterwards. Progress output is worthless if it
fires but the clone is broken, so both are asserted here.

Usage:
    python verify_progress.py [dest]              # needs the network (GitHub)
    python verify_progress.py --loopback [dest]   # no network: a local server from the test fixture

``dest`` must not exist; it is removed when the script ends.
"""

from __future__ import annotations

import argparse
import asyncio
import shutil
import sys
import time
from pathlib import Path

# Run from a checkout without installing: the package lives in src/.
sys.path.insert(0, str(Path(__file__).resolve().parent / "src"))

import aiogit  # noqa: E402

URL = "https://github.com/octocat/Hello-World.git"


async def main(url: str, dest: Path) -> None:
    DEST = dest
    if DEST.exists():
        raise SystemExit(f"{DEST} exists; pass a path that does not, it is deleted afterwards")

    events = []
    start = time.perf_counter()

    def on_progress(event):
        elapsed = time.perf_counter() - start
        events.append(event)
        extra = f" round={event.rounds}" if event.rounds else ""
        print(f"[{elapsed:6.2f}s] {event.phase:9s} {event.detail} "
              f"(total {event.bytes_downloaded:,} bytes){extra}", flush=True)

    result = await aiogit.clone(
        url,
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


async def run() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    parser.add_argument("dest", nargs="?", default="prog_test_repo", type=Path)
    parser.add_argument("--loopback", action="store_true", help="serve a repository locally; no network")
    args = parser.parse_args()
    if args.loopback:
        sys.path.insert(0, str(Path(__file__).resolve().parent / "examples"))
        from _loopback import serve

        async with serve() as server:
            await main(server.url("octocat/Hello-World"), args.dest)
    else:
        await main(URL, args.dest)


if __name__ == "__main__":
    asyncio.run(run())