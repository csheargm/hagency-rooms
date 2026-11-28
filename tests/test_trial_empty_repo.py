"""A demo repo with no seeded issue (GPT review): it never starves the rest of the pool, the heartbeat stops
counting it free, and a request no repo can serve is given back.
Run: .venv/bin/python -m unittest tests.test_trial_empty_repo"""
import asyncio
import tempfile
import unittest
from pathlib import Path

from server import trial_build
from server import trial_github
from server import trial_jobs
from server import trial_pool
from server import trial_worker
from tests import trial_build_kit as kit
from tests.fake_trial_github import FakeTrialGitHub

SECOND = "hagency-trials/demo-2"


class EmptyRepo(unittest.TestCase):
    def setUp(self):
        self.folder = Path(tempfile.mkdtemp())
        env = kit.configured_env(self.folder)
        env.start()
        self.addCleanup(env.stop)
        self.now = [1_000_000.0]

    def two_repos(self, second_has_work=True) -> trial_build.Deps:
        """The first repo has no seeded issue; the second has one (or none)."""
        gh = FakeTrialGitHub({kit.REPO: kit.TEMPLATE, SECOND: kit.TEMPLATE})
        gh.issues[kit.REPO] = []
        if not second_has_work:
            gh.issues[SECOND] = []
        d = kit.deps(self.folder, gh=gh)
        d.gh = trial_github.TrialGitHub("12345", str(kit.key_file()), [kit.REPO, SECOND], call=gh.call, fetch=gh.fetch)
        d.pool = trial_pool.Pool(self.folder / "pool2.json", [kit.REPO, SECOND], 7, clock=lambda: self.now[0])
        return d

    def run_one(self, d, visitor="@anna:bridge.localhost", github_id=777) -> dict:
        state, job_id, _ = d.jobs.enqueue(visitor, github_id, "!dm", 5)
        self.assertEqual(state, trial_jobs.QUEUED)
        asyncio.run(trial_worker.tick(d))
        return d.jobs.all()[job_id]

    def test_an_empty_first_repo_is_skipped_for_a_usable_second_in_the_same_request(self):
        d = self.two_repos()
        job = self.run_one(d)
        self.assertEqual(job["state"], trial_jobs.DONE, job.get("outcome"))
        self.assertEqual(job["outcome"]["repo"], SECOND)
        self.assertFalse(d.pool.has_work(kit.REPO))
        self.assertIsNone(d.pool.entry(kit.REPO).get("since") or None)   # released, not kept by the visitor

    def test_the_next_request_never_leases_the_empty_repo_again(self):
        d = self.two_repos()
        self.run_one(d)
        with self.assertRaises(trial_pool.NoRepoFree):                    # SECOND holds the first visitor's open PR,
            asyncio.run(d.pool.lease(d.gh, 888))                          # and the empty one is never handed out
        self.assertEqual(asyncio.run(d.pool.status(d.gh)), (0, [777]))    # nor counted free

    def test_the_heartbeat_stops_counting_the_empty_repo_free(self):
        d = self.two_repos()
        self.assertEqual(asyncio.run(trial_worker.pool_status(d))["free_repos"], 2)
        self.run_one(d)
        self.assertIsNone(d.pool_seen)                                    # the cached count is dropped at once
        self.assertEqual(asyncio.run(trial_worker.pool_status(d))["free_repos"], 0)   # SECOND is now leased

    def test_an_empty_repo_is_looked_at_again_after_a_while(self):
        d = self.two_repos()
        self.run_one(d)
        self.now[0] += trial_pool.EMPTY_RECHECK_S
        self.assertTrue(d.pool.has_work(kit.REPO))                        # the operator may have seeded it

    def test_no_repo_with_work_is_no_issue_and_given_back(self):
        d = self.two_repos(second_has_work=False)
        job = self.run_one(d)
        self.assertEqual(job["outcome"]["why"], "no_issue")
        self.assertIn("no_issue", trial_build.REFUNDED)                   # the operator's doing, not the visitor's
        self.assertEqual(asyncio.run(d.pool.status(d.gh)), (0, []))


if __name__ == "__main__":
    unittest.main()
