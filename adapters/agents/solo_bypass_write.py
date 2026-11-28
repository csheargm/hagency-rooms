"""One write of a ruleset's bypass list, and reading it back (docs/adr/0023-solo-review.md; solo_github.ruleset).

Rulesets have no ETag, so whether a write landed is read back. A write that may have landed but couldn't be
confirmed is Unsure, which @pm records as added so switching off takes it out. A write counts as refused (nothing
written) only on GitHub's own 4xx status line (`gh api --include`), never on words in an error message, and a
failure to clean up the request's temporary file never stands in for the write's outcome (GPT review).
"""
import json
import os
import re
import tempfile

from common.github import GitHubError, run, run_json
from common.solo_review import ADMIN_BYPASS

NOT_ADMIN = ("your GitHub account can't change {repo}'s rules (it must be the repo's admin; GitHub said: {why}). "
             "A repo admin adds the bypass on GitHub instead")
UNSURE_LINE = "I may have let repo admins past the ruleset \"{name}\" on {repo} but couldn't confirm it ({why})"
NO_REQUEST = "couldn't prepare the change to {repo}'s rules ({why}); nothing was sent"
ACTOR_FIELDS = ("actor_id", "actor_type", "bypass_mode")
STATUS_LINE = re.compile(r"\AHTTP/\S+ (\d{3})\b")   # the first line `gh api --include` prints
CLIENT_ERROR = range(400, 500)                        # GitHub refused the request: nothing was written
REQUEST_TIMEOUT = 408                                 # ...except a timeout, which may have been half taken
NOT_FOUND = 404                                       # a ruleset read GitHub itself answered "not there"


class Unsure(ValueError):   # the bypass write may have landed, but whether it did couldn't be read (nightly review)
    pass


class Refused(ValueError):  # GitHub answered the write with a 4xx status: nothing was written
    pass


def http_status(e: GitHubError) -> int | None:
    """The HTTP status of the response gh printed (None: no response came, e.g. a timeout or a network error)."""
    return status_of(getattr(e, "stdout", ""))


def status_of(out: str) -> int | None:
    m = STATUS_LINE.match(out or "")
    return int(m.group(1)) if m else None


def refused(e: GitHubError) -> bool:
    status = http_status(e)
    return status in CLIENT_ERROR and status != REQUEST_TIMEOUT


def _remove(path: str) -> None:
    try:
        os.unlink(path)
    except FileNotFoundError:
        pass                                  # already gone: nothing to clean up
    except OSError:
        # Deliberately not raised (GPT review): the write's outcome is already decided by GitHub's answer, and
        # a raise here replaced it, losing a bypass that landed. What is left is a temp file holding only the
        # ruleset's bypass list (actor ids), no token; the OS's temp cleanup removes it.
        pass


async def put_bypass(agent: str, repo: str, rid: int, actors: list[dict]) -> None:
    """Only bypass_actors is sent: GitHub keeps the ruleset's rules and conditions as they are. Raises Refused
    (GitHub's 4xx: nothing written), GitHubError (no clear answer: it may have landed) or ValueError (never sent)."""
    try:
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
            json.dump({"bypass_actors": actors}, f)
    except OSError as e:
        raise ValueError(NO_REQUEST.format(repo=repo, why=e)) from e
    try:
        await run(["api", "-X", "PUT", f"repos/{repo}/rulesets/{rid}", "--include", "--input", f.name], agent)
    except GitHubError as e:
        if refused(e):
            raise Refused(NOT_ADMIN.format(repo=repo, why=str(e)[:200])) from e
        raise
    finally:
        _remove(f.name)


async def _admin_of(agent: str, repo: str) -> bool:
    """This account still administers the repo (review: GitHub also says 404 for a ruleset it may no longer see)."""
    try:
        info = await run_json(["api", f"repos/{repo}"], agent)
    except GitHubError:
        return False                          # can't tell: the ruleset is kept on record, never dropped blind
    return isinstance(info, dict) and (info.get("permissions") or {}).get("admin") is True


async def read_status(agent: str, repo: str, rid: int) -> int | None:
    """GitHub's own HTTP status for reading the ruleset."""
    return await path_status(agent, f"repos/{repo}/rulesets/{rid}")


async def path_status(agent: str, path: str) -> int | None:
    """GitHub's own HTTP status for reading `path` (`gh api --include --silent`: the status line, no body);
    None when no response came (GPT review round 3: words like "404" in an error message never decide it)."""
    try:
        return status_of(await run(["api", path, "--include", "--silent"], agent))
    except GitHubError as e:
        return http_status(e)


async def read_actors(agent: str, repo: str, rid: int, on: bool) -> tuple[dict | None, list[dict]]:
    """(the ruleset, its bypass list); (None, []) when it is gone and that is fine (taking ours out): only on
    GitHub's own 404 for it, from an account still the repo's admin. Any other failure is raised, so the ruleset
    stays on record (GPT review round 3: a transport error mentioning 404 dropped a bypass still there)."""
    try:
        rs = await run_json(["api", f"repos/{repo}/rulesets/{rid}"], agent)
    except GitHubError:
        if not on and await read_status(agent, repo, rid) == NOT_FOUND and await _admin_of(agent, repo):
            return None, []                   # deleted (or another repo's): nothing left
        raise
    if not isinstance(rs, dict) or not isinstance(rs.get("bypass_actors"), list):   # shown to admins only
        raise ValueError(NOT_ADMIN.format(repo=repo, why="the ruleset's bypass list isn't readable"))
    return rs, [{k: a.get(k) for k in ACTOR_FIELDS} for a in rs["bypass_actors"] if isinstance(a, dict)]


async def write_checked(agent: str, repo: str, rid: int, name: object, actors: list[dict], on: bool) -> bool:
    """Write the bypass list, read it back: True when ours holds. On, unconfirmed and not refused by GitHub's own
    status: Unsure, which @pm records as added so switching off takes it out (nightly review). Off: an
    unconfirmed removal raises, and the ruleset stays on record anyway."""
    try:
        await put_bypass(agent, repo, rid, [*actors, ADMIN_BYPASS] if on else [a for a in actors if a != ADMIN_BYPASS])
    except GitHubError as e:                  # no 4xx came back: it may have landed
        if on:
            raise Unsure(UNSURE_LINE.format(name=name, repo=repo, why=str(e)[:120])) from e
        raise ValueError(NOT_ADMIN.format(repo=repo, why=str(e)[:200])) from e
    try:
        return (ADMIN_BYPASS in (await read_actors(agent, repo, rid, on))[1]) == on
    except (GitHubError, ValueError) as e:
        if not on:
            raise
        raise Unsure(UNSURE_LINE.format(name=name, repo=repo, why=str(e)[:120])) from e
