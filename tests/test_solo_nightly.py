"""Nightly review of solo review (ADR 0023): an admin merge never runs where the rules require the PR to be up
to date with its base; a bypass write undone by a concurrent change is retried, then refused; a 👍 never
switches solo review on for a repo the room was rebound away from while it was written; and a ruleset answer
from the agent asked still counts after its owner left the room.
Run: .venv/bin/python -m unittest tests.test_solo_nightly"""
import asyncio
import os
import unittest
from types import SimpleNamespace
from unittest import mock

from adapters.agents import solo_bypass_write, solo_github
from common import github, intents, solo_review
from tests.test_solo_github import GREEN, OTHER, REPO, FakeGitHub
from tests import test_solo_late_answer as late   # the module, so its own tests aren't collected here again
from tests.test_solo_review import CX, Base

STRICT = {"type": "required_status_checks", "ruleset_id": 42, "parameters": {
    "strict_required_status_checks_policy": True, "required_status_checks": [{"context": "ci"}]}}
PR = {"state": "OPEN", "mergeable": "MERGEABLE", "mergeStateStatus": "BLOCKED", "headRefOid": "abc",
      "baseRefName": "main", "reviewDecision": "REVIEW_REQUIRED", "statusCheckRollup": GREEN}


class Compared(FakeGitHub):
    def __init__(self, **kw):
        super().__init__(**kw)
        self.compared = []
        self.pr = dict(PR)

    async def run_json(self, args, agent=None):
        if args[0] == "api" and args[1].startswith(f"repos/{REPO}/compare/"):
            self.compared.append(args[1])
            return {"behind_by": 0}
        return await super().run_json(args, agent)


class StaleHead(unittest.TestCase):
    def merge(self, gh):
        with gh.patch():
            return asyncio.run(solo_github.admin_merge("cx-agent", REPO, 7, 9, "abc"))

    def test_an_up_to_date_rule_is_always_a_persons_merge(self):
        """GPT review: a compare before the merge still raced a base that moved after it (GitHub has no "merge only
        if the base is X"), so a ruleset or classic strict rule is never merged with --admin, up to date or not."""
        ruleset = Compared(extra_rules=[STRICT])
        classic = Compared()
        classic.protection = {"required_status_checks": {"strict": True, "contexts": ["ci"]}}
        for gh in (ruleset, classic):
            with self.subTest(gh=gh), self.assertRaisesRegex(ValueError, "a repo admin merges it on GitHub"):
                self.merge(gh)
            self.assertEqual((gh.ran, gh.compared), ([], []))

    def test_no_up_to_date_rule_merges_at_the_reviewed_commit(self):
        gh = Compared()
        self.merge(gh)
        self.assertEqual((gh.compared, gh.ran[-1][-3:]), ([], ["--admin", "--match-head-commit", "abc"]))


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


class LostReadBack(FakeGitHub):
    """The PUT lands, then reading the ruleset back fails (or the PUT itself fails after GitHub took it). A
    status line (gh api --include) is GitHub's own answer: a 4xx is refused before anything is written."""
    def __init__(self, put_error=None, status_line="", **kw):
        super().__init__(**kw)
        self.put_error, self.status_line, self.wrote = put_error, status_line, False

    async def run_json(self, args, agent=None):
        if self.wrote and args[1].startswith(f"repos/{REPO}/rulesets/"):
            raise solo_github.GitHubError("gh api failed: connection reset")
        return await super().run_json(args, agent)

    async def run(self, args, agent=None, **kw):
        put = args[:3] == ["api", "-X", "PUT"]
        if put and self.status_line.startswith("HTTP/2.0 4") and not self.status_line.startswith("HTTP/2.0 408"):
            self.ran.append(args)             # refused: GitHub wrote nothing (a 408 timeout may have landed)
            raise solo_github.GitHubError(self.put_error, self.status_line)
        out = await super().run(args, agent, **kw)
        self.wrote = self.wrote or put
        if self.put_error and put:
            raise solo_github.GitHubError(self.put_error, self.status_line)
        return out


class UnconfirmedBypass(unittest.TestCase):
    """GPT review: a bypass that landed but couldn't be read back went unrecorded, so switching off left it."""
    def go(self, gh, on=True, ids=()):
        with gh.patch():
            return asyncio.run(solo_github.ruleset("cx-agent", "codex", None, {"repo": REPO, "on": on, "rulesets": ids}))

    def test_a_failed_read_back_or_a_write_without_a_4xx_is_reported_as_unsure(self):
        """GPT review round 2: words like "HTTP 4" in a message never decide it; a 5xx may have landed too."""
        for gh in (LostReadBack(bypass=[OTHER]), LostReadBack(put_error="gh api timed out", bypass=[OTHER]),
                   LostReadBack(put_error="gh: proxy said HTTP 404 page", bypass=[OTHER]),
                   LostReadBack(put_error="gh: Bad gateway (HTTP 502)", status_line="HTTP/2.0 502 Bad Gateway\n",
                                bypass=[OTHER])):
            with self.subTest(put_error=gh.put_error):
                out = self.go(gh)
                self.assertEqual((out["changed"], out[solo_review.UNSURE]), ([], [42]))
                self.assertIn("couldn't confirm", out["error"])

    def test_a_write_github_refused_is_not_unsure_and_changed_nothing(self):
        gh = LostReadBack(put_error="gh: Resource not accessible (HTTP 403)", status_line="HTTP/2.0 403 Forbidden\n",
                          bypass=[OTHER])
        with self.assertRaisesRegex(ValueError, "must be the repo's admin"):
            self.go(gh)
        self.assertEqual((gh.puts, gh.rulesets[42]["bypass_actors"]), ([], [OTHER]))

    def test_an_unconfirmed_removal_raises_and_stays_on_record(self):
        with self.assertRaisesRegex(ValueError, "connection reset"):   # nothing reported changed: still recorded
            self.go(LostReadBack(bypass=[OTHER, solo_review.ADMIN_BYPASS]), on=False, ids=[42])


TWO = {"type": "pull_request", "ruleset_id": 43, "ruleset_source_type": "Repository"}


class TempFileTrouble(unittest.TestCase):
    """GPT review round 2: an OSError removing the request's temp file escaped the per-ruleset handler, so a
    bypass that landed (and every earlier ruleset's result) was lost."""
    def go(self, gh):
        with gh.patch():
            return asyncio.run(solo_github.ruleset("cx-agent", "codex", None, {"repo": REPO, "on": True}))

    def test_a_cleanup_error_never_discards_what_was_written(self):
        left, real = [], os.unlink

        def stuck(path):
            left.append(path)
            raise PermissionError(path)
        self.addCleanup(lambda: [real(p) for p in left if os.path.exists(p)])
        gh = FakeGitHub(bypass=[OTHER], extra_rules=[TWO])
        with mock.patch.object(solo_bypass_write.os, "unlink", stuck):
            out = self.go(gh)
        self.assertEqual((out["changed"], "error" in out, len(left)), ([42, 43], False, 2))

    def test_a_request_that_couldnt_be_prepared_keeps_the_earlier_results(self):
        real = solo_bypass_write.tempfile.NamedTemporaryFile
        calls = iter([real, mock.Mock(side_effect=OSError("disk full"))])
        gh = FakeGitHub(bypass=[OTHER], extra_rules=[TWO])
        with mock.patch.object(solo_bypass_write.tempfile, "NamedTemporaryFile",
                               lambda *a, **kw: next(calls)(*a, **kw)):
            out = self.go(gh)
        self.assertEqual((out["changed"], out[solo_review.UNSURE]), ([42], []))
        self.assertIn("nothing was sent", out["error"])


class UnsureRecorded(Base):
    def test_flow_an_unsure_bypass_is_recorded_and_switching_off_takes_it_out(self):
        self.enable()
        self.answer(self.job(), on=True, changed=[], already=[], **{solo_review.UNSURE: [42]},
                    error="I may have let repo admins past the ruleset but couldn't confirm it")
        rec = self.recorded()
        self.assertEqual((rec["bypass_added"], rec["ok"]), ([42], False))
        self.run_(self.lp.act(self.room, CX, intents.SOLO_OFF))
        off = self.tasks(solo_review.TASK_KIND)[-1]
        self.assertEqual((off["on"], off["rulesets"]), (False, [42]))


class RebindWhileWritten(Base):
    def confirm(self):
        """The 👍 to the question asked under the room's binding now (its repo and binding event)."""
        return self.lp.solo_confirmed(self.room, CX, REPO, binding=self.lp.client.events[github.LEVEL_EVENT]["event_id"])

    def test_a_rebind_between_the_read_and_the_write_switches_nothing_on(self):
        confirm = self.confirm()
        self.lp.client.bind("o/other")        # the room's repo now; the read just before still said REPO
        with mock.patch("common.room_state.repo_of", mock.AsyncMock(return_value=REPO)):
            err = self.run_(confirm)
        self.assertFalse(self.recorded()["on"])
        self.assertIn("repo changed since I asked", err)

    def test_a_rebind_between_the_switchs_read_and_its_write_waits_for_the_write(self):
        """GPT review: the switch and the binding were written under two locks, so a rebind could land between
        write_solo's read of the binding and its write. Now the rebind waits for the binding lock."""
        self.lp.kick, order, real, reads = (lambda: None), [], solo_review.read, []

        async def read_then_rebind(client, rid, strict=False):
            state = await real(client, rid, strict=strict)
            reads.append(rid)
            if len(reads) == 2:               # record_on's own read, then write_solo's, under the lock
                order.append("read")
                rebind = asyncio.ensure_future(self.lp.write_level("!r", None, "o/other"))
                for _ in range(5):
                    await asyncio.sleep(0)    # the rebind runs as far as it can
                order.append(("bound", (await real(client, rid))["bound"]))
                self.addCleanup(lambda: rebind.done() or rebind.cancel())
                self.rebind = rebind
            return state

        async def go():
            with mock.patch("common.solo_review.read", read_then_rebind):
                err = await self.confirm()
                await self.rebind
            return err
        self.assertIsNone(self.run_(go()))
        self.assertEqual(order, ["read", ("bound", REPO)])        # the rebind waited for the switch's write
        self.assertEqual(self.recorded()["repo"], REPO)
        self.assertEqual(self.run_(solo_review.read(self.lp.client, "!r"))["bound"], "o/other")   # landed after it

    def test_a_rebind_after_records_read_switches_nothing_on(self):
        """The confirmed repo is carried into record_on: a rebind between its read and its write refuses."""
        async def rebind(rid, state, repo):
            self.lp.client.bind("o/other")
            return False
        self.lp.drop_other_repo = rebind
        err = self.run_(self.confirm())
        self.assertIn("repo changed since I asked", err)
        self.assertFalse(self.recorded()["on"])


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
