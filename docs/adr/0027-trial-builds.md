# 0027: Trial agents that build

## Status
Accepted, 2026-11-27. Builds on ADR 0025 (the server agent, "Server agent (free, limited)"; code name trial). Drafted as "0024 (draft)"; renumbered, since
0024 is the agent auto-update work and 0026 the panel restore.

Owner decisions (answers to the draft's open questions):
1. **Sandbox vendor:** E2B, on a dedicated account with **prepaid credit and no card on file** (the hard spend cap).
2. **Ollama sharing:** all trial traffic, talk and builds together, uses **at most 1** of Ollama Cloud's 3 concurrent
   slots, and **talk goes first**.
3. **Demo repos:** **private**, Hagency-owned, in a `hagency-trials` org, **leased per visitor and recycled to the template**.
4. **Gate:** a **GitHub-linked** account (ADR 0007) **at least 30 days old**, of a **local** (not federated) user.
5. **Caps:** **3 builds a day per visitor** (per GitHub account), **20 a day for the server**.
6. **Merge stays manual:** "ready, a person merges". The trial never merges.
7. **Concurrency:** **one active build server-wide**, a **queue of at most 5**.

## Context
Everyone signed in can talk to the shared server agent (ADR 0025), but cannot see the BUILD flow:
claim an issue, write code, run tests, open a PR, get a review, reach "ready, a person merges". The owner wants that flow
shown by the server itself, without overloading the VM and safely enough to run untrusted code.

Constraints: one Oracle A1 VM (2 OCPU, 11 GB RAM, 45 GB disk; 18 GB of it is an unrelated project in `~/sandbox`, which
must not be affected). Docker; @pm is on `edge`, Synapse on `edge` and `db`. @pm holds the Synapse registration secret
and the read-only App key (ADR 0004). Ollama Cloud Pro: 3 concurrent requests, shared with another project, with usage
caps. Sign-up is open to any email (ADR 0013), so per-account quotas are cheap to get around.

Threats: arbitrary code from visitors or model output; the server `.env`, the App keys and Matrix data; other tenants;
mining and other abuse; GitHub token misuse; the visitor's own CI secrets and caches; leaking private repos; cost.

## Options
- **A. GitHub Actions in the visitor's own repo.** Rejected: a same-repo branch runs model-written code with the repo's
  secrets, and `ACTIONS_RUNTIME_TOKEN` can poison default-branch caches. Too much onboarding for a demo, too.
- **B. A gVisor container per job on our VM.** Rejected: untrusted code next to the Synapse secret, the App PEM,
  Postgres and `~/sandbox`; a root runner running `git` on a hostile tree; unmetered disk I/O.
- **C. An E2B Firecracker microVM per build; our server only orchestrates.** Adopted, with the fixes below. About $0.02
  a build; the VM's added load is a few HTTPS calls.

## Decision
Option C, Phase 1: **Hagency-owned demo repos only**.

- **Demo repos.** A fixed pool (`TRIAL_REPOS`, default `demo-1,demo-2,demo-3`) in `TRIAL_ORG` (`hagency-trials`), made
  by the owner from a template with seeded, known-solvable `agent-ok` issues. Private. Actions disabled org-wide, no
  secrets. A visitor (by GitHub account id) leases one; the lease ends after a day (`TRIAL_LEASE_DAYS`), once every PR
  it opened is closed, or after an hour with no PR, and the next visitor gets it recycled: trial PRs closed, `trial/` branches deleted, the default branch reset to
  the template commit (the one the pool first saw). No repo is created at runtime, so no Administration permission.
- **Untrusted execution only in E2B** (`common/sandbox.py`, SDK `e2b==2.66.0`, worker-only `deploy/requirements-trial.txt`).
  - BUILD sandbox: our pinned template (`TRIAL_E2B_TEMPLATE`), 2 vCPU, 1 GiB, E2B timeout 15 min, `envs={}`. Egress
    `deny_out` all traffic, `allow_out` only `pypi.org`, `files.pythonhosted.org`, `registry.npmjs.org` (E2B: allow
    wins over deny; with a domain allowed, its default DNS server 8.8.8.8 is reachable too). Before anything is
    uploaded: a blocked host (`example.com`) is probed and must be positively refused (curl: resolve failed,
    connect refused or unreachable, TLS cut, empty reply, reset); a timeout, curl's or ours, is inconclusive and
    refuses the build (nightly review: fail closed; if E2B's firewall silently drops rather than refuses, every
    build is refused until the probe gets a positive signal, which the live check below must confirm), and `env` must hold only plain settings
    (no credential-like names); otherwise the build is refused ("stopped for safety").
  - TEST sandbox: fresh, `allow_internet_access=False`, the pristine tree plus the validated patch, the template's
    fixed test command (never one taken from the repo: `python -P -m pytest -c /dev/null --rootdir=. … tests`, no plugin
    auto-loading, so no repo config, conftest outside the template's or plugin is read; every pytest config file is
    refused in a patch anyway). **The verdict** (`server/trial_verdict.py`, nightly review): never an exit code or
    a report file the patched code could write. The tests that must pass are read on our side by parsing the
    pristine template's test files (a patch can't touch them). In the sandbox our harness
    (`server/trial_harness.py`, `python3 -I -S`, stdlib only) is the parent of the test command: it takes a one-run
    HMAC key from an uploaded file and deletes it before the tests start, makes itself non-dumpable (prctl), gives
    the test process its stdout/stderr only to /dev/null, collects each test's outcome from our pytest plugin
    (`trial_harness_plugin.py`) over a pipe with a per-run token, and prints one HMAC-signed line with the run's
    nonce. Pass only if: exactly one correctly signed line, every expected test reported passed by its exact id in
    its setup, call and teardown (each once, in that order), exactly one session end reported passed and nothing after it, the guard line
    first, the expected ids equal to the ids pytest collected (the plugin reports them before any test runs, so a
    manifest that leaves out a case fails; GPT review round 2), `tests/` unchanged by the run, nothing failed,
    skipped, malformed, out of order or left holding the pipe, exit 0. Anything missing, unparseable or contradictory fails. Expected ids are the parsed
    test functions, or, when the template has `tests/hagency-tests.txt` (its `pytest --collect-only -q` ids; a
    patch can't touch `tests/`), exactly those: a parametrized case is never stood in for by another, so a
    template with parametrized tests or fixture params needs that file or always fails (GPT review).
    **What remains forgeable**, said to the visitor ("the tests reported passing; code written to cheat could
    still fake that, so a person reads the change before merging") and in the PR's self-check: the code under test
    runs in the same process as the tests, so code written to cheat (finding the token and the pipe in its own
    process, special-casing the tests' inputs, rewriting a later test file or fixture on disk and restoring it, below) can
    still make tests report passing; such a cheat has to be in the diff, under `src/`, which the AI self-check and
    the person who merges read. If the sandbox user can `sudo`, it could also read the harness's memory and key.
    **The process boundary (GPT review), and why it stops there.** The plugin makes the pytest process
    non-dumpable as well, and the verdict requires both processes guarded, so a template whose tests run the code
    under test as a subprocess (`subprocess.run([sys.executable, "-c", ...])`) and never import it keeps the token
    and the pipe out of that code's reach through `/proc` (`/proc/<pytest>/mem`, `fd` and `environ` are closed to
    it; the Linux test checks those three paths only). It does **not** isolate files (GPT review round 2): the
    child runs as the same user and shares the checkout with pytest, and test modules are imported at collection
    but helpers imported inside a test, data fixtures and anything else read at test time are loaded later, so
    the child can rewrite them before a later test reads them. The harness narrows this: it clears the write bits
    on `tests/` for the run (a plain write fails) and hashes `tests/` before and after (a change left behind, or
    modes left changed, on `tests/` itself or anything in it, fails the verdict as `tampered`, and so does a
    `tests/` the harness can no longer read afterwards; GPT review round 3). Putting the modes back afterwards is best effort and can't hide that verdict: `tests/` first, then top-down, a path that now resolves through a link skipped rather than followed (a link swapped in after that check, before the chmod, would still be followed on Linux, which has no `lchmod`), failures counted as `unthawed` (GPT review round 4). The remaining window: same-user code can chmod the files
    back, change a fixture, and restore both before the run ends, and root ignores the modes; only a separate
    test user would close it (point 2 below). Files outside `tests/` are not covered. That is the owner's choice of how to write the template's tests, not something the worker can
    enforce, and it is left there on purpose: (1) special-casing the tests' inputs still passes, so the AI
    self-check and the person who merges remain the gate either way and the visitor's note doesn't change;
    (2) giving the test files to another user would need root in the TEST sandbox for the upload and a test user
    without sudo, and E2B's `user` can usually `sudo`, which voids any same-machine boundary (checked at launch,
    below); (3) moving the assertions out of the sandbox entirely would need a protocol per template. Templates
    that import `src/` in their tests keep today's in-process residual risk.
    A template test that is skipped counts as not passed (seed the template without skips).
  - Every sandbox is killed in `finally`; a reaper kills any of ours older than 20 min (metadata `hagency=trial-build`),
    and all of them when the worker starts or is switched off.
- **The tool loop** (`server/trial_tools.py`) runs in the worker: tools `run`, `read_file`, `write_file`, `list_dir`,
  `finish`, each executed inside the BUILD sandbox. Caps: 40 tool calls, 10 min, 150k tokens a build, 8 KB of each
  output kept. Not finishing within them is a failure (R14).
- **The patch is built on our side** (`server/trial_patch.py`): the worker keeps the pristine tarball in memory, reads
  back only files whose hash changed, and builds the patch itself; every change is a plain blob with the pristine mode
  (else 100644), so no symlink, gitlink or mode change can come out. Refused: `.github/`, `.devcontainer/`,
  `.vscode/`, `.git` paths, `.gitattributes`, `.gitmodules`, `.pre-commit-config.yaml`; symlinks or other non-files;
  binary content; test files or test config (incl. `conftest.py`, `pyproject.toml`, `setup.cfg`, `package.json`); over
  200 KB or 50 files; bad paths (absolute, `..`, control or markup characters, not NFC, case/NFKC collisions); no change.
- **GitHub:** a separate App, "Hagency Trial Builder" (`server/trial_github.py`): Contents RW, Pull requests RW, Issues
  RW, Metadata R; never Workflows, Administration, Actions or Secrets; installed only on `hagency-trials`. Each step mints
  a fresh token for one demo repo with only what it needs (read: tarball, issue; write: branch, PR, label, review) and
  revokes it at once. Writes pass an allowlist: tree/commit, `trial/` refs only, the PR, its label, a COMMENT review,
  closing its own PRs, and the recycle. No merge call exists. The PR is labelled "written by AI in a sandbox" and
  carries an opaque job id, never the Matrix ID.
- **The reviewer** (`server/trial_review.py`) is talk-only: the issue, the diff and the test result go to the model as
  text; its notes go on the PR as a COMMENT review headed "AI self-check", with a fixed part listing the files and any
  outside `src/` and `tests/`. It never approves. @pm then says "Ready: a person merges". Model words reach GitHub and
  Matrix only as inert text (`common/redact.inert`: no links, mentions, markup or HTML).
- **The worker is its own compose service, `trial-worker`** (`server/trial_worker.py`): `read_only`, tmpfs `/tmp`,
  `cap_drop: ALL`, `no-new-privileges`, `pids_limit: 128`, `cpus: 0.5`, `mem_limit: 512m`; its own outbound network
  `trial-out` (never `db` or `edge`); only `deploy/trial.env` (E2B key, Trial App id, its Ollama key, caps) and
  `deploy/trial-secrets/trial-app.pem`; this commit's code read-only. It never gets @pm's `.env`, the registration secret
  or @pm's App key. **No Matrix credentials either**: @pm tells visitors the news (below), so the draft's "trial bots'
  Matrix tokens" are not needed.
- **@pm and the worker share one folder** (`~/hagency/trial-shared`, nothing secret in it; `server/trial_jobs.py`):
  the queue (flock'd read-modify-write), the worker's heartbeat with the caps, the leases and the Ollama slot's lock.
  @pm offers builds only while the heartbeat is fresh, so **the feature is OFF unless E2B_API_KEY, TRIAL_APP_ID (and its
  key file), TRIAL_ORG and OLLAMA_API_KEY are configured**: without them the worker exits at once, writes no heartbeat,
  and nothing changes for anyone (the trial card, the welcome and @pm's words are exactly as before).
- **The visitor flow, GUI first** (`server/pm_build.py`): a **Try a build** part on the Server agent card in My agents (My Hagency), for everyone who passes the gate (owning
  an agent doesn't exclude anyone),
  or "try a build" in their chat with @pm. The gate (`server/trial_gate.py`), then "queued: you're #N" with where the
  code goes; "started: issue #N in <repo>"; "done: pull request #N … Ready: a person merges" with an escaped,
  length-capped excerpt of the self-check (no links, no mentions, no markup); or "didn't finish: <fixed reason>".
- **Ollama:** one cross-process slot (`common/model_slot.py`): a file lock in the shared folder, used by the talk trial
  (replacing its in-process semaphore) and by every build model call; a waiting talk answer leaves a marker and builds
  never take the slot while one is fresh. The worker counts its tokens in its own month (`trial_budget.Budget`,
  `build-budget.json`), pausing at `TRIAL_MAX_SHARE` (0.7) of the plan or `TRIAL_MONTHLY_TOKENS`; a 429/402 pauses it.
- **Caps** (counted by @pm when a job is queued; given back only for the server's failures, below): per GitHub account, the person's tier's `builds_day` and `builds_total` (`server/trial_tiers.py`; free: 3 and 10, so a
  paid tier can raise them later); 20 a day
  for the server, bypassed by the operator's `TRIAL_BUILD_DEMO_USERS`; the queue holds 5; one job at a time per visitor;
  2 sandbox-hours a day (`TRIAL_SANDBOX_S_PER_DAY`), after which builds wait for 00:00 UTC.
- **Kill switch:** `TRIAL_BUILD=off` in `trial.env`, then recreate `trial-worker` (`up -d --force-recreate`; a plain
  restart keeps the old settings): our sandboxes are killed, waiting and
  running builds fail ("switched off"), the heartbeat goes, the offer disappears; the talk-only trial keeps working.

## Consequences
- Nothing generated runs on our VM; the worker does only HTTPS and holds at most a 50 MB tarball in memory (100 MB
  unpacked); the tarball is gunzipped as a stream, refused once past MAX_STREAM decompressed bytes or MAX_MEMBERS
  members (counted while reading, never all parsed first); sandbox output is capped inside the sandbox, and changed
  files are read only once their sizes fit.
- One worker at a time (a lock held for its life), so an overlapping restart can't fail a live build. A worker that
  finds the lock held exits 1, so `restart: on-failure` retries it (Docker's backoff) until the old one is gone;
  "not configured" alone exits 0 and stays stopped.
- A demo repo counts as free for @pm only if the Trial App's installation reaches it; a build that finds no seeded
  issue tries the next free repo in the same request, and gives that lease back at once unless the lease opened a PR:
  a lease that did is kept, so a later recycle never closes a trial PR the visitor still has open or deletes its
  branch (GPT review); it ends as usual once those PRs are closed or the lease runs out. An empty repo is passed
  over by leases (the visitor's own included) and by the heartbeat's free count for `EMPTY_RECHECK_S` (15 min; kept in the worker's memory, so a
  restart looks again), and when no repo has work the build fails as `no_issue`, which is given back (GPT review:
  one empty repo starved the pool and charged the visitor). Residual: a free count read from GitHub before a repo
  is found empty can still admit one build, which then fails and is given back. A GitHub read failure during a
  build follows the same rule (GPT review round 3: it zeroed a lease that held an open PR, so the next visitor's
  recycle could close it): a lease with no PR is given back; one with a PR is kept; either way the repo is passed
  over for `EMPTY_RECHECK_S`, so the next build goes elsewhere meanwhile (GPT review round 4: a released repo
  whose read kept failing was leased again at once while a healthy one sat idle). The build that met the failure
  still fails as `github`; it does not retry another repo in the same request.
- Job ids are full-width random UUIDs (`uuid4().hex`), and a new id is never one the jobs file already holds
  (checked under its lock), so a new job never overwrites one kept for its history or refund (GPT review round 3:
  ids were 32 bits, unchecked). Ids already on disk (8 hex characters) keep working. Residual: the refund markers
  in the usage file are not checked; a new id meeting one is a 122-bit random collision.
- While the AI budget is stopped or the day's sandbox time is used, the worker claims nothing, says why in its
  heartbeat (`paused`), and fails what waits as "paused"; it also publishes how many demo repos are free. @pm
  refuses before counting when builds are paused or every repo is someone else's. A build the server failed
  (`trial_build.REFUNDED`: budget, no repo, no seeded issue, paused, off, restart, sandbox, GitHub, model, a crash) is given back.
  The give-back is written first, keyed by job id in the same write as the counts (`trial_gate.Usage.give_back`),
  then the job is marked: a crash between the two is retried on the next relay round as a no-op, never lost or
  doubled (nightly review). `Usage` changes a copy and keeps it only once it is on disk, so a failed write retried
  on the same object still gives back (GPT review). The worker prunes a finished job after 7 days only once @pm has
  told its end (and so refunded it); an untold one waits `trial_jobs.UNTOLD_KEEP_S` (90 days), so a refund is lost
  only if @pm stays down that long. A refund's job-id marker is kept `trial_gate.REFUND_KEEP_S` (90 days plus a day of clock margin) from
  the day of the refund, so it outlives every job that could replay it (GPT review round 2: kept 30 days from the
  charge, an aged job whose mark failed could be refunded again after an unrelated refund pruned its marker).
  Residual: markers written before this change carry the charge day, so a job that waited more than a day between
  charge and finish could, for that one deploy window, lose its marker up to that many days early.
  The charge at enqueue is written to the usage file (with the job id, as a pending charge) before the jobs file is
  committed; the two are separate files, so this is not a transaction. Each relay round @pm reads the pending
  charges, then the jobs: a pending charge whose job is present is dropped (the job carries it); one whose job is
  missing is given back once (job-id marker). Residual: a pending charge older than `trial_gate.CHARGE_SURE_S`
  (6 days, under the worker's 7-day prune) whose job is gone cannot be told from a pruned job and is dropped, not
  given back (logged) - only if @pm stays down that long; and a damaged jobs file (read as empty) gives back every
  charge still pending, whose jobs are lost with it. Each model call reserves a high estimate that covers the tool schemas and
  earlier tool calls' arguments, and is settled in the month `Budget.reserve` returns, read once with the write. The estimate is 1 token per 2 characters sent,
  plus the capped reply (`num_predict`): high for real text, not a strict bound for unusual text (e.g. random
  bytes tokenise worse), so `TRIAL_MONTHLY_TOKENS` can be passed by a fraction of one call at most.
  One build request per person every 20 s; a failed GitHub age lookup is cached 10 minutes (independent review).
- Builds are counted per GitHub account but the allowance comes from the Matrix user's tier: someone who links a
  different (30-day-old) GitHub account gets that account's fresh count. Accepted while only FREE exists; a paid tier
  should also count per Matrix user (GPT review of the rebase onto PR #78).
- "Talk first" means a waiting talk answer gets the slot before the next build call; a build call already underway
  (up to 3 minutes) is not interrupted, so a talk message sent then may be told "busy, try again in a minute".
- **Private demo repos are not visible to visitors**: adding them as collaborators would need Administration, which the
  owner ruled out. They see the outcome in chat (PR number, files, tests, the self-check excerpt); the owner can add a
  visitor by hand. Phase 2 (their own public repo via a `hagency-trials` fork, cross-repo PR) is a separate ADR.
- **Deviations from the draft, on purpose:** no Matrix accounts for `@trial-builder` / `@trial-reviewer` and no
  `checkers_for` routing: the build and its review are self-contained in the worker and relayed by @pm, so `loop.py`
  is untouched and the worker holds fewer secrets. Per-IP and per-email-domain caps are not possible from Matrix events
  (no IP), so the per-GitHub-account caps and the 30-day age carry the abuse limit.
- Prompt injection's worst case: a bad diff in a demo repo, shown as a PR, tested from the pristine copy with the fixed
  command under the harness. Exiting 0 at import, a faked report or a printed verdict no longer pass (the verdict
  above), but changed source written to cheat can still make tests report passing: the reviewer and the person
  who merges are the last check, and the PR says it was written by AI in a sandbox.
- Before launch (R6): an end-to-end run on a real demo repo (claim, PR, review, ready); a live check that the egress probe
  fails closed on E2B; **verifying E2B's provider-side egress policy itself on the deployed template** (GPT review:
  the curl probe is only a smoke test, since a TLS or DNS failure on an open network looks like a refusal to it,
  and a firewall that silently drops looks like a timeout and refuses every build): from a BUILD sandbox, an
  allowed index answers, and other hosts by name and by raw IP (HTTP and HTTPS, plus DNS to a resolver other than
  E2B's) get nothing back, and the sandbox's network settings show `deny_out`/`allow_out` as sent; whether `sudo -n
  true` works as `user` in a TEST sandbox (if it does, the process boundary above is void; note it in the setup
  doc); and measuring the chosen model's tool calling on the seeded issues (`TRIAL_BUILD_MODEL`), so a
  weak model isn't mistaken for a broken flow.
- What the owner creates is listed in `docs/TRIAL_BUILDER_SETUP.md`.
