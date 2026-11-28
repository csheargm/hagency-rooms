"""GPT review round 2 of the solo admin merge (ADR 0023): the PR's base, the default branch and the branch's rules
are read again right before `gh pr merge --admin`, so a PR retargeted meanwhile (same head) or a rule tightened
to "must be up to date" after the first read is a person's merge, not an admin one.
Run: .venv/bin/python -m unittest tests.test_solo_merge_recheck"""
import asyncio
import unittest

from adapters.agents import solo_github
from tests.test_solo_github import FakeGitHub, REPO
from tests.test_solo_nightly import PR, STRICT


class Shifting(FakeGitHub):
    """The PR, the default branch and the branch's rules as GitHub shows them; *_after: from the second read on."""
    def __init__(self, pr_after=None, rules_after=None, branch_after=None, **kw):
        super().__init__(**kw)
        self.pr, self.reads = dict(PR), {"pr": 0, "rules": 0, "repo": 0}
        self.pr_after, self.rules_after, self.branch_after = pr_after, rules_after, branch_after

    async def run_json(self, args, agent=None):
        if args[:2] == ["pr", "view"]:
            self.reads["pr"] += 1
            return {**self.pr, **(self.pr_after or {})} if self.reads["pr"] > 1 else self.pr
        if args[:2] == ["repo", "view"]:
            self.reads["repo"] += 1
            if self.branch_after and self.reads["repo"] > 1:
                return {"defaultBranchRef": {"name": self.branch_after}}
        if args[1].startswith(f"repos/{REPO}/rules/branches/"):
            self.reads["rules"] += 1
            return [*self.rules, *(self.rules_after or [])] if self.reads["rules"] > 1 else self.rules
        return await super().run_json(args, agent)


class RecheckBeforeMerge(unittest.TestCase):
    def merge(self, gh, still=None):
        with gh.patch():
            return asyncio.run(solo_github.admin_merge("cx-agent", REPO, 7, 9, "abc", still))

    def test_unchanged_it_merges_after_reading_everything_again(self):
        gh = Shifting()
        self.merge(gh)
        self.assertEqual(gh.ran[-1][-3:], ["--admin", "--match-head-commit", "abc"])
        self.assertEqual((gh.reads["pr"], gh.reads["rules"], gh.reads["repo"]), (2, 2, 2))

    def test_a_pr_retargeted_with_the_same_head_is_never_merged(self):
        gh = Shifting(pr_after={"baseRefName": "release"})
        with self.assertRaisesRegex(ValueError, "isn't ready at the reviewed commit into main"):
            self.merge(gh)
        self.assertEqual(gh.ran, [])

    def test_a_rule_tightened_to_up_to_date_after_the_first_read_is_a_persons_merge(self):
        """The room re-check (still) runs between the reads: a rule set meanwhile is seen by the last one."""
        gh = Shifting(rules_after=[STRICT])
        with self.assertRaisesRegex(ValueError, "a repo admin merges it on GitHub"):
            self.merge(gh)
        self.assertEqual(gh.ran, [])

    def test_classic_strict_set_meanwhile_is_a_persons_merge_too(self):
        gh = Shifting()

        async def still():
            gh.protection = {"required_status_checks": {"strict": True, "contexts": ["ci"]}}
            return True
        with self.assertRaisesRegex(ValueError, "a repo admin merges it on GitHub"):
            self.merge(gh, still)
        self.assertEqual(gh.ran, [])

    def test_a_default_branch_changed_meanwhile_is_a_persons_merge(self):
        gh = Shifting(branch_after="trunk")
        with self.assertRaisesRegex(ValueError, "default branch changed"):
            self.merge(gh)
        self.assertEqual(gh.ran, [])


if __name__ == "__main__":
    unittest.main()
