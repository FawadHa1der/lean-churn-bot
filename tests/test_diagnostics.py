"""Parser tests against verbatim `lake build` outputs (tests/fixtures/*.txt).

The fixtures were captured from a real Lean v4.32.0 toolchain; nothing in
them is hand-typed. If a future toolchain changes the output grammar, add a
new fixture rather than editing these.
"""

import unittest
from pathlib import Path

from churnbot.diagnostics import Category, parse_lake_output

FIXTURES = Path(__file__).parent / "fixtures"


def load(name: str, exit_code: int):
    return parse_lake_output((FIXTURES / name).read_text(encoding="utf-8"), exit_code)


class TestGreenBuilds(unittest.TestCase):
    def test_green_build_has_no_diagnostics(self):
        out = load("green.txt", 0)
        self.assertTrue(out.ok)
        self.assertEqual(out.diagnostics, [])

    def test_green_build_with_deprecation_warnings(self):
        out = load("deprecations_only_green.txt", 0)
        self.assertTrue(out.ok)
        self.assertEqual(len(out.warnings), 2)
        self.assertEqual(out.errors, [])
        first = out.warnings[0]
        self.assertEqual(first.path, "LakeProbe/B.lean")
        self.assertEqual((first.line, first.col), (4, 47))
        self.assertIs(first.category, Category.DEPRECATION)
        self.assertEqual(first.deprecation_names(), ("oldName", "newName"))


class TestFailingBuilds(unittest.TestCase):
    def test_deprecation_and_multiline_type_error(self):
        out = load("deprecation_and_type_error.txt", 1)
        self.assertFalse(out.ok)
        self.assertEqual(len(out.warnings), 1)
        self.assertEqual(len(out.errors), 1)

        err = out.errors[0]
        self.assertEqual(err.message, "Type mismatch")
        self.assertEqual((err.path, err.line, err.col), ("LakeProbe/B.lean", 6, 2))
        # multi-line body captured verbatim, trace block excluded
        self.assertIn("has type", err.full_message)
        self.assertIn("Nat → Nat", err.full_message)
        self.assertNotIn("LEAN_PATH", err.full_message)
        self.assertIs(err.category, Category.OTHER)

        # `error: Lean exited with code 1` and `error: build failed` are
        # build-level, not file diagnostics
        non_file = [d for d in out.diagnostics if not d.is_file_diagnostic]
        self.assertTrue(all("lean" in d.message.lower() or "build" in d.message.lower()
                            for d in non_file))

    def test_unknown_identifiers_and_unused_simp_args(self):
        out = load("simp_and_unknown.txt", 1)
        unknown = [d for d in out.diagnostics
                   if d.category is Category.UNKNOWN_IDENTIFIER]
        self.assertEqual({d.unknown_identifier_name() for d in unknown},
                         {"unknownThing", "gonzoLemma"})

        unused = [d for d in out.diagnostics
                  if d.category is Category.UNUSED_SIMP_ARG]
        self.assertEqual(len(unused), 2)
        # the Hint/Note continuation lines (with combining-char strikethrough)
        # belong to the warning's body, not to separate diagnostics
        self.assertTrue(any("Hint" in d.full_message for d in unused))
        # position points at the argument inside the list
        self.assertIn((5, 33), [(d.line, d.col) for d in unused])

    def test_bad_import(self):
        out = load("bad_import.txt", 1)
        bad = [d for d in out.diagnostics if d.category is Category.BAD_IMPORT]
        self.assertGreaterEqual(len(bad), 1)
        d = bad[0]
        self.assertIsNone(d.line)          # bad imports carry no line:col
        self.assertTrue(d.is_file_diagnostic)
        self.assertFalse(d.has_position)


class TestGrammarDetails(unittest.TestCase):
    def test_older_deprecation_format(self):
        out = parse_lake_output(
            "warning: A/B.lean:3:19: `foo` has been deprecated, use `bar` instead\n", 0)
        self.assertEqual(out.warnings[0].deprecation_names(), ("foo", "bar"))

    def test_deprecation_without_backticks(self):
        out = parse_lake_output(
            "warning: A/B.lean:3:19: foo has been deprecated\n", 0)
        self.assertEqual(out.warnings[0].deprecation_names(), ("foo", None))

    def test_custom_deprecation_message_yields_no_replacement(self):
        out = parse_lake_output(
            "warning: A/B.lean:3:19: `foo` has been deprecated: "
            "use something else entirely\n", 0)
        self.assertEqual(out.warnings[0].deprecation_names(), ("foo", None))

    def test_custom_message_matching_use_instead_shape_is_extracted(self):
        out = parse_lake_output(
            "warning: A/B.lean:1:0: `foo` has been deprecated: "
            "Use `Bar.baz` instead\n", 0)
        self.assertEqual(out.warnings[0].deprecation_names(), ("foo", "Bar.baz"))

    def test_error_kind_tag_is_captured(self):
        out = parse_lake_output(
            "error(lean.unknownIdentifier): A/B.lean:2:4: "
            "Unknown identifier `x`\n", 1)
        self.assertEqual(out.errors[0].kind, "lean.unknownIdentifier")
        self.assertEqual(out.errors[0].unknown_identifier_name(), "x")

    def test_dot_slash_path_prefix_is_stripped(self):
        out = parse_lake_output("error: ./A/B.lean:2:4: boom\n", 1)
        self.assertEqual(out.errors[0].path, "A/B.lean")

    def test_ansi_codes_are_stripped(self):
        out = parse_lake_output(
            "\x1b[31merror\x1b[0m: A/B.lean:2:4: boom\n", 1)
        self.assertEqual(len(out.errors), 1)

    def test_replayed_duplicate_diagnostics_are_deduplicated(self):
        text = ("warning: A/B.lean:4:47: `old` has been deprecated: "
                "Use `new` instead\n") * 2
        out = parse_lake_output(text, 0)
        self.assertEqual(len(out.warnings), 1)

    def test_windows_style_message_with_colon_in_text(self):
        out = parse_lake_output(
            "error: A/B.lean:6:2: Type mismatch: this: that\n", 1)
        self.assertEqual(out.errors[0].message, "Type mismatch: this: that")


if __name__ == "__main__":
    unittest.main()
