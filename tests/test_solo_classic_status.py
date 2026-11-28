"""Classic branch protection is "none" only on GitHub's own 404 whose body says "Branch not protected", read from
ONE response with status and body (GPT review round 4: an access-masked 404 "Not Found", or a 200 whose body isn't
an object, let an admin merge go ahead with classic protection unknown). Anything else: a person merges.
Run: .venv/bin/python -m unittest tests.test_solo_classic_status"""
import asyncio
import json
import unittest
from unittest import mock

from adapters.agents import solo_bypass_write, solo_github
from common.github import GitHubError

REPO, PATH = "o/r", "repos/o/r/branches/main/protection"
NOT_PROTECTED = 'HTTP/2.0 404 Not Found\r\nContent-Type: application/json\r\n\r\n{"message": "Branch not protected"}'
PROT_URL = f"https://api.github.com/{PATH}"
MASKED = 'HTTP/2.0 404 Not Found\r\n\r\n{"message": "Not Found", "documentation_url": "https://docs.github.com"}'


def protection_response(prot, raw=False, path=PATH):
    """What `gh api PATH --include` gives for classic protection `prot` (None: GitHub's "Branch not protected"),
    with the "url" every real protection object carries; raw: the body exactly as given."""
    if prot is None:
        raise GitHubError("gh: Branch not protected (HTTP 404)", NOT_PROTECTED)
    return "HTTP/2.0 200 OK\r\nContent-Type: application/json\r\n\r\n" + json.dumps(
        prot if raw or not isinstance(prot, dict) else {"url": f"https://api.github.com/{path}", **prot})


def fakes(out: str, fails: bool):
    async def run_json(args, agent=None, **kw):
        raise AssertionError(f"read through a second request: {args}")

    async def run(args, agent=None, **kw):
        assert args == ["api", PATH, "--include"], args
        if fails:
            raise GitHubError("gh: failed (HTTP 404)", out)
        return out
    return mock.patch.multiple(solo_github, run_json=run_json, run=run), \
        mock.patch.multiple(solo_bypass_write, run_json=run_json, run=run)


class ClassicStatus(unittest.TestCase):
    def read(self, out, fails=True):
        a, b = fakes(out, fails)
        with a, b:
            return asyncio.run(solo_github.classic_protection("agent", REPO, "main"))

    def test_githubs_branch_not_protected_means_none(self):
        self.assertEqual(self.read(NOT_PROTECTED), {})

    def test_an_access_masked_404_fails_closed(self):
        with self.assertRaisesRegex(ValueError, "a person merges"):
            self.read(MASKED)

    def test_a_404_without_a_readable_body_fails_closed(self):
        with self.assertRaises(ValueError):
            self.read("HTTP/2.0 404 Not Found\r\n\r\n<html>")

    def test_words_saying_404_without_a_404_status_fail_closed(self):
        with self.assertRaises(ValueError):
            self.read('HTTP/2.0 502 Bad Gateway\r\n\r\n{"message": "Branch not protected"}')

    def test_no_response_fails_closed(self):
        with self.assertRaises(ValueError):
            self.read("")

    def test_a_malformed_200_fails_closed(self):
        for body in ("[]", "null", "not json", ""):
            with self.subTest(body=body), self.assertRaises(ValueError):
                self.read("HTTP/2.0 200 OK\r\n\r\n" + body, fails=False)

    def test_a_protection_object_is_read_from_the_same_response(self):
        prot = {"required_status_checks": {"strict": False, "contexts": ["ci"]}}
        self.assertEqual(self.read(protection_response(prot), fails=False), {"url": PROT_URL, **prot})


if __name__ == "__main__":
    unittest.main()
