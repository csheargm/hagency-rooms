"""The trial harness's reading of the plugin's result pipe (server/trial_harness.py's Collector; ADR 0027), and its
trusted-folder tripwire. The harness runs in the sandbox, so its source is loaded here as text.
Run: .venv/bin/python -m unittest tests.test_trial_harness_collect"""
import os
import shutil
import stat
import tempfile
import unittest
from pathlib import Path

from server import trial_verdict as tv

ADD = "tests/test_calc.py::test_add"


def harness() -> dict:
    names = {}
    exec(compile(tv.HARNESS_SRC, "trial_harness.py", "exec"), names)
    return names


class Collect(unittest.TestCase):
    def setUp(self):
        self.got = harness()["Collector"](-1, "tok", 10)

    def say(self, *lines):
        for line in lines:
            self.got.take(("tok\t" + line).encode())

    def run_one(self, session: str = "passed"):
        self.say("<guard>\tguard\tpassed", f"{ADD}\tcollected\tpassed", f"{ADD}\tsetup\tpassed",
                 f"{ADD}\tcall\tpassed", f"{ADD}\tteardown\tpassed", f"<session>\tsession\t{session}")

    def test_a_test_passes_only_with_setup_call_and_teardown_passed(self):
        self.say("<guard>\tguard\tpassed", f"{ADD}\tsetup\tpassed", f"{ADD}\tcall\tpassed")   # no teardown yet
        self.assertEqual(self.got.outcomes(), {ADD: "error"})
        self.say(f"{ADD}\tteardown\tpassed", "<session>\tsession\tpassed")
        self.assertEqual((self.got.outcomes(), self.got.finished, self.got.inner_guarded, self.got.bad),
                         ({ADD: "passed"}, True, True, 0))

    def test_the_plugin_guard_failing_once_sticks_and_unknown_phases_are_bad(self):
        self.say("<guard>\tguard\tfailed", "<guard>\tguard\tpassed", f"{ADD}\tlater\tpassed", f"{ADD}\tpassed")
        self.assertEqual((self.got.inner_guarded, self.got.bad, self.got.results), (False, 3, {}))  # dup guard too

    def test_a_failed_session_record_is_kept_as_failed(self):
        """GPT round 2, #2: a failed session record counted as "finished" alongside exit 0 and passing phases."""
        self.run_one("failed")
        self.assertEqual((self.got.session, self.got.bad), ("failed", 0))
        verdict = {"exit": 0, "results": self.got.outcomes(), "guarded": True, "finished": self.got.finished,
                   "session": self.got.session, "tampered": False, "collected": sorted(self.got.collected)}
        self.assertEqual(tv.judge(verdict, {ADD}), "tests_failed")
        self.assertIsNone(tv.judge({**verdict, "session": "passed"}, {ADD}))

    def test_anything_after_the_session_end_is_bad_and_ignored(self):
        self.run_one()
        self.say("<session>\tsession\tpassed", f"{ADD}\tcall\tfailed", "x\tcollected\tpassed", "<guard>\tguard\tpassed")
        self.assertEqual((self.got.bad, self.got.outcomes(), self.got.collected), (4, {ADD: "passed"}, {ADD}))

    def test_control_lines_out_of_order_are_bad(self):
        self.say(f"{ADD}\tcollected\tpassed", "<guard>\tguard\tpassed")          # the guard isn't first
        self.assertEqual(self.got.bad, 1)
        self.say(f"{ADD}\tsetup\tpassed", "tests/test_calc.py::late\tcollected\tpassed",
                 "tests/test_calc.py::odd\tcollected\tfailed")
        self.assertEqual((self.got.bad, self.got.collected), (3, {ADD}))        # collected after a test ran

    def test_collected_ids_are_capped_like_results(self):
        self.say(*(f"t::{n}\tcollected\tpassed" for n in range(11)))
        self.assertEqual((len(self.got.collected), self.got.overflow), (10, True))

    def test_a_non_ascii_token_is_bad_and_the_reader_keeps_going(self):
        """GPT round 3: str compare_digest raised on a non-ASCII token, killing the reader after the session
        end was recorded, so the malformed trailing record escaped `bad`."""
        self.run_one()
        self.got.take("t\u00f6k\tx\tcall\tpassed".encode())
        self.got.take(b"\xff\xfe\tx\tcall\tpassed")
        self.got.take(b"tok\t\xff\tcall\tpassed")                 # the token, then a field that isn't UTF-8
        self.assertEqual((self.got.bad, self.got.outcomes()), (3, {ADD: "passed"}))

    def test_a_reader_that_breaks_fails_the_verdict(self):
        """GPT round 3: any exception in the reader thread is counted, not lost with the thread."""
        r, w = os.pipe()
        os.write(w, b"tok\t<guard>\tguard\tpassed\n")
        os.close(w)
        got = harness()["Collector"](r, "tok", 10)
        got.take = None                                              # calling it raises TypeError
        got.read()
        self.assertEqual(got.bad, 1)

    def test_phases_must_come_once_each_in_order(self):
        """GPT round 3: phases were a set, so a duplicate or out-of-order phase still made a test pass."""
        for lines in ([f"{ADD}\tcall\tpassed", f"{ADD}\tsetup\tpassed", f"{ADD}\tteardown\tpassed"],
                      [f"{ADD}\tsetup\tpassed", f"{ADD}\tcall\tpassed", f"{ADD}\tcall\tpassed",
                       f"{ADD}\tteardown\tpassed"],
                      [f"{ADD}\tsetup\tpassed", f"{ADD}\tcall\tpassed", f"{ADD}\tteardown\tpassed",
                       f"{ADD}\tsetup\tpassed"]):
            self.got = harness()["Collector"](-1, "tok", 10)
            self.say("<guard>\tguard\tpassed", f"{ADD}\tcollected\tpassed", *lines, "<session>\tsession\tpassed")
            self.assertEqual(self.got.bad, 1, lines)
        self.got = harness()["Collector"](-1, "tok", 10)
        self.say("<guard>\tguard\tpassed", f"{ADD}\tsetup\tskipped", f"{ADD}\tteardown\tpassed")
        self.assertEqual((self.got.bad, self.got.outcomes()), (0, {ADD: "skipped"}))   # pytest skips the call

    def test_the_control_ids_match_the_plugins(self):
        for name in ("GUARD", "SESSION"):
            self.assertIn(f'"<{name.lower()}>"', tv.PLUGIN_SRC)
        self.assertIn('GUARD_ID, SESSION_ID = "<guard>", "<session>"', tv.HARNESS_SRC)
        self.assertIn('COLLECTED = "collected"', tv.PLUGIN_SRC)
        self.assertIn('COLLECTED = "collected"', tv.HARNESS_SRC)


class Trusted(unittest.TestCase):
    """GPT round 2, #1: the child shares files with pytest, so tests/ is made read-only and hashed around the run."""
    def setUp(self):
        self.h = harness()
        self.root = Path(tempfile.mkdtemp()) / "tests"
        (self.root / "data").mkdir(parents=True)
        (self.root / "data" / "expected.txt").write_text("5\n")
        (self.root / "test_calc.py").write_text("def test_add(): pass\n")
        self.addCleanup(shutil.rmtree, self.root.parent, True)

    def writable(self, path: Path) -> bool:
        return bool(path.stat().st_mode & stat.S_IWUSR)

    def test_the_folder_is_read_only_for_the_run_and_put_back_after(self):
        saved = self.h["freeze"](str(self.root))
        try:
            self.assertFalse(any(self.writable(p) for p in [self.root, *self.root.rglob("*")]))
            if os.geteuid() != 0:                       # root ignores the mode: the ADR says so
                with self.assertRaises(PermissionError):
                    (self.root / "data" / "expected.txt").write_text("6\n")
                with self.assertRaises(PermissionError):
                    (self.root / "helper.py").write_text("x = 1\n")
        finally:
            self.h["thaw"](saved)
        self.assertTrue(all(self.writable(p) for p in [self.root, *self.root.rglob("*")]))

    def test_a_change_left_behind_is_seen_even_when_chmodded_back(self):
        saved = self.h["freeze"](str(self.root))
        before = self.h["snapshot"](str(self.root))
        self.assertEqual(self.h["snapshot"](str(self.root)), before)
        data = self.root / "data" / "expected.txt"
        os.chmod(data.parent, 0o755)
        os.chmod(data, 0o644)
        data.write_text("6\n")
        self.assertNotEqual(self.h["snapshot"](str(self.root)), before)
        self.h["thaw"](saved)

    def test_a_mode_left_changed_on_the_folder_itself_is_seen(self):
        """GPT round 3: only entries under tests/ were recorded, and thaw() then erased the root's change."""
        saved = self.h["freeze"](str(self.root))
        before = self.h["snapshot"](str(self.root))
        os.chmod(self.root, 0o777)
        self.assertTrue(self.h["changed"](str(self.root), before))
        self.h["thaw"](saved)

    def test_a_folder_that_cant_be_read_after_the_run_counts_as_changed(self):
        """GPT round 3: os.walk skipped what it couldn't list, so an unreadable subfolder hid its contents."""
        if os.geteuid() == 0:
            self.skipTest("root ignores the mode bits")
        before = self.h["snapshot"](str(self.root))
        os.chmod(self.root / "data", 0)
        self.addCleanup(os.chmod, self.root / "data", 0o755)
        self.assertTrue(self.h["changed"](str(self.root), before))
        with self.assertRaises(OSError):
            self.h["snapshot"](str(self.root))

    def test_a_template_without_tests_is_left_alone(self):
        self.assertEqual(self.h["freeze"](str(self.root.parent / "absent")), [])
        self.assertEqual(self.h["snapshot"](str(self.root.parent / "absent")), {})


if __name__ == "__main__":
    unittest.main()
