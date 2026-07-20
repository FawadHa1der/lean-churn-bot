"""End-to-end tests for the v2 suggestion-engine layer, on a real toolchain.

The scenario upstream ships a v2 that breaks a downstream in ways v1
churnbot could only report:

* `combo_simp` deleted — it was the *sole* argument of a squeezed
  `simp only [...]` (v1's pruner refuses sole arguments);
* `strong_simp`'s *statement* drifts (same name, weaker equation) so the
  proof it used to close now leaves an unsolved goal;
* `at_lemma` deleted — used in a `simp only [...] at h`;
* `hard_gone` deleted — the whole right-hand side of a term proof.

Standard mode must repair the first three by re-squeezing through `simp?`
(both engines), and aggressive mode must additionally recover the term
proof via `exact?` — with the final `lake build` green in each case, and
byte-identical repairs from the oneshot and REPL engines.

The REPL binary comes from the normal acquisition cache
(~/.cache/churnbot or $CHURNBOT_CACHE_DIR); if it is missing, the first
REPL test builds it (slow once, cached after). Full clone→build acquisition
into a throwaway cache is exercised separately behind CHURNBOT_E2E_ACQUIRE=1.

Skipped automatically when `lake`/`git` are missing.
"""

import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from churnbot.cli import main as churnbot_main

HAVE_LAKE = shutil.which("lake") is not None and shutil.which("git") is not None
TOOLCHAIN = "leanprover/lean4:v4.32.0"   # matches ci.yml and the seeded cache

UPSTREAM_V1 = """\
namespace Upstream

theorem combo_simp (n : Nat) : n + 0 = n := Nat.add_zero n

theorem strong_simp (n : Nat) : (n + 0) * 1 = n := by
  rw [Nat.add_zero, Nat.mul_one]

theorem at_lemma (n : Nat) : n + 0 = n := Nat.add_zero n

theorem hard_gone : 5 = 5 := rfl

end Upstream
"""

UPSTREAM_V2 = """\
namespace Upstream

theorem strong_simp (n : Nat) : n * 1 = n := Nat.mul_one n

end Upstream
"""

DOWNSTREAM_USES = """\
import Upstream

example (n : Nat) : n + 0 = n := by
  simp only [Upstream.combo_simp]

example (n : Nat) : (n + 0) * 1 = n := by simp only [Upstream.strong_simp]

example (n : Nat) (h : n + 0 = 7) : n = 7 := by
  simp only [Upstream.at_lemma] at h
  exact h
"""

DOWNSTREAM_BROKEN = """\
import Upstream

example : 5 = 5 := Upstream.hard_gone
"""


def run(argv, cwd, check=True):
    proc = subprocess.run(argv, cwd=cwd, text=True, timeout=1800,
                          stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    if check and proc.returncode != 0:
        raise AssertionError(
            f"`{' '.join(map(str, argv))}` failed ({proc.returncode}):\n{proc.stdout}")
    return proc


def git(args, cwd):
    return run(["git", "-c", "user.name=e2e", "-c", "user.email=e2e@test",
                "-c", "commit.gpgsign=false", *args], cwd)


class ScenarioV2:
    def __init__(self, base: Path, with_broken_file: bool):
        self.base = base
        self.upstream = base / "upstream"
        self.downstream = base / "downstream"
        self._make_upstream()
        self._make_downstream(with_broken_file)

    def _make_upstream(self):
        u = self.upstream
        (u / "Upstream").mkdir(parents=True)
        (u / "lean-toolchain").write_text(TOOLCHAIN + "\n", encoding="utf-8")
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
        git(["commit", "-m", "v2"], self.upstream)

    def _make_downstream(self, with_broken_file: bool):
        d = self.downstream
        (d / "Downstream").mkdir(parents=True)
        (d / "lean-toolchain").write_text(TOOLCHAIN + "\n", encoding="utf-8")
        (d / "lakefile.toml").write_text(
            'name = "downstream"\ndefaultTargets = ["Downstream"]\n\n'
            '[[require]]\nname = "upstream"\n'
            f'git = "{self.upstream}"\nrev = "main"\n\n'
            '[[lean_lib]]\nname = "Downstream"\n', encoding="utf-8")
        (d / "churnbot.toml").write_text(
            '[churnbot]\ndependency = "upstream"\n', encoding="utf-8")
        imports = ["import Downstream.Uses"]
        (d / "Downstream" / "Uses.lean").write_text(DOWNSTREAM_USES, encoding="utf-8")
        if with_broken_file:
            imports.append("import Downstream.Broken")
            (d / "Downstream" / "Broken.lean").write_text(
                DOWNSTREAM_BROKEN, encoding="utf-8")
        (d / "Downstream.lean").write_text("\n".join(imports) + "\n", encoding="utf-8")
        run(["lake", "update"], d)
        run(["lake", "build"], d)          # v1 world must be green

    def churnbot(self, *extra):
        report = self.base / "report.md"
        code = churnbot_main([
            "run", "--dir", str(self.downstream), "--no-color",
            "--out", str(report), *extra,
        ])
        return code, (report.read_text(encoding="utf-8")
                      if report.exists() else "")

    def uses_text(self):
        return (self.downstream / "Downstream" / "Uses.lean").read_text(encoding="utf-8")


def assert_resqueezed(tc: unittest.TestCase, uses: str):
    tc.assertIn("simp only [Nat.add_zero]\n", uses)                # combo_simp case
    tc.assertIn("by simp only [Nat.add_zero, Nat.mul_one]", uses)  # drifted statement
    tc.assertIn("simp only [Nat.add_zero] at h", uses)             # at-clause case
    tc.assertNotIn("combo_simp", uses)
    tc.assertNotIn("at_lemma", uses)
    tc.assertNotIn("strong_simp", uses)


@unittest.skipUnless(HAVE_LAKE, "requires lake and git on PATH")
class TestResqueezeBothEngines(unittest.TestCase):
    """Standard mode repairs all three simp breakages to green — with the
    one-shot engine and the REPL engine producing identical repairs."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        base = Path(cls.tmp.name)
        cls.results = {}
        for engine in ("oneshot", "repl"):
            scenario = ScenarioV2(base / engine, with_broken_file=False)
            scenario.upstream_to_v2()
            code, report = scenario.churnbot("--engine", engine)
            cls.results[engine] = (code, report, scenario)

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def test_oneshot_engine_repairs_to_green(self):
        code, report, scenario = self.results["oneshot"]
        self.assertEqual(code, 0, report)
        assert_resqueezed(self, scenario.uses_text())
        self.assertIn("resqueeze", report)

    def test_repl_engine_repairs_to_green(self):
        code, report, scenario = self.results["repl"]
        self.assertEqual(code, 0, report)
        assert_resqueezed(self, scenario.uses_text())

    def test_engines_produce_identical_repairs(self):
        self.assertEqual(self.results["oneshot"][2].uses_text(),
                         self.results["repl"][2].uses_text())

    def test_rebuilds_confirm_green(self):
        for engine in ("oneshot", "repl"):
            run(["lake", "build"], self.results[engine][2].downstream)


@unittest.skipUnless(HAVE_LAKE, "requires lake and git on PATH")
class TestAggressiveRecovery(unittest.TestCase):
    """Aggressive mode additionally recovers a deleted term proof via
    `exact?` — and the report flags the machine-found term."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.scenario = ScenarioV2(Path(cls.tmp.name), with_broken_file=True)
        cls.scenario.upstream_to_v2()
        cls.exit_code, cls.report = cls.scenario.churnbot(
            "--mode", "aggressive", "--engine", "repl")
        cls.broken = (cls.scenario.downstream / "Downstream" / "Broken.lean"
                      ).read_text(encoding="utf-8")

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def test_everything_repaired_to_green(self):
        self.assertEqual(self.exit_code, 0, self.report)
        assert_resqueezed(self, self.scenario.uses_text())

    def test_term_proof_recovered(self):
        self.assertNotIn("hard_gone", self.broken)
        self.assertIn("example : 5 = 5 :=", self.broken)

    def test_report_flags_machine_found_terms(self):
        self.assertIn("recover-exact", self.report)
        self.assertIn("machine-found", self.report)

    def test_rebuild_confirms_green(self):
        run(["lake", "build"], self.scenario.downstream)


@unittest.skipUnless(HAVE_LAKE, "requires lake and git on PATH")
class TestStandardModeStaysConservative(unittest.TestCase):
    """Without aggressive mode, the deleted term proof is reported, not
    guessed at — exit 1, file untouched, both fixers' reasons surfaced."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.scenario = ScenarioV2(Path(cls.tmp.name), with_broken_file=True)
        cls.scenario.upstream_to_v2()
        cls.exit_code, cls.report = cls.scenario.churnbot(
            "--engine", "oneshot")   # mode defaults to standard
        cls.broken = (cls.scenario.downstream / "Downstream" / "Broken.lean"
                      ).read_text(encoding="utf-8")

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def test_exit_signals_failure_and_term_untouched(self):
        self.assertEqual(self.exit_code, 1)
        self.assertIn("Upstream.hard_gone", self.broken)
        self.assertIn("hard_gone", self.report)

    def test_simp_repairs_still_applied(self):
        assert_resqueezed(self, self.scenario.uses_text())


@unittest.skipUnless(HAVE_LAKE, "requires lake and git on PATH")
class TestSetupReplCommand(unittest.TestCase):
    def test_setup_repl_reports_ready(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            (d / "lean-toolchain").write_text(TOOLCHAIN + "\n", encoding="utf-8")
            code = churnbot_main(["setup-repl", "--dir", str(d), "--no-color"])
            self.assertEqual(code, 0)


@unittest.skipUnless(HAVE_LAKE and os.environ.get("CHURNBOT_E2E_ACQUIRE"),
                     "full REPL acquisition is slow; set CHURNBOT_E2E_ACQUIRE=1")
class TestFullAcquisition(unittest.TestCase):
    """Clone → checkout matching tag → lake build (with the macOS
    system-clang link fallback if needed) → cached binary answers the
    protocol. Uses $CHURNBOT_E2E_REPL_URL as the clone source when set
    (e.g. a local mirror), else the real GitHub repo."""

    def test_acquire_from_scratch_into_empty_cache(self):
        from churnbot.repl import REPL_GIT_URL, ReplSession, acquire_repl
        url = os.environ.get("CHURNBOT_E2E_REPL_URL", REPL_GIT_URL)
        with tempfile.TemporaryDirectory() as tmp:
            binary = acquire_repl(TOOLCHAIN, Path(tmp), git_url=url,
                                  log=lambda s: print(f"  {s}", flush=True))
            self.assertTrue(binary.exists())
            session = ReplSession(binary, cwd=Path(tmp), use_lake_env=False)
            try:
                resp = session.request({"cmd": "theorem t : 1 = 1 := rfl"})
                self.assertEqual(resp, {"env": 0})
            finally:
                session.close()


if __name__ == "__main__":
    unittest.main()
