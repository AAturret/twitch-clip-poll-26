"""Cross-check the incremental allocator against independently computed dashboard totals."""

import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

import app


class ExposureTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        with patch.dict("os.environ", {}, clear=True):
            self.cfg = app.Config()
        self.cfg.data_dir = Path(tmp.name)
        self.cfg.poll_html = Path("poll_single.html")
        self.cfg.poll_mode = "single"
        self.cfg.tiers_file = Path("tiers.json")
        self.cfg.clips_csv = self.cfg.data_dir / "clips.csv"
        self.cfg.clips_csv.write_text("url,title\n" + "".join(
            f"https://clips.twitch.tv/Example{i},Example {i}\n" for i in range(19)
        ))
        self.store = app.PollStore(self.cfg)

    def check_counts(self, total):
        rows = self.store.get_dashboard_data()["ranking"]
        with self.store._connect() as db:
            cached = self.store._exposure(db)
        self.assertEqual(sum(cached.values()), total)
        for row in rows:
            self.assertEqual(cached[row["id"]], row["effective"])

    def test_migration_resume_and_expiry(self):
        first = self.store.allocate_session("a")
        answers = {c["id"]: t["code"] for c, t in zip(first["clips"], first["tiers"])}
        self.store.submit_vote("a", first["token"], answers)
        pending = self.store.allocate_session("b")
        self.store.allocate_session("c")
        self.check_counts(21)
        with self.store._connect() as db:
            db.execute("DROP TABLE exposure")  # simulate an earlier version
        self.store = app.PollStore(self.cfg)
        self.assertEqual(self.store.allocate_session("b")["token"], pending["token"])
        self.check_counts(21)
        with self.store._connect() as db:
            db.execute("UPDATE sessions SET created_at=0")
        self.check_counts(7)
        self.assertEqual(self.store.get_dashboard_data()["sessions"]["expired"], 2)

    def test_parallel_allocations_balance_across_connections(self):
        other = app.PollStore(self.cfg)
        with ThreadPoolExecutor(4) as pool:
            list(pool.map(lambda i: (other if i % 2 else self.store).allocate_session(str(i)),
                          range(19)))
        self.check_counts(19 * 7)
        self.assertEqual(self.store.get_dashboard_data()["effective_hist"], {7: 19})

    def test_reservation_rollback(self):
        with patch.object(self.store, "_add_exposure", side_effect=RuntimeError):
            with self.assertRaises(RuntimeError):
                self.store.allocate_session("v")
        self.check_counts(0)
        self.assertEqual(self.store.get_dashboard_data()["sessions"]["total"], 0)
