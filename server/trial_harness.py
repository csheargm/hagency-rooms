"""The trial test harness (ADR 0027): runs INSIDE the TEST sandbox as `python3 -I -S -c <this file> <args>`;
never imported here (server/trial_verdict.py ships its source and checks what it prints).

It is the parent of the test run, so the verdict channel is outside the process that runs the patched code:
  1. reads the run's HMAC key from a file the worker uploaded, and deletes it before anything else starts;
  2. makes itself non-dumpable (prctl), so a same-user process can't read the key from its memory;
  3. runs the template's fixed test command as a child, with our pytest plugin (trial_harness_plugin.py)
     and a random token on a pipe the child is told about only by fd number; the child's stdout and stderr
     go nowhere, so it can't write the verdict line. The plugin makes the test process non-dumpable too and
     says so; "guarded" is true only if both are. A test passes only with setup, call and teardown reported
     passed, and the run only if the plugin saw the session finish;
  4. prints one line: MARK, the results (base64 JSON) and their HMAC. A line without the right HMAC is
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
TEST_PHASES = frozenset({"setup", "call", "teardown"})
PHASES = TEST_PHASES | {"collect", "guard", "session"}
GUARD_ID, SESSION_ID = "<guard>", "<session>"    # trial_harness_plugin.GUARD / SESSION (it can't import us)
PR_SET_DUMPABLE = 4
LINGER_S = 5                     # after the child ends, how long its pipe may stay open
MAX_LINE = 4096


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
    setup, call and teardown all passed; the plugin's guard line and the session's end are kept apart (review)."""
    def __init__(self, fd: int, token: str, max_results: int) -> None:
        self.fd, self.token, self.max = fd, token, max_results
        self.results, self.phases, self.bad, self.overflow = {}, {}, 0, False
        self.inner_guarded, self.finished = None, False

    def control(self, nodeid: str, phase: str, outcome: str) -> bool:
        if (nodeid, phase) == (GUARD_ID, "guard"):
            self.inner_guarded = outcome == "passed" and self.inner_guarded is not False
        elif (nodeid, phase) == (SESSION_ID, "session"):
            self.finished = True
        else:
            return False
        return True

    def take(self, line: bytes) -> None:
        parts = line.decode("utf-8", "replace").split("\t")
        if (len(parts) != 4 or not hmac.compare_digest(parts[0], self.token) or not parts[1]
                or parts[2] not in PHASES or parts[3] not in RANK):
            self.bad += 1
        elif self.control(*parts[1:]):
            return
        elif parts[1] not in self.results and len(self.results) >= self.max:
            self.overflow = True
        else:
            node, phase, outcome = parts[1:]
            self.phases.setdefault(node, set()).add(phase)
            if RANK[outcome] >= RANK.get(self.results.get(node, "passed"), 0):
                self.results[node] = outcome         # a test's worst outcome wins

    def outcomes(self) -> dict:
        """Each test's worst outcome; one that passed without all of setup, call and teardown is an error."""
        return {n: ("error" if o == "passed" and self.phases.get(n) != TEST_PHASES else o)
                for n, o in self.results.items()}

    def read(self) -> None:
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
    code, timed_out, lingering, got = run_child(args, plugin_dir, secrets.token_hex(16))
    verdict = {"nonce": args["nonce"], "exit": code, "timeout": timed_out, "lingering": lingering,
               "finished": got.finished, "guarded": guarded and got.inner_guarded is True,   # both processes
               "results": got.outcomes(), "bad": got.bad, "overflow": got.overflow}
    body = base64.b64encode(json.dumps(verdict).encode()).decode()
    if len(body) > args["max_bytes"]:
        verdict.update(results={}, overflow=True)
        body = base64.b64encode(json.dumps(verdict).encode()).decode()
    sys.stdout.write(f"{args['mark']} {body} {hmac.new(key, body.encode(), hashlib.sha256).hexdigest()}\n")


if __name__ == "__main__":
    main(sys.argv)
