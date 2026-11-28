"""The TEST sandbox's verdict, made as hard to forge as is practical (ADR 0027, "The verdict").

The worker never believes an exit code or a report file the patched code could write. Instead:
  - the tests that must pass are read HERE, from the pristine template's test files (which a patch can't
    change: trial_patch refuses test paths), by parsing them or the template's MANIFEST, never running them;
  - in the sandbox, server/trial_harness.py is the PARENT of the fixed test command: it takes a one-run HMAC
    key from a file and deletes it before the tests start, collects each test's outcome from a pipe (with a
    token) through our plugin, and prints one signed line;
  - here: exactly one line with the right HMAC and nonce, every expected test (exact id) reported passed in
    its setup, call and teardown, exactly one session end reported passed, the expected ids equal to what
    pytest collected, tests/ unchanged, nothing failed, skipped, malformed, out of order or left running,
    exit 0. Anything missing, unparseable or contradictory FAILS.
What remains forgeable (stated to visitors, see VISITOR_NOTE): code under test that a template test imports
runs in the same process as the tests, so code written to cheat (e.g. finding the token and pipe, or
special-casing the test's inputs) can still make tests report passing. A template whose tests run the code as a
subprocess (and never import it) keeps the token and pipe out of /proc's reach (the plugin makes pytest
non-dumpable), but not the files: the child runs as the same user, so it can rewrite a helper or data fixture
that a later test loads; tests/ is made read-only and hashed around the run, which catches a change left behind,
not one that is chmodded back and restored. Special-casing the inputs still works too; the cheat has to be in the
diff, which the AI self-check and a person read before merging. A sandbox user with root (sudo) could also read the
harness's memory.
"""
import ast
import base64
import binascii
import hashlib
import hmac
import json
import logging
import secrets
import shlex
from dataclasses import dataclass, field
from pathlib import Path

log = logging.getLogger("trial-build")
HERE = Path(__file__).resolve().parent
HARNESS_SRC = (HERE / "trial_harness.py").read_text()
PLUGIN_SRC = (HERE / "trial_harness_plugin.py").read_text()
HARNESS_PYTHON = "python3 -I -S"         # no site-packages, no env vars, no repo on sys.path: stdlib only
MARK = "__hagency_verdict__"
MAX_VERDICT = 192 * 1024                 # the signed line we accept (its body is capped below this)
MAX_RESULTS = 2000
MARGIN_S = 30                            # the sandbox command's timeout beyond the harness's own
NO_TESTS = 5                             # pytest: nothing was collected
TEST_DIR = "tests/"
# The template's exact test ids, one per line (`pytest --collect-only -q` on the template), when it has
# parametrized tests or fixture params: each case must then be reported. A patch can't touch it (tests/).
MANIFEST = TEST_DIR + "hagency-tests.txt"
VISITOR_NOTE = ("reported passing; code under test could still fake that, so the AI self-check and a person "
                "read the change before it is merged")


@dataclass
class Run:
    """One test run's secrets and expectations: kept in the worker, only the key file goes in the sandbox."""
    expected: set
    key: bytes = field(default_factory=lambda: secrets.token_hex(32).encode())
    nonce: str = field(default_factory=lambda: secrets.token_hex(16))
    key_file: str = field(default_factory=lambda: f".hagency-key-{secrets.token_hex(8)}")

    def command(self, test_cmd: str, timeout_s: int) -> str:
        args = {"key_file": self.key_file, "cmd": test_cmd, "plugin": PLUGIN_SRC, "timeout": timeout_s,
                "nonce": self.nonce, "mark": MARK, "trusted": TEST_DIR.rstrip("/"), "max_results": MAX_RESULTS,
                "max_bytes": MAX_VERDICT - 1024}
        blob = base64.b64encode(json.dumps(args).encode()).decode()
        return f"{HARNESS_PYTHON} -c {shlex.quote(HARNESS_SRC)} {blob}"


def is_test_file(path: str) -> bool:
    name = path.rsplit("/", 1)[-1]
    return path.startswith(TEST_DIR) and name.endswith(".py") and (name.startswith("test_") or name.endswith("_test.py"))


def tests_in(path: str, source: bytes) -> set:
    """`path::name` and `path::Class::name` for pytest's default test functions and Test* classes."""
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError):    # the template's own file won't import either: pytest reports it as an error
        return set()
    found = set()
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith("test"):
            found.add(f"{path}::{node.name}")
        elif isinstance(node, ast.ClassDef) and node.name.startswith("Test"):
            methods = [n for n in node.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]
            if not any(m.name == "__init__" for m in methods):
                found |= {f"{path}::{node.name}::{m.name}" for m in methods if m.name.startswith("test")}
    return found


def manifest_ids(data: bytes) -> set:
    lines = (line.strip() for line in data.decode("utf-8", "replace").splitlines())
    return {line for line in lines if line and not line.startswith("#")}


def expected_tests(pristine: dict) -> set:
    """Every test the template defines ({path: (mode, bytes)}), by exact id: each must be reported passed. The
    manifest, if the template has one; else the test functions parsed from its test files, which a parametrized
    test (ids like `name[1]`) never matches, so such a template fails closed until it adds the manifest."""
    if MANIFEST in pristine:
        return manifest_ids(pristine[MANIFEST][1])
    return set().union(*(tests_in(p, d) for p, (_, d) in pristine.items() if is_test_file(p)))


def sign(key: bytes, body: str) -> str:
    return hmac.new(key, body.encode(), hashlib.sha256).hexdigest()


def parse(out: str, run: Run) -> dict | None:
    """The one verdict line signed with this run's key and nonce; None when there isn't exactly one, or any
    line carrying the mark is forged (a forgery is never outvoted by a real line)."""
    lines = [line.split(" ") for line in out.splitlines() if line.startswith(MARK)]
    good = [p for p in lines if len(p) == 3 and hmac.compare_digest(sign(run.key, p[1]), p[2])]
    if len(lines) != 1 or len(good) != 1:
        return None
    try:
        verdict = json.loads(base64.b64decode(good[0][1], validate=True))
    except (binascii.Error, ValueError):  # signed by us yet unreadable: a harness bug, so a failure (R14)
        log.warning("trial verdict: a signed line that isn't JSON")
        return None
    return verdict if isinstance(verdict, dict) and verdict.get("nonce") == run.nonce else None


def ran_at_all(v: dict) -> bool:
    code = v.get("exit")
    return (isinstance(code, int) and code != NO_TESTS and code < 126 and not v.get("timeout")
            and v.get("finished") is True and not v.get("overflow")
            and isinstance(v.get("results"), dict) and bool(v["results"]) and isinstance(v.get("collected"), list))


def judge(v: dict | None, expected: set, need_guard: bool = True) -> str | None:
    """None: passed. Else the WHY key: "tests_unrun" (no trustworthy run) or "tests_failed". The sandbox is Linux,
    so a harness that couldn't make itself non-dumpable is untrusted there (review: fail closed); only the local
    real-harness test, which may run on macOS, passes need_guard=False."""
    if v is None or not expected or not ran_at_all(v):
        return "tests_unrun"
    if not v.get("guarded"):
        log.warning("trial verdict: the harness couldn't make itself non-dumpable")
        if need_guard:
            return "tests_unrun"
    results, collected = v["results"], set(v["collected"])
    reported = {n for n, outcome in results.items() if outcome == "passed"}   # exact ids (review: no suffix strip)
    if (v.get("bad") or v.get("lingering") or v["exit"] != 0 or expected - reported
            or any(outcome != "passed" for outcome in results.values())):
        return "tests_failed"     # a failure, a forged or stray line, a test missing, or exit and results disagree
    if v.get("session") != "passed" or v.get("tampered") is not False:
        return "tests_failed"     # pytest said the session failed, or the trusted tests/ changed (GPT round 2)
    if collected != expected or set(results) - collected:
        return "tests_failed"     # the manifest left out a collected case, or a result for a test never collected
    return None
