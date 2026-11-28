"""GPT review round 5 of solo review (ADR 0023): a classic-protection 200 must be a real protection object, or no
--admin merge; a Matrix read error during one ruleset's recheck refuses only that ruleset, keeping what already
changed; agents on any commit before the round-5 fix (the pool and harness commits included) are held.
Run: .venv/bin/python -m unittest tests.test_solo_round5"""
import asyncio
import unittest

from adapters.agents import solo_protection_shape, tasks
from common import code_report, solo_review
from tests.test_solo_classic_status import protection_response
from tests.test_solo_github import REPO, AdminMerge, FakeGitHub
from tests import test_solo_round4 as round4

MALFORMED = ({}, {"message": "Not Found"}, {"url": 7},
             {"url": "u", "required_status_checks": {"checks": [None]}},
             {"url": "u", "required_status_checks": {"checks": [{"context": 5}]}},
             {"url": "u", "required_status_checks": {"checks": [{"context": "ci", "app_id": "15368"}]}},
             {"url": "u", "required_status_checks": {"contexts": [None]}},
             {"url": "u", "required_status_checks": {"contexts": "ci"}},
             {"url": "u", "required_status_checks": []},
             {"url": "u", "required_status_checks": {"strict": "yes"}},
             {"url": "u", "required_signatures": True},
             {"url": "u", "lock_branch": {"enabled": "true"}},
             {"url": "u", "required_pull_request_reviews": []},
             {"url": "u", "restrictions": ["someone"]})
# Committer times (git log -1 --format=%ct): the pool and harness commits that passed the round-4 cutoff without the
# solo fixes (9749408, 1de77d6), and the round-4 solo fix itself (212a651).
BEFORE_FIX = (1795899261, 1795899420, 1795899697)


class MalformedProtection(AdminMerge):
    def test_a_malformed_200_never_reaches_admin(self):
        for prot in MALFORMED:
            gh = FakeGitHub()
            gh.protection = prot

            async def run(args, agent=None, _gh=gh, _prot=prot, **kw):
                if args[1].endswith("/protection"):
                    return protection_response(_prot, raw=True)     # exactly this body, no url added
                return await FakeGitHub.run(_gh, args, agent, **kw)
            gh.run = run
            with self.subTest(prot=prot):
                with self.assertRaisesRegex(ValueError, "a person merges"):
                    self.merge(gh)
                self.assertFalse(any("--admin" in a for a in gh.ran))

    def test_a_real_protection_object_still_merges(self):
        gh = FakeGitHub()
        gh.protection = {"required_status_checks": {"strict": False, "contexts": ["ci"],
                                                    "checks": [{"context": "ci", "app_id": None}]},
                         "enforce_admins": {"enabled": False}, "required_signatures": {"enabled": False},
                         "required_pull_request_reviews": {"require_code_owner_reviews": False}, "restrictions": None}
        self.merge(gh)
        self.assertIn("--admin", gh.ran[-1])

    def test_the_shape_check_names_what_is_wrong(self):
        self.assertIsNone(solo_protection_shape.problem({"url": "u"}))
        self.assertEqual(solo_protection_shape.problem({}), "no protection url")


class RecheckReadError(unittest.TestCase):
    def test_a_matrix_error_on_the_second_ruleset_keeps_the_first(self):
        gh = FakeGitHub(extra_rules=[{"type": "pull_request", "ruleset_id": 43}])
        answers = iter([True, OSError("Matrix unreachable")])

        async def still():
            answer = next(answers)
            if isinstance(answer, Exception):
                raise answer
            return answer
        with gh.patch():
            out = asyncio.run(tasks.handle("cx-agent", "codex", None, {"kind": solo_review.TASK_KIND, "repo": REPO,
                                                                       "on": True, "_still": still}))
        self.assertEqual(out["changed"], [42])
        self.assertIn("couldn't read the room", out["error"])
        self.assertEqual([p for p, _ in gh.puts], [f"repos/{REPO}/rulesets/42"])


class CutoffAfterEveryEarlierCommit(round4.VersionGate):
    def test_every_earlier_build_is_held_for_add_removal_and_merge(self):
        for when in BEFORE_FIX:
            code = {**round4.PRE_FIX, "time": when}
            for step in (code_report.SOLO_ADD, "solo_ruleset", code_report.SOLO_MERGE):
                with self.subTest(time=when, step=step):
                    self.assertFalse(code_report.runs_task(code, step))
            self.code = code
            for on, ids in ((True, []), (False, [42])):
                with self.subTest(time=when, on=on):
                    self.said[:] = []
                    self.run_(self.lp.ask_ruleset(self.room, round4.CX, on, ids, REPO))
                    self.assertEqual(self.tasks(solo_review.TASK_KIND), [])
                    self.assertIn("needs an update first", self.said[-1][0])

    def test_the_fix_and_later_pass(self):
        for when in (code_report.SOLO_FIXED, code_report.SOLO_FIXED + 1):
            for step in (code_report.SOLO_ADD, "solo_ruleset", code_report.SOLO_MERGE):
                with self.subTest(time=when, step=step):
                    self.assertTrue(code_report.runs_task({**round4.PRE_FIX, "time": when}, step))


class EarlierBuildMerge(round4.version_gate.Gate):
    def test_dispatch_holds_a_merge_for_each_earlier_build_and_sends_it_after(self):
        for when, held in (*((t, True) for t in BEFORE_FIX), (code_report.SOLO_FIXED, False)):
            with self.subTest(time=when):
                self.codes["cx-agent"], self.said[:] = {**round4.PRE_FIX, "time": when}, []
                item = self.approved(False)
                self.assertEqual((item["stage"] == "stopped", len(self.tasks("merge"))), (held, 0 if held else 1))


if __name__ == "__main__":
    unittest.main()
