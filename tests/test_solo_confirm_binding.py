"""GPT review round 2 (ADR 0023): a solo review 👍 binds to the very binding it was asked under, not only the repo's
name, so A → B → A makes the old 👍 change nothing (the switch-on question and the bypass question); and an off
that comes while an enable already past its 👍 is still on its way (waiting for the binding lock, or reading
the room) wins: the enable never writes on after it.
Run: .venv/bin/python -m unittest tests.test_solo_confirm_binding"""
import asyncio
import unittest
from unittest import mock

from common import github, intents, room_state, solo_review
from server import pm_solo, pm_solo_code, pm_solo_rules
from tests.test_solo_review import CX, REPO, Base


class RebindBackAndForth(Base):
    def ask(self):
        self.run_(self.lp.act(self.room, CX, intents.classify("@pm allow solo review")))
        return self.lp.pending["!r"]

    def test_the_question_carries_the_binding_it_was_asked_under(self):
        asked = self.ask()
        self.assertEqual((asked["repo"], asked["binding"]), (REPO, self.lp.client.events[github.LEVEL_EVENT]["event_id"]))

    def test_a_thumb_after_a_to_b_to_a_switches_nothing_on(self):
        self.ask()
        self.lp.client.bind("o/other")
        self.lp.client.bind(REPO)             # the same repo again, but another binding
        self.thumb()
        self.assertFalse(self.recorded()["on"])
        self.assertIn(pm_solo.REPO_MOVED, [s for s, _, _ in self.said])

    def test_a_thumb_under_the_same_binding_switches_it_on(self):
        self.ask()
        self.thumb()
        self.assertTrue(self.recorded()["on"])

    def test_a_question_saved_without_a_binding_asks_again(self):
        """One saved before this change (pending is on disk): fail closed, never switched on blind."""
        self.ask().pop("binding")
        self.thumb()
        self.assertFalse(self.recorded()["on"])
        self.assertIn(pm_solo.REPO_MOVED, [s for s, _, _ in self.said])

    def test_the_bypass_question_after_a_to_b_to_a_changes_nothing_on_github(self):
        self.ask()
        self.thumb()                          # on; the bypass question follows with its own 👍
        self.assertTrue(self.lp.pending["!r"].get("bypass"))
        self.lp.client.bind("o/other")
        self.lp.client.bind(REPO)
        self.thumb()
        self.assertIn(pm_solo_rules.BYPASS_MOVED, [s for s, _, _ in self.said])
        self.assertEqual(self.tasks(solo_review.TASK_KIND), [])


class OffWhileEnabling(Base):
    def test_an_off_while_the_enable_waits_for_the_lock_wins(self):
        async def go():
            lock = room_state.binding_lock(self.lp)
            await lock.acquire()              # a rebind (or another switch write) holds it
            enable = asyncio.ensure_future(self.lp.solo_confirmed(self.room, CX))
            for _ in range(5):
                await asyncio.sleep(0)        # the enable runs up to the lock
            off = asyncio.ensure_future(self.lp.solo_off(self.room, CX))
            for _ in range(5):
                await asyncio.sleep(0)
            lock.release()
            return await enable, await off
        err, off_err = self.run_(go())
        self.assertEqual((err, off_err), (pm_solo_code.OFF_MEANWHILE, None))
        self.assertFalse(self.recorded()["on"])

    def test_an_off_while_the_consumed_enable_reads_the_room_wins(self):
        """The 👍 was taken (pending popped), then the off finished before the enable's write."""
        self.run_(self.lp.act(self.room, CX, intents.classify("@pm allow solo review")))
        real = room_state.repo_of

        async def off_meanwhile(client, rid):
            self.assertNotIn("!r", self.lp.pending)        # confirm already consumed the question
            await self.lp.solo_off(self.room, CX)
            return await real(client, rid)
        with mock.patch("common.room_state.repo_of", off_meanwhile):
            self.thumb()
        self.assertFalse(self.recorded()["on"])
        self.assertIn(pm_solo_code.OFF_MEANWHILE, [s for s, _, _ in self.said])

    def test_an_enable_after_the_off_is_a_new_choice_and_counts(self):
        self.run_(self.lp.solo_off(self.room, CX))
        self.assertIsNone(self.run_(self.lp.solo_confirmed(self.room, CX)))
        self.assertTrue(self.recorded()["on"])


if __name__ == "__main__":
    unittest.main()
