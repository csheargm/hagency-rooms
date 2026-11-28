"""Trial builds' shared queue (server/trial_jobs.py, ADR 0027): at most 5 waiting, one running server-wide,
one job per visitor, positions, the news @pm says once, and the worker's heartbeat.
Run: .venv/bin/python -m unittest tests.test_trial_jobs"""
import tempfile
import unittest
from pathlib import Path

from server import trial_jobs as tj


class Queue(unittest.TestCase):
    def setUp(self):
        self.now = [1000.0]
        self.jobs = tj.Jobs(Path(tempfile.mkdtemp()), clock=lambda: self.now[0])
        self.jobs.beat({})

    def add(self, n):
        self.now[0] += 1
        return self.jobs.enqueue(f"@v{n}:s", n, f"!dm{n}", 5)

    def test_positions_and_at_most_five_waiting(self):
        self.assertEqual([self.add(n)[2] for n in range(5)], [1, 2, 3, 4, 5])
        self.assertEqual(self.add(5)[0], tj.BUSY)
        self.jobs.claim()                                     # #1 runs: the others are behind it
        self.assertEqual(self.jobs.of("@v1:s")[1]["position"], 2)
        self.assertEqual(self.add(6)[:1], (tj.QUEUED,))       # a place came free

    def test_one_job_at_a_time_per_visitor(self):
        state, job_id, _ = self.add(1)
        self.assertEqual(self.jobs.enqueue("@v1:s", 1, "!dm1", 5), (tj.ALREADY, job_id, 1))
        self.jobs.claim()
        self.assertEqual(self.jobs.enqueue("@v1:s", 1, "!dm1", 5), (tj.ALREADY, job_id, 0))   # 0: running

    def test_one_running_server_wide(self):
        self.add(1), self.add(2)
        first = self.jobs.claim()
        self.assertIsNone(self.jobs.claim())
        self.jobs.finish(first[0], tj.DONE, {"pr": 1})
        self.assertEqual(self.jobs.claim()[1]["visitor"], "@v2:s")

    def test_news_is_said_once_each(self):
        _, job_id, _ = self.add(1)
        self.assertEqual(self.jobs.news(), [])                 # "queued" was said when it was queued
        self.jobs.claim()
        self.assertEqual([e for _, _, e in self.jobs.news()], ["started"])
        self.jobs.told(job_id, "started")
        self.jobs.finish(job_id, tj.FAILED, {"why": "tests_failed"})
        self.assertEqual([e for _, _, e in self.jobs.news()], [tj.FAILED])
        self.jobs.told(job_id, tj.FAILED)
        self.assertEqual(self.jobs.news(), [])

    def test_finished_jobs_are_pruned_after_a_week(self):
        _, job_id, _ = self.add(1)
        self.jobs.claim()
        self.jobs.finish(job_id, tj.DONE, {})
        self.jobs.told(job_id, tj.DONE)
        self.now[0] += tj.KEEP_S + 1
        self.jobs.prune()
        self.assertEqual(self.jobs.all(), {})

    def test_heartbeat_freshness(self):
        self.jobs.stop_beating()
        self.assertIsNone(self.jobs.alive())
        self.assertEqual(self.jobs.enqueue("@x:s", 1, "!x", 5)[0], tj.OFF)   # nothing queues without a worker
        self.jobs.beat({"TRIAL_BUILD_QUEUE": 5})
        self.assertEqual(self.jobs.alive(), {"TRIAL_BUILD_QUEUE": 5})
        self.now[0] += tj.HEARTBEAT_S + 1
        self.assertIsNone(self.jobs.alive())                   # a worker that stopped: builds aren't offered
        self.jobs.beat({})
        self.jobs.stop_beating()
        self.assertIsNone(self.jobs.alive())

    def test_a_damaged_file_is_no_jobs(self):
        self.jobs.folder.mkdir(parents=True, exist_ok=True)
        self.jobs.path.write_text("{nope")
        self.assertEqual(self.jobs.all(), {})


class JobIds(unittest.TestCase):
    """GPT review round 3: a 32-bit id, unchecked, could overwrite a retained job (or meet an old refund marker)."""
    def setUp(self):
        self.now = [1000.0]
        self.folder = Path(tempfile.mkdtemp())

    def jobs(self, ids=None) -> tj.Jobs:
        jobs = tj.Jobs(self.folder, clock=lambda: self.now[0], **({"new_id": iter(ids).__next__} if ids else {}))
        jobs.beat({})
        return jobs

    def test_ids_are_full_width_uuids(self):
        _, job_id, _ = self.jobs().enqueue("@a:s", 1, "!a", 5)
        self.assertRegex(job_id, r"^[0-9a-f]{32}$")

    def test_a_colliding_id_never_overwrites_a_retained_job(self):
        jobs = self.jobs(["1" * 32, "1" * 32, "2" * 32])
        _, first, _ = jobs.enqueue("@a:s", 1, "!a", 5)
        jobs.claim()
        jobs.finish(first, tj.FAILED, {"why": "sandbox"})              # finished, kept for its refund
        charged = []
        _, second, _ = jobs.enqueue("@b:s", 2, "!b", 5, charge=lambda j: charged.append(j) or "2026-11-28")
        self.assertEqual(second, "2" * 32)
        self.assertEqual(charged, [second])                            # the charge is filed under the new id
        everything = jobs.all()
        self.assertEqual(everything[first]["visitor"], "@a:s")
        self.assertEqual(everything[first]["state"], tj.FAILED)

    def test_a_short_id_already_on_disk_still_runs(self):
        jobs = self.jobs()
        jobs._write(jobs.path, {"1a2b3c4d": {"visitor": "@a:s", "github_id": 1, "dm": "!a", "state": tj.QUEUED,
                                             "created": 1.0, "told": [tj.QUEUED], "charged": "2026-11-28"}})
        job_id, _ = jobs.claim()
        self.assertEqual(job_id, "1a2b3c4d")
        jobs.finish(job_id, tj.FAILED, {"why": "sandbox"})
        self.assertEqual(jobs.mark_refunded(job_id), "2026-11-28")


if __name__ == "__main__":
    unittest.main()
