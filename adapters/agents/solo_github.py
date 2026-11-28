"""Solo review on GitHub (docs/adr/0023-solo-review.md), run by an agent as ITS OWN GitHub account.

The live test: all of the owner's agents used one GitHub account, which also opened the PRs, and the repo's
ruleset required an approving review with no bypass. GitHub never lets an account approve its own PR, so in
solo mode the reviewing agent posts its verdict as a comment (tasks.submit_review) and the merge goes past the
review rule as a repo admin (`gh pr merge --admin`).

  - ruleset: the room owner's agent adds (or takes out again) {"Repository admin", pull requests only} on the
    rulesets that require a review on the default branch. Only `bypass_actors` is sent: every rule and every
    other bypass entry stay; only an entry Hagency added is ever taken out (@pm records which).
  - admin_merge: the builder's merge in solo mode. --admin goes past the WHOLE ruleset (GPT review), so it runs
    only when the only rule it would skip is the review: every other rule type on the branch is one a squash
    merge of a PR into its own base meets anyway, and every required check passed.
"""
import asyncio
import urllib.parse

from aiohttp import ClientError
from nio import LocalProtocolError

from adapters.agents import solo_protection_shape
from adapters.agents.solo_bypass_write import NOT_FOUND, Unsure, read_actors, response_of, write_checked
from common import github
from common.github import GitHubError, run, run_json
from common.room_state import StateUnreadable
from common.solo_review import ADMIN_BYPASS, NO_BYPASS, TASK_KIND, UNSURE, checks_state, is_admin_bypass

ORG_RULE = "an organization ruleset requires the review on {repo}; an organization owner adds the bypass there"
CAN_BYPASS = ("always", "pull_requests_only")
PAGE = 100
# Rule types a squash merge of a PR into its own base meets anyway; anything else (a merge queue, code scanning,
# deployments, ...) would be skipped by --admin, so then the merge is a person's.
SAFE_RULES = {"pull_request", "deletion", "non_fast_forward", "required_linear_history", "creation",
              "required_status_checks"}
MERGE_STATES = ("BLOCKED", "CLEAN", "HAS_HOOKS")   # never BEHIND, DIRTY, UNSTABLE, UNKNOWN or DRAFT
CHECK_WAIT_S, CHECK_POLL_S = 600, 20
ROOM_STOPPED = "the room stopped, or solo review was switched off, while the checks ran"
ADD_STOPPED = ("solo review was switched off (or on again), or the room's repo changed, since the 👍, so I left the "
               "ruleset \"{name}\" as it was; a new 👍 is needed")
BYPASS_TRIES = 3                                   # writes of the bypass list a concurrent change may undo
RACED = ("someone else changed the bypass list of the ruleset \"{name}\" on {repo} while I updated it, {n} times; "
         "check its Bypass list on GitHub, then switch solo review off and on again")
STRICT = ("{repo}'s rules require PR #{pr} to be up to date with {branch}. --admin would skip that, and {branch} can "
          "move while it merges, so a repo admin merges it on GitHub (update the branch first if it is behind)")


def _repo(task: dict) -> str:
    repo = task.get("repo")
    if not isinstance(repo, str) or not github.REPO_RE.match(repo):
        raise ValueError(f"task has no valid repo: {repo!r}")
    return repo


async def _default_branch(agent: str, repo: str) -> str:
    return (await run_json(["repo", "view", repo, "--json", "defaultBranchRef"], agent))["defaultBranchRef"]["name"]


async def branch_rules(agent: str, repo: str, branch: str) -> list[dict]:
    """Every active rule on the branch, from every ruleset (GitHub's own list)."""
    rules = await run_json(["api", f"repos/{repo}/rules/branches/{urllib.parse.quote(branch, safe='')}?per_page={PAGE}"],
                           agent)
    if not isinstance(rules, list) or len(rules) >= PAGE:
        raise ValueError(f"couldn't read every rule on {repo}'s {branch} branch")
    return [r for r in rules if isinstance(r, dict)]


async def review_rulesets(agent: str, repo: str) -> list[tuple[int, str]]:
    """(ruleset id, its source type) for every rule that requires a pull request review on the default branch."""
    found: dict[int, str] = {}
    for r in await branch_rules(agent, repo, await _default_branch(agent, repo)):
        if r.get("type") == "pull_request" and isinstance(r.get("ruleset_id"), int):
            found.setdefault(r["ruleset_id"], str(r.get("ruleset_source_type") or "Repository"))
    return sorted(found.items())


async def _change_one(agent: str, repo: str, rid: int, on: bool, still=None) -> str:
    """"changed", "already" or "gone" (nothing of Hagency's there to take out) for one ruleset; else ValueError. No
    ETag on rulesets, so each write is read back (nightly review): one undone meanwhile is tried again, bounded; one
    landing between our read and our write (one round trip) can't be seen: ADR 0023 says so. still: the room read
    once more right before each add (solo_review.add_allowed; GPT review round 4)."""
    name: object = rid
    for _ in range(BYPASS_TRIES):
        rs, actors = await read_actors(agent, repo, rid, on)
        if rs is None or not on and ADMIN_BYPASS not in actors:
            return "gone"
        name = rs.get("name", rid)
        if on and any(is_admin_bypass(a) for a in actors):
            return "already"
        if on and (more := beyond_review(rs.get("rules") or [], checks_ok=False)):   # GPT review: a bypass covers the WHOLE ruleset
            raise ValueError(f"the ruleset \"{name}\" on {repo} also requires {', '.join(more)}, which a "
                             "bypass would skip too. Put the review rule in a ruleset of its own, then switch solo review "
                             "off and on again")
        if on and not await _room_allows(still):
            raise ValueError(ADD_STOPPED.format(name=name))
        if await write_checked(agent, repo, rid, name, actors, on):
            return "changed"                  # ours holds; a later change by someone else is theirs and stays
    raise ValueError(RACED.format(name=name, repo=repo, n=BYPASS_TRIES))


MATRIX_ERRORS = (OSError, asyncio.TimeoutError, ClientError, LocalProtocolError)
ROOM_UNREAD = "couldn't read the room right before the change ({why}), so I changed nothing more"
ROOM_RECHECK_S = 30          # round 6: nio retries timeouts and rate limits without end; a stalled read is a refusal


class RoomUnread(ValueError):   # round 7: the room can't be read, so no later ruleset is tried either
    pass


async def _room_allows(still) -> bool:
    """still() (None: True), with a Matrix read error turned into RoomUnread (GPT review rounds 5, 7; a garbled
    response is UnicodeDecodeError, a ValueError): ruleset() stops there and reports the ones already changed, so
    @pm can take them out again, without waiting out the deadline once per remaining ruleset."""
    try:
        return not callable(still) or await asyncio.wait_for(still(), ROOM_RECHECK_S)
    except (*MATRIX_ERRORS, UnicodeDecodeError, StateUnreadable) as e:   # round 8: an error answer too
        raise RoomUnread(ROOM_UNREAD.format(why=str(e)[:120] or type(e).__name__)) from e


async def ruleset(agent: str, backend: str, base, task: dict) -> dict:
    """On: let repo admins merge past every review ruleset on the default branch. Off: take Hagency's entry out of
    exactly the rulesets @pm recorded (GPT review: also one that no longer applies to the branch). One ruleset that
    fails never stops the others (review: a deleted one blocked every later removal); what was done is reported
    with the errors, so @pm keeps track of it."""
    repo, on = _repo(task), task.get("on") is True
    if on:
        targets = await review_rulesets(agent, repo)
    else:
        targets = [(i, "Repository") for i in task.get("rulesets") or [] if isinstance(i, int)]
    done: dict[str, list[int]] = {"changed": [], "already": [], "gone": [], UNSURE: []}
    errors: list[str] = []
    for rid, source in targets:
        try:
            if source != "Repository":
                raise ValueError(ORG_RULE.format(repo=repo))
            if outcome := await _change_one(agent, repo, rid, on, task.get("_still")):
                done[outcome].append(rid)
        except (ValueError, GitHubError) as e:
            done[UNSURE] += [rid] if isinstance(e, Unsure) else []   # reported, never raised away
            errors.append(str(e)[:300])
            if isinstance(e, RoomUnread):
                break
    if errors and not any(done.values()):
        raise ValueError("; ".join(dict.fromkeys(errors)))
    if errors:
        return {"kind": TASK_KIND, "on": on, **done, "error": "; ".join(dict.fromkeys(errors))[:600],
                "line": f"⚠️ changed only part of {repo}'s rules"}
    word = "let repo admins merge past" if on else "took the admin bypass out of"
    return {"kind": TASK_KIND, "on": on, **done, "line": f"{word} {len(done['changed'])} review rule(s) on {repo}"
            if done["changed"] else f"no review rule to change on {repo}"}


async def can_bypass(agent: str, repo: str, rules: list[dict]) -> bool:
    """This account may merge past every review ruleset on the branch (GitHub's own answer)."""
    for rid in sorted({r["ruleset_id"] for r in rules if r.get("type") == "pull_request" and isinstance(r.get("ruleset_id"), int)}):
        rs = await run_json(["api", f"repos/{repo}/rulesets/{rid}"], agent)
        if not isinstance(rs, dict) or rs.get("current_user_can_bypass") not in CAN_BYPASS:
            return False
    return True


def beyond_review(rules: list, checks_ok: bool = True) -> list[str]:
    """What --admin (or an admin bypass) would skip besides the approval itself; [] when nothing (GPT review).
    checks_ok False: required checks count too (a bypass would let an admin merge past red CI by hand)."""
    allowed = SAFE_RULES if checks_ok else SAFE_RULES - {"required_status_checks"}
    more = sorted({str(r.get("type")) for r in rules if isinstance(r, dict)} - allowed)
    for r in rules:
        params = (r.get("parameters") or {}) if isinstance(r, dict) else {}
        if r.get("type") == "pull_request" and params.get("required_review_thread_resolution") is True:
            more.append("resolved conversations")
        if r.get("type") == "pull_request" and params.get("require_code_owner_review") is True:
            more.append("a code owner's review")          # GPT review: the bypass would waive it too
        if r.get("type") == "pull_request" and params.get("required_reviewers"):
            more.append("approval from designated reviewers")
        if r.get("type") == "pull_request" and params.get("allowed_merge_methods") not in (None, []) \
                and "squash" not in params["allowed_merge_methods"]:
            more.append("a merge method other than squash")
        if r.get("type") == "required_status_checks" and any(
                isinstance(c, dict) and c.get("integration_id") for c in params.get("required_status_checks") or []):
            more.append("checks from one particular app")
    return more


def required_checks_passed(rules: list[dict], rollup: object, classic: list[str] = ()) -> bool:
    """Each check a ruleset (or classic branch protection) requires is there and passed (--admin would skip a
    missing one)."""
    ran = {c.get("name") or c.get("context"): c for c in rollup if isinstance(c, dict)} if isinstance(rollup, list) else {}
    needed = [need.get("context") for r in rules if r.get("type") == "required_status_checks"
              for need in (r.get("parameters") or {}).get("required_status_checks") or [] if isinstance(need, dict)]
    return all(name in ran and checks_state([ran[name]]) == "passed" for name in [*needed, *classic])


NOT_PROTECTED, OK = "Branch not protected", 200   # GitHub's documented 404 message for a branch with no protection
CLASSIC_EXTRA = {"required_signatures": "signed commits", "required_conversation_resolution": "resolved conversations",
                 "lock_branch": "a locked branch", "block_creations": "blocked creations"}


async def classic_protection(agent: str, repo: str, branch: str) -> dict:
    """The branch's classic protection ({} when it has none), from ONE response's status and body (GPT review round
    4): none only on GitHub's 404 saying NOT_PROTECTED; any other 404 (one hiding what this credential can't see), a
    200 that isn't a real protection object (round 5: `{}`, a message, `checks: [null]`; solo_protection_shape), or
    no response: ValueError, and a person merges."""
    path = f"repos/{repo}/branches/{urllib.parse.quote(branch, safe='')}/protection"
    try:
        status, body = response_of(await run(["api", path, "--include"], agent))
    except GitHubError as e:
        status, body = response_of(e.stdout)
        if status == NOT_FOUND and isinstance(body, dict) and body.get("message") == NOT_PROTECTED:
            return {}
        raise ValueError(f"couldn't read {repo}'s branch protection, so a person merges ({str(e)[:120]})") from e
    if status != OK or not isinstance(body, dict):
        raise ValueError(f"couldn't read {repo}'s branch protection (HTTP {status}), so a person merges")
    return solo_protection_shape.checked(repo, body, path)


def classic_checks(repo: str, prot: dict) -> list[str]:
    """The checks classic branch protection (prot) requires on the branch. Raises ValueError when it also requires
    what --admin would skip beyond reviews and checks (review: signed commits, resolved conversations, push limits)."""
    extra = [word for key, word in CLASSIC_EXTRA.items() if isinstance(prot.get(key), dict) and prot[key].get("enabled")]
    extra += ["limits on who may push"] if prot.get("restrictions") else []
    extra += ["a code owner's review"] if (prot.get("required_pull_request_reviews") or {}).get(
        "require_code_owner_reviews") is True else []      # GPT review: --admin skips it as well
    if extra:
        raise ValueError(f"{repo}'s branch protection also requires {', '.join(extra)}, which --admin would skip; "
                         "a person merges")
    req = prot.get("required_status_checks") or {}
    checks = [c for c in req.get("checks") or [] if isinstance(c, dict)]
    if any(c.get("app_id") not in (None, -1) for c in checks):     # GPT review: a namesake from another app
        raise ValueError(f"{repo}'s branch protection requires checks from one particular app; a person merges")
    return [*(req.get("contexts") or []), *(c.get("context") for c in checks)]


def must_be_current(rules: list[dict], prot: dict) -> bool:
    """A ruleset or classic protection requires the PR to be up to date with its base ("strict" checks), which
    --admin would skip (nightly review: GitHub may say BLOCKED, not BEHIND, while a review is also missing)."""
    return any(r.get("type") == "required_status_checks" and (r.get("parameters") or {}).get(
        "strict_required_status_checks_policy") is True for r in rules) or \
        (prot.get("required_status_checks") or {}).get("strict") is True


async def _pr_info(agent: str, repo: str, pr: int) -> dict:
    return await run_json(["pr", "view", str(pr), "-R", repo, "--json", "state,mergeable,mergeStateStatus,"
                           "headRefOid,baseRefName,reviewDecision,statusCheckRollup"], agent)


async def _ready_pr(agent: str, repo: str, pr: int) -> dict:
    """The PR once every check finished (waits up to CHECK_WAIT_S); raises ValueError when it can't merge."""
    for _ in range(CHECK_WAIT_S // CHECK_POLL_S):
        info = await _pr_info(agent, repo, pr)
        if checks_state(info.get("statusCheckRollup")) != "pending":
            return info
        await asyncio.sleep(CHECK_POLL_S)
    raise ValueError(f"PR #{pr}'s checks didn't finish in {CHECK_WAIT_S // 60} min; once they pass, a repo admin "
                     "merges it on GitHub")


async def _gate(agent: str, repo: str, pr: int, sha: str, branch: str, info: dict) -> list[dict]:
    """The branch's rules, once the PR (info) is at the reviewed commit into `branch`, every check green, and the
    review is the only rule --admin would skip; else ValueError."""
    if (info.get("state") != "OPEN" or info.get("mergeable") != "MERGEABLE" or info.get("headRefOid") != sha
            or info.get("baseRefName") != branch or info.get("mergeStateStatus") not in MERGE_STATES):
        raise ValueError(f"GitHub says PR #{pr} isn't ready at the reviewed commit into {branch}")
    if info.get("reviewDecision") == "CHANGES_REQUESTED" or checks_state(info.get("statusCheckRollup")) != "passed":
        raise ValueError(f"PR #{pr} has changes requested, or a check that hasn't passed")
    rules = await branch_rules(agent, repo, branch)
    if other := beyond_review(rules):
        raise ValueError(f"{repo}'s rules also require {', '.join(other)}, which --admin would skip; a person merges")
    prot = await classic_protection(agent, repo, branch)
    if not required_checks_passed(rules, info.get("statusCheckRollup"), classic_checks(repo, prot)):
        raise ValueError(f"a check {repo}'s rules require hasn't passed on PR #{pr}")
    if must_be_current(rules, prot):          # GPT review: a compare first still raced a base that moved after it,
        raise ValueError(STRICT.format(pr=pr, branch=branch, repo=repo))   # and GitHub has no "only if base is X"
    return rules


async def _room_still(still) -> None:
    """still: the agent adapter's one-read check of the room (solo_review.still_allowed); False: no merge."""
    if not await _room_allows(still):
        raise ValueError(ROOM_STOPPED)


async def admin_merge(agent: str, repo: str, n: int, pr: int, sha: str, still=None) -> dict:
    """Solo mode's merge past the review rule as an admin: the reviewed commit, into the default branch, every
    check green, and only when the review is the only rule --admin would skip. still: the agent adapter's own
    re-read of the room (Autonomous, solo review on), asked again right before the merge (GPT review: the wait
    for checks may be long). Then the default branch, the PR's base and the branch's rules are read once more
    (GPT review: a retarget or a tightened rule meanwhile), and the room once more after those reads, right before
    the merge (GPT review round 3: a stop during them); a change after the last reads isn't seen (ADR 0023)."""
    branch = await _default_branch(agent, repo)
    rules = await _gate(agent, repo, pr, sha, branch, await _ready_pr(agent, repo, pr))
    if not await can_bypass(agent, repo, rules):
        raise ValueError(NO_BYPASS)
    await _room_still(still)
    if await _default_branch(agent, repo) != branch:
        raise ValueError(f"{repo}'s default branch changed while PR #{pr}'s checks ran; a person merges")
    await _gate(agent, repo, pr, sha, branch, await _pr_info(agent, repo, pr))
    await _room_still(still)
    await run(["pr", "merge", str(pr), "-R", repo, "--squash", "--admin", "--match-head-commit", sha], agent)
    return {"kind": "merge", "issue": n, "pr": pr, "line": f"merged PR #{pr} (closes #{n}; solo review)"}
