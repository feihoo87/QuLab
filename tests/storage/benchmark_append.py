"""Manual offline benchmark. Use a temporary local store, never measurement data."""

import argparse
from statistics import median
from tempfile import TemporaryDirectory
from time import perf_counter

import numpy as np
from sqlalchemy import event, text

from qulab.storage import LocalStorage


def measure(store, points, batched):
    """Measure confirmed writes and eight independent reads in one trial."""
    ds = store.create_dataset("synthetic", {}).get()
    commits = []

    def count(_):
        commits.append(1)

    event.listen(store.engine, "commit", count)
    try:
        start = perf_counter()
        if batched:
            count_written = ds.append_many(iter(points))
            assert count_written == len(points)
        else:
            for pos, row in points:
                ds.append(pos, row)
        ds.flush()
        write_ms = (perf_counter() - start) * 1000
    finally:
        event.remove(store.engine, "commit", count)

    iq = store.get_dataset(ds.id).get_array("iq")
    with store.engine.connect() as conn:
        blocks = conn.scalar(text(
            "SELECT count(*) FROM array_records r JOIN arrays a ON r.array_id=a.id "
            "WHERE a.dataset_id=:dataset"
        ), {"dataset": ds.id})
    return write_ms, len(commits), blocks, *measure_reads(iq, points)


def measure_reads(iq, points):
    """Time a full scan and point queries with an independent result check."""
    start = perf_counter()
    grid = iq.toarray()
    grid_ms = (perf_counter() - start) * 1000
    np.testing.assert_array_equal(grid, [row["iq"] for _, row in points])
    indices = [i * len(points) // 256 for i in (17, 198, 12, 242, 250, 34, 9, 177)]
    start = perf_counter()
    for i in indices:
        sample = iq.at((i,)) if hasattr(iq, "at") else iq.toarray()[i]
        assert np.array_equal(sample, points[i][1]["iq"])
    return grid_ms, (perf_counter() - start) * 1000


def main():
    """Print trial medians without imposing machine-specific thresholds on CI."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--points", type=int, default=256)
    parser.add_argument("--trials", type=int, default=3)
    parser.add_argument("--batch-only", action="store_true")
    args = parser.parse_args()
    if min(args.points, args.trials) < 1:
        parser.error("points and trials must be positive")
    points = [
        ((i,), {"x": float(i), "y": i * 0.5, "iq": np.arange(16, dtype=float) + 1j * i})
        for i in range(args.points)
    ]
    with TemporaryDirectory() as root:
        store = LocalStorage(root)
        try:
            for batched in ([True] if args.batch_only else [False, True]):
                trials = [measure(store, points, batched) for _ in range(args.trials)]
                write, commits, blocks, full, random = map(median, zip(*trials))
                method = "append_many" if batched else "append"
                print(f"{method} n={args.points} write_ms={write:.2f} commits={commits} "
                      f"blocks={blocks} grid_ms={full:.2f} eight_lookups_ms={random:.2f}")
        finally:
            store.engine.dispose()


if __name__ == "__main__":
    main()
