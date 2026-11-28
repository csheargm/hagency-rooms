"""Classic branch protection is "none" only on GitHub's own 404 status line, never on words in an error
(GPT review round 3: a transport error mentioning "404" made the admin merge skip classic protection checks)."""
import asyncio
import unittest
from unittest import mock

from adapters.agents import solo_bypass_write, solo_github
from common.github import GitHubError

REPO, PATH = "o/r", "repos/o/r/branches/main/protection"


def fakes(status_line: str):
    async def run_json(args, agent=None, **kw):
        raise GitHubError("proxy said: upstream 404 page cached")
    async def run(args, agent=None, **kw):
        assert args == ["api", PATH, "--include", "--silent"], args
        if status_line.startswith("HTTP/2.0 404"):
            raise GitHubError("gh: Branch not protected (HTTP 404)", status_line)
        if not status_line:
            raise GitHubError("timeout")
        return status_line
    return mock.patch.multiple(solo_github, run_json=run_json, run=run), \
        mock.patch.multiple(solo_bypass_write, run_json=run_json, run=run)


class ClassicStatus(unittest.TestCase):
    def read(self, status_line):
        a, b = fakes(status_line)
        with a, b:
            return asyncio.run(solo_github.classic_protection("agent", REPO, "main"))

    def test_githubs_own_404_means_not_protected(self):
        self.assertEqual(self.read("HTTP/2.0 404 Not Found\n"), {})

    def test_words_saying_404_without_a_404_status_fail_closed(self):
        with self.assertRaises(ValueError):
            self.read("HTTP/2.0 200 OK\n")

    def test_no_response_fails_closed(self):
        with self.assertRaises(ValueError):
            self.read("")


if __name__ == "__main__":
    unittest.main()
