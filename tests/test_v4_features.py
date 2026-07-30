"""Unit tests for v0.4: the import-renames fixer, tactic-position exact?
recovery, and the upstream-changelog section of the report."""

import subprocess
import tempfile
import unittest
from pathlib import Path

from churnbot.config import Config, ConfigError, load_config
from churnbot.diagnostics import BuildOutput, Diagnostic
from churnbot.edits import apply_edits
from churnbot.fixers import create_fixers
from churnbot.fixers.imports import ImportRenameFixer
from churnbot.fixers.resqueeze import RecoverExactFixer
from churnbot.blame import commit_log
from churnbot.report import render_markdown

from tests.test_resqueeze import FakeEngine, err, info, out


def bad_import(path, module):
    return Diagnostic("error", path=path, line=None, col=None,
                      message=f"bad import '{module}'")


class FixtureCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def write(self, rel, text):
        p = self.root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")
        return p


class TestImportRenameFixer(FixtureCase):
    def fixer(self, renames):
        return ImportRenameFixer(renames)

    def test_mapped_import_is_rewritten(self):
        p = self.write("A.lean", "import Upstream.Extra\nimport Other\n")
        prop = self.fixer({"Upstream.Extra": "Upstream.Better"}).propose(
            bad_import("A.lean", "Upstream.Extra"), self.root)
        self.assertTrue(prop.fixable)
        apply_edits(self.root, prop.edits)
        self.assertEqual(p.read_text(encoding="utf-8"),
                         "import Upstream.Better\nimport Other\n")

    def test_import_with_trailing_comment(self):
        p = self.write("A.lean", "import Upstream.Extra  -- for notation\n")
        prop = self.fixer({"Upstream.Extra": "Upstream.Better"}).propose(
            bad_import("A.lean", "Upstream.Extra"), self.root)
        self.assertTrue(prop.fixable)
        apply_edits(self.root, prop.edits)
        self.assertIn("import Upstream.Better  -- for notation",
                      p.read_text(encoding="utf-8"))

    def test_unmapped_module_skips_with_config_hint(self):
        self.write("A.lean", "import Upstream.Extra\n")
        prop = self.fixer({}).propose(
            bad_import("A.lean", "Upstream.Extra"), self.root)
        self.assertFalse(prop.fixable)
        self.assertIn("[churnbot.module_renames]", prop.skip_reason)
        self.assertIn('"Upstream.Extra"', prop.skip_reason)

    def test_cascade_bad_import_of_existing_module_is_skipped(self):
        # Downstream.lean reports `bad import 'Downstream.Uses'` only because
        # Uses.lean itself is broken — Uses is not in the map, so skip.
        self.write("Downstream.lean", "import Downstream.Uses\n")
        prop = self.fixer({"Upstream.Extra": "Upstream.Better"}).propose(
            bad_import("Downstream.lean", "Downstream.Uses"), self.root)
        self.assertFalse(prop.fixable)

    def test_module_not_actually_imported_is_skipped(self):
        self.write("A.lean", "-- no imports here\n")
        prop = self.fixer({"Upstream.Extra": "X"}).propose(
            bad_import("A.lean", "Upstream.Extra"), self.root)
        self.assertFalse(prop.fixable)
        self.assertIn("could not find", prop.skip_reason)

    def test_partial_name_is_not_rewritten(self):
        # `Upstream.ExtraStuff` must not match a rename of `Upstream.Extra`
        p = self.write("A.lean",
                       "import Upstream.ExtraStuff\nimport Upstream.Extra\n")
        prop = self.fixer({"Upstream.Extra": "Upstream.Better"}).propose(
            bad_import("A.lean", "Upstream.Extra"), self.root)
        apply_edits(self.root, prop.edits)
        text = p.read_text(encoding="utf-8")
        self.assertIn("import Upstream.ExtraStuff", text)
        self.assertIn("import Upstream.Better", text)

    def test_enabled_in_every_mode_and_wired_through_config(self):
        for mode in ("conservative", "standard", "aggressive"):
            cfg = Config(mode=mode,
                         module_renames={"A.B": "A.C"})
            self.assertIn("import-renames", cfg.enabled_fixers)
            fixers = create_fixers(cfg.enabled_fixers, None, cfg)
            fixer = next(f for f in fixers if f.name == "import-renames")
            self.assertEqual(fixer.renames, {"A.B": "A.C"})


class TestModuleRenamesConfig(FixtureCase):
    def load(self, toml_text):
        (self.root / "churnbot.toml").write_text(toml_text, encoding="utf-8")
        return load_config(self.root)

    def test_parse_table(self):
        cfg = self.load('[churnbot.module_renames]\n'
                        '"Mathlib.Old" = "Mathlib.New"\n')
        self.assertEqual(cfg.module_renames, {"Mathlib.Old": "Mathlib.New"})

    def test_invalid_value_rejected(self):
        with self.assertRaises(ConfigError):
            self.load('[churnbot.module_renames]\n"Mathlib.Old" = 3\n')

    def test_non_module_name_rejected(self):
        with self.assertRaises(ConfigError):
            self.load('[churnbot.module_renames]\n"has spaces" = "X"\n')


class TestTacticExactRecovery(FixtureCase):
    def unknown(self, line, col, name):
        return err(line, col, f"Unknown identifier `{name}`")

    def test_whole_exact_tactic_recovered_in_tactic_form(self):
        self.write("A.lean", "example : 5 = 5 := by\n  exact Upstream.gone\n")
        engine = FakeEngine([out(info(2, 2, "Try this:\n  [apply] exact rfl"))])
        prop = RecoverExactFixer(engine).propose(
            self.unknown(2, 8, "Upstream.gone"), self.root)
        self.assertTrue(prop.fixable)
        e = prop.edits[0]
        self.assertEqual((e.line, e.col_start), (2, 2))   # whole tactic span
        self.assertEqual(e.replacement, "exact rfl")      # stays a tactic
        self.assertIn("exact?", engine.probes[0])
        self.assertNotIn("by exact?", engine.probes[0].splitlines()[1])

    def test_exact_with_arguments_is_not_touched(self):
        self.write("A.lean", "example : P := by\n  exact congr Upstream.gone h\n")
        prop = RecoverExactFixer(FakeEngine([])).propose(
            self.unknown(2, 14, "Upstream.gone"), self.root)
        self.assertFalse(prop.fixable)

    def test_term_rhs_path_unchanged(self):
        self.write("A.lean", "example : 5 = 5 := Upstream.gone\n")
        engine = FakeEngine([out(info(1, 22, "Try this:\n  [apply] exact rfl"))])
        prop = RecoverExactFixer(engine).propose(
            self.unknown(1, 19, "Upstream.gone"), self.root)
        self.assertTrue(prop.fixable)
        self.assertEqual(prop.edits[0].replacement, "rfl")   # term form


class TestUpstreamChangelog(FixtureCase):
    def make_pkg_history(self, n):
        pkg = self.root / ".lake" / "packages" / "upstream"
        pkg.mkdir(parents=True)

        def git(*args):
            return subprocess.run(
                ["git", "-C", str(pkg), "-c", "user.name=t",
                 "-c", "user.email=t@t", "-c", "commit.gpgsign=false", *args],
                check=True, capture_output=True, text=True).stdout.strip()

        git("init", "-b", "main")
        revs = []
        for i in range(n):
            (pkg / "f.txt").write_text(str(i), encoding="utf-8")
            git("add", "-A")
            git("commit", "-m", f"commit {i}")
            revs.append(git("rev-parse", "HEAD"))
        return revs

    def test_log_lines_newest_first(self):
        revs = self.make_pkg_history(4)
        lines = commit_log(self.root, "upstream", revs[0], revs[3])
        self.assertEqual(len(lines), 3)
        self.assertIn("commit 3", lines[0])
        self.assertIn("commit 1", lines[-1])

    def test_cap_appends_ellipsis(self):
        revs = self.make_pkg_history(6)
        lines = commit_log(self.root, "upstream", revs[0], revs[5], cap=2)
        self.assertEqual(len(lines), 3)
        self.assertIn("and 3 more commits", lines[-1])

    def test_missing_package_is_silent(self):
        self.assertEqual(commit_log(self.root, "nope", "a", "b"), [])

    def test_report_renders_commit_details_and_hides_internals(self):
        from tests.test_config_and_report import make_outcome
        outcome = make_outcome(self.root)
        md = render_markdown(self.root, outcome, bump_info={
            "dependency": "upstream", "revision": "`aaa` → `bbb`",
            "old_rev": "aaa" * 10, "new_rev": "bbb" * 10,
            "_commits": ["abc1234 commit 2", "def5678 commit 1"],
        })
        self.assertIn("2 upstream commit(s) in this bump", md)
        self.assertIn("abc1234 commit 2", md)
        self.assertNotIn("aaa" * 10, md)      # raw revs are internal


if __name__ == "__main__":
    unittest.main()
