"""End-to-end tests for the v0.3 features on a real toolchain:

* `--blame` bisects a real upstream git history (benign commit, then the
  breaking one) through real `lake build`s, names the culprit in the report,
  and leaves the project in the bumped state;
* the standalone `churnbot blame --good` command;
* `--interactive` drives the real CLI prompt loop (decline-all leaves files
  untouched; approve-all repairs to green).
"""

import io
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

from churnbot.cli import main as churnbot_main

from .test_e2e_v2 import (DOWNSTREAM_BROKEN, ScenarioV2, UPSTREAM_V1,
                          UPSTREAM_V2, git, run)

HAVE_LAKE = shutil.which("lake") is not None and shutil.which("git") is not None


@unittest.skipUnless(HAVE_LAKE, "requires lake and git on PATH")
class TestBlameEndToEnd(unittest.TestCase):
    """Upstream history: v1 (good) → c2 benign comment (good) → c3 breaking
    (bad). Blame must attribute the breakage to c3, not c2."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.scenario = ScenarioV2(Path(cls.tmp.name), with_broken_file=True)
        up = cls.scenario.upstream

        cls.v1_rev = git(["rev-parse", "HEAD"], up).stdout.strip()

        basic = up / "Upstream" / "Basic.lean"
        basic.write_text(UPSTREAM_V1 + "\n-- benign comment, changes nothing\n",
                         encoding="utf-8")
        git(["add", "-A"], up)
        git(["commit", "-m", "c2: benign comment"], up)

        basic.write_text(UPSTREAM_V2, encoding="utf-8")
        git(["add", "-A"], up)
        git(["commit", "-m", "c3: the breaking refactor"], up)
        cls.bad_rev = git(["rev-parse", "HEAD"], up).stdout.strip()

        # standard mode: hard_gone is unfixable -> red -> blame runs
        cls.exit_code, cls.report = cls.scenario.churnbot(
            "--engine", "oneshot", "--blame")

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def test_run_is_red_but_repairs_applied(self):
        self.assertEqual(self.exit_code, 1)
        self.assertIn("simp only [Nat.add_zero]", self.scenario.uses_text())

    def test_blame_names_the_breaking_commit_not_the_benign_one(self):
        self.assertIn("First breaking upstream commit", self.report)
        # inspect the blame section only: the Bump changelog legitimately
        # lists every commit in the range, including the benign one
        blame_section = self.report.split("First breaking upstream commit")[1]
        blame_section = blame_section.split("###")[0]
        self.assertIn("c3: the breaking refactor", blame_section)
        self.assertNotIn("c2: benign comment", blame_section)

    def test_project_left_in_bumped_state(self):
        from churnbot.blame import manifest_rev
        self.assertEqual(
            manifest_rev(self.scenario.downstream, "upstream"), self.bad_rev)

    def test_standalone_blame_command(self):
        code = churnbot_main([
            "blame", "--dir", str(self.scenario.downstream),
            "--good", self.v1_rev, "--no-color",
        ])
        self.assertEqual(code, 0)


UPSTREAM_C3_RENAME = """\
namespace Upstream

theorem combo_simp (n : Nat) : n + 0 = n := Nat.add_zero n

theorem strong_simp (n : Nat) : (n + 0) * 1 = n := by
  rw [Nat.add_zero, Nat.mul_one]

theorem at_lemma2 (n : Nat) : n + 0 = n := Nat.add_zero n

@[deprecated at_lemma2 (since := "2026-07-01")]
theorem at_lemma (n : Nat) : n + 0 = n := at_lemma2 n

theorem hard_gone : 5 = 5 := rfl

end Upstream
"""

UPSTREAM_C4_DELETE = UPSTREAM_C3_RENAME.replace(
    "theorem hard_gone : 5 = 5 := rfl\n", "")


@unittest.skipUnless(HAVE_LAKE, "requires lake and git on PATH")
class TestBlameBisectsPristineTree(unittest.TestCase):
    """History: v1 → c2 benign → c3 renames at_lemma (fixable, with alias)
    → c4 deletes hard_gone (unfixable). churnbot's repair rewrites the
    source to `at_lemma2`, which does not exist at c2 — so bisecting the
    REPAIRED tree would misblame c2. Blame must bisect the pristine
    pre-repair tree and name c4."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.scenario = ScenarioV2(Path(cls.tmp.name), with_broken_file=True)
        up = cls.scenario.upstream
        basic = up / "Upstream" / "Basic.lean"

        basic.write_text(UPSTREAM_V1 + "\n-- benign tweak\n", encoding="utf-8")
        git(["add", "-A"], up)
        git(["commit", "-m", "c2: benign"], up)

        basic.write_text(UPSTREAM_C3_RENAME, encoding="utf-8")
        git(["add", "-A"], up)
        git(["commit", "-m", "c3: rename at_lemma (alias kept)"], up)

        basic.write_text(UPSTREAM_C4_DELETE, encoding="utf-8")
        git(["add", "-A"], up)
        git(["commit", "-m", "c4: delete hard_gone"], up)

        cls.exit_code, cls.report = cls.scenario.churnbot(
            "--engine", "oneshot", "--blame")
        cls.uses = cls.scenario.uses_text()

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def test_rename_was_repaired(self):
        self.assertIn("at_lemma2", self.uses)

    def test_blame_names_the_deletion_not_the_repaired_rename(self):
        self.assertEqual(self.exit_code, 1)
        blame_section = self.report.split("First breaking upstream commit")[1]
        blame_section = blame_section.split("###")[0]
        self.assertIn("c4: delete hard_gone", blame_section)
        self.assertNotIn("c2: benign", blame_section)
        self.assertNotIn("c3: rename", blame_section)

    def test_repairs_survive_the_bisect(self):
        # the pristine-tree bisect must restore the repaired state afterwards
        text = self.scenario.uses_text()
        self.assertIn("at_lemma2", text)
        self.assertNotIn("simp only [Upstream.at_lemma]", text)


@unittest.skipUnless(HAVE_LAKE, "requires lake and git on PATH")
class TestInteractiveEndToEnd(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.scenario = ScenarioV2(Path(cls.tmp.name), with_broken_file=False)
        cls.scenario.upstream_to_v2()
        run(["lake", "update", "upstream"], cls.scenario.downstream)

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def churnbot_with_input(self, answers, *argv):
        old_stdin = sys.stdin
        sys.stdin = io.StringIO(answers)
        try:
            return churnbot_main([
                "repair", "--dir", str(self.scenario.downstream),
                "--no-color", "--interactive", "--engine", "oneshot", *argv,
            ])
        finally:
            sys.stdin = old_stdin

    def test_decline_all_then_approve_all(self):
        before = self.scenario.uses_text()

        code = self.churnbot_with_input("q\n")     # decline everything
        self.assertEqual(code, 1)
        self.assertEqual(self.scenario.uses_text(), before)

        code = self.churnbot_with_input("a\n")     # approve everything
        self.assertEqual(code, 0)
        self.assertIn("simp only [Nat.add_zero]", self.scenario.uses_text())
        run(["lake", "build"], self.scenario.downstream)


if __name__ == "__main__":
    unittest.main()
