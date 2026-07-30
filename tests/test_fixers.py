import tempfile
import unittest
from pathlib import Path

from churnbot.diagnostics import Diagnostic
from churnbot.fixers import FIXER_FACTORIES
from churnbot.edits import apply_edits

ALL_FIXERS = {name: factory(None, None)
              for name, factory in FIXER_FACTORIES.items()}


def diag(sev, path, line, col, message, body=()):
    return Diagnostic(severity=sev, path=path, line=line, col=col,
                      message=message, body=list(body))


def deprecation(path, line, col, old, new):
    return diag("warning", path, line, col,
                f"`{old}` has been deprecated: Use `{new}` instead")


class FixerCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.addCleanup(self.tmp.cleanup)

    def write(self, rel, text):
        p = self.root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")
        return p

    def apply(self, proposal):
        return apply_edits(self.root, proposal.edits)


class TestDeprecationFixer(FixerCase):
    fixer = ALL_FIXERS["deprecations"]

    def test_exact_name_rewrite(self):
        p = self.write("A.lean", "example : 1 = 1 := oldName\n")
        prop = self.fixer.propose(
            deprecation("A.lean", 1, 19, "oldName", "newName"), self.root)
        self.assertTrue(prop.fixable)
        self.apply(prop)
        self.assertEqual(p.read_text(), "example : 1 = 1 := newName\n")

    def test_suffix_written_form_gets_fully_qualified_replacement(self):
        # `open Foo` in effect: source says `bar`, message names `Foo.bar`
        p = self.write("A.lean", "example := bar\n")
        prop = self.fixer.propose(
            deprecation("A.lean", 1, 11, "Foo.bar", "Foo.baz"), self.root)
        self.assertTrue(prop.fixable)
        self.apply(prop)
        self.assertEqual(p.read_text(), "example := Foo.baz\n")

    def test_root_prefixed_written_form(self):
        p = self.write("A.lean", "example := _root_.foo\n")
        prop = self.fixer.propose(
            deprecation("A.lean", 1, 11, "foo", "bar"), self.root)
        self.assertTrue(prop.fixable)
        self.apply(prop)
        self.assertEqual(p.read_text(), "example := _root_.bar\n")

    def test_dot_notation_is_skipped_not_mangled(self):
        # `h.symm` resolves to `Eq.symm`; the written token doesn't suffix-match
        self.write("A.lean", "example := h.symm\n")
        prop = self.fixer.propose(
            deprecation("A.lean", 1, 11, "Eq.symm", "Eq.symm'"), self.root)
        self.assertFalse(prop.fixable)
        self.assertIn("not safe to rewrite", prop.skip_reason)

    def test_custom_message_without_replacement_is_reported(self):
        self.write("A.lean", "example := foo\n")
        prop = self.fixer.propose(
            diag("warning", "A.lean", 1, 11,
                 "`foo` has been deprecated: use something else entirely"),
            self.root)
        self.assertFalse(prop.fixable)
        self.assertIn("custom message", prop.skip_reason)

    def test_stale_position_is_skipped(self):
        # position points at whitespace -> no identifier -> skip
        self.write("A.lean", "example := foo\n")
        prop = self.fixer.propose(
            deprecation("A.lean", 1, 10, "foo", "bar"), self.root)
        self.assertFalse(prop.fixable)

    def test_missing_file_is_skipped(self):
        prop = self.fixer.propose(
            deprecation("Gone.lean", 1, 0, "foo", "bar"), self.root)
        self.assertFalse(prop.fixable)

    def test_in_simp_list_rewrite(self):
        p = self.write("A.lean",
                       "example (n : Nat) : n + 0 = n := by simp only [oldName, Nat.add_zero]\n")
        prop = self.fixer.propose(
            deprecation("A.lean", 1, 47, "oldName", "newName"), self.root)
        self.assertTrue(prop.fixable)
        self.apply(prop)
        self.assertIn("simp only [newName, Nat.add_zero]", p.read_text())


class TestUnusedSimpArgFixer(FixerCase):
    fixer = ALL_FIXERS["unused-simp-args"]

    def unused(self, path, line, col, name):
        return diag("warning", path, line, col,
                    "This simp argument is unused:",
                    body=[f"  {name}", "", "Hint: Omit it from the simp argument list."])

    def test_remove_first_arg(self):
        p = self.write("A.lean",
                       "example (n : Nat) : n + 0 = n := by simp only [foo, Nat.add_zero]\n")
        prop = self.fixer.propose(self.unused("A.lean", 1, 47, "foo"), self.root)
        self.assertTrue(prop.fixable)
        self.apply(prop)
        self.assertIn("simp only [Nat.add_zero]", p.read_text())

    def test_remove_last_arg(self):
        p = self.write("A.lean",
                       "example : True := by simp only [foo, bar]\n")
        prop = self.fixer.propose(self.unused("A.lean", 1, 37, "bar"), self.root)
        self.assertTrue(prop.fixable)
        self.apply(prop)
        self.assertIn("simp only [foo]", p.read_text())

    def test_remove_middle_arg(self):
        p = self.write("A.lean",
                       "example : True := by simp only [a, b, c]\n")
        prop = self.fixer.propose(self.unused("A.lean", 1, 35, "b"), self.root)
        self.apply(prop)
        self.assertIn("simp only [a, c]", p.read_text())

    def test_remove_reversed_arrow_arg(self):
        p = self.write("A.lean",
                       "example : True := by simp only [← foo, bar]\n")
        prop = self.fixer.propose(self.unused("A.lean", 1, 34, "foo"), self.root)
        self.assertTrue(prop.fixable)
        self.apply(prop)
        self.assertIn("simp only [bar]", p.read_text())

    def test_sole_argument_is_skipped(self):
        self.write("A.lean", "example : True := by simp only [foo]\n")
        prop = self.fixer.propose(self.unused("A.lean", 1, 32, "foo"), self.root)
        self.assertFalse(prop.fixable)
        self.assertIn("only simp argument", prop.skip_reason)

    def test_not_in_simp_list_is_skipped(self):
        self.write("A.lean", "example : True := by rw [foo, bar]\n")
        prop = self.fixer.propose(self.unused("A.lean", 1, 25, "foo"), self.root)
        self.assertFalse(prop.fixable)

    def test_simp_with_config_parens(self):
        p = self.write("A.lean",
                       "example : True := by simp (config := {}) only [a, b]\n")
        prop = self.fixer.propose(self.unused("A.lean", 1, 47, "a"), self.root)
        self.assertTrue(prop.fixable)
        self.apply(prop)
        self.assertIn("only [b]", p.read_text())


class TestUnknownSimpLemmaFixer(FixerCase):
    fixer = ALL_FIXERS["unknown-simp-lemma"]

    def unknown(self, path, line, col, name):
        return diag("error", path, line, col, f"Unknown identifier `{name}`")

    def test_prune_unknown_lemma_from_simp_only(self):
        p = self.write("A.lean",
                       "example : 1 = 1 := by simp only [Nat.add_zero, gonzoLemma]\n")
        prop = self.fixer.propose(self.unknown("A.lean", 1, 47, "gonzoLemma"), self.root)
        self.assertTrue(prop.fixable)
        self.apply(prop)
        self.assertIn("simp only [Nat.add_zero]", p.read_text())

    def test_unknown_identifier_outside_simp_is_left_to_humans(self):
        self.write("A.lean", "example : 1 = 1 := unknownThing\n")
        prop = self.fixer.propose(self.unknown("A.lean", 1, 19, "unknownThing"), self.root)
        self.assertFalse(prop.fixable)
        self.assertIn("not inside", prop.skip_reason)

    def test_unknown_in_rw_is_left_to_humans(self):
        self.write("A.lean", "example : 1 = 1 := by rw [gone]\n")
        prop = self.fixer.propose(self.unknown("A.lean", 1, 26, "gone"), self.root)
        self.assertFalse(prop.fixable)

    def test_token_mismatch_is_skipped(self):
        self.write("A.lean", "example : True := by simp only [other]\n")
        prop = self.fixer.propose(self.unknown("A.lean", 1, 32, "gonzo"), self.root)
        self.assertFalse(prop.fixable)
        self.assertIn("does not match", prop.skip_reason)


if __name__ == "__main__":
    unittest.main()
