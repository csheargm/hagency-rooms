"""GPT review round 3 of solo review (ADR 0023): a bypass 👍 keeps its binding through dispatch (a rebind during
the agent choice, or before record_on, sends nothing; the agent refuses a task for another binding); a room that
stops during the final GitHub checks of an admin merge is never merged, and the room is read in one snapshot;
a ruleset is dropped from the record on removal only on GitHub's own 404, and a 408 PUT may have landed.
Run: .venv/bin/python -m unittest tests.test_solo_round3"""
import asyncio
import unittest
from types import SimpleNamespace
from unittest import mock

from adapters.agents import solo_github
from common import github, intents, solo_review
from server import pm_solo_rules
from tests.test_solo_github import OTHER, REPO, FakeGitHub, solo_github_state
from tests.test_solo_merge_recheck import Shifting
from tests.test_solo_nightly import LostReadBack
from tests.test_solo_review import CX, Base


class BypassBindingThroughDispatch(Base):
    def asked(self):
        """Solo review on with its 👍; the bypass question is waiting for its own 👍."""
        self.run_(self.lp.act(self.room, CX, intents.classify("@pm allow solo review")))
        self.thumb()
        self.assertTrue(self.lp.pending["!r"].get("bypass"))

    def rebind_during(self, name):
        real = getattr(self.lp, name)

        async def a_to_b_to_a(*args, **kw):
            self.lp.client.bind("o/other")
            self.lp.client.bind(REPO)         # the same repo again, but another binding
            return await real(*args, **kw)
        setattr(self.lp, name, a_to_b_to_a)

    def test_a_rebind_during_the_agent_choice_sends_nothing(self):
        self.asked()
        self.rebind_during("ruleset_agent")
        self.thumb()
        self.assertEqual(self.tasks(solo_review.TASK_KIND), [])
        self.assertIn(pm_solo_rules.BYPASS_MOVED, [s for s, _, _ in self.said])

    def test_a_rebind_just_before_record_on_sends_nothing(self):
        self.asked()
        self.rebind_during("record_on")
        self.thumb()
        self.assertEqual(self.tasks(solo_review.TASK_KIND), [])

    def test_an_off_and_on_during_the_agent_choice_sends_nothing(self):
        self.asked()
        real = self.lp.ruleset_agent

        async def off_and_on(*args, **kw):
            self.lp.note_solo_off("!r")       # solo_off's own count; the switch itself reads on again
            return await real(*args, **kw)
        self.lp.ruleset_agent = off_and_on
        self.thumb()
        self.assertEqual(self.tasks(solo_review.TASK_KIND), [])
        self.assertIn(pm_solo_rules.BYPASS_OFF, [s for s, _, _ in self.said])

    def test_the_task_names_the_binding_its_thumb_was_given_under(self):
        self.asked()
        binding = self.lp.client.events[github.LEVEL_EVENT]["event_id"]
        self.thumb()
        task = self.tasks(solo_review.TASK_KIND)[-1]
        self.assertEqual((task["on"], task["binding"]), (True, binding))


def room(binding_id, level="autonomous"):
    events = [{"type": solo_review.SOLO_EVENT, "state_key": "", "sender": "@pm:s",
               "content": solo_review.content(True, [], REPO)},
              {"type": github.LEVEL_EVENT, "state_key": "", "sender": "@pm:s", "event_id": binding_id,
               "content": {"level": level, "repos": [REPO]}}]
    return SimpleNamespace(user_id="@cx-agent:s", room_get_state=mock.AsyncMock(return_value=solo_github_state(events)))


class AgentChecksTheBinding(unittest.TestCase):
    def repo_for(self, client, task):
        with mock.patch.object(github, "bound_repo", lambda r: r):
            return asyncio.run(solo_review.task_repo(client, "!r", task))

    def test_a_task_for_another_binding_of_the_same_repo_is_refused(self):
        self.assertIsNone(self.repo_for(room("$bind2"), {"repo": REPO, "binding": "$bind1"}))
        self.assertEqual(self.repo_for(room("$bind1"), {"repo": REPO, "binding": "$bind1"}), REPO)

    def test_the_room_is_read_once_for_an_admin_merge(self):
        """GPT review round 3: binding, mode and solo state from one snapshot (two reads let a switch land between)."""
        client = room("$b")
        with mock.patch.object(github, "bound_repo", lambda r: r):
            self.assertTrue(asyncio.run(solo_review.still_allowed(client, "!r", REPO)))
            self.assertFalse(asyncio.run(solo_review.still_allowed(room("$b", "assist"), "!r", REPO)))
        self.assertEqual(client.room_get_state.await_count, 1)


class StopDuringFinalChecks(Shifting):
    """The room is switched off while the last GitHub reads (the final gate) run."""
    def __init__(self, **kw):
        super().__init__(**kw)
        self.allowed = True

    async def run_json(self, args, agent=None):
        if args[:2] == ["pr", "view"] and self.reads["pr"] >= 1:
            self.allowed = False              # the second PR read is the final gate's
        return await super().run_json(args, agent)


class RoomRecheckedAfterTheLastGate(unittest.TestCase):
    def test_switched_off_during_the_final_gate_never_merges(self):
        gh = StopDuringFinalChecks()

        async def still():
            return gh.allowed
        with gh.patch(), self.assertRaisesRegex(ValueError, "switched off"):
            asyncio.run(solo_github.admin_merge("cx-agent", REPO, 7, 9, "abc", still))
        self.assertEqual(gh.ran, [])


class MisleadingNotFound(FakeGitHub):
    """Reading the ruleset fails with words that mention 404, but no response from GitHub came."""
    async def run_json(self, args, agent=None):
        if args[1] == f"repos/{REPO}/rulesets/42":
            raise github.GitHubError("gh api failed: proxy error 404 while reconnecting")
        return await super().run_json(args, agent)


class RemovalOnlyOnGitHubs404(unittest.TestCase):
    def go(self, gh, on=False, ids=(42,)):
        with gh.patch():
            return asyncio.run(solo_github.ruleset("cx-agent", "codex", None, {"repo": REPO, "on": on, "rulesets": ids}))

    def test_an_error_that_mentions_404_keeps_the_ruleset_on_record(self):
        gh = MisleadingNotFound(bypass=[OTHER, solo_review.ADMIN_BYPASS])
        with self.assertRaisesRegex(ValueError, "proxy error 404"):   # nothing reported gone: still recorded
            self.go(gh)
        self.assertIn(solo_review.ADMIN_BYPASS, gh.rulesets[42]["bypass_actors"])

    def test_githubs_own_404_drops_it(self):
        gh = FakeGitHub(bypass=[OTHER, solo_review.ADMIN_BYPASS])
        gh.missing.add(42)
        self.assertEqual(self.go(gh)["gone"], [42])

    def test_a_put_timed_out_with_408_may_have_landed_and_is_unsure(self):
        gh = LostReadBack(put_error="gh: Request Timeout (HTTP 408)", status_line="HTTP/2.0 408 Request Timeout\n",
                          bypass=[OTHER])
        out = self.go(gh, on=True, ids=())
        self.assertEqual((out["changed"], out[solo_review.UNSURE]), ([], [42]))
        self.assertEqual(len(gh.puts), 1)     # the fake let it land: a 408 is not a refusal


if __name__ == "__main__":
    unittest.main()
