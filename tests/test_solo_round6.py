"""GPT review round 6: an incomplete or foreign protection object, a room recheck that never returns, and a
typing-sign cleanup that fails, each after work was already done."""
import asyncio
import unittest
import urllib.parse
from unittest import mock

from adapters.agents import bridge_typing, solo_room_check, solo_protection_shape as shape, tasks
from common import solo_review
from common.room_state import StateUnreadable
from tests.test_solo_github import REPO, FakeGitHub

PATH = "repos/o/r/branches/main/protection"
URL = f"https://api.github.com/{PATH}"
GOOD = {"url": URL, "required_status_checks": {"strict": True, "contexts": ["ci"], "checks": []}}


class Shape(unittest.TestCase):
    def test_a_real_object_for_this_branch_passes(self):
        self.assertIsNone(shape.problem(GOOD, PATH))

    def test_incomplete_or_foreign_bodies_fail_closed(self):
        for body in ({"url": URL, "required_status_checks": {}},                       # no strict, no contexts
                     {"url": URL, "required_status_checks": {"contexts": ["ci"]}},     # no strict
                     {"url": URL, "required_status_checks": {"strict": True}},         # no contexts
                     {"url": URL, "message": "Not Found"},                             # an error envelope with a url
                     {"url": "https://api.github.com/repos/o/other/branches/main/protection"},   # someone else's
                     {"url": "anything"}):
            with self.subTest(body=body), self.assertRaisesRegex(ValueError, "malformed"):
                shape.checked("o/r", body, PATH)


    def test_the_url_must_be_exactly_this_resource(self):        # round 7
        self.assertIsNone(shape.problem({**GOOD, "url": "https://api.github.com/repos/O/R/branches/main/protection"}, PATH))
        for url in ("https://api.github.com/repos/o/r/branches/Main/protection",          # another branch (case)
                    "https://evil.example/x#/repos/o/r/branches/main/protection",          # suffix in a fragment
                    "https://api.github.com/repos/o/r/branches/main/protection?x=1",
                    "http://api.github.com/repos/o/r/branches/main/protection",
                    "https://api.github.com/repos/o/r/x/branches/main/protection"):
            with self.subTest(url=url):
                self.assertEqual(shape.problem({**GOOD, "url": url}, PATH), "a url for something else")


    def test_bad_bytes_never_equal_a_branch_holding_the_replacement_character(self):   # round 8
        path = "repos/o/r/branches/" + urllib.parse.quote("a\ufffd", safe="") + "/protection"
        bad = "https://api.github.com/repos/o/r/branches/a%FF/protection"
        self.assertEqual(shape.problem({**GOOD, "url": bad}, path), "a url for something else")
        self.assertIsNone(shape.problem({**GOOD, "url": "https://api.github.com/" + path}, path))


    def test_encoded_slashes_never_stand_in_for_the_route(self):   # round 9
        for url in ("https://api.github.com/repos/o/r/branches%2Fmain%2Fprotection",
                    "https://api.github.com/repos/o/r/branches/main%2Fprotection",
                    "https://api.github.com//repos/o/r/branches/main/protection",           # round 10
                    "https://api.github.com/repos/o/r/bran\tches/main/protection"):
            with self.subTest(url=url):
                self.assertEqual(shape.problem({**GOOD, "url": url}, PATH), "a url for something else")


class RoomUnreadStopsTheBatch(unittest.TestCase):
    def test_a_garbled_room_read_after_one_write_stops_there_and_keeps_it(self):   # round 7
        gh = FakeGitHub(extra_rules=[{"type": "pull_request", "ruleset_id": 43},
                                     {"type": "pull_request", "ruleset_id": 44}])
        gh.rulesets[44] = {**gh.rulesets[43], "id": 44}
        calls = []

        async def still():
            calls.append(1)
            if len(calls) > 1:
                raise UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid start byte")
            return True
        with gh.patch():
            out = asyncio.run(tasks.handle("cx-agent", "codex", None, {"kind": solo_review.TASK_KIND, "repo": REPO,
                                                                       "on": True, "_still": still}))
        self.assertEqual(out["changed"], [42])
        self.assertIn("couldn't read the room", out["error"])
        self.assertEqual(len(calls), 2)                    # never tried the third: no deadline per remaining ruleset
        self.assertEqual(len(gh.puts), 1)


    def test_an_error_answer_from_matrix_also_stops_the_batch(self):   # round 8: was read as "off", batch went on
        gh = FakeGitHub(extra_rules=[{"type": "pull_request", "ruleset_id": 43},
                                     {"type": "pull_request", "ruleset_id": 44}])
        gh.rulesets[44] = {**gh.rulesets[43], "id": 44}
        client, calls = mock.Mock(), []

        async def get_state(room_id):
            calls.append(room_id)
            return mock.Mock(name="RoomGetStateError")       # not a RoomGetStateResponse: an error answer
        client.room_get_state = get_state
        task = {"kind": solo_review.TASK_KIND, "repo": REPO, "on": True, "binding": "$b", solo_review.SOLO_ID: "$s"}
        answers = iter([True])

        async def still():
            return next(answers, None) or await solo_review.add_allowed(client, "!r", task)
        with gh.patch():
            out = asyncio.run(tasks.handle("cx-agent", "codex", None, {**task, "_still": still}))
        self.assertEqual(out["changed"], [42])
        self.assertIn("couldn't read the room", out["error"])
        self.assertEqual((len(calls), len(gh.puts)), (1, 1))   # stopped at the first unreadable room, not per ruleset


    def test_a_denied_recheck_stops_the_batch_too(self):   # round 9: a later "yes" never changes a later ruleset
        gh = FakeGitHub(extra_rules=[{"type": "pull_request", "ruleset_id": 43},
                                     {"type": "pull_request", "ruleset_id": 44}])
        gh.rulesets[44] = {**gh.rulesets[43], "id": 44}
        answers = iter([True, False, True])

        async def still():
            return next(answers)
        with gh.patch():
            out = asyncio.run(tasks.handle("cx-agent", "codex", None, {"kind": solo_review.TASK_KIND, "repo": REPO,
                                                                       "on": True, "_still": still}))
        self.assertEqual((out["changed"], len(gh.puts)), ([42], 1))

    def test_an_empty_state_answer_is_unreadable_for_a_strict_read(self):   # round 9
        from nio import RoomGetStateResponse
        client = mock.Mock()

        async def empty(room_id):
            return RoomGetStateResponse([], "!r")
        client.room_get_state = empty
        with self.assertRaises(StateUnreadable):
            asyncio.run(solo_review.read(client, "!r", strict=True))


class StalledRecheck(unittest.TestCase):
    def test_a_room_read_that_never_returns_is_a_refusal_not_a_hang(self):
        async def never():
            await asyncio.sleep(3600)
        with mock.patch.object(solo_room_check, "ROOM_RECHECK_S", 0.05), self.assertRaisesRegex(ValueError, "couldn't read the room"):
            asyncio.run(asyncio.wait_for(solo_room_check.room_allows(never), 5))


class TypingOff(unittest.TestCase):
    def run_off(self, typing):
        client = mock.Mock(room_typing=typing)
        asyncio.run(asyncio.wait_for(bridge_typing.typing_off(client, "!r"), 5))

    def test_a_failure_is_logged_not_raised(self):
        async def broken(*a, **k):
            raise OSError("down")
        with self.assertLogs("agent-bridge", "WARNING"):
            self.run_off(broken)

    def test_a_garbled_response_is_logged_not_raised(self):     # round 7
        async def garbled(*a, **k):
            raise UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid start byte")
        with self.assertLogs("agent-bridge", "WARNING"):
            self.run_off(garbled)

    def test_a_stall_ends_at_the_deadline(self):
        async def stalled(*a, **k):
            await asyncio.sleep(3600)
        with mock.patch.object(bridge_typing, "TYPING_OFF_S", 0.05), self.assertLogs("agent-bridge", "WARNING"):
            self.run_off(stalled)


if __name__ == "__main__":
    unittest.main()
