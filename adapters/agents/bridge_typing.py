"""Clearing the agent's "typing…" sign after a turn or a task (GPT review round 6): nio can retry a stalled
request without end, and a failure here once stopped the result that follows from being sent at all. The sign
is cosmetic (Matrix also drops it by itself after its timeout), so it gets a short deadline and its errors are
logged, never raised: the reply or task result after it always goes out."""
import asyncio
import logging

from aiohttp import ClientError
from nio import LocalProtocolError

log = logging.getLogger("agent-bridge")
TYPING_OFF_S = 10
TYPING_ERRORS = (OSError, asyncio.TimeoutError, ClientError, LocalProtocolError)


async def typing_off(client, room_id: str) -> None:
    try:
        await asyncio.wait_for(client.room_typing(room_id, False), TYPING_OFF_S)
    except TYPING_ERRORS as e:   # deliberate: the sign expires on its own; the result must still be sent (above)
        log.warning("couldn't clear typing in %s: %s", room_id, type(e).__name__)
