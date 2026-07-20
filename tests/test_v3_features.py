"""Unit tests for the v0.3 features: blame bisection, interactive review,
scaffolding, Zulip summaries, and build-time reporting."""

import json
import subprocess
import tempfile
import unittest
from pathlib import Path

from churnbot.blame import (BlameError, bisect, commit_range, manifest_rev,
                            run_blame, set_manifest_rev)
from churnbot.config import Config
from churnbot.diagnostics import BuildOutput
from churnbot.repair import run_repair
from churnbot.report import render_zulip, render_markdown
from churnbot.scaffold import write_scaffold

from tests.test_repair_loop import FakeLake


class TestBisect(unittest.TestCase):
    def check(self, flags):
        """flags: list of bools, True = good. Last must be bad."""
        revs = [f"rev{i}" for i in range(len(flags))]
        probes = []
        idx, used = bisect(revs, lambda r: flags[revs.index(r)],
                           log=probes)
        return idx, used, probes

    def test_first_bad_in_middle(self):
        idx, used, _ = self.check([True, True, False, False, False])
        self.assertEqual(idx, 2)

    def test_first_commit_is_bad(self):
        idx, _, _ = self.check([False, False, False])
        self.assertEqual(idx, 0)

    def test_last_commit_is_first_bad(self):
        idx, _, _ = self.check([True, True, True, False])
        self.assertEqual(idx, 3)

    def test_single_candidate_needs_no_probes(self):
        idx, used, _ = self.check([False])
        self.assertEqual((idx, used), (0, 0))

    def test_probe_count_is_logarithmic(self):
        flags = [True] * 100 + [False] * 28
        _, used, _ = self.check(flags)
        self.assertLessEqual(used, 8)   # ceil(log2(128)) == 7, allow slack


class TestManifest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        (self.root / "lake-manifest.json").write_text(json.dumps({
            "version": "1.1.0",
            "packages": [
                {"name": "batteries", "rev": "aaa"},
                {"name": "mathlib", "rev": "bbb"},
            ],
        }), encoding="utf-8")

    def test_read_rev(self):
        self.assertEqual(manifest_rev(self.root, "mathlib"), "bbb")
        self.assertIsNone(manifest_rev(self.root, "nope"))

    def test_set_rev_roundtrip(self):
        set_manifest_rev(self.root, "mathlib", "ccc")
        self.assertEqual(manifest_rev(self.root, "mathlib"), "ccc")
        self.assertEqual(manifest_rev(self.root, "batteries"), "aaa")

    def test_set_unknown_dep_raises(self):
        with self.assertRaises(BlameError):
            set_manifest_rev(self.root, "nope", "x")

    def test_missing_manifest_returns_none(self):
        self.assertIsNone(manifest_rev(self.root / "sub", "mathlib"))


class TestRunBlameWithRealGit(unittest.TestCase):
    """run_blame against a real git history and a scripted build predicate:
    upstream commits c1(good) c2(good) c3(BAD) c4(bad)."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.pkg = self.root / ".lake" / "packages" / "upstream"
        self.pkg.mkdir(parents=True)
        def git(*args):
            return subprocess.run(
                ["git", "-C", str(self.pkg), "-c", "user.name=t",
                 "-c", "user.email=t@t", "-c", "commit.gpgsign=false", *args],
                check=True, capture_output=True, text=True).stdout.strip()

        git("init", "-b", "main")
        self.revs = []
        for i, marker in enumerate(["good", "good", "bad", "bad"], start=1):
            (self.pkg / "state.txt").write_text(f"{marker} c{i}",
                                                encoding="utf-8")
            git("add", "-A")
            git("commit", "-m", f"c{i}: make {marker}")
            self.revs.append(git("rev-parse", "HEAD"))
        (self.root / "lake-manifest.json").write_text(json.dumps({
            "packages": [{"name": "upstream", "rev": self.revs[-1]}],
        }), encoding="utf-8")

        test_case = self

        class ScriptedLake:
            def build(self):
                state = (test_case.pkg / "state.txt").read_text(encoding="utf-8")
                ok = state.startswith("good")
                return BuildOutput(exit_code=0 if ok else 1, diagnostics=[],
                                   raw="")

        self.lake = ScriptedLake()

    def test_finds_first_bad_commit_and_restores_state(self):
        result = run_blame(self.root, self.lake, "upstream",
                           good_rev=self.revs[0], bad_rev=self.revs[3])
        self.assertEqual(result.first_bad_rev, self.revs[2])
        self.assertIn("c3", result.subject)
        self.assertEqual(result.candidates, 3)   # c2, c3, c4
        # state restored to the bad (bumped) revision
        self.assertEqual(manifest_rev(self.root, "upstream"), self.revs[3])
        self.assertEqual((self.pkg / "state.txt").read_text(encoding="utf-8"),
                         "bad c4")

    def test_commit_range_is_oldest_first(self):
        revs = commit_range(self.pkg, self.revs[0], self.revs[3])
        self.assertEqual(revs, self.revs[1:])

    def test_empty_range_raises(self):
        with self.assertRaises(BlameError):
            run_blame(self.root, self.lake, "upstream",
                      good_rev=self.revs[3], bad_rev=self.revs[3])

    def test_budget_exceeded_raises_with_guidance(self):
        with self.assertRaises(BlameError) as ctx:
            run_blame(self.root, self.lake, "upstream",
                      good_rev=self.revs[0], bad_rev=self.revs[3],
                      max_builds=0)
        self.assertIn("blame_max_builds", str(ctx.exception))

    def test_non_git_dependency_raises(self):
        with self.assertRaises(BlameError):
            run_blame(self.root, self.lake, "missing",
                      good_rev="a", bad_rev="b")


class TestInteractiveApproval(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.lake = FakeLake(self.root)
        self.config = Config()

    def test_declined_edits_are_not_applied_and_reported(self):
        p = self.root / "A.lean"
        p.write_text("a := oldOne\nb := oldOne\n", encoding="utf-8")

        def decline_all(proposals):
            return set()

        outcome = run_repair(self.root, self.config, self.lake,
                             approve=decline_all)
        self.assertEqual(p.read_text(encoding="utf-8"),
                         "a := oldOne\nb := oldOne\n")
        self.assertEqual(outcome.fixed_edits, [])
        self.assertTrue(all("declined by the reviewer" in (pr.skip_reason or "")
                            for r in outcome.rounds for pr in r.proposals))

    def test_partial_approval_applies_only_accepted(self):
        p = self.root / "A.lean"
        p.write_text("a := oldOne\nb := oldOne\n", encoding="utf-8")

        def approve_first_only(proposals):
            fixable = [e for pr in proposals for e in pr.edits]
            return {e for e in fixable if e.line == 1}

        outcome = run_repair(self.root, self.config, self.lake,
                             approve=approve_first_only)
        text = p.read_text(encoding="utf-8")
        self.assertIn("a := newOne", text)
        self.assertIn("b := oldOne", text)   # declined stays
        self.assertEqual(len(outcome.fixed_edits), 1)


class TestScaffold(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def test_creates_config_and_workflow(self):
        results = dict(write_scaffold(self.root, workflow=True))
        self.assertEqual(results["churnbot.toml"], "created")
        self.assertEqual(results[".github/workflows/churnbot.yml"], "created")
        # the generated config must be loadable by churnbot itself
        from churnbot.config import load_config
        cfg = load_config(self.root)
        self.assertEqual(cfg.mode, "standard")

    def test_never_overwrites(self):
        (self.root / "churnbot.toml").write_text("[churnbot]\nmode = \"conservative\"\n",
                                                 encoding="utf-8")
        results = dict(write_scaffold(self.root, workflow=False))
        self.assertEqual(results["churnbot.toml"], "exists")
        self.assertIn("conservative",
                      (self.root / "churnbot.toml").read_text(encoding="utf-8"))


class TestReportAdditions(unittest.TestCase):
    def outcome(self):
        from tests.test_config_and_report import make_outcome
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        return root, make_outcome(root)

    def test_zulip_summary(self):
        _, outcome = self.outcome()
        text = render_zulip(outcome, {"dependency": "mathlib",
                                      "revision": "`aaa` → `bbb`"})
        self.assertIn("**churnbot** bumped mathlib", text)
        self.assertIn("🔴", text)
        self.assertIn("1 automatic fix(es)", text)

    def test_build_time_row_present_when_measured(self):
        root, outcome = self.outcome()
        outcome.rounds[0].build.duration_s = 60.0
        outcome.final_build.duration_s = 66.0
        md = render_markdown(root, outcome)
        self.assertIn("| Build time (broken → final) | 60s → 66s (+10%) |", md)

    def test_blame_section_rendered(self):
        root, outcome = self.outcome()
        from churnbot.blame import BlameResult
        blame = BlameResult(first_bad_rev="abcdef1234567890",
                            subject="refactor: remove old lemmas",
                            author="A. Author", date="2026-07-01",
                            good_rev="1111111111111", bad_rev="2222222222222",
                            candidates=9, builds_used=4)
        md = render_markdown(root, outcome, blame=blame)
        self.assertIn("First breaking upstream commit", md)
        self.assertIn("`abcdef123456`", md)
        self.assertIn("refactor: remove old lemmas", md)
        self.assertIn("9 commits, 4 extra builds", md)


if __name__ == "__main__":
    unittest.main()
