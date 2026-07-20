import json
import tempfile
import unittest
from pathlib import Path

from churnbot.config import ConfigError, load_config
from churnbot.diagnostics import BuildOutput, Diagnostic
from churnbot.edits import Edit
from churnbot.fixers import Proposal
from churnbot.repair import RepairOutcome, Round
from churnbot.report import render_json, render_markdown, summary_line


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
                         ["deprecations", "unused-simp-args"])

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

    def test_json_is_valid_and_complete(self):
        payload = json.loads(render_json(self.root, self.outcome))
        self.assertFalse(payload["green"])
        self.assertEqual(len(payload["fixes"]), 1)
        self.assertEqual(payload["fixes"][0]["path"], "A.lean")
        self.assertEqual(len(payload["needs_human"]), 1)
        self.assertEqual(len(payload["other_diagnostics"]), 1)
        self.assertIn("A.lean", payload["diffs"])


if __name__ == "__main__":
    unittest.main()
