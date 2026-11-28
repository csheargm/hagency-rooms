"""The agent's last look at the room right before a solo GitHub change (solo_github; ADR 0023), split out of
solo_github.py to keep it in budget. A room that can't be read stops the whole bypass batch (GPT review rounds 5–9):
what was already changed is still reported, so @pm can take it out again."""
import asyncio

from aiohttp import ClientError
from nio import LocalProtocolError

from common.room_state import StateUnreadable

MATRIX_ERRORS = (OSError, asyncio.TimeoutError, ClientError, LocalProtocolError)
ROOM_UNREAD = "couldn't read the room right before the change ({why}), so I changed nothing more"
ROOM_RECHECK_S = 30          # round 6: nio retries timeouts and rate limits without end; a stalled read is a refusal


class StopBatch(ValueError):
    """Rounds 7, 9: no later ruleset is tried; what changed already is reported."""


class RoomUnread(StopBatch):
    """Round 7: the room can't be read."""


async def room_allows(still) -> bool:
    """still() (None: True), with a Matrix read error turned into RoomUnread (GPT review rounds 5, 7; a garbled
    response is UnicodeDecodeError, a ValueError): ruleset() stops there and reports the ones already changed, so
    @pm can take them out again, without waiting out the deadline once per remaining ruleset."""
    try:
        return not callable(still) or await asyncio.wait_for(still(), ROOM_RECHECK_S)
    except (*MATRIX_ERRORS, UnicodeDecodeError, StateUnreadable) as e:   # round 8: an error answer too
        raise RoomUnread(ROOM_UNREAD.format(why=str(e)[:120] or type(e).__name__)) from e
