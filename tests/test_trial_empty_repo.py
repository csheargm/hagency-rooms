"""A demo repo with no seeded issue (GPT review): it never starves the rest of the pool, the heartbeat stops
counting it free, and a request no repo can serve is given back.
Run: .venv/bin/python -m unittest tests.test_trial_empty_repo"""
import asyncio
import tempfile
import unittest
from pathlib import Path

from server import trial_build
from server import trial_gate
from server import trial_github
from server import trial_jobs
from server import trial_pool
from server import trial_worker
from tests import trial_build_kit as kit
from tests.fake_trial_github import FakeTrialGitHub
from tests.test_trial_build_flow import BuildFlowBase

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

    def test_an_emptied_repo_keeps_a_lease_with_an_open_pr_and_never_recycles_it(self):
        d = self.two_repos()
        d.fake.issues[kit.REPO] = [dict(i) for i in d.fake.issues[SECOND]]   # the first repo has work at first
        first = self.run_one(d)
        self.assertEqual(first["outcome"]["repo"], kit.REPO)
        pr = first["outcome"]["pr"]
        d.fake.issues[kit.REPO] = []                                      # its last seeded issue is closed
        d.ask_build = kit.scripted(*kit.FIX)                              # a fresh builder for the second build
        again = self.run_one(d)
        self.assertEqual(again["outcome"]["repo"], SECOND)                # their next build goes elsewhere
        self.assertEqual(d.pool.entry(kit.REPO)["github_id"], 777)        # but the lease holding their PR is kept
        self.now[0] += trial_pool.EMPTY_RECHECK_S                         # looked at again; someone else asks
        d.fake.issues[kit.REPO] = [{"number": 2, "title": "t", "body": "b", "labels": [{"name": "agent-ok"}]}]
        with self.assertRaises(trial_pool.NoRepoFree):
            asyncio.run(d.pool.lease(d.gh, 888))
        self.assertEqual(d.fake.pulls[pr]["state"], "open")               # never closed by a recycle
        self.assertFalse([r for r in d.fake.requests if r[0] == "DELETE" and "/git/refs/" in r[1]])   # nor its branch

    def test_a_failed_read_keeps_a_lease_with_an_open_pr_and_never_recycles_it(self):
        """GPT review round 3: a transient GitHub error on a returning visitor's repo zeroed their lease, so the
        next visitor's lease recycled it, closing their open PR and deleting its branch."""
        d = self.two_repos()
        d.fake.issues[kit.REPO] = [dict(i) for i in d.fake.issues[SECOND]]
        first = self.run_one(d)
        self.assertEqual(first["outcome"]["repo"], kit.REPO)
        pr, since = first["outcome"]["pr"], d.pool.entry(kit.REPO)["since"]
        real = d.gh.seeded_issues

        async def flaky(token, repo):
            raise trial_github.github.GitHubError("HTTP 502")
        d.gh.seeded_issues = flaky
        again = self.run_one(d)
        self.assertEqual(again["outcome"]["why"], "github")
        self.assertEqual(d.pool.entry(kit.REPO)["since"], since)          # the lease holding their PR is kept
        self.assertFalse(d.pool.has_work(kit.REPO))                       # passed over a while: no retry loop
        d.gh.seeded_issues = real
        self.assertEqual(asyncio.run(d.pool.lease(d.gh, 888)), SECOND)    # the next visitor gets the free one
        self.now[0] += trial_pool.EMPTY_RECHECK_S                         # looked at again; a third one asks
        with self.assertRaises(trial_pool.NoRepoFree):
            asyncio.run(d.pool.lease(d.gh, 999))
        self.assertEqual(d.fake.pulls[pr]["state"], "open")               # never closed by a recycle
        self.assertFalse([r for r in d.fake.requests if r[0] == "DELETE" and "/git/refs/" in r[1]])   # nor its branch

    def test_a_failed_read_on_a_lease_that_opened_nothing_releases_it_and_passes_it_over(self):
        d = self.two_repos()
        d.pool.state[kit.REPO] = {"template": "t", "github_id": 777, "since": self.now[0], "prs": []}
        d.pool.emptied(kit.REPO)
        self.assertEqual(d.pool.entry(kit.REPO)["since"], 0.0)
        self.assertFalse(d.pool.has_work(kit.REPO))                       # not leased again at once (round 4)

    def test_a_first_repo_whose_read_keeps_failing_never_starves_a_healthy_second(self):
        """GPT review round 4: a failed read released the first repo with no cooldown, so every next build leased
        it again and failed while the second repo sat idle."""
        d = self.two_repos()
        d.fake.issues[kit.REPO] = [dict(i) for i in d.fake.issues[SECOND]]
        real = d.gh.seeded_issues

        async def first_fails(token, repo):
            if repo == kit.REPO:
                raise trial_github.github.GitHubError("HTTP 502")
            return await real(token, repo)
        d.gh.seeded_issues = first_fails
        self.assertEqual(self.run_one(d)["outcome"]["why"], "github")
        again = self.run_one(d)
        self.assertEqual(again["state"], trial_jobs.DONE, again.get("outcome"))
        self.assertEqual(again["outcome"]["repo"], SECOND)

    def test_an_emptied_repo_whose_lease_opened_nothing_is_released(self):
        d = self.two_repos()
        d.pool.state[kit.REPO] = {"template": "t", "github_id": 777, "since": self.now[0], "prs": []}
        d.pool.emptied(kit.REPO)
        self.assertEqual(d.pool.entry(kit.REPO)["since"], 0.0)
        self.assertIsNone(d.pool.mine(777))                               # and never handed back while empty


class NoIssueIsGivenBack(BuildFlowBase):
    """Every repo empty: the visitor is told why and the build is given back in the usage on disk."""
    def test_no_issue_is_relayed_and_refunded_on_disk(self):
        self.worker.fake.issues[kit.REPO] = []
        self.click()
        self.work_and_relay()
        (job,) = self.worker.jobs.all().values()
        self.assertEqual(job["outcome"]["why"], "no_issue")
        self.assertTrue(job.get("refunded"))
        self.assertEqual(trial_gate.Usage(self.folder / "usage.json").counts(777)[:2], (0, 0))
        self.assertIn(trial_build.WHY["no_issue"], self.dm()[-1])
        self.assertIn("3 builds left today", self.dm()[-1])


if __name__ == "__main__":
    unittest.main()
