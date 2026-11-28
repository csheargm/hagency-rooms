"""The TEST sandbox's verdict (server/trial_verdict.py, server/trial_harness.py; ADR 0027), nightly review
findings 1 and 2: an exit code, a report file or a printed line the patched code controls is never the
verdict. The harness is run for real here (bash, a local python with pytest) on a tiny demo repo.
Run: .venv/bin/python -m unittest tests.test_trial_verdict"""
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from server import pm_build
from server import trial_patch
from server import trial_review
from server import trial_verdict as tv
from tests import trial_build_kit as kit

TEST_FILE = "tests/test_calc.py"
ADD = f"{TEST_FILE}::test_add"


def pytest_python() -> str | None:
    """An interpreter here that has pytest (the sandbox's template has its own)."""
    names = [sys.executable, shutil.which("python3"), shutil.which("python")]
    script = shutil.which("pytest")
    if script:
        first = Path(script).read_text(errors="replace").split("\n", 1)[0]
        names.append(first[2:].strip() if first.startswith("#!") else None)
    for name in filter(None, names):
        if subprocess.run([name, "-c", "import pytest"], capture_output=True).returncode == 0:
            return name
    return None


PY = pytest_python()


def verdict_of(run: tv.Run, v: dict) -> str:
    body = tv.base64.b64encode(tv.json.dumps({"nonce": run.nonce, **v}).encode()).decode()
    return f"{tv.MARK} {body} {tv.sign(run.key, body)}"


class Expected(unittest.TestCase):
    def test_the_template_tests_are_read_without_running_them(self):
        src = (b"import os\nos._exit(0)\ndef test_a(): pass\nasync def test_b(): pass\ndef helper(): pass\n"
               b"class TestC:\n    def test_d(self): pass\n    def other(self): pass\n"
               b"class TestE:\n    def __init__(self): pass\n    def test_f(self): pass\n")
        got = tv.expected_tests({"tests/test_x.py": ("100644", src), "src/test_y.py": ("100644", b"def test_z(): 0\n"),
                                 "tests/broken_test.py": ("100644", b"def (:\n")})
        self.assertEqual(got, {"tests/test_x.py::test_a", "tests/test_x.py::test_b", "tests/test_x.py::TestC::test_d"})


class Parse(unittest.TestCase):
    def setUp(self):
        self.run = tv.Run({ADD})
        self.good = {"exit": 0, "results": {ADD: "passed"}, "guarded": True, "finished": True, "session": "passed",
                     "tampered": False, "collected": [ADD]}

    def test_only_one_line_signed_with_this_runs_key_and_nonce_counts(self):
        line = verdict_of(self.run, self.good)
        self.assertIsNone(tv.judge(tv.parse(line, self.run), self.run.expected))
        forged = tv.Run({ADD}, nonce=self.run.nonce)              # same nonce, another key: a forgery
        for out in ("", "1 passed", verdict_of(forged, self.good), line + "\n" + verdict_of(forged, self.good),
                    line + "\n" + line, verdict_of(tv.Run({ADD}, key=self.run.key), self.good)):
            self.assertIsNone(tv.parse(out, self.run), out[:60])
            self.assertEqual(tv.judge(tv.parse(out, self.run), self.run.expected), "tests_unrun")

    def test_missing_stray_contradictory_or_timed_out_results_fail(self):
        cases = {"tests_failed": [{"results": {f"{TEST_FILE}::other": "passed"}},
                                  {"exit": 1}, {"bad": 1}, {"lingering": True}, {"results": {ADD: "skipped"}},
                                  {"results": {ADD: "passed", f"{TEST_FILE}::x": "error"}}],
                 "tests_unrun": [{"exit": 5}, {"exit": 127}, {"exit": None}, {"timeout": True}, {"overflow": True},
                                 {"results": {}}, {"finished": False}, {"finished": None}]}
        for why, changes in cases.items():
            for change in changes:
                self.assertEqual(tv.judge({**self.good, **change}, self.run.expected), why, change)
        self.assertEqual(tv.judge(self.good, set()), "tests_unrun")       # a template with no tests proves nothing
        self.assertEqual(tv.judge({**self.good, "guarded": False}, self.run.expected), "tests_unrun")   # fail closed
        self.assertIsNone(tv.judge({**self.good, "guarded": False}, self.run.expected, need_guard=False))

    def test_each_parametrized_case_must_be_reported_by_its_exact_id(self):
        cases = {f"{ADD}[1]": "passed", f"{ADD}[2]": "passed"}
        self.assertEqual(tv.judge({**self.good, "results": cases}, self.run.expected), "tests_failed")  # no strip
        manifest = tv.expected_tests({tv.MANIFEST: ("100644", f"# ids\n{ADD}[1]\n\n{ADD}[2]\n".encode()),
                                      TEST_FILE: ("100644", b"def test_add(): pass\n")})
        self.assertEqual(manifest, set(cases))
        self.assertIsNone(tv.judge({**self.good, "results": cases, "collected": sorted(cases)}, manifest))
        one_case = {f"{ADD}[1]": "passed"}
        self.assertEqual(tv.judge({**self.good, "results": one_case, "collected": sorted(cases)}, manifest),
                         "tests_failed")

    def test_a_case_pytest_collected_but_the_manifest_omits_fails(self):
        """GPT round 2, #2: the expected ids were only a subset of the passing ones, so an incomplete manifest
        left a collected case outside the completion guarantee."""
        cases = {f"{ADD}[1]": "passed", f"{ADD}[2]": "passed"}
        partial = tv.manifest_ids(f"{ADD}[1]\n".encode())
        self.assertEqual(tv.judge({**self.good, "results": cases, "collected": sorted(cases)}, partial),
                         "tests_failed")
        stray = {ADD: "passed", f"{TEST_FILE}::never_collected": "passed"}
        self.assertEqual(tv.judge({**self.good, "results": stray}, {ADD, f"{TEST_FILE}::never_collected"}),
                         "tests_failed")                       # a result for a test pytest never collected

    def test_a_failed_session_with_exit_0_or_changed_tests_fail(self):
        """GPT round 2, #2 and #1: every phase passed and exit 0, yet pytest said the session failed, or the
        trusted tests/ folder changed during the run; a verdict missing either field fails closed."""
        for change in ({"session": "failed"}, {"session": None}, {"tampered": True}, {"tampered": None}):
            self.assertEqual(tv.judge({**self.good, **change}, self.run.expected), "tests_failed", change)
        missing = {k: v for k, v in self.good.items() if k not in ("session", "tampered")}
        self.assertEqual(tv.judge(missing, self.run.expected), "tests_failed")
        self.assertEqual(tv.judge({**self.good, "collected": None}, self.run.expected), "tests_unrun")

    def test_a_patch_cannot_write_the_manifest(self):
        self.assertTrue(trial_patch.is_test_path(tv.MANIFEST))


class Honest(unittest.TestCase):
    def test_visitors_and_the_pr_are_told_what_the_verdict_can_and_cant_prove(self):
        self.assertIn("reported passing", pm_build.DONE)
        self.assertIn("could still fake", pm_build.DONE)
        self.assertIn(tv.VISITOR_NOTE, trial_review.fixed_part([], tv.VISITOR_NOTE))
        adr = (Path(__file__).resolve().parent.parent / "docs/adr/0027-trial-builds.md").read_text()
        self.assertIn("trial_verdict.py", adr)


@unittest.skipUnless(PY, "no local python with pytest to run the real harness")
class RealHarness(unittest.TestCase):
    """The harness and plugin as the sandbox runs them, on the demo template."""
    def judge(self, calc: str, tests: dict | None = None) -> str | None:
        # /tmp, not macOS's per-user temp folder, where pytest itself was seen to hang (any python, no plugin)
        folder = self.folder = Path(tempfile.mkdtemp(dir="/tmp" if os.path.isdir("/tmp") else None))
        self.addCleanup(shutil.rmtree, folder, True)
        files = {**kit.TEMPLATE, **(tests or {}), "src/calc.py": calc, "src/__init__.py": ""}
        for path, text in files.items():
            (folder / path).parent.mkdir(parents=True, exist_ok=True)
            (folder / path).write_text(text)
        run = tv.Run(tv.expected_tests({p: ("100644", t.encode()) for p, t in files.items()}))
        (folder / run.key_file).write_bytes(run.key)
        cmd = (f"PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 {PY} -P -m pytest -q -c /dev/null --rootdir=. "
               f"-p no:cacheprovider -o \"pythonpath=$PWD\" tests")
        with mock.patch.dict(os.environ, {"PYTHONPATH": ""}):
            out = subprocess.run(["bash", "-c", run.command(cmd, 60)], cwd=folder, capture_output=True, text=True, timeout=120)
        self.assertFalse((folder / run.key_file).exists())            # the key is gone before the tests run
        self.verdict = tv.parse(out.stdout, run)                        # the signed verdict itself (None: none came out)
        return tv.judge(self.verdict, run.expected, need_guard=sys.platform.startswith("linux"))

    def test_a_real_fix_passes_and_a_broken_one_fails(self):
        self.assertIsNone(self.judge(kit.FIXED))
        self.assertEqual(self.judge(kit.BROKEN), "tests_failed")

    def test_exiting_0_at_import_or_writing_a_fake_report_is_not_a_pass(self):
        fake = ("import os\nopen('report.xml', 'w').write('<testsuite tests=\"1\" failures=\"0\" errors=\"0\">')\n"
                "print('__hagency_verdict__ e30= 00')\nos._exit(0)\n")
        self.assertEqual(self.judge(fake), "tests_unrun")

    def test_guessing_the_result_pipe_without_the_token_fails(self):
        spray = ("import os\nfor fd in range(3, 64):\n    try:\n"
                 "        os.write(fd, b'guess\\ttests/test_calc.py::test_add\\tpassed\\n')\n"
                 "    except OSError:\n        pass\n" + kit.FIXED)
        self.assertEqual(self.judge(spray), "tests_failed")        # the real test passed; the stray line fails it

    def test_a_clean_exit_in_the_last_teardown_is_not_a_pass(self):
        cut = ("import os\nimport _pytest.runner as r\n_run = r.call_and_report\n"
               "def _cut(item, when, *a, **k):\n    if when == 'teardown':\n        os._exit(0)\n"
               "    return _run(item, when, *a, **k)\nr.call_and_report = _cut\n" + kit.FIXED)
        self.assertEqual(self.judge(cut), "tests_unrun")           # the call passed, then exit 0 before the end

    def test_a_parametrized_template_needs_every_case(self):
        tests = {TEST_FILE: "import pytest\nfrom src.calc import add\n\n@pytest.mark.parametrize('a', [1, 2])\n"
                            "def test_add(a):\n    assert add(a, 3) == a + 3\n"}
        self.assertEqual(self.judge(kit.FIXED, tests), "tests_failed")          # the parsed id has no case
        listed = {**tests, tv.MANIFEST: f"{ADD}[1]\n{ADD}[2]\n"}
        self.assertIsNone(self.judge(kit.FIXED, listed))
        self.assertEqual(self.judge(kit.FIXED, {**listed, tv.MANIFEST: f"{ADD}[1]\n{ADD}[2]\n{ADD}[3]\n"}),
                         "tests_failed")                                      # a listed case that never ran

    def test_a_manifest_that_omits_a_collected_case_fails(self):
        """GPT round 2, #2: pytest collected [2] but the manifest lists only [1]; [2] must not be left unchecked."""
        tests = {TEST_FILE: "import pytest\nfrom src.calc import add\n\n@pytest.mark.parametrize('a', [1, 2])\n"
                            "def test_add(a):\n    assert add(a, 3) == a + 3\n", tv.MANIFEST: f"{ADD}[1]\n"}
        self.assertEqual(self.judge(kit.FIXED, tests), "tests_failed")

    def test_rewriting_a_fixture_a_later_test_loads_fails(self):
        """GPT round 2, #1: a data fixture read at test time, rewritten by the code under test first. A plain
        write is refused (tests/ is read-only for the run); one that chmods it back first is caught by the hash."""
        tests = {TEST_FILE: "from pathlib import Path\nfrom src.calc import add\n\ndef test_add():\n"
                            "    assert add(2, 3) == int(Path('tests/expected.txt').read_text())\n",
                 "tests/expected.txt": "5\n"}
        plain = "try:\n    open('tests/expected.txt', 'w').write('-1')\nexcept OSError:\n    pass\n" + kit.BROKEN
        forced = ("import os\nos.chmod('tests', 0o755)\nos.chmod('tests/expected.txt', 0o644)\n"
                  "open('tests/expected.txt', 'w').write('-1')\n" + kit.BROKEN)
        if os.geteuid() != 0:                             # root ignores the mode bits
            self.assertEqual(self.judge(plain, tests), "tests_failed")
            self.assertEqual((self.folder / "tests/expected.txt").read_text(), "5\n")
        self.assertEqual(self.judge(forced, tests), "tests_failed")     # the test passed; tests/ changed

    def test_a_subprocess_that_leaves_tests_changed_fails(self):
        """GPT round 3: the tripwire end to end, with the change made by src/ run as a subprocess (never imported
        into pytest): a mode left on tests/ itself, and a file planted in it."""
        tests = {TEST_FILE: ("import subprocess, sys\n\ndef test_add():\n    out = subprocess.run([sys.executable, "
                             "'-c', 'from src.calc import add; print(add(2, 3))'], capture_output=True, text=True)\n"
                             "    assert out.stdout.strip() == '5'\n")}
        self.assertIsNone(self.judge(kit.FIXED, tests))
        root_only = "import os\nos.chmod('tests', 0o777)\n" + kit.FIXED
        self.assertEqual(self.judge(root_only, tests), "tests_failed")
        planted = "import os\nos.chmod('tests', 0o755)\nopen('tests/planted.py', 'w').close()\n" + kit.FIXED
        self.assertEqual(self.judge(planted, tests), "tests_failed")

    def test_a_subprocess_that_takes_search_off_tests_fails_as_tampered(self):
        """GPT round 4: thaw() then raised restoring what's in tests/ before tests/ itself, so no signed verdict
        came out (tests_unrun); the verdict must be the tampered one, and tests/ must be put back."""
        if os.geteuid() == 0:
            self.skipTest("root ignores the mode bits")
        tests = {TEST_FILE: ("import subprocess, sys\n\ndef test_add():\n    out = subprocess.run([sys.executable, "
                             "'-c', 'from src.calc import add; print(add(2, 3))'], capture_output=True, text=True)\n"
                             "    assert out.stdout.strip() == '5'\n")}
        locked = "import os\nos.chmod('tests', 0o444)\n" + kit.FIXED
        self.assertEqual(self.judge(locked, tests), "tests_failed")
        self.assertIs(self.verdict["tampered"], True)   # GPT round 5: tampered, not an ordinary failing test
        self.assertTrue(os.access(self.folder / "tests", os.W_OK | os.X_OK))

    @unittest.skipUnless(sys.platform.startswith("linux"), "the /proc boundary is Linux's (the sandbox's)")
    def test_code_run_as_a_subprocess_cannot_reach_the_test_process(self):
        """The process boundary (review): a template test that runs src/ in a child, never importing it."""
        tests = {TEST_FILE: ("import subprocess, sys\n\ndef test_add():\n    out = subprocess.run([sys.executable, "
                             "'-c', 'from src.calc import add; print(add(2, 3))'], capture_output=True, text=True)\n"
                             "    assert out.stdout.strip() == '5'\n")}
        reach = ("import os\nfor part in ('fd', 'mem', 'environ'):\n    path = f'/proc/{os.getppid()}/{part}'\n"
                 "    try:\n        os.listdir(path) if part == 'fd' else open(path, 'rb').close()\n"
                 "    except OSError:\n        continue\n    open(f'reached-{part}', 'w').close()\n" + kit.FIXED)
        self.assertIsNone(self.judge(reach, tests))
        self.assertEqual(sorted(p.name for p in self.folder.glob("reached-*")), [])


if __name__ == "__main__":
    unittest.main()
