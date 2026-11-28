"""The pytest plugin of the trial test harness (ADR 0027), run INSIDE the TEST sandbox; never imported here.

server/trial_harness.py writes this file to a fresh temp folder and loads it with `-p`, so it is imported
before pytest collects anything (before any repo code runs). At import it takes, from the two file
descriptors named in HAGENCY_VERDICT_FDS, the run's token (then closes that pipe) and the pipe it reports on,
and drops the variable. Every test's outcome goes to that pipe as "token<TAB>nodeid<TAB>outcome". Code under
test runs in this same process, so a deliberate forger can still find the token and the pipe: this stops a
run that exits early, a faked report file or faked stdout, not code written to cheat (ADR 0027).
Only the standard library and pytest's hooks; the sandbox's own Python runs it.
"""
import os

FDS_ENV = "HAGENCY_VERDICT_FDS"
_TOKEN_FD, _RESULT_FD = (int(x) for x in os.environ.pop(FDS_ENV).split(","))
_TOKEN = os.read(_TOKEN_FD, 256).decode("ascii", "replace")
os.close(_TOKEN_FD)


def _clean(text: str) -> str:
    return text.replace("\t", " ").replace("\n", " ").replace("\r", " ")


def _say(nodeid: str, outcome: str) -> None:
    data = f"{_TOKEN}\t{_clean(nodeid)}\t{outcome}\n".encode("utf-8", "replace")
    while data:
        data = data[os.write(_RESULT_FD, data):]


def pytest_runtest_logreport(report) -> None:
    if report.when == "call":
        _say(report.nodeid, "skipped" if report.outcome == "skipped" else report.outcome)
    elif report.failed:
        _say(report.nodeid, "error")                 # a setup or teardown that broke
    elif report.skipped:
        _say(report.nodeid, "skipped")               # skipped in setup: never ran


def pytest_collectreport(report) -> None:
    if report.failed:
        _say(report.nodeid or "<collection>", "error")
