"""Who may start a trial build, and how many (ADR 0027), checked by @pm before a job is queued.

The gate: a person with an account on THIS server (not federated), who connected GitHub (ADR 0007:
the account they proved is theirs), whose GitHub account is at least TRIAL_MIN_ACCOUNT_DAYS old
(30). Sign-up is open to any email (ADR 0013), so the caps count per GitHub account id, never per
Matrix id: the person's tier sets how many a UTC day and how many ever (trial_tiers.BUILDS_DAY /
BUILDS_TOTAL, free: 3 and 10), and TRIAL_BUILDS_PER_DAY for the whole server (20), which the
operator's demo allowlist bypasses.
A build is counted when it is queued; only one the server failed (trial_build.REFUNDED) is given back.
The caps come from the worker's heartbeat (trial_build_config.caps), so they live in trial.env only.

The account's age: GitHub's public GET /user/<id> (no token), read once a day per account.
"""
import asyncio
import copy
import datetime
import json
import logging
import os
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

from common import github_app
from common import identity
from common.bridge_config import ROOT, SERVER_NAME
from server import trial_jobs

log = logging.getLogger("loop")

USAGE_FILE = ROOT / "data" / "trial-build-usage.json"
AGE_CACHE_S = 24 * 3600
AGE_FAIL_CACHE_S = 600                # a failed read is retried after this (independent review)
REMOTE = "Builds are for people with an account on this server."
NO_GITHUB = ("Builds need your GitHub account connected first: in My Hagency, click **Connect GitHub**. "
             "It must be at least {days} days old.")
NO_AGE = "I couldn't check your GitHub account's age just now. Please try again in a few minutes."
TOO_NEW = "Builds need a GitHub account at least {days} days old; yours is {age} days old."
PER_DAY = "You've used today's {n} server agent builds. They come back at 00:00 UTC."
TOTAL = "You've used all {n} of your server agent builds. To keep building, use your own agent (type \"bring my own\")."
SERVER = "This server has used all of today's server agent builds. Please try again tomorrow (after 00:00 UTC)."
CLOCK_MARGIN_S = 24 * 3600            # @pm's and the worker's clocks, and markers kept by whole UTC days
# a refund marker is kept this long after the refund: past every job that could replay it (GPT review round 2:
# kept 30 days from the charge, an untold job kept 90 days could be refunded twice)
REFUND_KEEP_S = trial_jobs.UNTOLD_KEEP_S + CLOCK_MARGIN_S
# a charge whose job is missing within this long of it was never committed (the worker prunes none sooner)
CHARGE_SURE_S = trial_jobs.KEEP_S - CLOCK_MARGIN_S
_ages: dict[int, tuple[float, float | None]] = {}     # github id → (read at, created at)


def day(now: float) -> str:
    return datetime.datetime.fromtimestamp(now, datetime.timezone.utc).strftime("%Y-%m-%d")


def _created_at(github_id: int) -> float | None:
    req = urllib.request.Request(f"{github_app.API}/user/{int(github_id)}",
                                 headers={"Accept": github_app.REST_ACCEPT, "User-Agent": "hagency-rooms-pm"})
    try:
        with urllib.request.urlopen(req, timeout=github_app.HTTP_TIMEOUT_S) as r:
            raw = json.loads(r.read(200_000) or b"{}")
        stamp = str(raw.get("created_at", "")) if isinstance(raw, dict) else ""
        return datetime.datetime.fromisoformat(stamp.replace("Z", "+00:00")).timestamp()
    except (urllib.error.URLError, TimeoutError, ValueError, OSError):
        return None               # unknown: the gate says it couldn't check (NO_AGE), never lets it through


async def account_created(github_id: int, now: float, read=None) -> float | None:
    cached = _ages.get(github_id)
    if cached and now - cached[0] < (AGE_CACHE_S if cached[1] is not None else AGE_FAIL_CACHE_S):
        return cached[1]                  # a failure too, briefly: GitHub's anonymous quota is shared
    created = await asyncio.to_thread(read or _created_at, github_id)
    _ages[github_id] = (now, created)
    return created


class Usage:
    """{"day", "server", "today": {github id: n}, "total": {github id: n}} on disk (restarts keep it)."""
    def __init__(self, path: Path | None = None, clock=time.time) -> None:
        self.path, self.clock, self.lock = path or USAGE_FILE, clock, threading.Lock()
        try:
            self.data = json.loads(self.path.read_text())
        except (OSError, ValueError):
            self.data = {}        # nothing yet (or damaged): counts start at 0, totals too
        if not isinstance(self.data, dict):
            self.data = {}

    def _today(self) -> dict:
        """A copy to change (GPT review): self.data is replaced only once that copy is on disk, so a failed
        write leaves memory as the disk is and a retry on this same object does the change again."""
        d, now = copy.deepcopy(self.data), day(self.clock())
        if d.get("day") != now:
            d = {"day": now, "server": 0, "today": {}, "total": d.get("total") or {},
                 "refunds": d.get("refunds") or {}, "charges": d.get("charges") or {}}
        return d

    def counts(self, github_id: int) -> tuple[int, int, int]:
        with self.lock:
            d, key = self._today(), str(github_id)
            return int(d["today"].get(key, 0)), int(d["total"].get(key, 0)), int(d.get("server", 0))

    def give_back(self, github_id: int, charged_on: str, job_id: str) -> None:
        """A build the server failed (trial_build.REFUNDED) doesn't count: always against the total, and against
        the day only if it was charged today (a refund never lowers a later day's count). Once per job, in the
        same write as the counts: a refund retried after a crash (pm_build.refund) gives nothing back twice."""
        with self.lock:
            d = self._today()
            if job_id in (d.get("refunds") or {}):
                return
            self._give(d, str(github_id), charged_on, job_id)
            self._publish(d)

    def _give(self, d: dict, key: str, charged_on: str, job_id: str) -> None:
        """One give-back into `d`, marked by job id on the day it was given (kept REFUND_KEEP_S from then)."""
        cutoff = day(self.clock() - REFUND_KEEP_S)
        refunds = {j: on for j, on in (d.get("refunds") or {}).items() if str(on) >= cutoff}
        refunds[job_id] = d["day"]
        d["refunds"] = refunds
        for where in (d["total"], *((d["today"],) if charged_on == d["day"] else ())):
            if int(where.get(key, 0)) > 0:
                where[key] = int(where[key]) - 1
        if charged_on == d["day"]:
            d["server"] = max(0, int(d.get("server", 0)) - 1)

    def pending_charges(self) -> set[str]:
        """Job ids charged by take() whose job @pm hasn't yet seen in the jobs file."""
        with self.lock:
            return set(self.data.get("charges") or {})

    def settle_charges(self, pending: set[str], committed: set[str]) -> list[str]:
        """`pending` (read before the jobs file): a charge whose job is there is the job's to refund and dropped;
        one whose job is missing was never committed (the enqueue's write failed) and is given back, unless it is
        older than CHARGE_SURE_S (the job may have been pruned: dropped, logged). The job ids given back."""
        with self.lock:
            d, given = self._today(), []
            charges = d.setdefault("charges", {})
            for job_id in sorted(pending & set(charges)):
                charge = charges.pop(job_id)
                charge = charge if isinstance(charge, dict) else {}     # damaged: too old to tell, below
                if job_id in committed:
                    continue
                if self.clock() - float(charge.get("at") or 0) >= CHARGE_SURE_S:
                    log.warning("trial build charge %s: no job, too old to tell; not given back", job_id)
                elif job_id not in (d.get("refunds") or {}):
                    self._give(d, str(charge.get("id")), str(charge.get("on")), job_id)
                    given.append(job_id)
            if pending:
                self._publish(d)
            return given

    def take(self, github_id: int, job_id: str | None = None) -> str:
        """Count one build; the day it was counted on (kept with the job, for an exact refund). `job_id`: kept as a
        pending charge in the same write, so one whose job never reaches the jobs file is given back
        (settle_charges; GPT review round 2: the enqueue saved the charge before the job)."""
        with self.lock:
            d, key = self._today(), str(github_id)
            if job_id is not None:
                d.setdefault("charges", {})[job_id] = {"id": key, "on": d["day"], "at": self.clock()}
            d["today"][key] = int(d["today"].get(key, 0)) + 1
            d["total"][key] = int(d["total"].get(key, 0)) + 1
            d["server"] = int(d.get("server", 0)) + 1
            self._publish(d)
            return d["day"]

    def _publish(self, d: dict) -> None:
        self._save(d)                     # raises on a failed write: self.data is left as the disk has it
        self.data = d

    def _save(self, d: dict) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(f".{os.getpid()}.tmp")
        tmp.write_text(json.dumps(d))
        os.replace(tmp, self.path)


def left_today(usage: Usage, github_id: int | None, allowance: tuple[int, int]) -> int:
    """Builds left today; `allowance`: (a day, ever), from their tier."""
    if github_id is None:
        return allowance[0]
    today, total, _ = usage.counts(github_id)
    return max(0, min(allowance[0] - today, allowance[1] - total))


async def refusal(person: str, link: dict | None, caps: dict, allowance: tuple[int, int], usage: Usage, now: float,
                  read=None) -> str | None:
    """Why `person` may not start a build now, or None (go ahead: counted by the caller once queued).
    `caps`: the server's (the worker's heartbeat); `allowance`: theirs, (a day, ever), from their tier."""
    days = int(caps.get("TRIAL_MIN_ACCOUNT_DAYS", 30))
    if identity.split(person)[1] != SERVER_NAME:
        return REMOTE
    if not link:
        return NO_GITHUB.format(days=days)
    created = await account_created(link["id"], now, read)
    if created is None:
        return NO_AGE
    if (age := int((now - created) // 86400)) < days:
        return TOO_NEW.format(days=days, age=max(0, age))
    today, total, server = usage.counts(link["id"])
    if total >= allowance[1]:
        return TOTAL.format(n=allowance[1])
    if today >= allowance[0]:
        return PER_DAY.format(n=allowance[0])
    if server >= int(caps["TRIAL_BUILDS_PER_DAY"]) and person not in (caps.get("demo_users") or []):
        return SERVER
    return None
