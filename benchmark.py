"""Exercise PollStore concurrently using isolated temporary storage and one voter per round."""

import argparse
import math
import statistics
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import app


def run(store: app.PollStore, rounds: int, workers: int) -> None:
    def vote(i: int) -> float:
        voter = f"voter{i}"
        start = time.perf_counter()
        session = store.allocate_session(voter)
        answers = {c["id"]: t["code"] for c, t in zip(session["clips"], session["tiers"])}
        store.submit_vote(voter, session["token"], answers)
        return (time.perf_counter() - start) * 1000

    start = time.perf_counter()
    with ThreadPoolExecutor(workers) as pool:
        timings = sorted(pool.map(vote, range(rounds)))
    elapsed = time.perf_counter() - start
    data = store.get_dashboard_data()
    n_votes = sum(row["votes"] for row in data["ranking"])
    if (data["sessions"]["completed"] != rounds
            or n_votes != rounds * min(store.cfg.items_per_round, len(store.clips))
            or data["completed_max"] - data["completed_min"] > 1):
        raise RuntimeError("Incorrect round count, vote count or exposure balance")
    print(f"{workers} workers, {rounds} rounds, {n_votes} votes, {rounds / elapsed:.1f} rounds/s")
    print(f"Start + submit latency: median {statistics.median(timings):.1f} ms, "
          f"p95 {timings[math.ceil(0.95 * rounds) - 1]:.1f} ms")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--rounds", type=int, default=500)
    parser.add_argument("--workers", type=int, default=8)
    args = parser.parse_args()
    if args.rounds < 1 or args.workers < 1:
        parser.error("--rounds and --workers must be positive")
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(__file__).resolve().parent
        cfg = app.Config()
        cfg.data_dir = Path(tmp)
        cfg.poll_html = root / "poll_single.html"
        cfg.poll_mode = "double_af"
        cfg.clips_csv = root / "clips.csv"
        cfg.tiers_file = root / "tiers.json"
        cfg.items_per_round = 7
        run(app.PollStore(cfg), args.rounds, args.workers)
