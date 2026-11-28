"""Solo review (docs/adr/0023-solo-review.md), the parts both sides share (R3): @pm (server/pm_solo.py) and an
agent adapter (adapters/agents/solo_github.py) read and write exactly these.

A room's switch lives in its own Matrix state (SOLO_EVENT), written only by @pm after its checks, and it
counts only if @pm wrote it (like the room's repo and mode: room_state.binding_in). ON by default (owner
decision): a room that never set it is on ("default"), an explicit off stays off, and any other sender's event
is off (fail closed). Its GitHub part (the admin bypass asked for, added or known) names its repo: it never
carries over to another repo, and @pm says what was left on the old one (pm_solo_rules.follow_repo).
"""
from nio import AsyncClient, RoomGetStateResponse

from common import room_state

SOLO_EVENT = "xyz.hagencylabs.solo_review"
TASK_KIND = "solo_ruleset"     # @pm → the room owner's agent: let repo admins merge past GitHub's review rule
SOLO_ID = "solo_event"         # the switch's event id the bypass 👍 was taken under (read; an add task names it)
UNSURE = "unsure"              # its answer: rulesets whose bypass write may have landed (recorded as added)
# GitHub's "Repository admin" role (actor_id 5), allowed past a ruleset only when merging a pull request.
ADMIN_BYPASS = {"actor_id": 5, "actor_type": "RepositoryRole", "bypass_mode": "pull_request"}
NO_BYPASS = "GitHub's review rule doesn't let this account merge past it"   # in a failed merge's error
BYPASS_STEPS = ("**To let it merge:** on GitHub open **{repo} → Settings → Rules → Rulesets**, open the rule that "
                "requires a pull request review, and under **Bypass list** add **Repository admin** with "
                "**For pull requests only**.")
TAKE_OUT = ("On GitHub open **{repo} → Settings → Rules → Rulesets** and take **Repository admin** out of the "
            "Bypass list of the review rule (Hagency added it there).")


def content(on: bool, added: list[int] | None = None, repo: str | None = None, ok: bool = False,
            default: bool = False, asked: str | None = None) -> dict:
    """added: the rulesets whose admin bypass Hagency itself added (only those are taken out again); repo: the
    repo the GitHub part is about; ok: GitHub's review rule is known to let repo admins merge past it; default:
    nobody chose on or off (on); asked: the repo whose bypass @pm already asked a 👍 for (asked once)."""
    return {"on": on is True, "bypass_added": sorted({int(i) for i in (added or [])}),
            "repo": repo if isinstance(repo, str) else None, "ok": ok is True, "default": default is True,
            "asked": asked if isinstance(asked, str) else None}


def default_state() -> dict:
    """A room that never set it: on, nobody's choice."""
    return content(True, default=True)


def state_in(events: list, pm: str) -> dict:
    """The room's SOLO_EVENT content if @pm wrote it; none at all: the default (on); anyone else's or unparsable: off."""
    for ev in events:
        if isinstance(ev, dict) and ev.get("type") == SOLO_EVENT and ev.get("state_key") == "":
            c = ev.get("content")
            if ev.get("sender") != pm or not isinstance(c, dict):
                return content(False)
            added = c.get("bypass_added")
            ids = [i for i in added if isinstance(i, int)] if isinstance(added, list) else []
            return content(c.get("on") is True, ids, c.get("repo"), c.get("ok"), c.get("default"), c.get("asked"))
    return default_state()


def event_state(ev: object, pm: str) -> dict:
    """One GET of SOLO_EVENT (?format=event): never set (404 M_NOT_FOUND) is the default; any other error is off."""
    if isinstance(ev, dict) and "_status" in ev:
        return default_state() if ev.get("_status") == 404 and ev.get("errcode") == "M_NOT_FOUND" else content(False)
    if not isinstance(ev, dict) or ev.get("type") != SOLO_EVENT or ev.get("state_key") != "":
        return content(False)             # GPT review: a malformed answer is never "never set"
    return state_in([ev], pm)


def live(state: dict, bound_repo: str | None) -> bool:
    """On (by default or by choice) in a room with a repo. The bypass consent is per repo (bypass_ok)."""
    return state["on"] and bool(bound_repo)


def bypass_ok(state: dict, repo: str | None) -> bool:
    """GitHub's review rule on `repo` is known to let repo admins merge past it (recorded for that very repo)."""
    return state["ok"] and bool(repo) and state["repo"] == repo


async def read(client: AsyncClient, room_id: str, strict: bool = False) -> dict:
    """This room's solo review state now, with "bound": the room's repo from the same read ("level": its mode), and "binding_id": that
    binding's event id (every rebind is a new event, so A → B → A tells the two A's apart). Unreadable: off (fail
    closed), or with strict, room_state.StateUnreadable (never the base of a write: review)."""
    r = await client.room_get_state(room_id)
    if not isinstance(r, RoomGetStateResponse) or not r.events:   # round 9: a room always has state; none is unread
        if strict:
            raise room_state.StateUnreadable(f"couldn't read {room_id}'s state: {r}")
        return {**content(False), "bound": None, "binding_id": None, "level": "off"}
    pm, binding = room_state.pm_id(client), room_state.binding_in(r.events, room_state.pm_id(client))
    return {**state_in(r.events, pm), "bound": room_state.repo_in(binding), "level": room_state.level_of(binding),
            "binding_id": (room_state.binding_event(r.events, pm) or {}).get("event_id"), SOLO_ID: _solo_id(r.events)}


def _solo_id(events: list) -> str | None:
    """The switch's own event id: every write is a new event, so an off and on again tells two "on"s apart."""
    ev = next((e for e in events if isinstance(e, dict) and e.get("type") == SOLO_EVENT and e.get("state_key") == ""), {})
    return ev.get("event_id")


async def enabled(client: AsyncClient, room_id: str) -> bool:
    state = await read(client, room_id)
    return live(state, state["bound"])


async def still_allowed(client: AsyncClient, room_id: str, repo: str | None) -> bool:
    """An admin merge into `repo` may still go ahead: the room is Autonomous, solo review is on, and `repo` is the
    room's repo, all from ONE read now (review: never into another repo; GPT review round 3: two reads let a
    switch land between them)."""
    state = await read(client, room_id)
    return live(state, state["bound"]) and state["bound"] == repo and state["level"] == "autonomous"


async def add_allowed(client: AsyncClient, room_id: str, task: dict) -> bool:
    """Adding the bypass may still go ahead, from ONE read right before the write (GPT review round 4): solo review on
    for the task's repo, under the very binding and the very switch event the 👍 was taken under (an off and on
    again, or A → B → A, since then is another event: a new 👍 is needed). A task without them: never. An unreadable
    room raises StateUnreadable (round 8: read as "off", it looked like a switch and the batch went on)."""
    state = await read(client, room_id, strict=True)
    return (live(state, state["bound"]) and state["bound"] == task.get("repo") and bool(task.get("binding"))
            and state["binding_id"] == task["binding"] and SOLO_ID in task and state[SOLO_ID] == task[SOLO_ID])


def recheck(client: AsyncClient, room_id: str, task: dict):
    """The agent adapter's last look at the room before a solo GitHub change (ADR 0023), or None: an admin merge
    (still_allowed) or adding the bypass (add_allowed)."""
    if task.get("kind") == "merge" and any(task.get(f) is True for f in ("admin", "solo")):
        return lambda: still_allowed(client, room_id, task.get("repo"))
    if task.get("kind") == TASK_KIND and task.get("on") is True:
        return lambda: add_allowed(client, room_id, task)
    return None


async def task_repo(client: AsyncClient, room_id: str, task: dict) -> str | None:
    """The room's repo for the agent's check before it runs a task (None: refused as the wrong repo). A task that
    names the binding event its 👍 was given under gets it only while that very binding is the room's (GPT review
    round 3: A → B → A during dispatch); one without (a removal, other steps, an older @pm): by repo, as before."""
    if not task.get("binding"):
        return await room_state.repo_of(client, room_id)
    try:
        repo, binding = await room_state.binding_ref(client, room_id)
    except room_state.StateUnreadable:
        return None                           # fail closed: refused, and the agent's answer says so; never blind
    return repo if binding == task["binding"] else None


PASSED = ("SUCCESS", "NEUTRAL", "SKIPPED")
WAITING = ("QUEUED", "IN_PROGRESS", "PENDING", "WAITING", "REQUESTED", "EXPECTED")


def checks_state(rollup: object) -> str:
    """"passed", "pending" or "failed" for a PR's statusCheckRollup (none at all: passed). A merge past the review
    rule (--admin) must never skip a red or unfinished check."""
    state = "passed"
    for c in rollup if isinstance(rollup, list) else [None]:
        if not isinstance(c, dict):
            return "failed"
        if c.get("conclusion") in PASSED or c.get("state") == "SUCCESS":
            continue
        if c.get("status") in WAITING or c.get("state") in WAITING or (c.get("status") and not c.get("conclusion")
                                                                       and c.get("status") != "COMPLETED"):
            state = "pending"
        else:
            return "failed"
    return state


def is_admin_bypass(actor: object) -> bool:
    """An entry that already lets repository admins past (pull requests only, or always)."""
    return (isinstance(actor, dict) and actor.get("actor_type") == ADMIN_BYPASS["actor_type"]
            and actor.get("actor_id") == ADMIN_BYPASS["actor_id"] and actor.get("bypass_mode") in ("pull_request", "always"))
