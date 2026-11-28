"""The shape of GitHub's classic branch protection object, checked before an admin merge trusts it (GPT review round
5): HTTP 200 with `{}`, `{"message": ...}` or a nested field of the wrong type (`"checks": [null]`) once read as
"nothing required", so --admin could skip a check. Only GitHub's "Branch not protected" 404 means none
(solo_github.classic_protection); a 200 must look like a real protection object, or a person merges.
Schema: https://docs.github.com/en/rest/branches/branch-protection#get-branch-protection"""

import urllib.parse

# The {"enabled": bool} flags GitHub returns; solo_github.CLASSIC_EXTRA reads some of them.
FLAGS = ("enforce_admins", "required_linear_history", "allow_force_pushes", "allow_deletions", "block_creations",
         "required_conversation_resolution", "lock_branch", "allow_fork_syncing", "required_signatures")
MALFORMED = "{repo}'s branch protection came back malformed ({why}), so a person merges"


def _check_entry(c: object) -> bool:
    """One entry of required_status_checks.checks: {"context": str, "app_id": int or null}."""
    return (isinstance(c, dict) and isinstance(c.get("context"), str)
            and (c.get("app_id") is None or type(c.get("app_id")) is int))


def _status_checks_problem(req: object) -> str | None:
    if not isinstance(req, dict):
        return "required_status_checks isn't an object"
    contexts, checks = req.get("contexts", []), req.get("checks", [])
    if not isinstance(contexts, list) or not all(isinstance(c, str) for c in contexts):
        return "required_status_checks.contexts isn't a list of names"
    if not isinstance(checks, list) or not all(_check_entry(c) for c in checks):
        return "required_status_checks.checks isn't a list of checks"
    if not isinstance(req.get("strict"), bool) or "contexts" not in req:   # round 6: documented fields, not optional
        return "required_status_checks has no strict or contexts"
    return None


API_ORIGIN = ("https", "api.github.com")
CONTROL_END, DEL = 0x20, 0x7F                    # raw control characters (urlsplit quietly drops tabs)
BRANCH_TAIL = 3                                  # "branches", <branch, one segment>, "protection"
OWNER_REPO = 3                                   # "repos", owner, repo: GitHub may answer with another case there


def same_resource(url: str, path: str) -> bool:
    """The body's url is exactly GitHub's API url for `path` (round 7: a suffix match let a fragment, or a branch
    differing only in case, through). Owner and repo compare without case; the branch and the rest exactly."""
    try:
        u = urllib.parse.urlsplit(url)
    except ValueError:                           # round 8: a url that won't parse is malformed, never a crash
        return False
    if (u.scheme, u.netloc) != API_ORIGIN or u.query or u.fragment or u.path.startswith("//") \
            or any(ord(c) < CONTROL_END or ord(c) == DEL for c in url):   # round 10: never normalize a malformed url
        return False
    got, want = u.path.lstrip("/").split("/", OWNER_REPO), path.split("/", OWNER_REPO)
    # round 8: compare the decoded BYTES of "branches/<branch>/protection": a lossy text decode made bad bytes equal
    # a real branch name holding U+FFFD
    if len(got) != len(want) or len(got) != OWNER_REPO + 1 or [p.lower() for p in got[:-1]] != [p.lower() for p in want[:-1]]:
        return False
    tail_got, tail_want = got[-1].split("/"), want[-1].split("/")   # round 9: literal "/" delimiters around the branch
    return (len(tail_got) == len(tail_want) == BRANCH_TAIL and tail_got[0] == tail_want[0] == "branches"
            and tail_got[2] == tail_want[2] == "protection"
            and urllib.parse.unquote_to_bytes(tail_got[1]) == urllib.parse.unquote_to_bytes(tail_want[1]))


def problem(prot: object, path: str = "") -> str | None:
    """What is wrong with a 200 body for classic protection, or None when it has the shape the merge gate reads.
    path: the API path asked for; the body's url must name that very resource (round 6: any string once passed)."""
    if not isinstance(prot, dict) or not isinstance(prot.get("url"), str):
        return "no protection url"
    if "message" in prot:                                    # an error envelope, never a protection object
        return "an error message"
    if path and not same_resource(prot["url"], path):
        return "a url for something else"
    if "required_status_checks" in prot and (why := _status_checks_problem(prot["required_status_checks"])):
        return why
    for key in FLAGS:
        if key in prot and not (isinstance(prot[key], dict) and isinstance(prot[key].get("enabled"), bool)):
            return f"{key} isn't an enabled flag"
    reviews = prot.get("required_pull_request_reviews", {})
    if not isinstance(reviews, dict) or not isinstance(reviews.get("require_code_owner_reviews", False), bool):
        return "required_pull_request_reviews isn't an object"
    if prot.get("restrictions") is not None and not isinstance(prot["restrictions"], dict):
        return "restrictions isn't an object"
    return None


def checked(repo: str, prot: object, path: str = "") -> dict:
    """prot when it is a real protection object for `path`; else ValueError, and a person merges."""
    if why := problem(prot, path):
        raise ValueError(MALFORMED.format(repo=repo, why=why))
    return prot
