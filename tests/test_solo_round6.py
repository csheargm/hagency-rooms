"""GPT review round 6: an incomplete or foreign protection object, a room recheck that never returns, and a
typing-sign cleanup that fails, each after work was already done."""
import asyncio
import unittest
from unittest import mock

from adapters.agents import bridge_typing, solo_github, solo_protection_shape as shape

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


class StalledRecheck(unittest.TestCase):
    def test_a_room_read_that_never_returns_is_a_refusal_not_a_hang(self):
        async def never():
            await asyncio.sleep(3600)
        with mock.patch.object(solo_github, "ROOM_RECHECK_S", 0.05), self.assertRaisesRegex(ValueError, "couldn't read the room"):
            asyncio.run(asyncio.wait_for(solo_github._room_allows(never), 5))


class TypingOff(unittest.TestCase):
    def run_off(self, typing):
        client = mock.Mock(room_typing=typing)
        asyncio.run(asyncio.wait_for(bridge_typing.typing_off(client, "!r"), 5))

    def test_a_failure_is_logged_not_raised(self):
        async def broken(*a, **k):
            raise OSError("down")
        with self.assertLogs("agent-bridge", "WARNING"):
            self.run_off(broken)

    def test_a_stall_ends_at_the_deadline(self):
        async def stalled(*a, **k):
            await asyncio.sleep(3600)
        with mock.patch.object(bridge_typing, "TYPING_OFF_S", 0.05), self.assertLogs("agent-bridge", "WARNING"):
            self.run_off(stalled)


if __name__ == "__main__":
    unittest.main()
