"""The pytest plugin of the trial test harness (ADR 0027), run INSIDE the TEST sandbox; never imported here.

server/trial_harness.py writes this file to a fresh temp folder and loads it with `-p`, so it is imported
before pytest collects anything (before any repo code runs). At import it takes, from the two file
descriptors named in HAGENCY_VERDICT_FDS, the run's token (then closes that pipe) and the pipe it reports on,
drops the variable, and makes the pytest process non-dumpable, so a process it starts (a template test that
runs the code under test as a subprocess) can't read the token or reach the pipe through /proc. Every phase
of every test goes to the pipe as "token<TAB>nodeid<TAB>phase<TAB>outcome", and the session's end as one
last line. Before any test runs, every collected test id goes to the pipe (phase "collected"), so the
harness can check the template's manifest against what pytest actually collected. Code under test imported
INTO this process can still find the token and the pipe: this stops a run that exits early, a faked report
file or faked stdout, not in-process code written to cheat (ADR 0027).
Only the standard library and pytest's hooks; the sandbox's own Python runs it.
"""
import ctypes
import os

FDS_ENV = "HAGENCY_VERDICT_FDS"
PR_SET_DUMPABLE = 4              # linux/prctl.h; the harness holds the same kernel constant (it can't import us)
GUARD, SESSION = "<guard>", "<session>"   # trial_harness.Collector's control lines (no test id has "<")
COLLECTED = "collected"                   # trial_harness.COLLECTED: one line per collected test, before any runs
_TOKEN_FD, _RESULT_FD = (int(x) for x in os.environ.pop(FDS_ENV).split(","))
_TOKEN = os.read(_TOKEN_FD, 256).decode("ascii", "replace")
os.close(_TOKEN_FD)


def _undumpable() -> bool:
    try:
        return ctypes.CDLL(None).prctl(PR_SET_DUMPABLE, 0, 0, 0, 0) == 0
    except (OSError, AttributeError):    # not Linux: reported as "no", so the verdict fails closed there
        return False


def _clean(text: str) -> str:
    return text.replace("\t", " ").replace("\n", " ").replace("\r", " ")


def _say(nodeid: str, phase: str, outcome: str) -> None:
    data = f"{_TOKEN}\t{_clean(nodeid)}\t{phase}\t{outcome}\n".encode("utf-8", "replace")
    while data:
        data = data[os.write(_RESULT_FD, data):]


_say(GUARD, "guard", "passed" if _undumpable() else "failed")


def pytest_runtest_logreport(report) -> None:
    if report.when == "call" or not report.failed:
        _say(report.nodeid, report.when, report.outcome)
    else:
        _say(report.nodeid, report.when, "error")    # a setup or teardown that broke


def pytest_collectreport(report) -> None:
    if report.failed:
        _say(report.nodeid or "<collection>", "collect", "error")


def pytest_collection_finish(session) -> None:
    for item in session.items:
        _say(item.nodeid, COLLECTED, "passed")


def pytest_sessionfinish(session, exitstatus) -> None:
    _say(SESSION, "session", "passed" if exitstatus == 0 else "failed")
