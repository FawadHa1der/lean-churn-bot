import json
import tempfile
import unittest
from pathlib import Path

from churnbot.config import ConfigError, load_config
from churnbot.diagnostics import BuildOutput, Diagnostic
from churnbot.edits import Edit
from churnbot.fixers import Proposal
from churnbot.repair import RepairOutcome, Round
from churnbot.report import (GITHUB_BODY_LIMIT, PR_BODY_TARGET, render_json,
                             render_markdown, render_pr_body, summary_line)


class TestConfig(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.addCleanup(self.tmp.cleanup)

    def load(self, toml_text):
        (self.root / "churnbot.toml").write_text(toml_text, encoding="utf-8")
        return load_config(self.root)

    def test_defaults_without_file(self):
        cfg = load_config(self.root)
        self.assertEqual(cfg.dependency, "mathlib")
        self.assertEqual(cfg.mode, "standard")
        self.assertEqual(cfg.effective_cache_command(), "lake exe cache get")

    def test_full_file(self):
        cfg = self.load("""
[churnbot]
dependency = "batteries"
mode = "conservative"
max_rounds = 3
cache_command = ""
exclude = ["Wip/"]
[churnbot.fixers]
unused-simp-args = true
""")
        self.assertEqual(cfg.dependency, "batteries")
        self.assertIsNone(cfg.effective_cache_command())  # "" disables
        self.assertTrue(cfg.is_excluded("Wip/File.lean"))
        self.assertFalse(cfg.is_excluded("WipFile.lean"))
        self.assertEqual(sorted(cfg.enabled_fixers),
                         ["deprecations", "import-renames", "unused-simp-args"])

    def test_non_mathlib_dependency_has_no_default_cache(self):
        cfg = self.load('[churnbot]\ndependency = "batteries"\n')
        self.assertIsNone(cfg.effective_cache_command())

    def test_unknown_key_rejected(self):
        with self.assertRaises(ConfigError):
            self.load("[churnbot]\ntypo_key = 1\n")

    def test_unknown_mode_rejected(self):
        with self.assertRaises(ConfigError):
            self.load('[churnbot]\nmode = "yolo"\n')

    def test_unknown_fixer_rejected(self):
        with self.assertRaises(ConfigError):
            self.load("[churnbot.fixers]\nnot-a-fixer = true\n")

    def test_invalid_toml_rejected(self):
        with self.assertRaises(ConfigError):
            self.load("this is not toml [")


def make_outcome(root: Path) -> RepairOutcome:
    (root / "A.lean").write_text("example := newName\n", encoding="utf-8")
    edit = Edit("A.lean", 1, 11, 18, "newName", "`oldName` → `newName` (deprecated)")
    fixed_diag = Diagnostic("warning", path="A.lean", line=1, col=11,
                            message="`oldName` has been deprecated: Use `newName` instead")
    skipped_diag = Diagnostic("warning", path="B.lean", line=2, col=4,
                              message="`x` has been deprecated: see the migration guide")
    other_diag = Diagnostic("error", path="C.lean", line=9, col=0,
                            message="Type mismatch", body=["  foo", "has type", "  Nat"])
    round1 = Round(number=1,
                   build=BuildOutput(1, [fixed_diag, skipped_diag, other_diag], ""))
    round1.proposals = [
        Proposal("deprecations", fixed_diag, edits=[edit]),
        Proposal("deprecations", skipped_diag,
                 skip_reason="deprecation has a custom message with no "
                             "machine-readable replacement"),
    ]
    from churnbot.edits import ApplyResult
    round1.apply_result = ApplyResult(applied=[edit], rejected=[])
    final = BuildOutput(1, [skipped_diag, other_diag], "")
    return RepairOutcome(rounds=[round1], final_build=final,
                         snapshots={"A.lean": "example := oldName\n"},
                         stop_reason="no fixer can make further progress")


class TestReport(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.addCleanup(self.tmp.cleanup)
        self.outcome = make_outcome(self.root)

    def test_summary_line(self):
        line = summary_line(self.outcome)
        self.assertIn("STILL FAILING", line)
        self.assertIn("1 automatic fix(es)", line)

    def test_markdown_contains_the_essentials(self):
        md = render_markdown(self.root, self.outcome,
                             bump_info={"dependency": "mathlib"})
        self.assertIn("churnbot report", md)
        self.assertIn("build still failing", md)
        self.assertIn("| Automatic fixes | **1** |", md)
        self.assertIn("Needs human attention", md)
        self.assertIn("B.lean:2:4", md)
        self.assertIn("custom message", md)
        self.assertIn("```diff", md)
        self.assertIn("-example := oldName", md)
        self.assertIn("+example := newName", md)
        self.assertIn("C.lean:9:0", md)          # out-of-scope diagnostics listed
        self.assertIn("never inserts `sorry`", md)  # disclosure footer

    def test_pr_body_of_small_report_is_the_full_report(self):
        self.assertEqual(render_pr_body(self.root, self.outcome),
                         render_markdown(self.root, self.outcome))

    def test_json_is_valid_and_complete(self):
        payload = json.loads(render_json(self.root, self.outcome))
        self.assertFalse(payload["green"])
        self.assertEqual(len(payload["fixes"]), 1)
        self.assertEqual(payload["fixes"][0]["path"], "A.lean")
        self.assertEqual(len(payload["needs_human"]), 1)
        self.assertEqual(len(payload["other_diagnostics"]), 1)
        self.assertIn("A.lean", payload["diffs"])


def make_huge_outcome(root: Path, n_files=40, n_diags=300) -> RepairOutcome:
    """An outcome mimicking a mathlib-scale bump: tens of large diffs and
    hundreds of remaining diagnostics — far beyond the 64K PR-body limit."""
    snapshots = {}
    edits = []
    for i in range(n_files):
        path = f"Big/File{i:03}.lean"
        before = "".join(f"theorem t{j} : oldName{j} = oldName{j} := rfl\n"
                         for j in range(120))
        after = before.replace("oldName", "renamedToSomethingLonger")
        (root / path).parent.mkdir(parents=True, exist_ok=True)
        (root / path).write_text(after, encoding="utf-8")
        snapshots[path] = before
        edits.append(Edit(path, 1, 0, 7, "renamedToSomethingLonger",
                          f"rename in {path}"))
    diags = [Diagnostic("error", path=f"Big/File{i % n_files:03}.lean",
                        line=i + 1, col=0, message="Type mismatch",
                        body=[f"  very long goal state line {i} " + "x" * 200])
             for i in range(n_diags)]
    round1 = Round(number=1, build=BuildOutput(1, diags, ""))
    round1.proposals = []
    from churnbot.edits import ApplyResult
    round1.apply_result = ApplyResult(applied=edits, rejected=[])
    return RepairOutcome(rounds=[round1],
                         final_build=BuildOutput(1, diags, ""),
                         snapshots=snapshots, stop_reason="test")


class TestPrBodyLimit(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.addCleanup(self.tmp.cleanup)

    def test_full_report_exceeds_limit_but_pr_body_never_does(self):
        outcome = make_huge_outcome(self.root)
        full = render_markdown(self.root, outcome)
        self.assertGreater(len(full), GITHUB_BODY_LIMIT)   # the problem is real
        body = render_pr_body(self.root, outcome)
        self.assertLessEqual(len(body), PR_BODY_TARGET)
        self.assertLess(len(body), GITHUB_BODY_LIMIT)
        # degraded gracefully, not gutted: summary + omission markers remain
        self.assertIn("### Summary", body)
        self.assertIn("diff omitted for size", body)

    def test_moderate_report_keeps_small_diffs_drops_large(self):
        outcome = make_huge_outcome(self.root, n_files=12, n_diags=10)
        body = render_pr_body(self.root, outcome)
        self.assertLessEqual(len(body), PR_BODY_TARGET)
        self.assertIn("```diff", body)                     # some diffs survive

    def test_pathological_single_messages_are_capped(self):
        outcome = make_huge_outcome(self.root, n_files=1, n_diags=3)
        outcome.final_build.diagnostics[0].body = ["y" * 300_000]
        body = render_pr_body(self.root, outcome)
        self.assertLessEqual(len(body), PR_BODY_TARGET)

    def test_hard_truncation_last_resort_still_bounded(self):
        outcome = make_huge_outcome(self.root, n_files=2, n_diags=2)
        # blow up a section the ladder can't cap: the stop reason
        outcome.stop_reason = "z" * 200_000
        body = render_pr_body(self.root, outcome)
        self.assertLessEqual(len(body), PR_BODY_TARGET)
        self.assertIn("truncated to fit", body)


if __name__ == "__main__":
    unittest.main()
