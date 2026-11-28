# 0023: Solo review, for a room owner testing alone with their own agents

## Status
Accepted, 2026-11-27 (owner, testing alone with several of their own agents: "no need for a second person
at this testing stage". GUI first: everything is doable from Hagency Rooms, without a terminal).

## Context
- The checker of a build (review, verify) had to be an agent of a DIFFERENT person (`routing.checkers_for`,
  ADR 0005). Alone in a room, every finished PR paused: "there's no second person's agent here to review it".
- In the live test all of the owner's agents used ONE GitHub account, which also opened the PRs. GitHub never
  lets an account approve its own PR, so their review could only be a comment (ADR 0016).
- The repo's ruleset (`docs/github-ruleset.json`) requires 1 approving review and the last pusher's approval,
  with no bypass actors. So even with a second agent's verdict, nothing could merge.

## Decision
- **A per-room switch, on by default** (amended 2026-11-27, see below; first off by default):
  `xyz.hagencylabs.solo_review` room state, written only by @pm and trusted only when @pm wrote it
  (`common/solo_review.py`), like the room's repo and mode.
- **Turning it on is a relaxation**: only the room owner or a maintainer; in chat always asked with a 👍
  (`@pm allow solo review`, or the owner AI's `solo_review_on` action), never from words alone; in the panel's
  Mode card the moderator's click is the confirmation. **Turning it off** is anyone's, at once (like stop):
  `@pm solo review off`, the owner AI's `solo_review_off`, or the panel.
- **Who checks**: another person's agent is still preferred. Only when none is here and the switch is on, another
  agent of the builder's owner checks (`routing.own_checkers`), never the builder itself. The item records
  `solo`, and a solo checker's result counts only while the switch is still on; switched off mid-check, the
  item pauses and says so.
- **On GitHub**: a solo checker posts its verdict as a COMMENT review, never APPROVE (`tasks.submit_review`).
  Where the repo's rules then report `REVIEW_REQUIRED`, Autonomous asks the builder to merge with
  `gh pr merge --admin` (`solo_github.admin_merge`). `--admin` goes past the whole ruleset, not only the review
  (GPT review), so it runs only: at the reviewed commit, into the default branch, with a merge state of BLOCKED or
  CLEAN (never BEHIND, DIRTY, UNSTABLE); when every reported check passed (unfinished ones are waited for up to
  10 minutes, a red one pauses) and every check a ruleset requires is there and passed; when every other rule type
  on the branch is one a squash merge meets anyway (deletion, non-fast-forward, linear history, creation;
  anything else, e.g. a merge queue, leaves the merge to a person); when GitHub says this account may bypass
  every review ruleset there; and only while the agent adapter itself reads the switch as on. Assist tells the
  person to merge as the repo's admin.
- **The ruleset is changed from Hagency, never by hand**: after its own 👍 (amendment below), @pm asks the room owner's agent (it runs
  `gh` as the owner, the repo's admin) to add `{"actor_id": 5, "actor_type": "RepositoryRole", "bypass_mode":
  "pull_request"}` to each repository ruleset that requires a review on the default branch (GET/PUT
  `repos/{repo}/rulesets/{id}`, sending only `bypass_actors`: existing entries and every rule stay). An equal entry
  already there counts as done and is not recorded. The rulesets Hagency changed are recorded in the room's
  switch (also after a partial failure, and for an answer that comes late: asks are kept on disk by task id);
  switching off takes out only those entries, by their ids. If the switch moved while the agent worked, @pm
  follows it with another ask. Anything that fails (not admin, an organization ruleset,
  no owner agent here) is said plainly in the room, with exactly what to change on GitHub.
- **Paused items go on**: an item paused for want of a checker is marked `no_checker`; its pause message offers
  solo review (chat and panel), and `@pm retry #N` returns it to the review/verify step with its PR kept, instead
  of requeueing a fresh build that would race the open PR.

## Consequences
- With the switch on, one person's agents can build, check and merge their own work in that room. That is the
  owner's explicit choice for testing; the default and every other room keep the two-person rule.
- While the bypass is in a ruleset, any repo admin may merge a pull request without an approval (never push
  directly). `docs/github-ruleset.json` itself keeps no bypass.
- GitHub's ruleset API has no compare-and-set: the PUT sends the bypass list read a moment before, so a bypass
  entry someone edits on GitHub in that same moment could be undone. A bypass is only added to a ruleset whose
  rules are the review plus ones a squash merge meets anyway, never required checks (a bypass covers the whole
  ruleset, and a person could then merge past red CI by hand); otherwise the
  owner is told to give the review rule a ruleset of its own. Classic branch protection's required checks are
  read too. The agent asks the room again (Autonomous, solo on) right before `--admin`, after waiting for checks.
- A ruleset answer that reaches @pm while it is restarting is lost like any agent result then; the bypass is
  then still on GitHub but not recorded, and a person takes it out there.
- **Consent is per repo**: the switch names the repo it was switched on for, and counts only while that is the
  room's repo (`solo_review.live`; also re-read by the agent adapters). It is switched on only once the room has
  a repo. When the repo changes or is removed, @pm switches it off and names the admin bypass Hagency left on the
  old repo, with how to take it out by hand (an agent only works on the room's own repo). A change made while @pm
  was down is not announced, but the switch is still off for the new repo, and "solo review off" still names it.
- An unreadable room state is never the base of a write (the fail-closed "off, nothing recorded" read would
  erase the record). A recorded ruleset that no longer exists is dropped from the record, and never blocks the
  removal of the others.
- An item checked in solo mode whose switch is off by merge time pauses for another person's check (`retry`
  goes back to the review). An admin merge GitHub refuses pauses with how to let it merge, and `retry` tries the
  merge again. Assist's "merge past the rules" advice is given only when the rule is known to let admins past.
- Classic branch protection is read too (`branches/{b}/protection`): signed commits, resolved conversations,
  push limits, a locked branch or blocked creations make the merge a person's.
- A maintainer may switch it on, like every other owner-level setting here (ADR 0002); the bypass is added by
  the room owner's agent as the owner. Reviewed and kept on purpose.
- Hermes agents (MCP tools) can't run the ruleset task yet; @pm says the agent couldn't, with the manual steps.
- Supersedes ADR 0016's "always another person's agent" for rooms that switched solo review on.

## Amendment 2026-11-27: on by default
Owner decision: solo review is **on by default** for rooms. Kept: another person's agent is always preferred;
anyone can switch it off at once; the GitHub consent stays tied to the room's repo.
- **State**: no SOLO_EVENT at all ("never set", every existing room too) reads as on, with `default: true`.
  An explicit off (anyone's) stays off, also across a repo change, until a moderator switches it on again with
  a 👍 or a click. An event by anyone but @pm, an unparsable one, or an unreadable room is off (fail closed).
  The agents' own single read (`mcp_build.require_autonomous`) counts only a 404 `M_NOT_FOUND` as never set
  (`solo_review.event_state`).
- **Per-repo consent is now the GitHub part only**: `repo`, `ok`, `bypass_added` and the new `asked` name the
  repo they are about (`solo_review.bypass_ok`). On a repo change @pm drops them and names a bypass Hagency left
  on the old repo (`pm_solo_rules.follow_repo`); on/off itself is kept. An admin merge still goes only into the
  room's own repo (`still_allowed`, `mcp_build`).
- **Safeguard: never a ruleset change just because the default is on.** @pm asks the room's owner (any
  moderator may answer) ONCE per repo with a 👍, in the owner's words: "To merge with only your own agents,
  Hagency needs to let repo admins merge past GitHub's review rule on <repo>. 👍 to allow." Only after that 👍
  does it send the `solo_ruleset` task (`pm_solo_rules.offer_bypass` / `bypass_confirmed`). Asked: the first
  time a solo merge needs the bypass (an Autonomous admin merge refused with `NO_BYPASS`, or Assist's "a person
  merges" without a known bypass), when a repo is bound (at the next poll, after the bind's answer), and when a
  moderator switches solo review on or says "allow solo review" while it is on. Not asked: when the bypass is
  known (`ok` for this repo), when the repo's default branch has no review rule, when solo review is off, or a
  second time for the same repo (only a person's own "allow solo review" asks again). A 👍 after a rebind or
  after switching off changes nothing. "Switched on again while the bypass was being taken out" now asks again
  instead of putting it back on its own.
- **Known limit**: @pm's GitHub App is read-only and can't see a ruleset's bypass list, so a bypass a person
  added by hand is "known" only once a ruleset task reported it (`already`); but an Autonomous admin merge that
  GitHub lets through never triggers the ask. Assist may ask once although the
  bypass is already there; the owner's agent then answers "already lets repo admins merge" and changes nothing.
- GPT review of this change: every ruleset ask names the repo it was consented to / recorded for and is sent
  only while that is still the room's repo (`ask_ruleset(expect=...)`); records are written only for the
  room's own repo, checked under the switch's lock (`write_solo(for_repo=...)`); the 👍 counts only from a
  joined moderator read now; a malformed single-event read is off; a record left for another repo (e.g. across
  a restart) is dropped by the next offer instead of blocking it; the switch and binding are read again after
  the owner's agent is chosen; a failed repo read in the poll never drops the current repo's record. The
  question takes a 👍, a reply to that very message, or the panel's Approve (whose card shows the question),
  never a stray unthreaded "yes". Rejected: the 👍 emoji alone — a threaded reply or the Approve click is
  equally that person's own act on that very question.
- **Agents on older code** (independent review): code from before this default reads only an explicit @pm
  event, on and for the room's repo, so "never set" looked off to it and it refused an admin merge @pm had
  sent ("solo review is off in this room"). Before a step the agent re-checks (an admin merge, the ruleset
  task) and when a moderator switches it on, @pm writes the switch out as on for the room's repo
  (`pm_solo_code.record_on`; an off is never written as on). An agent whose reported code predates solo review
  itself (`code_report.TASK_SINCE["solo_step"]`) gets no solo check or admin merge: the room is told it needs
  an update first, it is asked to update through the auto-update scheduler, and `@pm retry #N` goes on.
  Accepted (GPT whole-batch review): the gate compares the reported commit's *time*, so a fork commit made
  after `TASK_SINCE` on top of older code passes it. Gating on ancestry would not close this: the report is
  the agent's own (a fork can report any commit and time), so it is a compatibility guard for honest older
  official code, never a boundary against the owner's own code. The worst case is the owner's own fork, with
  two of the owner's own GitHub accounts, posting a real approval instead of a comment: an approval by the
  owner's own account, on a PR in a room where the owner consented to solo review.
- **Later agent-side safety checks** (GPT whole-batch review): a solo merge (admin, or a regular one marked
  `solo`) goes only to code that re-reads the switch right before the merge and refuses code-owner and
  designated-reviewer rules (`code_report.TASK_SINCE["solo_merge"]`), and adding the bypass only to code that
  refuses those rules (`"solo_bypass_add"`); older code gets "needs an update first" and `@pm retry #N`.
  Round 4 (GPT review): the solo merge, adding the bypass and taking it out (`"solo_ruleset"`) all move to
  `code_report.SOLO_FIXED`, a time just before the round-4 commit, so code without the round-3/4 agent-side checks
  (the binding and switch-event check, the Matrix read after the final GitHub gate, a removal kept on a bare 404,
  classic protection from one response) is held; like every gate here it is by commit time, not ancestry (above),
  so it holds back honest older official code only. Round 5 (GPT review): "just before the round-4 commit" let
  two later commits on the same branch (the trial pool and harness fixes, made after that time but without the
  solo fixes) through, so `SOLO_FIXED` is now the round-5 commit's own time, taken right before it: every earlier
  commit on the branch is held (tests check both of those commits). Commit time still orders branches that run in
  parallel only roughly: a branch committed later that lacks these fixes would pass. A capability the fixed code
  reports itself would close that; it isn't built. Another person's agent that is in
  the room but offline is waited for, never replaced by the builder's sibling, and a sibling's verdict doesn't
  count while one is here.
- Readiness ("Check readiness"), the panel's Mode card and the pinned status read the same state, so a room
  that never set it shows solo review on; the readiness check counts a bypass only for the repo it checks.

## Amendment 2026-11-28: nightly review of the solo merge

- **A branch that must be up to date is never merged with `--admin`.** When a ruleset
  (`strict_required_status_checks_policy`) or classic protection (`required_status_checks.strict`) requires the
  PR to be up to date with its base, `admin_merge` refuses and the room is told a repo admin merges it on GitHub
  (updating the branch first if it is behind). A first fix compared `base...reviewed sha` before merging, but
  the base could still move between that compare and the merge, and GitHub has no server-side "merge only if
  the base is X" for an admin merge (GPT review). Cost: on such repos solo review never merges by itself.
  Merges stay pinned with `--match-head-commit`. This refusal holds for a strict rule the agent *reads*: the
  PR's target and the branch's policy are read, then the merge runs, and only the head is pinned by GitHub.
  Round 2 (GPT review) narrows that: right before `gh pr merge --admin` (after the room re-check), the default
  branch, the PR (base, head, checks) and the branch's rules and classic protection are read again, and a
  retarget, a moved default branch or a rule tightened meanwhile refuses. Round 3 (GPT review): the room is
  re-checked once more after those reads, right before the merge, from one Matrix read of binding, mode and
  solo state (`still_allowed`); a stop or an off after that last Matrix read is not seen either (one Matrix
  round trip plus the merge call). **Remaining window, not closed:** a
  retarget to a strict branch with the same head, or a strict (or any other) rule added, in the few API round
  trips between that last read and GitHub acting on the merge, is not seen, and `--admin` would skip it. Only
  a server-enforced merge path (a merge queue, or GitHub checking the base itself) would close it; until then
  this is an accepted, narrowed race on repos whose admins change rules or retarget PRs while a solo merge runs.
- **The bypass list is read back after each write.** Rulesets have no ETag or conditional write, so the
  read-modify-write of `bypass_actors` can't be made atomic. Each write is read back: if a concurrent change
  undid ours, it is retried from a fresh read (`BYPASS_TRIES`), then refused plainly. Left: a change by someone
  else that lands between our read and our write (one API round trip) is overwritten and can't be detected.
  A write that may have landed but couldn't be confirmed (the read back failed, or the PUT got no 4xx answer:
  a timeout, a network error, a 5xx) is reported as `unsure`. "Refused" is decided from GitHub's own status
  line (`gh api --include`, `solo_bypass_write.http_status`), never from words in an error message; a 408 is
  not a refusal. A failure to remove the request's temp file never replaces the write's outcome, and one that
  stops a request before it is sent reports only that ruleset, keeping every other one's result (round 2) and @pm records it as added (GPT review: else it
  stayed on GitHub with no record, a later enable said "already" and switching off had nothing to take out).
  Switching off then takes it out; one that was never there comes back "gone", and only on GitHub's own 404
  status for reading it (`solo_bypass_write.read_status`, round 3) from an account still the repo's admin whose
  readable one-page list of the repo's rulesets lacks it (round 4: GitHub also answers 404 for a resource a
  credential may not see, so a bare 404 is no proof): any other failure keeps it on record. Cost: a ruleset that
  really is gone but whose listing can't be read stays on record, and each switch-off names it again until a
  person checks it. Classic branch protection likewise counts as absent only on a 404 whose body says GitHub's
  "Branch not protected", read with its status from one `gh api --include` response; an access-masked 404, a 200
  whose body isn't an object, or no response leaves the merge to a person (round 4). Round 5 (GPT review): a 200
  must also look like a real protection object (`solo_protection_shape`): a `url`, and the fields the merge gate
  reads of the right type (`required_status_checks` an object whose `contexts` are names and whose `checks` each
  name a `context`, every enabled flag an `{"enabled": bool}`); `{}`, a `{"message": ...}` or `checks: [null]`
  once read as "nothing required", and now leave the merge to a person. This checks shape, not truth: a
  well-formed object that leaves a rule out is still believed. Round 6: the `url` must name the very branch asked
  about, an error envelope (`message`) is refused, and a status-check rule needs its documented `strict` and
  `contexts`; that url must be GitHub's API origin and exactly this path (owner and repo without case, the branch
  exactly, between literal `/branches/` and `/protection`, compared as decoded bytes; rounds 7–9). The agent's room recheck before each change has a 30 s deadline
  (nio retries without end); a room that can't be read (a timeout, a garbled response, or Matrix answering with an
  error, or an empty state answer; rounds 7–9) stops the batch there, as does a recheck that says no (round 9), and what was already changed is reported. Clearing the typing sign is
  best effort with its own deadline and never stops the attempt to send the result; delivery itself still depends
  on Matrix. The ask itself is on disk
  before the task goes out (`solo_jobs`), so an answer lost entirely is named at switch-off (`UNANSWERED`).
- **A 👍 binds to the repo it was asked for.** The switch is written under the same lock as the room's binding
  (`room_state.binding_lock`, also held by `write_level` and `write_unbound`; GPT review: two locks let a rebind
  land between the switch's read and its write), and the confirmed repo is carried into `record_on`, which
  writes "on" and the repo in one write only while that repo is still bound: a rebind anywhere in between
  switches nothing on. Round 2 (GPT review): the question carries the binding *event* it was asked under, not
  only the repo's name, so A → B → A (a new binding event to the same repo) makes the old 👍 change nothing,
  for the switch-on question and the bypass question alike; a question saved without one asks again. An off
  counts every enable that began before it (its 👍 already taken, still reading the room or waiting for the
  binding lock) as stale: `solo_off` notes the off before its own write, and `write_solo` checks the binding
  event and that count under the shared lock before writing on. The count lives in @pm's memory: a restart
  also ends any enable in flight, so nothing is lost with it. Round 3 (GPT review): the bypass 👍's binding event
  and off count are carried through dispatch (`ask_ruleset`), checked again after the agent is chosen and under
  the lock (`record_on`), and the task names the binding, which the agent checks itself before it writes
  (`solo_review.task_repo`). Round 4 (GPT review): `record_on` checks the off count before its early return
  (already recorded for the repo) too; after it, @pm reads the room once more and the add task names the switch's
  own event id (`solo_review.SOLO_ID`), and right before each bypass write the agent reads binding, switch event,
  repo and on/off from ONE Matrix snapshot (`solo_review.add_allowed`): an off and on again after the task went
  out is a new switch event, so the old 👍 changes nothing (a new 👍 is asked). Any other write of the switch in
  that time refuses the add as well (fail closed; the room is told a new 👍 is needed). Left: a change after the
  agent's last snapshot and before GitHub acts on the write (one Matrix read plus the PUT) is not seen; what the
  agent added is still recorded or named by @pm (`on_solo_result`). Round 5 (GPT review): a Matrix read error
  during that snapshot (`OSError`, a timeout, aiohttp's or nio's errors) refuses only that ruleset; before, it
  escaped the whole task, and the result lost the ids of rulesets already changed, so switching off had nothing
  to take out.
- **A ruleset answer counts after its owner left the room**, from the very agent it was asked of only
  (`awaited_solo`); before, it was dropped and the bypass it added went unrecorded.
