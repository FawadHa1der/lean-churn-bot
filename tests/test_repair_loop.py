"""Repair-loop behavior, driven by a deterministic fake compiler.

FakeLake recomputes diagnostics from current file contents on every build,
like the real toolchain would — so these tests exercise the loop's actual
control flow: multi-round convergence, fixed-point termination, the
regression guard, and the repeated-edit guard.
"""

import tempfile
import unittest
from pathlib import Path

from churnbot.config import Config
from churnbot.diagnostics import BuildOutput, Diagnostic
from churnbot.repair import run_repair


def find_all(text, needle):
    for lineno, line in enumerate(text.splitlines(), start=1):
        col = 0
        while (col := line.find(needle, col)) != -1:
            yield lineno, col
            col += len(needle)


class FakeLake:
    """Content-driven diagnostics:

    - token `oldOne`   -> deprecation warning, replacement `newOne`
    - token `oldTwo`   -> deprecation warning, replacement `newTwo`,
                          but only reported once `newOne` is present
                          (staged discovery, like errors masking later ones)
    - token `sticky`   -> deprecation warning whose replacement is `sticky`
                          itself (a pathological no-op suggestion)
    - token `trapOld`  -> deprecation warning, replacement `trapNew`
    - token `trapNew`  -> two hard errors (the "fix" makes things worse)
    - token `broken`   -> hard error (no fixer applies)
    Exit code 1 iff any errors.
    """

    def __init__(self, root: Path):
        self.root = root
        self.build_count = 0

    def build(self) -> BuildOutput:
        self.build_count += 1
        diags = []
        text_by_file = {
            p.relative_to(self.root).as_posix(): p.read_text(encoding="utf-8")
            for p in sorted(self.root.rglob("*.lean"))
        }
        all_text = "\n".join(text_by_file.values())

        def warn(path, line, col, old, new):
            diags.append(Diagnostic(
                severity="warning", path=path, line=line, col=col,
                message=f"`{old}` has been deprecated: Use `{new}` instead"))

        def err(path, line, col, msg):
            diags.append(Diagnostic(severity="error", path=path, line=line,
                                    col=col, message=msg))

        for path, text in text_by_file.items():
            for line, col in find_all(text, "oldOne"):
                warn(path, line, col, "oldOne", "newOne")
            if "newOne" in all_text:
                for line, col in find_all(text, "oldTwo"):
                    warn(path, line, col, "oldTwo", "newTwo")
            for line, col in find_all(text, "sticky"):
                warn(path, line, col, "sticky", "sticky")
            for line, col in find_all(text, "trapOld"):
                warn(path, line, col, "trapOld", "trapNew")
            for line, col in find_all(text, "trapNew"):
                err(path, line, col, "Type mismatch")
                err(path, line, col + 1, "Type mismatch, again")
            for line, col in find_all(text, "broken"):
                err(path, line, col, "Type mismatch")

        exit_code = 1 if any(d.severity == "error" for d in diags) else 0
        return BuildOutput(exit_code=exit_code, diagnostics=diags, raw="")


class RepairLoopCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.addCleanup(self.tmp.cleanup)
        self.lake = FakeLake(self.root)
        self.config = Config()

    def write(self, rel, text):
        p = self.root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")
        return p

    def repair(self, **kw):
        return run_repair(self.root, self.config, self.lake, **kw)


class TestConvergence(RepairLoopCase):
    def test_single_round_green(self):
        p = self.write("A.lean", "example := oldOne\n")
        outcome = self.repair()
        self.assertTrue(outcome.green)
        self.assertEqual(p.read_text(), "example := newOne\n")
        self.assertEqual(len(outcome.fixed_edits), 1)
        self.assertEqual(outcome.stop_reason,
                         "build is green and nothing is left to fix")

    def test_staged_discovery_needs_two_rounds(self):
        p = self.write("A.lean", "a := oldOne\nb := oldTwo\n")
        outcome = self.repair()
        self.assertTrue(outcome.green)
        self.assertEqual(p.read_text(), "a := newOne\nb := newTwo\n")
        # round 1 fixes oldOne, round 2 sees & fixes oldTwo, round 3 confirms
        self.assertEqual(len(outcome.fixed_edits), 2)
        self.assertGreaterEqual(len(outcome.rounds), 2)

    def test_multiple_files_and_occurrences(self):
        a = self.write("A.lean", "x := oldOne\ny := oldOne oldOne\n")
        b = self.write("B/C.lean", "z := oldOne\n")
        outcome = self.repair()
        self.assertTrue(outcome.green)
        self.assertNotIn("oldOne", a.read_text())
        self.assertNotIn("oldOne", b.read_text())
        self.assertEqual(len(outcome.fixed_edits), 4)

    def test_already_green_build_does_nothing(self):
        self.write("A.lean", "example := fine\n")
        outcome = self.repair()
        self.assertTrue(outcome.green)
        self.assertEqual(outcome.fixed_edits, [])
        self.assertEqual(self.lake.build_count, 1)


class TestGuards(RepairLoopCase):
    def test_regression_guard_reverts_and_stops(self):
        p = self.write("A.lean", "example := trapOld\n")
        outcome = self.repair()
        self.assertEqual(p.read_text(), "example := trapOld\n")  # reverted
        self.assertTrue(any(r.reverted for r in outcome.rounds))
        self.assertEqual(outcome.stop_reason,
                         "a repair round regressed the build and was reverted")
        self.assertEqual(outcome.fixed_edits, [])
        # the reverted proposal is surfaced for humans
        self.assertTrue(any("reverted" in (prop.skip_reason or "")
                            for r in outcome.rounds for prop in r.proposals))

    def test_noop_suggestion_terminates_via_seen_edits(self):
        self.write("A.lean", "example := sticky\n")
        outcome = self.repair()
        self.assertIn("left for humans", outcome.stop_reason)
        self.assertLessEqual(len(outcome.rounds), 3)
        self.assertTrue(any("already applied" in (prop.skip_reason or "")
                            for r in outcome.rounds for prop in r.proposals))

    def test_max_rounds_is_respected(self):
        self.config.max_rounds = 1
        self.write("A.lean", "a := oldOne\nb := oldTwo\n")
        outcome = self.repair()
        self.assertEqual(len(outcome.rounds), 1)

    def test_unfixable_error_reported_not_touched(self):
        p = self.write("A.lean", "example := broken\n")
        outcome = self.repair()
        self.assertFalse(outcome.green)
        self.assertEqual(p.read_text(), "example := broken\n")
        self.assertEqual(len(outcome.remaining_other), 1)

    def test_excluded_path_not_touched_but_reported(self):
        self.config.exclude = ["Vendored/"]
        p = self.write("Vendored/A.lean", "example := oldOne\n")
        outcome = self.repair()
        self.assertIn("oldOne", p.read_text())
        self.assertTrue(any("excluded" in (prop.skip_reason or "")
                            for prop in outcome.unfixed))


class TestDryRun(RepairLoopCase):
    def test_dry_run_changes_nothing_and_reports_proposals(self):
        p = self.write("A.lean", "example := oldOne\n")
        outcome = self.repair(dry_run=True)
        self.assertEqual(p.read_text(), "example := oldOne\n")
        self.assertEqual(outcome.fixed_edits, [])
        self.assertEqual(len(outcome.rounds), 1)
        self.assertTrue(outcome.rounds[0].proposals[0].fixable)
        self.assertEqual(self.lake.build_count, 1)


class TestModes(RepairLoopCase):
    def test_conservative_mode_skips_simp_pruning(self):
        self.config.mode = "conservative"
        self.assertEqual(self.config.enabled_fixers,
                         ["deprecations", "import-renames"])

    def test_standard_mode_includes_resqueeze_but_not_recovery(self):
        self.assertIn("resqueeze", self.config.enabled_fixers)
        self.assertNotIn("recover-exact", self.config.enabled_fixers)

    def test_aggressive_mode_adds_recovery(self):
        self.config.mode = "aggressive"
        self.assertIn("recover-exact", self.config.enabled_fixers)

    def test_fixer_override_disables_within_mode(self):
        self.config.fixer_overrides = {"unknown-simp-lemma": False,
                                       "resqueeze": False,
                                       "import-renames": False}
        self.assertEqual(sorted(self.config.enabled_fixers),
                         ["deprecations", "unused-simp-args"])


if __name__ == "__main__":
    unittest.main()
