"""End-to-end tests against a real Lean toolchain.

These tests build a miniature version of the exact situation churnbot exists
for — no mathlib download required, so anyone can run them in ~a minute:

* `upstream` is a real git-hosted lake package. v1 defines some lemmas.
  v2 renames several of them (leaving `@[deprecated]` aliases, as mathlib
  does), deletes one, and deprecates one with a prose-only message.
* `downstream` is a real lake package pinned to upstream v1, using the
  lemmas in term proofs, under `open`, inside `simp only` lists, and on a
  line with non-ASCII identifiers (exercising codepoint columns end to end).
* The test then runs the actual `churnbot run` CLI, which performs a real
  `lake update`, real `lake build`s, and real edits — and asserts both the
  final file contents and the exit code / report.

Skipped automatically when `lake` is not on PATH.
"""

import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from churnbot.cli import main as churnbot_main

HAVE_LAKE = shutil.which("lake") is not None and shutil.which("git") is not None

UPSTREAM_V1 = """\
namespace Upstream

theorem add_zero' (n : Nat) : n + 0 = n := Nat.add_zero n

theorem foo_simp : 1 + 1 = 2 := rfl

theorem old_thm : 2 = 2 := rfl

theorem old_top : 3 = 3 := rfl

theorem legacy_lemma : 4 = 4 := rfl

theorem hard_gone : 5 = 5 := rfl

end Upstream
"""

UPSTREAM_V2 = """\
namespace Upstream

theorem add_zero (n : Nat) : n + 0 = n := Nat.add_zero n

@[deprecated add_zero (since := "2026-07-01")]
theorem add_zero' (n : Nat) : n + 0 = n := add_zero n

theorem new_thm : 2 = 2 := rfl

@[deprecated new_thm (since := "2026-07-01")]
theorem old_thm : 2 = 2 := new_thm

theorem new_top : 3 = 3 := rfl

@[deprecated new_top (since := "2026-07-01")]
theorem old_top : 3 = 3 := new_top

@[deprecated "This lemma is gone; see the migration guide." (since := "2026-07-01")]
theorem legacy_lemma : 4 = 4 := rfl

end Upstream
"""

DOWNSTREAM_USES = """\
import Upstream

example : 3 = 3 := Upstream.old_top

open Upstream in
example : 2 = 2 := old_thm

example (n : Nat) : n + 0 = n := by
  simp only [Upstream.add_zero', Upstream.foo_simp]

example : 3 = 3 := by
  have hé : 3 = 3 := Upstream.old_top
  exact hé

example : 4 = 4 := Upstream.legacy_lemma
"""

DOWNSTREAM_BROKEN = """\
import Upstream

example : 5 = 5 := Upstream.hard_gone
"""


def run(argv, cwd, check=True):
    proc = subprocess.run(argv, cwd=cwd, text=True, timeout=1200,
                          stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    if check and proc.returncode != 0:
        raise AssertionError(
            f"`{' '.join(map(str, argv))}` failed ({proc.returncode}):\n{proc.stdout}")
    return proc


def git(args, cwd):
    return run(["git", "-c", "user.name=e2e", "-c", "user.email=e2e@test",
                "-c", "commit.gpgsign=false", *args], cwd)


class Scenario:
    """upstream(git: v1 → v2) + downstream(pinned to v1)."""

    def __init__(self, base: Path, with_broken_file: bool):
        self.base = base
        self.upstream = base / "upstream"
        self.downstream = base / "downstream"
        self._make_upstream_v1()
        self._make_downstream(with_broken_file)

    def _make_upstream_v1(self):
        u = self.upstream
        (u / "Upstream").mkdir(parents=True)
        (u / "lakefile.toml").write_text(
            'name = "upstream"\ndefaultTargets = ["Upstream"]\n\n'
            '[[lean_lib]]\nname = "Upstream"\n', encoding="utf-8")
        (u / "Upstream.lean").write_text("import Upstream.Basic\n", encoding="utf-8")
        (u / "Upstream" / "Basic.lean").write_text(UPSTREAM_V1, encoding="utf-8")
        git(["init", "-b", "main"], u)
        git(["add", "-A"], u)
        git(["commit", "-m", "v1"], u)

    def upstream_to_v2(self):
        (self.upstream / "Upstream" / "Basic.lean").write_text(
            UPSTREAM_V2, encoding="utf-8")
        git(["add", "-A"], self.upstream)
        git(["commit", "-m", "v2: renames with deprecation aliases"], self.upstream)

    def _make_downstream(self, with_broken_file: bool):
        d = self.downstream
        (d / "Downstream").mkdir(parents=True)
        (d / "lakefile.toml").write_text(
            'name = "downstream"\ndefaultTargets = ["Downstream"]\n\n'
            '[[require]]\nname = "upstream"\n'
            f'git = "{self.upstream}"\nrev = "main"\n\n'
            '[[lean_lib]]\nname = "Downstream"\n', encoding="utf-8")
        # exercises config-file loading through the whole pipeline
        (d / "churnbot.toml").write_text(
            '[churnbot]\ndependency = "upstream"\n', encoding="utf-8")
        imports = ["import Downstream.Uses"]
        (d / "Downstream" / "Uses.lean").write_text(DOWNSTREAM_USES, encoding="utf-8")
        if with_broken_file:
            imports.append("import Downstream.Broken")
            (d / "Downstream" / "Broken.lean").write_text(
                DOWNSTREAM_BROKEN, encoding="utf-8")
        (d / "Downstream.lean").write_text("\n".join(imports) + "\n", encoding="utf-8")
        run(["lake", "update"], d)          # pins the manifest to upstream v1
        run(["lake", "build"], d)           # sanity: v1 world is green

    def churnbot(self, *extra):
        report = self.base / "report.md"
        code = churnbot_main([
            "run", "--dir", str(self.downstream), "--dependency", "upstream",
            "--no-color", "--out", str(report), *extra,
        ])
        return code, (report.read_text(encoding="utf-8")
                      if report.exists() else "")

    def uses_text(self):
        return (self.downstream / "Downstream" / "Uses.lean").read_text(encoding="utf-8")


@unittest.skipUnless(HAVE_LAKE, "requires lake and git on PATH")
class TestEndToEndGreen(unittest.TestCase):
    """Everything churnbot can fix is fixable → exit 0 and a green build."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.scenario = Scenario(Path(cls.tmp.name), with_broken_file=False)
        cls.scenario.upstream_to_v2()
        cls.exit_code, cls.report = cls.scenario.churnbot()
        cls.uses = cls.scenario.uses_text()

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def test_exit_code_is_success(self):
        self.assertEqual(self.exit_code, 0)

    def test_fully_qualified_use_is_renamed(self):
        self.assertIn("example : 3 = 3 := Upstream.new_top", self.uses)

    def test_open_namespace_short_name_is_renamed(self):
        self.assertIn("example : 2 = 2 := Upstream.new_thm", self.uses)
        self.assertNotIn("old_thm", self.uses)

    def test_simp_list_rename_and_prune(self):
        self.assertIn("simp only [Upstream.add_zero]", self.uses)
        self.assertNotIn("foo_simp", self.uses)
        self.assertNotIn("add_zero'", self.uses)

    def test_codepoint_columns_survive_non_ascii_line(self):
        self.assertIn("have hé : 3 = 3 := Upstream.new_top", self.uses)

    def test_custom_message_deprecation_left_for_humans(self):
        self.assertIn("Upstream.legacy_lemma", self.uses)  # untouched
        self.assertIn("Needs human attention", self.report)
        self.assertIn("legacy_lemma", self.report)
        self.assertIn("custom message", self.report)

    def test_report_shows_green_and_diff(self):
        self.assertIn("build is green", self.report)
        self.assertIn("```diff", self.report)
        self.assertIn("-example : 3 = 3 := Upstream.old_top", self.report)
        self.assertIn("+example : 3 = 3 := Upstream.new_top", self.report)

    def test_rebuild_confirms_green(self):
        run(["lake", "build"], self.scenario.downstream)


@unittest.skipUnless(HAVE_LAKE, "requires lake and git on PATH")
class TestEndToEndStillBroken(unittest.TestCase):
    """A hard deletion churnbot cannot fix → exit 1, everything else still
    repaired, and the breakage reported honestly."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.scenario = Scenario(Path(cls.tmp.name), with_broken_file=True)
        cls.scenario.upstream_to_v2()
        cls.exit_code, cls.report = cls.scenario.churnbot()
        cls.uses = cls.scenario.uses_text()

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def test_exit_code_signals_failure(self):
        self.assertEqual(self.exit_code, 1)

    def test_fixable_repairs_still_happened(self):
        self.assertIn("Upstream.new_top", self.uses)
        self.assertIn("simp only [Upstream.add_zero]", self.uses)

    def test_hard_breakage_is_not_touched_and_is_reported(self):
        broken = (self.scenario.downstream / "Downstream" / "Broken.lean"
                  ).read_text(encoding="utf-8")
        self.assertIn("Upstream.hard_gone", broken)
        self.assertIn("build still failing", self.report)
        self.assertIn("hard_gone", self.report)


@unittest.skipUnless(HAVE_LAKE, "requires lake and git on PATH")
class TestCliSubprocessSmoke(unittest.TestCase):
    """The CLI works as an actual subprocess (packaging / entry point)."""

    def test_doctor_and_dry_run(self):
        with tempfile.TemporaryDirectory() as tmp:
            scenario = Scenario(Path(tmp), with_broken_file=False)
            repo_root = Path(__file__).resolve().parents[2]
            proc = run([sys.executable, "-m", "churnbot", "doctor",
                        "--dir", str(scenario.downstream)], cwd=repo_root)
            self.assertIn("lake on PATH", proc.stdout)

            scenario.upstream_to_v2()
            run(["lake", "update", "upstream"], scenario.downstream)
            before = scenario.uses_text()
            proc = run([sys.executable, "-m", "churnbot", "repair", "--dry-run",
                        "--dir", str(scenario.downstream)],
                       cwd=repo_root, check=False)
            # the bumped-but-unrepaired build is failing, and dry-run
            # honestly reports that state — as a full unified diff
            self.assertEqual(proc.returncode, 1, proc.stdout)
            self.assertIn("would be applied", proc.stdout)
            self.assertIn("--- a/Downstream/Uses.lean", proc.stdout)
            self.assertIn("+example : 3 = 3 := Upstream.new_top", proc.stdout)
            self.assertEqual(scenario.uses_text(), before)  # nothing modified


if __name__ == "__main__":
    unittest.main()
