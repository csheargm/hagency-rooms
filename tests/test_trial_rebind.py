"""The server agent's turns belong to one binding of their room (GPT review): A → B → A drops the old turns,
and an answer asked under one binding is never posted (or remembered) once the room is rebound.
Run: .venv/bin/python -m unittest tests.test_trial_rebind"""
import asyncio
import os
import unittest
from types import SimpleNamespace
from unittest import mock

from nio import RoomGetStateResponse

from common import github
from common import room_state
from server import trial_binding
from server import trial_turn
from tests.test_trial_agent import ME, NEW, Base, hear, message

A1, B, A2 = ("acme/app", "$bind1"), ("other/repo", "$bind2"), ("acme/app", "$bind3")


class Rebinding(Base):
    def setUp(self):
        super().setUp()
        env = mock.patch.dict(os.environ, {"TRIAL_PER_VISITOR": "9"})
        env.start()
        self.addCleanup(env.stop)
        self.enrol()
        self.dm = self.client.rooms["!trialdm"]

    def ask(self, text, *bindings):
        """`text` heard while the room's binding reads as each of `bindings` in turn (the last one repeats)."""
        seq = list(bindings)
        read = mock.AsyncMock(side_effect=lambda *a: seq.pop(0) if len(seq) > 1 else seq[0])
        with mock.patch.object(trial_binding.room_state, "binding_ref", read):
            self.run_(hear(self.agent, self.dm, message(NEW, text)))

    def sent(self):
        return [m["content"] for m in self.asked[-1] if m["role"] != "system"]

    def test_a_to_b_to_a_never_sends_the_first_as_turns(self):
        self.ask("about acme", A1)
        self.ask("and more?", A1)
        self.assertIn("about acme", self.sent())                   # same binding: earlier turns go along
        self.ask("hello", A2)                                      # rebound to B and back, no question meanwhile
        self.assertEqual(self.sent(), ["hello"])

    def test_an_answer_isnt_posted_or_remembered_once_rebound_during_the_model_call(self):
        self.ask("about acme", A1)
        posts = len(self.posts)
        self.ask("tell me more", A1, A1, B)                         # taken, checked after the wait; B at the post
        self.assertEqual(len(self.asked), 2)                       # the model was asked...
        self.assertEqual(len(self.posts), posts)                   # ...but nothing went to the rebound room
        self.assertEqual(self.agent.history[("!trialdm", NEW)][0]["content"], "about acme")
        self.assertEqual(len(self.agent.history[("!trialdm", NEW)]), 2)   # the unposted turn isn't kept

    def test_a_rebind_back_to_the_same_repo_during_the_answer_still_stops_it(self):
        self.ask("about acme", A1)
        posts = len(self.posts)
        self.ask("tell me more", A1, A1, A2)                       # A → B → A while the model answered
        self.assertEqual(len(self.posts), posts)

    def test_an_unreadable_binding_sends_no_earlier_turns_and_keeps_nothing(self):
        self.ask("about acme", A1)
        with mock.patch.object(trial_binding.room_state, "binding_ref",
                               mock.AsyncMock(side_effect=room_state.StateUnreadable("down"))):
            self.run_(hear(self.agent, self.dm, message(NEW, "still there?")))
        self.assertEqual(self.sent(), ["still there?"])
        self.assertTrue(any(s.startswith("An answer") for s in self.said()[-1:]))   # answered, without the repo
        self.assertEqual(len(self.agent.history[("!trialdm", NEW)]), 2)            # and not remembered

    def rebound_while_queued(self, text, now):
        """`text` taken under A1 while another answer holds the slot; the room reads as `now` once it's free."""
        binding, diffs = [A1], []

        async def pr_diff(repo, n):
            diffs.append((repo, n))
            return "a diff"

        async def go():
            await self.agent.slot.acquire()           # another visitor's answer holds the one slot
            await self.agent.on_message(self.dm, message(NEW, text))
            for _ in range(3):
                await asyncio.sleep(0)
            binding[0] = now                          # @pm rebinds the room meanwhile
            self.agent.slot.release()
            await self.agent.drain()
        read = mock.AsyncMock(side_effect=lambda *a: binding[0])
        with mock.patch.object(trial_binding.room_state, "binding_ref", read), \
             mock.patch.object(trial_turn.trial_reads, "pr_diff", pr_diff):
            self.run_(go())
        return diffs

    def test_a_rebind_while_queued_reads_no_pr_and_asks_nothing(self):
        posts = len(self.posts)
        diffs = self.rebound_while_queued("what does PR #5 do?", B)
        self.assertEqual((diffs, self.asked, len(self.posts)), ([], [], posts))   # never B's PR #5, never the model
        self.assertEqual(self.agent.usage.used(NEW), 0)                         # and not counted

    def test_a_to_b_to_a_while_queued_is_still_a_rebind(self):
        diffs = self.rebound_while_queued("what does PR #5 do?", A2)
        self.assertEqual((diffs, self.asked), ([], []))

    def test_unchanged_while_queued_it_reads_the_pr_and_answers(self):
        diffs = self.rebound_while_queued("what does PR #5 do?", A1)
        self.assertEqual(diffs, [("acme/app", 5)])
        self.assertEqual(len(self.asked), 1)


class BindingRef(unittest.TestCase):
    def state(self, *events):
        r = RoomGetStateResponse(list(events), "!r")
        return SimpleNamespace(user_id=ME, room_get_state=mock.AsyncMock(return_value=r))

    def test_the_binding_event_id_tells_a_rebind_to_the_same_repo_apart(self):
        pm = room_state.pm_id(SimpleNamespace(user_id=ME))

        def bound(event_id, sender=pm):
            return {"type": github.LEVEL_EVENT, "state_key": "", "sender": sender, "event_id": event_id,
                    "content": room_state.content("off", "acme/app")}
        first = asyncio.run(room_state.binding_ref(self.state(bound("$1")), "!r"))
        again = asyncio.run(room_state.binding_ref(self.state(bound("$3")), "!r"))
        self.assertEqual((first[0], again[0]), ("acme/app", "acme/app"))
        self.assertNotEqual(first, again)
        forged = asyncio.run(room_state.binding_ref(self.state(bound("$9", sender=NEW)), "!r"))
        self.assertEqual(forged, (None, None))                     # only @pm's binding counts

    def test_a_bound_repo_with_no_event_id_is_unreadable(self):
        pm = room_state.pm_id(SimpleNamespace(user_id=ME))
        ev = {"type": github.LEVEL_EVENT, "state_key": "", "sender": pm, "content": room_state.content("off", "acme/app")}
        with self.assertRaises(room_state.StateUnreadable):
            asyncio.run(room_state.binding_ref(self.state(ev), "!r"))

    def test_an_unreadable_room_raises(self):
        client = SimpleNamespace(user_id=ME, room_get_state=mock.AsyncMock(return_value="error"))
        with self.assertRaises(room_state.StateUnreadable):
            asyncio.run(room_state.binding_ref(client, "!r"))


if __name__ == "__main__":
    unittest.main()
