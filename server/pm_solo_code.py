"""Solo review with agents on older code (docs/adr/0023-solo-review.md, review of PR #74).

Code from before solo review was on by default reads only an explicit @pm event, on and for the room's very
repo (its solo_review.live), so a room that never set it is "off" there: @pm said on, the agent refused "solo
review is off in this room" and the item paused for a reason the panel contradicted. So before a step that the
agent re-checks (an admin merge, the ruleset task) @pm writes the switch out for the room's repo (record_on),
and an agent whose code predates solo review itself (code_report.TASK_SINCE[SOLO_STEP]) never gets a solo
step: the room is told it needs an update first, and it is asked to update (console_auto_update).
Mixed into loop.Loop through pm_solo_rules.SoloRules (client, write_solo, drop_other_repo).
"""
from common import code_report, registry, room_state, solo_review
from server import console_auto_update, ownership, routing
from server.pm_cards import local
from server.pm_paused import num

NEEDS_UPDATE = "{agent} needs an update first: its code is older than solo review needs. "   # live test 2026-11-27
THEN_ASKED = "I've asked it to update. Once My agents shows it Up to date, say **@pm retry #{n}**."
THEN_BY_HAND = "Update it in My agents (in your chat with Product Manager), then say **@pm retry #{n}**."
NOT_ON = "Solo review is off here now, so I sent nothing that needs it."
REPO_CHANGED = "This room's repo changed meanwhile, so I didn't note that for it."
UNREADABLE = "⚠️ I couldn't read this room's settings just now, so I changed nothing. Please try again in a minute."
OFF_MEANWHILE = "Solo review was switched off while I switched it on, so it stays off."


class SoloCode:
    def runs_solo(self, agent: str, step: str = code_report.SOLO_STEP) -> bool:
        """`agent` (a Matrix id) runs code that does this solo step (a solo check; SOLO_MERGE: a solo merge)."""
        owner = ownership.owner_id(agent)
        code = (registry.find(owner, local(agent)) or {}).get(registry.CODE) if owner else None
        return code_report.runs_task(code, step)

    async def saved_merge_waits(self, room_id: str, key: str, item: dict) -> bool:
        """A saved solo merge about to go out again (held while stopped, or the watchdog's resend): the same gate
        (GPT review: a task saved before an update, or a builder rolled back, skipped it). True: paused."""
        task = item.get("task") or {}
        if task.get("kind") != "merge" or not (item.get("solo") is True or any(task.get(f) is True for f in ("admin", "solo"))):
            return False
        if item.get("solo") is True and task.get("admin") is not True:   # GPT review: one saved before "solo" existed
            item["task"] = {**task, "solo": True}                         # goes out with it (the agent re-reads)
        return await self.merge_waits_for_update(room_id, key, item)

    async def merge_waits_for_update(self, room_id: str, key: str, item: dict) -> bool:
        """A solo merge goes only to code that re-reads the switch at the merge and refuses code-owner rules
        (code_report.SOLO_MERGE; GPT review). Else it pauses, the builder is asked to update, and "@pm retry #N"
        tries the merge again, PR kept. True: paused."""
        builder = item["builder"]
        if self.runs_solo(builder, code_report.SOLO_MERGE):
            return False
        item["resume"] = "approved"
        item.pop("held", None)                # a held merge never goes out after the retry: the merge is decided again
        await self.stop(room_id, key, item, f"{local(builder)} runs code too old for a solo merge", "**What you can do:**"
                        "\n\n- " + update_line(local(builder), await self.ask_update(builder), num(key)))
        return True

    async def ask_update(self, agent: str) -> bool:
        """A solo step `agent`'s code predates: it is asked to update, when its owner allows (True)."""
        return await console_auto_update.update_for_task(self, ownership.owner_id(agent), local(agent))

    def solo_offs(self, rid: str) -> int:
        """How many times solo review was switched off in this room since @pm started: an enable that began
        before an off (its 👍 already taken) never writes on after it (GPT review round 2; write_solo)."""
        return self.__dict__.setdefault("_solo_offs", {}).get(rid, 0)

    def note_solo_off(self, rid: str) -> None:
        self.__dict__.setdefault("_solo_offs", {})[rid] = self.solo_offs(rid) + 1

    async def record_on(self, rid: str, repo: str | None = None, confirm: bool = False, binding: str | None = None,
                        offs: int | None = None) -> str | None:
        """Before an agent re-checks the switch: on, written out for the room's repo (older agent code reads only
        that). None only when it is on and recorded for that repo; else the line to say (GPT review: never a
        step sent while off). Off is never written as on, except by confirm: a moderator switched it on for
        `repo` just now, so on and the repo go in one write. repo: only while that is still the room's repo,
        checked again under the binding lock (nightly review: a rebind meanwhile never switched on the new one);
        binding: only while that very binding event is the room's (A → B → A is a new one); offs: solo_offs when
        the enable began, so an off since then wins (both checked again under the lock: write_solo)."""
        try:
            state = await solo_review.read(self.client, rid, strict=True)
        except room_state.StateUnreadable:
            return UNREADABLE
        bound = state["bound"]
        if repo and bound != repo or binding and state["binding_id"] != binding:
            return REPO_CHANGED
        if offs is not None and self.solo_offs(rid) != offs:   # GPT review round 4: also before the early return
            return OFF_MEANWHILE
        if not confirm and not solo_review.live(state, bound):
            return NOT_ON
        if state["repo"] == bound and not confirm:
            return None                       # already explicit for this repo
        await self.drop_other_repo(rid, state, bound)   # another repo's GitHub part never carries over
        err, before = await self.write_solo(rid, True if confirm else None, repo=bound, for_repo=bound,
                                            for_binding=binding, offs=offs)
        return err or (None if confirm or before["on"] else NOT_ON)   # switched off meanwhile: kept off, nothing sent

    async def add_consent(self, rid: str, repo: str, binding: str | None, offs: int | None) -> tuple[str | None, object]:
        """Before the bypass task goes out: record_on, then ONE read after it, giving the switch's own event id the
        👍 now stands for (solo_review.add_allowed: the agent refuses once it is another event, e.g. an off and on
        again after the task went out; GPT review round 4). (the line to say, None) or (None, that id)."""
        if err := await self.record_on(rid, repo, binding=binding, offs=offs):
            return err, None
        try:
            state = await solo_review.read(self.client, rid, strict=True)
        except room_state.StateUnreadable:
            return UNREADABLE, None
        if state["bound"] != repo or binding and state["binding_id"] != binding:
            return REPO_CHANGED, None
        if not solo_review.live(state, repo) or offs is not None and self.solo_offs(rid) != offs:
            return OFF_MEANWHILE, None
        return None, state[solo_review.SOLO_ID]

    async def review_again(self, room_id: str, key: str, item: dict, why: str) -> None:
        """A fresh review by the item's reviewer (after fixes, or the PR moved); a solo one only to code that does
        solo steps (GPT review: else it pauses, its update is asked, and "@pm retry #N" goes back to the check)."""
        reviewer = item["reviewer"]
        room = getattr(self.client, "rooms", {}).get(room_id) if item.get("solo") is True else None
        if room is not None and routing.checkers_for(self.agents_in(room), item["builder"], ownership.owner_id):
            return await self.recheck_with(room, key, item)   # GPT review: another person's agent is here now
        if item.get("solo") is True and not self.runs_solo(reviewer):
            item["no_checker"] = True
            await self.stop(room_id, key, item, f"{local(reviewer)} runs code from before solo review",
                            "**What you can do:**\n\n- " + update_line(local(reviewer), await self.ask_update(reviewer),
                                                                        num(key)))
            return
        item["stage"] = "reviewing"
        await self.dispatch(room_id, item, reviewer, f"{reviewer}: review PR #{item['pr']} again ({why}) against "
                            f"#{num(key)}", routing.check_task(item, num(key)))


    async def recheck_with(self, room, key: str, item: dict) -> None:
        """A solo item's next check goes through checker selection again (another person's agent first). If the
        step can't go out (Matrix refused), it pauses for "@pm retry #N" (GPT review: never left at "reviewing"
        with the fix task for the watchdog to resend), as check_again does."""
        item.update(stage="reviewing", task_ids=[])
        try:
            await self.ask_checker(room, item, key)
        except RuntimeError:                  # loop.SendError / GitHub: said by the caller's log
            item.update(stage="stopped", no_checker=True)
            raise
        finally:
            self.save()                       # GPT review: the pause (or the sent step) survives a restart


def update_line(agent: str, asked: bool, n: int) -> str:
    """The room's words for it (agent: a localpart), and "@pm retry #n" once it is up to date."""
    return NEEDS_UPDATE.format(agent=agent) + (THEN_ASKED if asked else THEN_BY_HAND).format(n=n)
