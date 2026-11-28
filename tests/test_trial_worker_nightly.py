"""Regression tests for the nightly review of the trial worker (ADR 0027), one per verified finding.
Run: .venv/bin/python -m unittest tests.test_trial_worker_nightly"""
import asyncio
import gzip
import io
import tarfile
import unittest
from unittest import mock

from server import trial_github as tg
from server import trial_jobs
from server import trial_worker
from tests import trial_build_kit as kit
from tests.fake_trial_github import tarball
from tests.test_trial_build import BuildBase


def run(coro):
    return asyncio.run(coro)


def zeros_tarball(size: int) -> bytes:
    """One file of `size` zero bytes: a tiny download that decompresses big (a gzip bomb, scaled down)."""
    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode="w") as tar:
        info = tarfile.TarInfo("top/zeros.bin")
        info.size = size
        tar.addfile(info, io.BytesIO(bytes(size)))
    return gzip.compress(raw.getvalue())


class TarballLimits(unittest.TestCase):
    """Finding 1: the limits bound decompression and members while streaming, not after."""
    def test_decompression_stops_at_the_cap(self):
        bomb = zeros_tarball(4 * 1024 * 1024)
        self.assertLess(len(bomb), 64 * 1024)
        seen = []
        real = tg._CappedStream.read

        def spy(stream, n=-1):
            seen.append(stream)
            return real(stream, n)
        with mock.patch.object(tg, "MAX_STREAM", 256 * 1024), mock.patch.object(tg._CappedStream, "read", spy), \
                self.assertRaises(tg.TrialGitHubError) as e:
            tg.unpack(bomb)
        self.assertIn("too big", str(e.exception))
        self.assertLessEqual(seen[-1].seen, 256 * 1024 + 1)        # never decompressed past the cap

    def test_members_are_counted_while_iterating_never_all_parsed_first(self):
        many = tarball({f"f{i}.txt": "x" for i in range(20)})
        with mock.patch.object(tg, "MAX_MEMBERS", 5), \
                mock.patch.object(tarfile.TarFile, "getmembers", side_effect=AssertionError("parsed whole")), \
                self.assertRaises(tg.TrialGitHubError) as e:
            tg.unpack(many)
        self.assertIn("too many files", str(e.exception))

    def test_a_normal_tarball_still_unpacks(self):
        files = tg.unpack(tarball(kit.TEMPLATE))
        self.assertEqual(files["src/calc.py"], ("100644", kit.BROKEN.encode()))
        with self.assertRaises(tg.TrialGitHubError):
            tg.unpack(gzip.compress(b"not a tar") + b"trailing")


class LockHeldExit(BuildBase):
    """Finding 2: a worker that finds the lock held exits non-zero (Compose's on-failure retries it);
    not configured still exits 0 and stays stopped."""
    def test_lock_held_exits_non_zero(self):
        jobs = trial_jobs.Jobs(self.folder)
        with jobs.one_worker() as first:
            self.assertTrue(first)
            self.assertEqual(run(trial_worker.main()), trial_worker.LOCK_HELD_EXIT)
        self.assertNotEqual(trial_worker.LOCK_HELD_EXIT, 0)

    def test_not_configured_still_exits_zero(self):
        with kit.configured_env(self.folder, E2B_API_KEY=""):
            self.assertEqual(run(trial_worker.main()), 0)


class PoolStatus(BuildBase):
    """Finding 3: an unleased repo the App can't reach is not advertised as free."""
    def test_an_unreachable_unleased_repo_is_not_free(self):
        d = kit.deps(self.folder)
        self.assertEqual(run(d.pool.status(d.gh)), (1, []))
        d.fake.installed = False
        self.assertEqual(run(d.pool.status(d.gh)), (0, []))
        minted = [r for r in d.fake.requests if r[1].endswith("/access_tokens")]
        self.assertEqual(minted, [])                               # looked at, no token minted


class NoIssueReleases(BuildBase):
    """Finding 4: a build that finds no seeded issue gives the repo back."""
    def test_no_issue_releases_the_lease(self):
        d = kit.deps(self.folder)
        d.fake.issues[kit.REPO.lower()] = []
        job = self.queue_and_run(d)
        self.assertEqual(job["outcome"]["why"], "no_issue")
        self.assertIsNone(d.pool.mine(777))
        self.assertEqual(d.pool.entry(kit.REPO)["since"], 0.0)


if __name__ == "__main__":
    unittest.main()
