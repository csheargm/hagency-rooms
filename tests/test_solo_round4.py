"""GPT review round 4 of solo review (ADR 0023): agents on code from before the round-4 fixes are held for adding
the bypass, a solo merge and taking the bypass out ("needs an update first"); an off since the 👍 wins even when
the switch is already recorded for the repo (record_on's early return); the add task names the switch event its 👍
stands for, and the agent re-reads binding, switch and repo in ONE snapshot right before each bypass write, so an
off and on again after the task went out changes nothing; a removal's bare 404 keeps the ruleset on record.
Run: .venv/bin/python -m unittest tests.test_solo_round4"""
import asyncio
import itertools
from unittest import mock

from adapters.agents import solo_github
from common import code_report, intents, registry, solo_review
from server import pm_solo_code
from tests.test_solo_github import OTHER, REPO, FakeGitHub
from tests.test_solo_review import CX, Base
from tests import test_solo_version_gate as version_gate

PRE_FIX = {"commit": "f" * 40, "time": 1795898886, "own": False}   # fc95295: the round-3 code, before these fixes
FIXED = {**PRE_FIX, "time": code_report.SOLO_FIXED}
REAL_GATE = code_report.runs_task                              # Base lets every code run everything


class VersionGate(Base):
    EXPLICIT_OFF = False

    def setUp(self):
        super().setUp()
        self.code = PRE_FIX
        for target, value in (("common.code_report.runs_task", REAL_GATE),
                              ("common.registry.find", lambda owner, agent: {registry.CODE: self.code}),
                              ("server.console_auto_update.update_for_task", mock.AsyncMock(return_value=True))):
            patcher = mock.patch(target, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_a_pre_fix_agent_is_held_for_every_bypass_change(self):
        for on, ids in ((True, []), (False, [42])):
            with self.subTest(on=on):
                self.run_(self.lp.ask_ruleset(self.room, CX, on, ids, REPO))
                self.assertEqual(self.tasks(solo_review.TASK_KIND), [])
                self.assertIn("needs an update first", self.said[-1][0])

    def test_a_merge_needs_code_at_or_after_the_fix(self):
        self.assertFalse(code_report.runs_task(PRE_FIX, code_report.SOLO_MERGE))
        self.assertTrue(code_report.runs_task(FIXED, code_report.SOLO_MERGE))

    def test_a_fixed_agent_takes_the_bypass_out(self):
        self.code = FIXED
        self.run_(self.lp.ask_ruleset(self.room, CX, False, [42], REPO))
        self.assertEqual(self.tasks(solo_review.TASK_KIND)[-1]["rulesets"], [42])


class PreFixMerge(version_gate.Gate):
    def test_dispatch_holds_a_solo_merge_for_a_pre_fix_builder(self):
        for code, held in ((PRE_FIX, True), (FIXED, False)):
            with self.subTest(code=code["time"]):
                self.codes["cx-agent"], self.said[:] = code, []
                item = self.approved(False)
                self.assertEqual(item["stage"] == "stopped", held)
                # GPT round 5: the fixed build must actually get a merge task, not just "not stopped"
                self.assertEqual(len(self.tasks("merge")), 0 if held else 1)
                if not held:
                    self.assertIs(self.tasks("merge")[-1]["solo"], True)


class WithEventIds(Base):
    """Every write of the switch is a new event with its own id, as Synapse gives it."""
    def setUp(self):
        super().setUp()
        client, ids, real = self.lp.client, itertools.count(1), self.lp.client.room_put_state

        async def put(rid, kind, content, state_key=""):
            resp = await real(rid, kind, content, state_key)
            client.events[kind]["event_id"] = f"$solo{next(ids)}"
            return resp
        client.room_put_state = put

    def asked(self):
        self.run_(self.lp.act(self.room, CX, intents.classify("@pm allow solo review")))
        self.thumb()
        self.assertTrue(self.lp.pending["!r"].get("bypass"))

    def allowed(self, task):
        return self.run_(solo_review.add_allowed(self.lp.client, "!r", task))


class OffSinceTheThumb(WithEventIds):
    def test_an_off_during_record_on_sends_nothing_even_when_already_recorded(self):
        self.asked()
        self.assertEqual(self.recorded()["repo"], REPO)   # record_on's early return: already explicit for this repo
        real = self.lp.record_on

        async def off_and_on(*args, **kw):
            self.lp.note_solo_off("!r")       # an off (and on again) while record_on reads the room
            return await real(*args, **kw)
        self.lp.record_on = off_and_on
        self.thumb()
        self.assertEqual(self.tasks(solo_review.TASK_KIND), [])
        self.assertIn(pm_solo_code.OFF_MEANWHILE, [s for s, _, _ in self.said])

    def test_the_add_task_names_the_switch_event_and_the_agent_accepts_it(self):
        self.asked()
        self.thumb()
        task = self.tasks(solo_review.TASK_KIND)[-1]
        self.assertEqual(task[solo_review.SOLO_ID], self.lp.client.events[solo_review.SOLO_EVENT]["event_id"])
        self.assertTrue(self.allowed(task))

    def test_off_and_on_after_the_task_went_out_is_refused_by_the_agent(self):
        self.asked()
        self.thumb()
        task = self.tasks(solo_review.TASK_KIND)[-1]
        self.run_(self.lp.act(self.room, CX, intents.SOLO_OFF))
        self.run_(self.lp.solo_from_panel(self.room, CX, "on"))
        self.assertTrue(solo_review.live(self.recorded(), REPO))   # on again, same repo and binding
        self.assertFalse(self.allowed(task))

    def test_a_task_without_the_switch_event_or_binding_is_refused(self):
        self.asked()
        self.thumb()
        task = self.tasks(solo_review.TASK_KIND)[-1]
        self.assertFalse(self.allowed({k: v for k, v in task.items() if k != solo_review.SOLO_ID}))
        self.assertFalse(self.allowed({k: v for k, v in task.items() if k != "binding"}))

    def test_the_agent_re_reads_the_room_right_before_the_write(self):
        self.asked()
        self.thumb()
        task = self.tasks(solo_review.TASK_KIND)[-1]
        still = solo_review.recheck(self.lp.client, "!r", task)
        self.run_(self.lp.act(self.room, CX, intents.SOLO_OFF))
        self.run_(self.lp.solo_from_panel(self.room, CX, "on"))
        gh = FakeGitHub(bypass=[OTHER])
        with gh.patch(), self.assertRaisesRegex(ValueError, "a new 👍 is needed"):
            asyncio.run(solo_github.ruleset("cx-agent", "codex", None, {**task, "_still": still}))
        self.assertEqual(gh.puts, [])


class MaskedNotFound(FakeGitHub):
    """GitHub answers 404 for the ruleset, though it is still listed: access-masked, not gone."""
    def __init__(self, listed=True, **kw):
        super().__init__(**kw)
        self.listed = listed

    async def run_json(self, args, agent=None):
        if args[1].startswith(f"repos/{REPO}/rulesets?"):
            if self.listed is None:
                raise solo_github.GitHubError("gh: Not Found (HTTP 404)")
            return [{"id": i} for i in self.rulesets] if self.listed else []
        return await super().run_json(args, agent)


class RemovalKeepsAnAmbiguous404(WithEventIds):
    def removal_answered(self, gh):
        self.enable()
        self.answer(self.job(), on=True, changed=[42], already=[])
        self.run_(self.lp.act(self.room, CX, intents.SOLO_OFF))
        job, task = self.job(), self.tasks(solo_review.TASK_KIND)[-1]
        self.assertEqual((task["on"], task["rulesets"]), (False, [42]))
        gh.missing.add(42)
        with gh.patch():
            try:
                result = asyncio.run(solo_github.ruleset("cx-agent", "codex", None, task))
            except ValueError as e:           # tasks.handle reports a raise as the task's error
                result = {"kind": solo_review.TASK_KIND, "on": False, "error": str(e)}
        self.answer(job, **{k: v for k, v in result.items() if k != "kind"})
        return self.recorded()["bypass_added"]

    def test_a_404_for_a_ruleset_still_listed_keeps_it_on_record(self):
        self.assertEqual(self.removal_answered(MaskedNotFound(bypass=[solo_review.ADMIN_BYPASS])), [42])

    def test_a_404_with_an_unreadable_list_keeps_it_on_record(self):
        self.assertEqual(self.removal_answered(MaskedNotFound(listed=None, bypass=[solo_review.ADMIN_BYPASS])), [42])

    def test_a_404_for_a_ruleset_the_readable_list_lacks_drops_it(self):
        self.assertEqual(self.removal_answered(MaskedNotFound(listed=False, bypass=[solo_review.ADMIN_BYPASS])), [])
