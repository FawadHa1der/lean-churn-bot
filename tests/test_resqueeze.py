"""Unit tests for the engine-backed fixers, driven by a fake engine."""

import tempfile
import unittest
from pathlib import Path

from churnbot.diagnostics import BuildOutput, Diagnostic
from churnbot.engine import EngineError
from churnbot.fixers.resqueeze import RecoverExactFixer, ResqueezeFixer


def info(line, col, data):
    lines = data.splitlines()
    return Diagnostic("info", path="A.lean", line=line, col=col,
                      message=lines[0], body=lines[1:])


def err(line, col, msg):
    return Diagnostic("error", path="A.lean", line=line, col=col, message=msg)


class FakeEngine:
    """Returns canned diagnostics per probe; records what was probed."""

    name = "fake"

    def __init__(self, responses):
        self.responses = list(responses)   # one BuildOutput per probe call
        self.probes: list[str] = []

    def probe(self, rel_path, modified_text):
        self.probes.append(modified_text)
        if not self.responses:
            raise AssertionError("unexpected extra probe")
        resp = self.responses.pop(0)
        if isinstance(resp, Exception):
            raise resp
        return resp

    def close(self):
        pass


def out(*diags):
    return BuildOutput(exit_code=0, diagnostics=list(diags), raw="")


class FixerCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def write(self, text):
        (self.root / "A.lean").write_text(text, encoding="utf-8")


class TestResqueezeLocate(FixerCase):
    def no_progress(self, line, col):
        return err(line, col, "`simp` made no progress")

    def unsolved(self, line, col):
        return err(line, col, "unsolved goals\nn : Nat\n⊢ n + 0 = n")

    def test_no_progress_direct_hit(self):
        self.write("example : x := by\n  simp only [gone]\n")
        engine = FakeEngine([out(info(2, 2, "Try this:\n  [apply] simp only [Nat.add_zero]"))])
        prop = ResqueezeFixer(engine).propose(self.no_progress(2, 2), self.root)
        self.assertTrue(prop.fixable)
        e = prop.edits[0]
        self.assertEqual((e.line, e.col_start, e.col_end), (2, 2, 18))
        self.assertEqual(e.replacement, "simp only [Nat.add_zero]")
        # the probe text replaced the whole call with the query tactic
        self.assertIn("simp?", engine.probes[0])
        self.assertNotIn("[gone]", engine.probes[0].splitlines()[1])

    def test_unsolved_goals_inline_by(self):
        self.write("example : x := by simp only [old]\n")
        engine = FakeEngine([out(info(1, 18, "Try this:\n  [apply] simp only [new]"))])
        prop = ResqueezeFixer(engine).propose(self.unsolved(1, 15), self.root)
        self.assertTrue(prop.fixable)
        self.assertEqual(prop.edits[0].replacement, "simp only [new]")

    def test_unsolved_goals_block_single_simp(self):
        self.write("example : x := by\n  intro h\n  simp only [old]\n")
        engine = FakeEngine([out(info(3, 2, "Try this:\n  [apply] simp only [new]"))])
        prop = ResqueezeFixer(engine).propose(self.unsolved(1, 15), self.root)
        self.assertTrue(prop.fixable)
        self.assertEqual(prop.edits[0].line, 3)

    def test_unsolved_goals_block_two_simps_is_skipped(self):
        self.write("example : x := by\n  simp only [a]\n  simp only [b]\n")
        prop = ResqueezeFixer(FakeEngine([])).propose(self.unsolved(1, 15), self.root)
        self.assertFalse(prop.fixable)
        self.assertIn("uniquely locate", prop.skip_reason)

    def test_multiline_simp_list_is_skipped(self):
        self.write("example : x := by\n  simp only [a,\n    b]\n")
        prop = ResqueezeFixer(FakeEngine([])).propose(self.no_progress(2, 2), self.root)
        self.assertFalse(prop.fixable)

    def test_at_clause_preserved_in_probe_and_replacement(self):
        self.write("example (h : x) : y := by\n  simp only [old] at h\n  exact h\n")
        engine = FakeEngine([out(info(2, 2, "Try this:\n  [apply] simp only [new] at h"))])
        prop = ResqueezeFixer(engine).propose(self.no_progress(2, 2), self.root)
        self.assertTrue(prop.fixable)
        self.assertEqual(prop.edits[0].replacement, "simp only [new] at h")
        self.assertIn("simp? at h", engine.probes[0])

    def test_no_engine_skips(self):
        self.write("example : x := by\n  simp only [a]\n")
        prop = ResqueezeFixer(None).propose(self.no_progress(2, 2), self.root)
        self.assertFalse(prop.fixable)
        self.assertIn("no suggestion engine", prop.skip_reason)


class TestResqueezeProbeLadder(FixerCase):
    def test_falls_back_to_surviving_args_attempt(self):
        self.write("example : x := by\n  simp only [Custom.lemma, gone]\n")
        engine = FakeEngine([
            out(err(2, 2, "`simp` made no progress")),          # bare simp? fails
            out(info(2, 2, "Try this:\n  [apply] simp only [Custom.lemma]")),
        ])
        prop = ResqueezeFixer(engine).propose(
            err(2, 2, "`simp` made no progress"), self.root)
        self.assertTrue(prop.fixable)
        self.assertEqual(len(engine.probes), 2)
        self.assertIn("simp? [Custom.lemma, gone]", engine.probes[1])

    def test_both_attempts_failing_reports_for_humans(self):
        self.write("example : x := by\n  simp only [a]\n")
        engine = FakeEngine([out(err(2, 2, "`simp` made no progress"))] * 2)
        prop = ResqueezeFixer(engine).propose(
            err(2, 2, "`simp` made no progress"), self.root)
        self.assertFalse(prop.fixable)
        self.assertIn("needs a human", prop.skip_reason)

    def test_engine_error_reported(self):
        self.write("example : x := by\n  simp only [a]\n")
        engine = FakeEngine([EngineError("kaboom")])
        prop = ResqueezeFixer(engine).propose(
            err(2, 2, "`simp` made no progress"), self.root)
        self.assertFalse(prop.fixable)
        self.assertIn("kaboom", prop.skip_reason)

    def test_partial_suggestion_with_remaining_error_not_applied(self):
        # probe returns a Try this AND an error at the same line -> reject
        self.write("example : x := by\n  simp only [a]\n")
        engine = FakeEngine([
            out(info(2, 2, "Try this:\n  [apply] simp only [b]"),
                err(2, 2, "unsolved goals\n⊢ x")),
        ] * 2)
        prop = ResqueezeFixer(engine).propose(
            err(2, 2, "`simp` made no progress"), self.root)
        self.assertFalse(prop.fixable)


class TestRecoverExact(FixerCase):
    def unknown(self, line, col, name):
        return err(line, col, f"Unknown identifier `{name}`")

    def test_whole_rhs_recovery(self):
        self.write("example : 5 = 5 := Upstream.gone\n")
        engine = FakeEngine([out(info(1, 22, "Try this:\n  [apply] exact rfl"))])
        prop = RecoverExactFixer(engine).propose(
            self.unknown(1, 19, "Upstream.gone"), self.root)
        self.assertTrue(prop.fixable)
        e = prop.edits[0]
        self.assertEqual(e.replacement, "rfl")
        self.assertIn("by exact?", engine.probes[0])
        self.assertIn("review", e.description)

    def test_not_whole_rhs_is_skipped(self):
        self.write("example : 5 = 5 := congrArg id Upstream.gone\n")
        prop = RecoverExactFixer(FakeEngine([])).propose(
            self.unknown(1, 31, "Upstream.gone"), self.root)
        self.assertFalse(prop.fixable)
        self.assertIn("entire", prop.skip_reason)

    def test_library_search_failure_is_reported(self):
        self.write("example : P := Upstream.gone\n")
        engine = FakeEngine([out(err(1, 15, "`exact?` could not close the goal"))])
        prop = RecoverExactFixer(engine).propose(
            self.unknown(1, 15, "Upstream.gone"), self.root)
        self.assertFalse(prop.fixable)
        self.assertIn("found no", prop.skip_reason)

    def test_non_exact_suggestion_ignored(self):
        self.write("example : P := Upstream.gone\n")
        engine = FakeEngine([out(info(1, 18, "Try this:\n  [apply] simp"))])
        prop = RecoverExactFixer(engine).propose(
            self.unknown(1, 15, "Upstream.gone"), self.root)
        self.assertFalse(prop.fixable)

    def test_no_engine_skips(self):
        self.write("example : P := Upstream.gone\n")
        prop = RecoverExactFixer(None).propose(
            self.unknown(1, 15, "Upstream.gone"), self.root)
        self.assertFalse(prop.fixable)


if __name__ == "__main__":
    unittest.main()
