"""The room's words for a ruleset answer from the room owner's agent (pm_solo_rules.on_solo_result), and the
ruleset ids it reports. Split out of pm_solo_rules to keep it within the file budget (R4)."""


def ids_in(result: dict, key: str) -> set[int]:
    return {i for i in result.get(key) or [] if isinstance(i, int)}


def ruleset_line(repo: str, on: bool, changed: bool, already: bool) -> str:
    if on and changed:
        return (f"✓ GitHub's review rule on {repo} now lets repo admins merge pull requests past it. I'll take that "
                "out again when solo review is switched off.")
    if on:
        return (f"✓ GitHub's review rule on {repo} already lets repo admins merge pull requests past it." if already
                else f"✓ {repo} has no GitHub review rule to change.")
    return (f"✓ I took the admin bypass Hagency added out of GitHub's review rule on {repo}." if changed
            else f"Nothing to take out of GitHub's review rule on {repo}.")
