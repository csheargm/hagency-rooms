"""Regression tests for the nightly review of trial quotas (ADR 0027), one class per finding.
Run: .venv/bin/python -m unittest tests.test_trial_quota_review"""
import asyncio
import json
import time
import unittest
from unittest import mock

from common import model_slot
from server import trial_budget
from server import trial_build
from server import trial_build_model
from server import trial_gate
from server import trial_jobs
from server import trial_model
from server import trial_tools
from tests import trial_build_kit as kit
from tests.test_trial_build import BuildBase
from tests.test_trial_build_flow import BuildFlowBase

NOV_30_LATE = 1796083000.0            # 2026-11-30 23:56:40 UTC: a call that ends in December
FOUR_MIN_S = 240
NEW_MONTH_USE = 5000                   # what another call already used in the new month
NOV_30_LAST_S = 1796083199.0          # 2026-11-30 23:59:59 UTC: the next second is December


class RefundSurvivesACrash(BuildFlowBase):
    """A crash between giving the build back and marking the job must never lose the refund, nor give it twice."""
    def fail_for_the_server(self):
        self.click()
        (job_id,) = self.worker.jobs.all()
        self.worker.jobs.claim()
        self.worker.jobs.finish(job_id, trial_jobs.FAILED, {"why": "no_repo"})
        return job_id

    def test_a_crash_before_the_job_is_marked_is_recovered_next_round(self):
        self.fail_for_the_server()
        with mock.patch.object(trial_jobs.Jobs, "mark_refunded", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                self.run_(self.lp.relay_builds_once())
        self.lp._build_usage = trial_gate.Usage(self.folder / "usage.json")    # @pm restarts: read from disk
        self.assertEqual(self.lp._build_usage.counts(777)[:2], (0, 0))        # given back already
        self.run_(self.lp.relay_builds_once())                                # the news is retried
        self.assertEqual(self.lp._build_usage.counts(777)[:2], (0, 0))        # and nothing is given twice
        self.assertIn("3 builds left today", self.dm()[-1])
        self.assertTrue(next(iter(self.worker.jobs.all().values())).get("refunded"))

    def test_a_crash_before_the_usage_is_written_leaves_it_to_retry(self):
        self.fail_for_the_server()
        with mock.patch.object(trial_gate.Usage, "_save", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                self.run_(self.lp.relay_builds_once())
        self.assertFalse(next(iter(self.worker.jobs.all().values())).get("refunded"))   # not marked: retried
        self.lp._build_usage = trial_gate.Usage(self.folder / "usage.json")
        self.run_(self.lp.relay_builds_once())
        self.assertEqual(self.lp._build_usage.counts(777)[:2], (0, 0))

    def test_a_failed_write_retried_on_the_same_usage_still_gives_back(self):
        self.fail_for_the_server()
        usage = self.lp._build_usage                       # no restart: the retry uses this same object
        with mock.patch.object(trial_gate.Usage, "_save", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                self.run_(self.lp.relay_builds_once())
        self.assertEqual(usage.counts(777)[:2], (1, 1))    # memory still as the disk: nothing given back yet
        self.run_(self.lp.relay_builds_once())
        self.assertIs(self.lp._build_usage, usage)
        self.assertEqual(trial_gate.Usage(self.folder / "usage.json").counts(777)[:2], (0, 0))   # on disk
        self.assertIn("3 builds left today", self.dm()[-1])

    def test_a_failed_take_counts_nothing(self):
        usage = trial_gate.Usage(self.folder / "u.json")
        with mock.patch.object(trial_gate.Usage, "_save", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                usage.take(7)
        self.assertEqual(usage.counts(7), (0, 0, 0))

    def test_a_refund_survives_the_worker_pruning_while_pm_is_down(self):
        job_id = self.fail_for_the_server()
        later = time.time() + trial_jobs.KEEP_S + 1          # a week on, @pm never ran meanwhile
        self.worker.jobs.clock = lambda: later
        self.worker.jobs.prune()
        self.assertIn(job_id, self.worker.jobs.all())         # its news (and refund) are still pending
        self.run_(self.lp.relay_builds_once())
        self.assertEqual(self.lp._build_usage.counts(777)[:2], (0, 0))
        self.worker.jobs.prune()
        self.assertNotIn(job_id, self.worker.jobs.all())      # told: pruned as usual

    def test_an_untold_job_is_pruned_at_last(self):
        job_id = self.fail_for_the_server()
        later = time.time() + trial_jobs.UNTOLD_KEEP_S + 1
        self.worker.jobs.clock = lambda: later
        self.worker.jobs.prune()
        self.assertNotIn(job_id, self.worker.jobs.all())

    def test_a_give_back_is_once_per_job(self):
        usage = trial_gate.Usage(self.folder / "u.json")
        charged = usage.take(7)
        usage.take(7)
        usage.give_back(7, charged, "a")
        usage.give_back(7, charged, "a")
        self.assertEqual(usage.counts(7)[:2], (1, 1))


class ReservationCoversEverythingSent(unittest.TestCase):
    """Tool schemas and earlier tool calls' arguments are sent too: the reservation must cover them."""
    def test_tool_call_arguments_count(self):
        content = "x" * 100_000
        chat = [{"role": "assistant", "content": "", "tool_calls": [
            {"function": {"name": "write_file", "arguments": {"path": "a.py", "content": content}}}]}]
        self.assertGreaterEqual(trial_model.high_estimate(chat, 0), len(content) // 2)

    def test_the_tools_schemas_count_for_a_build(self):
        chat = [{"role": "user", "content": ""}]
        schemas = len(json.dumps(trial_build_model.TOOLS, ensure_ascii=False))
        self.assertGreaterEqual(trial_build_model.high_estimate(chat),
                                schemas // 2 + trial_build_model.MAX_REPLY_TOKENS)
        self.assertGreater(trial_build_model.high_estimate(chat), trial_model.high_estimate(chat, trial_build_model.MAX_REPLY_TOKENS))


class SettledInTheMonthReserved(BuildBase):
    """A call reserved in one month and finished in the next never touches the new month's count."""
    def budget(self, now):
        async def no_balance():
            return None
        return trial_budget.Budget(self.folder / "b.json", clock=lambda: now[0], fetch=no_balance)

    def test_a_build_call_across_the_month_boundary(self):
        now = [NOV_30_LATE]
        budget = self.budget(now)

        async def ask(chat):
            now[0] += FOUR_MIN_S                          # it is December when it answers
            budget.add_tokens(NEW_MONTH_USE)              # someone else's call in December
            return kit.tool("finish", summary="x"), 100
        slot = model_slot.Slot(model_slot.lock_path(self.folder), model_slot.BUILD)
        loop = trial_tools.ToolLoop(None, slot, budget, ask, clock=lambda: 0, seconds=100)
        asyncio.run(loop.run([{"role": "user", "content": "go"}]))
        self.assertEqual(budget.data["month"], "2026-12")
        self.assertEqual(budget.data["tokens"], NEW_MONTH_USE)

    def test_reserve_counts_in_the_month_it_returns(self):
        ticks = [NOV_30_LAST_S]

        def clock():                                      # every read is a second later: midnight mid-call
            ticks[0] += 0.5
            return ticks[0]
        budget = trial_budget.Budget(self.folder / "tick.json", clock=clock, fetch=None)
        at = budget.reserve(1000)
        self.assertEqual((at, budget.data["month"], budget.data["tokens"]), (budget.data["month"], at, 1000))

    def test_a_build_call_reserved_just_before_midnight(self):
        now = [NOV_30_LAST_S]
        budget = self.budget(now)
        reserve = budget.reserve

        def reserve_then_midnight(n):                     # midnight falls right after the reservation is written
            at = reserve(n)
            now[0] += 1
            budget.add_tokens(NEW_MONTH_USE)              # someone else's call in December
            return at
        budget.reserve = reserve_then_midnight

        async def ask(chat):
            return kit.tool("finish", summary="x"), 100
        slot = model_slot.Slot(model_slot.lock_path(self.folder), model_slot.BUILD)
        loop = trial_tools.ToolLoop(None, slot, budget, ask, clock=lambda: 0, seconds=100)
        asyncio.run(loop.run([{"role": "user", "content": "go"}]))
        self.assertEqual((budget.data["month"], budget.data["tokens"]), ("2026-12", NEW_MONTH_USE))

    def test_a_review_call_across_the_month_boundary(self):
        now = [NOV_30_LATE]
        d = kit.deps(self.folder)
        d.budget, d.ask_review = self.budget(now), None     # the real review call, its model faked

        async def ask(chat, count=None, model=None):
            now[0] += FOUR_MIN_S
            d.budget.add_tokens(NEW_MONTH_USE)
            count(100)
            return "fine"
        with mock.patch.object(trial_build.trial_model, "ask", ask):
            asyncio.run(trial_build.review_ask(d)([{"role": "user", "content": "x"}]))
        self.assertEqual(d.budget.data["tokens"], NEW_MONTH_USE)


if __name__ == "__main__":
    unittest.main()
