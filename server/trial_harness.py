"""The trial test harness (ADR 0027): runs INSIDE the TEST sandbox as `python3 -I -S -c <this file> <args>`;
never imported here (server/trial_verdict.py ships its source and checks what it prints).

It is the parent of the test run, so the verdict channel is outside the process that runs the patched code:
  1. reads the run's HMAC key from a file the worker uploaded, and deletes it before anything else starts;
  2. makes itself non-dumpable (prctl), so a same-user process can't read the key from its memory;
  3. runs the template's fixed test command as a child, with our pytest plugin (trial_harness_plugin.py)
     and a random token on a pipe the child is told about only by fd number; the child's stdout and stderr
     go nowhere, so it can't write the verdict line. The plugin makes the test process non-dumpable too and
     says so; "guarded" is true only if both are. A test passes only with setup, call and teardown reported
     passed, and the run only if the plugin reported exactly one session end, last; the plugin also reports
     every test pytest collected, so the worker can hold the manifest to it;
  4. makes the template's trusted test folder (tests/: test files, helpers, data fixtures) read-only for the
     run and hashes it before and after: a change left behind is reported ("tampered"). Same user, so this is
     a speed bump and a tripwire, not a boundary: code that chmods it back and restores it before the end
     isn't caught (ADR 0027, "The process boundary");
  5. prints one line: MARK, the results (base64 JSON) and their HMAC. A line without the right HMAC is
     refused by the worker: writing to the output file or a fake report proves nothing.
Standard library only, imported up front (the child can't swap a module in later).
"""
import base64
import ctypes
import hashlib
import hmac
import json
import os
import secrets
import signal
import subprocess
import sys
import tempfile
import threading

PLUGIN = "hagency_verdict_plugin"
RANK = {"passed": 0, "skipped": 1, "failed": 2, "error": 3}
TEST_PHASES = ("setup", "call", "teardown")    # each once, in this order (pytest skips the call if setup fails)
COLLECTED = "collected"          # trial_harness_plugin.COLLECTED
PHASES = frozenset(TEST_PHASES) | {"collect", "guard", "session", COLLECTED}
GUARD_ID, SESSION_ID = "<guard>", "<session>"    # trial_harness_plugin.GUARD / SESSION (it can't import us)
PR_SET_DUMPABLE = 4
LINGER_S = 5                     # after the child ends, how long its pipe may stay open
MAX_LINE = 4096
WRITE_BITS = 0o222               # cleared on the trusted folder for the run, then put back
HASH_CHUNK = 1 << 16


def take_key(path: str) -> bytes:
    with open(path, "rb") as f:
        key = f.read()
    os.unlink(path)              # gone before the child exists
    return key


def undumpable() -> bool:
    """True once same-user processes can't read our memory; False is reported, not hidden."""
    try:
        return ctypes.CDLL(None).prctl(PR_SET_DUMPABLE, 0, 0, 0, 0) == 0
    except (OSError, AttributeError):    # not Linux, or no prctl: the verdict says "guarded": false
        return False


class Collector:
    """Reads the child's result pipe ("token, nodeid, phase, outcome" lines from trial_harness_plugin.py): lines with
    the token, a known phase and a known outcome count, anything else is `bad`. A test counts as passed only once its
    setup, call and teardown all passed, each once and in that order (GPT review round 3). Control lines must come in
    order (GPT review round 2): the guard first and once, the collected ids before any test ran, one session end and
    nothing after it; anything else is `bad`. The token is compared as bytes and a line that isn't UTF-8 is `bad`
    (round 3: a str compare raised on a non-ASCII token and killed the reader)."""
    def __init__(self, fd: int, token: str, max_results: int) -> None:
        self.fd, self.token, self.max = fd, token.encode(), max_results
        self.results, self.phases, self.bad, self.overflow = {}, {}, 0, False
        self.inner_guarded, self.session, self.collected, self.seen = None, None, set(), 0

    @property
    def finished(self) -> bool:
        return self.session is not None

    def control(self, nodeid: str, phase: str, outcome: str) -> bool:
        if (nodeid, phase) == (GUARD_ID, "guard"):
            self.bad += self.seen > 1                    # not the first line: a duplicate or out of order
            self.inner_guarded = outcome == "passed" and self.inner_guarded is not False
        elif (nodeid, phase) == (SESSION_ID, "session"):
            self.session = outcome
        elif phase == COLLECTED:
            if self.results or outcome != "passed":
                self.bad += 1                            # collection reported after a test ran: out of order
            elif nodeid not in self.collected and len(self.collected) >= self.max:
                self.overflow = True
            else:
                self.collected.add(nodeid)
        else:
            return False
        return True

    def fields(self, line: bytes) -> list | None:
        """The line's nodeid, phase and outcome; None unless it carries the token and is well formed."""
        raw = line.split(b"\t")
        if len(raw) != 4 or not hmac.compare_digest(raw[0], self.token):
            return None
        try:
            parts = [part.decode("utf-8") for part in raw[1:]]
        except UnicodeDecodeError:                       # the plugin writes UTF-8: anything else is forged
            return None
        return parts if parts[0] and parts[1] in PHASES and parts[2] in RANK else None

    def in_order(self, node: str, phase: str) -> bool:
        """Records a test phase; False for a duplicate or one out of order (collect errors aren't ordered)."""
        if phase not in TEST_PHASES:
            return True
        done = self.phases.setdefault(node, [])
        if done and TEST_PHASES.index(phase) <= TEST_PHASES.index(done[-1]):
            return False
        done.append(phase)
        return True

    def take(self, line: bytes) -> None:
        parts = self.fields(line)
        if parts is None or self.session is not None:
            self.bad += 1                                # malformed, or anything after the session's end
            return
        self.seen += 1
        if self.control(*parts):
            return
        node, phase, outcome = parts
        if node not in self.results and len(self.results) >= self.max:
            self.overflow = True
            return
        if not self.in_order(node, phase):
            self.bad += 1
            return
        if RANK[outcome] >= RANK.get(self.results.get(node, "passed"), 0):
            self.results[node] = outcome             # a test's worst outcome wins

    def outcomes(self) -> dict:
        """Each test's worst outcome; one that passed without all of setup, call and teardown is an error."""
        return {n: ("error" if o == "passed" and tuple(self.phases.get(n, ())) != TEST_PHASES else o)
                for n, o in self.results.items()}

    def read(self) -> None:
        """The reader thread's body: an exception here would end the thread and lose what's left, so it's counted
        as `bad`, which fails the verdict (GPT review round 3)."""
        try:
            self.drain()
        except Exception:                                # noqa: BLE001 -- any reader bug fails the run closed
            self.bad += 1

    def drain(self) -> None:
        buf = b""
        with os.fdopen(self.fd, "rb", buffering=0) as pipe:
            while chunk := pipe.read(MAX_LINE):
                buf += chunk
                *lines, buf = buf.split(b"\n")
                for line in lines:
                    self.take(line)
                if len(buf) > MAX_LINE:
                    self.bad, buf = self.bad + 1, b""
        if buf:
            self.bad += 1                            # a last line without its newline


def digest(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while chunk := f.read(HASH_CHUNK):
            h.update(chunk)
    return h.hexdigest()


def entry(path: str) -> tuple:
    st = os.lstat(path)
    if os.path.islink(path):
        return ("link", os.readlink(path))
    if os.path.isfile(path):
        return ("file", st.st_mode, digest(path))
    return ("other", st.st_mode)


def walk_error(err: OSError) -> None:
    raise err                    # os.walk skips what it can't list; a folder we can't read hides its contents


def snapshot(root: str) -> dict:
    """`root` itself and every entry under it (not following links below it): its type and mode, and a file's hash
    or a link's target. Raises on anything it can't read. An absent `root` is {} (a template without tests/)."""
    if not os.path.lexists(root):
        return {}
    seen = {root: entry(root)}   # GPT review round 3: a mode left on tests/ itself was missed, then thawed away
    for folder, dirs, names in os.walk(root, onerror=walk_error):
        for name in dirs + names:
            path = os.path.join(folder, name)
            seen[path] = entry(path)
    return seen


def changed(root: str, before: dict) -> bool:
    """Whether the run left `root` changed; one it made unreadable counts as changed."""
    try:
        return snapshot(root) != before
    except OSError:              # the run took tests/ out of our reach: reported as tampered, never as clean
        return True


def freeze(root: str) -> list:
    """Clears the write bits under `root` (and on it); returns the modes to put back. A chmod that fails
    raises: the harness then prints no verdict, which the worker reads as a run that proved nothing."""
    saved = []
    if not os.path.isdir(root) or os.path.islink(root):
        return saved
    paths = [root] + [os.path.join(d, n) for d, dirs, names in os.walk(root) for n in dirs + names]
    for path in paths:
        if not os.path.islink(path):
            mode = os.lstat(path).st_mode & 0o7777
            os.chmod(path, mode & ~WRITE_BITS)
            saved.append((path, mode))
    return saved


def thaw(saved: list) -> None:
    for path, mode in reversed(saved):
        try:
            os.chmod(path, mode)
        except FileNotFoundError:    # removed by the run: the snapshot comparison already reports that
            pass


def kill_group(proc) -> None:
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):    # already gone: nothing of the run is left to stop
        pass


def run_child(args: dict, plugin_dir: str, token: str) -> tuple:
    res_r, res_w = os.pipe()
    tok_r, tok_w = os.pipe()
    os.write(tok_w, token.encode())
    os.close(tok_w)
    env = {**os.environ, "PYTHONPATH": plugin_dir, "PYTHONDONTWRITEBYTECODE": "1",
           "HAGENCY_VERDICT_FDS": f"{tok_r},{res_w}"}
    proc = subprocess.Popen(["bash", "-c", f"{args['cmd']} -p {PLUGIN}"], env=env, pass_fds=(tok_r, res_w),
                            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                            start_new_session=True)
    os.close(tok_r)
    os.close(res_w)
    collector = Collector(res_r, token, args["max_results"])
    reader = threading.Thread(target=collector.read, daemon=True)
    reader.start()
    try:
        code, timed_out = proc.wait(timeout=args["timeout"]), False
    except subprocess.TimeoutExpired:
        code, timed_out = None, True
    kill_group(proc)
    reader.join(LINGER_S)
    return code, timed_out, reader.is_alive(), collector


def main(argv: list) -> None:
    args = json.loads(base64.b64decode(argv[1]))
    key = take_key(args["key_file"])
    guarded = undumpable()
    plugin_dir = tempfile.mkdtemp(prefix="hagency-")
    with open(os.path.join(plugin_dir, PLUGIN + ".py"), "w") as f:
        f.write(args["plugin"])
    saved = freeze(args["trusted"])
    before = snapshot(args["trusted"])
    try:
        code, timed_out, lingering, got = run_child(args, plugin_dir, secrets.token_hex(16))
        tampered = changed(args["trusted"], before)
    finally:
        thaw(saved)
    verdict = {"nonce": args["nonce"], "exit": code, "timeout": timed_out, "lingering": lingering,
               "finished": got.finished, "session": got.session, "tampered": tampered,
               "guarded": guarded and got.inner_guarded is True,   # both processes
               "results": got.outcomes(), "collected": sorted(got.collected), "bad": got.bad,
               "overflow": got.overflow}
    body = base64.b64encode(json.dumps(verdict).encode()).decode()
    if len(body) > args["max_bytes"]:
        verdict.update(results={}, collected=[], overflow=True)
        body = base64.b64encode(json.dumps(verdict).encode()).decode()
    sys.stdout.write(f"{args['mark']} {body} {hmac.new(key, body.encode(), hashlib.sha256).hexdigest()}\n")


if __name__ == "__main__":
    main(sys.argv)
