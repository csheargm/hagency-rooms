"""The trial harness's reading of the plugin's result pipe (server/trial_harness.py's Collector; ADR 0027), and its
trusted-folder tripwire. The harness runs in the sandbox, so its source is loaded here as text.
Run: .venv/bin/python -m unittest tests.test_trial_harness_collect"""
import os
import shutil
import stat
import subprocess
import sys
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

    def test_a_collected_id_twice_is_bad(self):
        """GPT round 4: collected ids were a set, so a duplicate collapsed into one unnoticed."""
        self.say("<guard>\tguard\tpassed", f"{ADD}\tcollected\tpassed", f"{ADD}\tcollected\tpassed")
        self.assertEqual((self.got.bad, self.got.collected), (1, {ADD}))

    def test_only_the_pairs_the_plugin_writes_count(self):
        """GPT round 4: `collect/passed` (the plugin writes only collect/error) made an otherwise valid test pass."""
        forged = [f"{ADD}\tcollect\tpassed", "<guard>\tguard\terror", f"{ADD}\tguard\tpassed",
                  f"{ADD}\tsession\tpassed", "<guard>\tcall\tpassed", f"{ADD}\tcall\terror",
                  f"{ADD}\tcollected\tfailed", "<session>\tsession\tskipped"]
        self.say("<guard>\tguard\tpassed", *forged)
        self.assertEqual((self.got.bad, self.got.results, self.got.finished), (len(forged), {}, False))
        self.run_one()
        self.assertEqual(self.got.outcomes(), {ADD: "passed"})

    def test_the_reader_keeps_going_after_a_bad_record_on_the_pipe(self):
        """GPT round 4: the non-ASCII case called take() directly; this goes through the pipe and read()."""
        r, w = os.pipe()
        lines = [b"t\xc3\xb6k\tx\tcall\tpassed", b"tok\t\xff\tcall\tpassed", b"tok\t<guard>\tguard\tpassed",
                 f"tok\t{ADD}\tcollected\tpassed".encode(), f"tok\t{ADD}\tcollected\tpassed".encode()]
        lines += [f"tok\t{ADD}\t{p}\tpassed".encode() for p in ("setup", "call", "teardown")]
        os.write(w, b"\n".join(lines + [b"tok\t<session>\tsession\tpassed", b""]))
        os.close(w)
        got = harness()["Collector"](r, "tok", 10)
        got.read()
        self.assertEqual((got.bad, got.outcomes(), got.session), (3, {ADD: "passed"}, "passed"))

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

    def test_thaw_puts_search_back_on_the_folder_first_and_never_raises(self):
        """GPT round 4: with search taken off tests/, thaw() raised on the first descendant, losing the verdict."""
        if os.geteuid() == 0:
            self.skipTest("root ignores the mode bits")
        saved = self.h["freeze"](str(self.root))
        os.chmod(self.root, 0o444)
        self.assertEqual(self.h["thaw"](saved), 0)
        self.assertTrue(all(self.writable(p) for p in [self.root, *self.root.rglob("*")]))

    def test_thaw_skips_a_link_swapped_in_and_counts_it(self):
        """GPT round 4: a link left where a file or folder was would have been followed by chmod."""
        outside = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, outside, True)
        (outside / "expected.txt").write_text("x")
        os.chmod(outside / "expected.txt", 0o400)
        saved = self.h["freeze"](str(self.root))
        os.chmod(self.root, 0o755)
        os.chmod(self.root / "data", 0o755)
        (self.root / "data" / "expected.txt").unlink()
        (self.root / "data" / "expected.txt").symlink_to(outside / "expected.txt")
        os.rename(self.root / "data", self.root / "old")
        (self.root / "data").symlink_to(outside, target_is_directory=True)
        self.assertEqual(self.h["thaw"](saved), 2)                     # data/ and data/expected.txt
        self.assertEqual(stat.S_IMODE((outside / "expected.txt").stat().st_mode), 0o400)
        self.assertEqual(stat.S_IMODE(outside.stat().st_mode), 0o700)
        self.assertTrue(self.writable(self.root) and self.writable(self.root / "test_calc.py"))

    def test_a_template_without_tests_is_left_alone(self):
        self.assertEqual(self.h["freeze"](str(self.root.parent / "absent")), [])
        self.assertEqual(self.h["snapshot"](str(self.root.parent / "absent")), {})


# A stand-in for pytest under the real harness: it writes the given records with the real token, then exits 0.
FAKE_CHILD = ("import os, sys\ntok_fd, res_fd = (int(x) for x in os.environ['HAGENCY_VERDICT_FDS'].split(','))\n"
              "tok = os.read(tok_fd, 256)\nfor rec in sys.argv[1].split('|'):\n"
              "    os.write(res_fd, tok + b'\\t' + rec.encode('latin-1').replace(b'~', b'\\t') + b'\\n')\n")
GOOD = ["<guard>~guard~passed", f"{ADD}~collected~passed", f"{ADD}~setup~passed", f"{ADD}~call~passed",
        f"{ADD}~teardown~passed", "<session>~session~passed"]


class ThroughTheHarness(unittest.TestCase):
    """GPT round 4: malformed records through the real pipe and the signed verdict, not take() alone."""
    def verdict(self, records: list) -> tuple:
        folder = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, folder, True)
        (folder / "child.py").write_text(FAKE_CHILD)
        run = tv.Run({ADD})
        (folder / run.key_file).write_bytes(run.key)
        cmd = f"{sys.executable} child.py '{'|'.join(records)}'"          # the harness appends `-p <plugin>`
        out = subprocess.run(["bash", "-c", run.command(cmd, 30)], cwd=folder, capture_output=True, text=True,
                             timeout=60)
        v = tv.parse(out.stdout, run)
        return v, tv.judge(v, run.expected, need_guard=sys.platform.startswith("linux"))

    def test_a_clean_run_passes_and_each_forgery_fails_it(self):
        self.assertIsNone(self.verdict(GOOD)[1])
        for extra in (f"{ADD}~collected~passed", f"{ADD}~collect~passed"):
            v, why = self.verdict(GOOD[:2] + [extra] + GOOD[2:])
            self.assertEqual((v["bad"], v["results"], why), (1, {ADD: "passed"}, "tests_failed"), extra)

    def test_the_reader_keeps_going_after_a_line_that_isnt_utf8(self):
        v, why = self.verdict(["\xff~call~passed"] + GOOD)
        self.assertEqual((v["bad"], v["results"], v["session"], why), (1, {ADD: "passed"}, "passed", "tests_failed"))


if __name__ == "__main__":
    unittest.main()
