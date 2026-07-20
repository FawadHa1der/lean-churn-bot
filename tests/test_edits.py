import tempfile
import unittest
from pathlib import Path

from churnbot.edits import (Edit, apply_edits, ident_at, read_text_exact,
                            write_text_exact)


def mk(path, line, s, e, repl):
    return Edit(path, line, s, e, repl, description="test")


class TestIdentAt(unittest.TestCase):
    def test_simple(self):
        self.assertEqual(ident_at("example : 1 = 1 := oldName", 19), "oldName")

    def test_stops_at_delimiters(self):
        self.assertEqual(ident_at("simp only [foo.bar, baz]", 11), "foo.bar")
        self.assertEqual(ident_at("simp only [foo]", 11), "foo")
        self.assertEqual(ident_at("exact (foo)", 7), "foo")

    def test_unicode_and_primes(self):
        self.assertEqual(ident_at("have hé := foo'", 5), "hé")
        self.assertEqual(ident_at("have hé := foo'", 11), "foo'")
        self.assertEqual(ident_at("exact Nat.add_comm₂ x", 6), "Nat.add_comm₂")

    def test_empty_at_non_ident(self):
        self.assertEqual(ident_at("a + b", 2), "")


class TestApplyEdits(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.addCleanup(self.tmp.cleanup)

    def write(self, rel, text):
        p = self.root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")
        return p

    def test_single_replacement(self):
        p = self.write("A.lean", "example : 1 = 1 := oldName\n")
        res = apply_edits(self.root, [mk("A.lean", 1, 19, 26, "newName")])
        self.assertEqual(len(res.applied), 1)
        self.assertEqual(p.read_text(), "example : 1 = 1 := newName\n")

    def test_multiple_edits_same_line_do_not_shift(self):
        p = self.write("A.lean", "example := foo ∘ foo\n")
        res = apply_edits(self.root, [
            mk("A.lean", 1, 11, 14, "barbar"),
            mk("A.lean", 1, 17, 20, "barbar"),
        ])
        self.assertEqual(len(res.applied), 2)
        self.assertEqual(p.read_text(), "example := barbar ∘ barbar\n")

    def test_multiple_lines_bottom_up(self):
        p = self.write("A.lean", "a foo\nb foo\nc foo\n")
        res = apply_edits(self.root, [
            mk("A.lean", 1, 2, 5, "x"),
            mk("A.lean", 3, 2, 5, "zzz"),
        ])
        self.assertEqual(len(res.applied), 2)
        self.assertEqual(p.read_text(), "a x\nb foo\nc zzz\n")

    def test_unicode_codepoint_columns(self):
        # 'é' must count as one column, matching Lean's positions
        p = self.write("A.lean", "  have hé : 1 = 1 := oldName\n")
        res = apply_edits(self.root, [mk("A.lean", 1, 21, 28, "newName")])
        self.assertEqual(len(res.applied), 1)
        self.assertEqual(p.read_text(), "  have hé : 1 = 1 := newName\n")

    def test_overlapping_edits_rejected(self):
        self.write("A.lean", "example := foobar\n")
        res = apply_edits(self.root, [
            mk("A.lean", 1, 11, 17, "x"),
            mk("A.lean", 1, 14, 17, "y"),
        ])
        self.assertEqual(len(res.applied), 1)
        self.assertEqual(len(res.rejected), 1)
        self.assertIn("overlap", res.rejected[0][1])

    def test_identical_duplicate_edits_are_deduplicated(self):
        p = self.write("A.lean", "example := foo\n")
        e = mk("A.lean", 1, 11, 14, "bar")
        res = apply_edits(self.root, [e, e])
        self.assertEqual(len(res.applied), 1)
        self.assertEqual(p.read_text(), "example := bar\n")

    def test_out_of_range_rejected(self):
        self.write("A.lean", "short\n")
        res = apply_edits(self.root, [
            mk("A.lean", 99, 0, 1, "x"),
            mk("A.lean", 1, 0, 999, "x"),
        ])
        self.assertEqual(res.applied, [])
        self.assertEqual(len(res.rejected), 2)

    def test_missing_file_rejected(self):
        res = apply_edits(self.root, [mk("Nope.lean", 1, 0, 1, "x")])
        self.assertEqual(res.applied, [])
        self.assertIn("cannot read", res.rejected[0][1])

    def test_crlf_line_endings_preserved(self):
        p = self.root / "A.lean"
        write_text_exact(p, "example := foo\r\nrest\r\n")
        res = apply_edits(self.root, [mk("A.lean", 1, 11, 14, "bar")])
        self.assertEqual(len(res.applied), 1)
        self.assertEqual(read_text_exact(p), "example := bar\r\nrest\r\n")

    def test_no_trailing_newline_preserved(self):
        p = self.write("A.lean", "example := foo")
        apply_edits(self.root, [mk("A.lean", 1, 11, 14, "bar")])
        self.assertEqual(p.read_text(), "example := bar")


if __name__ == "__main__":
    unittest.main()
