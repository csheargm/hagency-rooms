"""Nightly review of solo review (ADR 0023): an admin merge never lands a head that is behind a base its rules
require it to be up to date with; a bypass write undone by a concurrent change is retried, then refused; a 👍 never
switches solo review on for a repo the room was rebound away from while it was written; and a ruleset answer
from the agent asked still counts after its owner left the room.
Run: .venv/bin/python -m unittest tests.test_solo_nightly"""
import asyncio
import unittest
from types import SimpleNamespace
from unittest import mock

from adapters.agents import solo_github
from common import github, solo_review
from tests.test_solo_github import GREEN, OTHER, REPO, FakeGitHub
from tests import test_solo_late_answer as late   # the module, so its own tests aren't collected here again
from tests.test_solo_review import CX, Base

STRICT = {"type": "required_status_checks", "ruleset_id": 42, "parameters": {
    "strict_required_status_checks_policy": True, "required_status_checks": [{"context": "ci"}]}}
PR = {"state": "OPEN", "mergeable": "MERGEABLE", "mergeStateStatus": "BLOCKED", "headRefOid": "abc",
      "baseRefName": "main", "reviewDecision": "REVIEW_REQUIRED", "statusCheckRollup": GREEN}


class Compared(FakeGitHub):
    def __init__(self, behind=0, **kw):
        super().__init__(**kw)
        self.behind, self.compared = behind, []
        self.pr = dict(PR)

    async def run_json(self, args, agent=None):
        if args[0] == "api" and args[1].startswith(f"repos/{REPO}/compare/"):
            self.compared.append(args[1])
            return {"behind_by": self.behind}
        return await super().run_json(args, agent)


class StaleHead(unittest.TestCase):
    def merge(self, gh):
        with gh.patch():
            return asyncio.run(solo_github.admin_merge("cx-agent", REPO, 7, 9, "abc"))

    def test_behind_a_base_it_must_be_current_with_is_never_merged(self):
        """GitHub says BLOCKED (the review), not BEHIND, so the compare decides."""
        ruleset = Compared(behind=2, extra_rules=[STRICT])
        classic = Compared(behind=1)
        classic.protection = {"required_status_checks": {"strict": True, "contexts": ["ci"]}}
        for gh in (ruleset, classic):
            with self.subTest(gh=gh), self.assertRaisesRegex(ValueError, "behind main"):
                self.merge(gh)
            self.assertEqual(gh.ran, [])
            self.assertEqual(gh.compared, [f"repos/{REPO}/compare/main...abc"])

    def test_up_to_date_merges_at_the_reviewed_commit(self):
        gh = Compared(behind=0, extra_rules=[STRICT])
        self.merge(gh)
        self.assertEqual(gh.ran[-1][-2:], ["--match-head-commit", "abc"])

    def test_no_up_to_date_rule_no_compare(self):
        gh = Compared(behind=5)
        self.merge(gh)
        self.assertEqual((gh.compared, gh.ran[-1][-3]), ([], "--admin"))

    def test_an_unreadable_compare_is_a_persons_merge(self):
        gh = Compared(extra_rules=[STRICT])

        async def broken(args, agent=None):
            if args[1].startswith(f"repos/{REPO}/compare/"):
                return {"message": "Not Found"}
            return await Compared.run_json(gh, args, agent)
        with mock.patch.multiple(solo_github, run_json=broken, run=gh.run), \
                self.assertRaisesRegex(ValueError, "a person merges"):
            asyncio.run(solo_github.admin_merge("cx-agent", REPO, 7, 9, "abc"))
        self.assertEqual(gh.ran, [])


class Clobbered(FakeGitHub):
    """Someone else writes the bypass list right after each of ours, `undo` times."""
    def __init__(self, undo, **kw):
        super().__init__(**kw)
        self.undo = undo

    async def run(self, args, agent=None, **kw):
        out = await super().run(args, agent, **kw)
        if args[:3] == ["api", "-X", "PUT"] and self.undo:
            self.undo -= 1
            self.rulesets[42]["bypass_actors"] = [OTHER, {"actor_id": 3, "actor_type": "Team", "bypass_mode": "always"}]
        return out


class ConcurrentBypass(unittest.TestCase):
    def go(self, gh, on=True, ids=()):
        with gh.patch():
            return asyncio.run(solo_github.ruleset("cx-agent", "codex", None, {"repo": REPO, "on": on, "rulesets": ids}))

    def test_a_write_undone_meanwhile_is_tried_again_from_a_fresh_read(self):
        gh = Clobbered(undo=1, bypass=[OTHER])
        out = self.go(gh)
        self.assertEqual(out["changed"], [42])
        self.assertEqual(len(gh.puts), 2)
        self.assertIn({"actor_id": 3, "actor_type": "Team", "bypass_mode": "always"}, gh.puts[1][1]["bypass_actors"])
        self.assertIn(solo_review.ADMIN_BYPASS, gh.rulesets[42]["bypass_actors"])

    def test_always_undone_is_refused_plainly_not_reported_done(self):
        gh = Clobbered(undo=99, bypass=[OTHER])
        with self.assertRaisesRegex(ValueError, "someone else changed the bypass list"):
            self.go(gh)
        self.assertEqual(len(gh.puts), solo_github.BYPASS_TRIES)

    def test_taking_it_out_is_read_back_too(self):
        gh = FakeGitHub(bypass=[OTHER, solo_review.ADMIN_BYPASS])
        out = self.go(gh, on=False, ids=[42])
        self.assertEqual((out["changed"], gh.rulesets[42]["bypass_actors"]), ([42], [OTHER]))


class RebindWhileWritten(Base):
    def test_a_rebind_between_the_read_and_the_write_switches_nothing_on(self):
        self.lp.client.bind("o/other")        # the room's repo now; the read just before still said REPO
        with mock.patch("common.room_state.repo_of", mock.AsyncMock(return_value=REPO)):
            err = self.run_(self.lp.solo_confirmed(self.room, CX, REPO))
        self.assertFalse(self.recorded()["on"])
        self.assertIn("repo changed since I asked", err)


class OwnerLeft(Base):
    posted_during_restart = late.LateAnswer.posted_during_restart

    def setUp(self):
        super().setUp()
        self.lp.busy, self.lp.started_ms = set(), 10 ** 13      # as LateAnswer: @pm started after it was posted
        self.lp.sync_point = SimpleNamespace(first_time=lambda e: True)
        self.lp.refresh_boards, self.lp.kick = mock.AsyncMock(), (lambda: None)

    def test_the_asked_agents_answer_counts_after_its_owner_left(self):
        self.enable()
        job = self.job()
        self.agents = []                      # agents_in: its owner isn't in the room anymore
        self.posted_during_restart(job, on=True, changed=[42])
        self.assertEqual(self.recorded()["bypass_added"], [42])
        self.assertEqual(self.lp.solo_jobs(), {})

    def test_another_agent_without_its_owner_still_doesnt_count(self):
        self.enable()
        job = self.job()
        self.agents, self.lp.user_id = [], "@pm:bridge.localhost"
        content = {github.RESULT_KEY: {"kind": solo_review.TASK_KIND, "task_id": job["task_id"], "on": True,
                                       "changed": [42]}}
        event = SimpleNamespace(server_timestamp=10 ** 14, event_id="$x", sender="@mallory-agent:bridge.localhost",
                                source={"content": content})
        self.run_(self.lp.on_message(self.room, event))
        self.assertEqual(self.recorded()["bypass_added"], [])
        self.assertIn(job["task_id"], self.lp.solo_jobs())


if __name__ == "__main__":
    unittest.main()
