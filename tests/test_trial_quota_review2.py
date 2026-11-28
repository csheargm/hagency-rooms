"""Regression tests for GPT's round-2 review of trial quotas (ADR 0027): refund markers that outlive the jobs
that could replay them, a precise clock read in Budget.reserve/settle, and a charge whose enqueue never
committed its job. Run: .venv/bin/python -m unittest tests.test_trial_quota_review2"""
import time
import unittest
from unittest import mock

from server import trial_budget
from server import trial_gate
from server import trial_jobs
from tests import trial_build_kit as kit
from tests.test_trial_build import BuildBase
from tests.test_trial_build_flow import BuildFlowBase
from tests.test_trial_quota_review import NOV_30_LAST_S
from tests.test_welcome import NEW

DAY_S = 86400
AGED_S = 40 * DAY_S                   # past the old 30-day marker window, inside the untold job's 90 days
GITHUB_ID = 777                       # the flow's visitor (BuildFlowBase links NEW to it)
OTHER_ID = 888
LINK = {"login": "anna-gh", "id": GITHUB_ID}


class FlowAt(BuildFlowBase):
    def at(self, when: float):
        """@pm (usage, jobs) and the worker all read `when` from now on."""
        for clocked in (self.lp._build_usage, self.lp._build_jobs, self.worker.jobs):
            clocked.clock = lambda: when

    def failed_job(self) -> str:
        self.click()
        (job_id,) = self.worker.jobs.all()
        self.worker.jobs.claim()
        self.worker.jobs.finish(job_id, trial_jobs.FAILED, {"why": "no_repo"})
        return job_id


class RefundMarkerOutlivesItsJob(FlowAt):
    def test_aged_job_failed_mark_then_another_refund_is_not_refunded_twice(self):
        job_id = self.failed_job()
        self.lp._build_usage.take(GITHUB_ID)              # a later build still counted: a double refund shows
        start = time.time()
        self.at(start + AGED_S)                            # @pm was down 40 days; the untold job is kept
        self.worker.jobs.prune()
        self.assertIn(job_id, self.worker.jobs.all())
        with mock.patch.object(trial_jobs.Jobs, "mark_refunded", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                self.run_(self.lp.relay_builds_once())
        self.assertEqual(self.lp._build_usage.counts(GITHUB_ID)[1], 1)
        self.at(start + AGED_S + DAY_S)
        self.lp._build_usage.give_back(OTHER_ID, trial_gate.day(start), "someone-else")   # prunes markers
        self.run_(self.lp.relay_builds_once())             # the job is replayed
        self.assertEqual(self.lp._build_usage.counts(GITHUB_ID)[1], 1)    # given back once only
        self.assertTrue(self.worker.jobs.all()[job_id].get("refunded"))

    def test_a_marker_is_kept_past_the_longest_job_retention(self):
        self.assertGreater(trial_gate.REFUND_KEEP_S, trial_jobs.UNTOLD_KEEP_S)
        now = [time.time()]
        usage = trial_gate.Usage(self.folder / "u.json", clock=lambda: now[0])
        on = usage.take(7)
        usage.take(7)
        usage.give_back(7, on, "a")
        now[0] += trial_jobs.UNTOLD_KEEP_S                 # the job could still be replayed until about now
        usage.give_back(8, on, "b")                        # an unrelated refund prunes old markers
        usage.give_back(7, on, "a")                        # the replay
        self.assertEqual(usage.counts(7)[1], 1)
        now[0] += 2 * trial_gate.CLOCK_MARGIN_S
        usage.give_back(8, on, "c")
        self.assertNotIn("a", usage.data["refunds"])       # pruned at last: the map stays bounded


class ReserveReadsTheClockOnce(BuildBase):
    def budget(self):
        reads = []

        def clock():                                       # every read a half second later: midnight mid-call
            reads.append(1)
            return NOV_30_LAST_S + 0.5 * len(reads)
        budget = trial_budget.Budget(self.folder / "b.json", clock=clock, fetch=None)
        reads.clear()
        return budget, reads

    def test_reserve_reads_once_and_counts_in_november(self):
        budget, reads = self.budget()
        at = budget.reserve(1000)
        self.assertEqual((len(reads), at, budget.data["month"], budget.data["tokens"]), (1, "2026-11", "2026-11", 1000))

    def test_settle_reads_once(self):
        budget, reads = self.budget()
        at = budget.reserve(1000)
        reads.clear()
        budget.settle(1000, 400, at)                       # the second read is still 23:59:59.x
        self.assertEqual((len(reads), budget.data["month"], budget.data["tokens"]), (1, "2026-11", 400))


class ChargeWithoutAJob(FlowAt):
    def enqueue_with_a_failed_jobs_write(self):
        real = trial_jobs.Jobs._write

        def write(jobs, path, data):
            if path == jobs.path:
                raise OSError("disk full")
            return real(jobs, path, data)
        with mock.patch.object(trial_jobs.Jobs, "_write", write):
            with self.assertRaises(OSError):
                self.lp.queue_build("!dm", NEW, LINK, kit.CAPS)

    def test_a_failed_jobs_write_is_given_back_once(self):
        self.enqueue_with_a_failed_jobs_write()
        self.assertEqual(self.worker.jobs.all(), {})       # no job: nothing for the job refund to find
        self.lp._build_usage = trial_gate.Usage(self.folder / "usage.json")     # @pm restarts: from disk
        self.assertEqual(self.lp._build_usage.counts(GITHUB_ID)[:2], (1, 1))
        self.run_(self.lp.relay_builds_once())
        self.assertEqual(self.lp._build_usage.counts(GITHUB_ID)[:2], (0, 0))
        self.assertEqual(self.lp._build_usage.pending_charges(), set())
        self.lp._build_usage.take(GITHUB_ID)
        self.run_(self.lp.relay_builds_once())             # nothing given twice
        self.assertEqual(self.lp._build_usage.counts(GITHUB_ID)[:2], (1, 1))

    def test_a_committed_job_keeps_its_charge(self):
        self.click()
        self.run_(self.lp.relay_builds_once())
        self.assertEqual(self.lp._build_usage.counts(GITHUB_ID)[:2], (1, 1))
        self.assertEqual(self.lp._build_usage.pending_charges(), set())
        self.assertEqual(len(self.worker.jobs.all()), 1)

    def test_a_charge_too_old_to_tell_is_dropped_not_given_back(self):
        self.enqueue_with_a_failed_jobs_write()
        self.at(time.time() + trial_gate.CHARGE_SURE_S + 1)  # its job could have been pruned meanwhile
        with self.assertLogs("loop", "WARNING"):
            self.run_(self.lp.relay_builds_once())
        self.assertEqual(self.lp._build_usage.counts(GITHUB_ID)[1], 1)
        self.assertEqual(self.lp._build_usage.pending_charges(), set())

    def test_a_failed_usage_write_while_settling_keeps_it_pending(self):
        self.enqueue_with_a_failed_jobs_write()
        with mock.patch.object(trial_gate.Usage, "_save", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                self.run_(self.lp.relay_builds_once())
        self.assertEqual(len(self.lp._build_usage.pending_charges()), 1)
        self.run_(self.lp.relay_builds_once())
        self.assertEqual(self.lp._build_usage.counts(GITHUB_ID)[:2], (0, 0))


if __name__ == "__main__":
    unittest.main()
