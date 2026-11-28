"""Which binding of its room an answer of the server agent belongs to (ADR 0025; GPT review).

A turn is asked under a binding: (repo, the id of @pm's binding event), read once when the question is
taken (room_state.binding_ref). Every rebind writes a new event, so A → B → A is three bindings, not one.
The visitor's remembered turns in a room belong to one binding and are dropped as soon as a question
meets another; an answer is posted, and remembered, only while the binding it was asked under still
holds, whether it used a PR's diff or only the earlier turns. A binding that can't be read is "unknown":
such a question goes to the model with no earlier turns (and no repo), and nothing about it is kept.
Mixed into trial_agent.TrialAgent (client, history, history_ref, still_here).
"""
import asyncio
import logging

from common import room_state

log = logging.getLogger("trial")
HISTORY_TURNS = 8                     # this visitor's last turns in this room, kept in memory only
UNREADABLE = (RuntimeError, OSError, asyncio.TimeoutError, KeyError, TypeError)   # StateUnreadable is a RuntimeError


class Bound:
    async def binding(self, room_id: str) -> tuple | None:
        """(repo, binding event id) now; None when the room's state can't be read."""
        try:
            return await room_state.binding_ref(self.client, room_id)
        except UNREADABLE as e:          # talked about without the repo or earlier turns, and never remembered
            log.warning("the binding of %s couldn't be read: %s", room_id, type(e).__name__)
            return None

    def turns_under(self, key: tuple, ref: tuple | None) -> list:
        """The visitor's earlier turns here, if they were said under `ref`; another binding's are dropped."""
        if ref is None:
            return []
        if self.history_ref.get(key) != ref:   # rebound, even back to the same repo: never sent again
            self.history.pop(key, None)
            self.history_ref[key] = ref
        return self.history.get(key, [])

    def remember(self, key: tuple, ref: tuple | None, turn: list | None) -> None:
        """A turn really said, kept only under the binding it was asked under."""
        if turn and ref is not None and self.history_ref.get(key) == ref:
            turns = self.history.setdefault(key, [])
            turns += turn
            del turns[:-HISTORY_TURNS]

    async def may_post(self, room_id: str, visitor: str, ref: tuple | None) -> bool:
        """The binding first (an await), then membership, so a leave during the read still counts. `ref` None:
        the answer used nothing of the room's repo, so only membership matters."""
        if ref is not None and await self.binding(room_id) != ref:
            log.warning("not posting an answer in %s: its repo binding changed meanwhile", room_id)
            return False
        return self.still_here(room_id, visitor)    # they left meanwhile: nothing goes to that room
