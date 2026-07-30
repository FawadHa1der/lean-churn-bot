"""End-to-end tests for v0.4 on a real toolchain.

Upstream v2 *moves a module* (`Upstream.Extra` → `Upstream.Better`) and
deletes a lemma used as a whole `exact` tactic. Verifies:

* `bad import` repaired from `[churnbot.module_renames]` and the build goes
  green (imports rewritten in place, cascades resolving over rounds);
* without a mapping, an honest red with the exact config hint in the report;
* tactic-position `exact?` recovery (aggressive mode);
* the upstream commit log rendered into the report's Bump section.
"""

import shutil
import tempfile
import unittest
from pathlib import Path

from churnbot.cli import main as churnbot_main

from .test_e2e_v2 import UPSTREAM_V1, UPSTREAM_V2, git, run

HAVE_LAKE = shutil.which("lake") is not None and shutil.which("git") is not None
TOOLCHAIN = "leanprover/lean4:v4.32.0"

EXTRA = "namespace Upstream\n\ntheorem extra_thm : 6 = 6 := rfl\n\nend Upstream\n"

DOWNSTREAM_EXT = """\
import Upstream.Extra

example : 6 = 6 := Upstream.extra_thm
"""

DOWNSTREAM_TAC = """\
import Upstream

example : 5 = 5 := by
  exact Upstream.hard_gone
"""

RENAME_TOML = ('[churnbot.module_renames]\n'
               '"Upstream.Extra" = "Upstream.Better"\n')


class ScenarioV4:
    def __init__(self, base: Path, with_mapping: bool):
        self.base = base
        self.upstream = base / "upstream"
        self.downstream = base / "downstream"
        self._make_upstream_v1()
        self._make_downstream(with_mapping)

    def _make_upstream_v1(self):
        u = self.upstream
        (u / "Upstream").mkdir(parents=True)
        (u / "lean-toolchain").write_text(TOOLCHAIN + "\n", encoding="utf-8")
        (u / "lakefile.toml").write_text(
            'name = "upstream"\ndefaultTargets = ["Upstream"]\n\n'
            '[[lean_lib]]\nname = "Upstream"\n', encoding="utf-8")
        (u / "Upstream.lean").write_text(
            "import Upstream.Basic\nimport Upstream.Extra\n", encoding="utf-8")
        (u / "Upstream" / "Basic.lean").write_text(UPSTREAM_V1, encoding="utf-8")
        (u / "Upstream" / "Extra.lean").write_text(EXTRA, encoding="utf-8")
        git(["init", "-b", "main"], u)
        git(["add", "-A"], u)
        git(["commit", "-m", "v1"], u)

    def upstream_to_v2(self):
        u = self.upstream
        (u / "Upstream" / "Basic.lean").write_text(UPSTREAM_V2, encoding="utf-8")
        (u / "Upstream" / "Extra.lean").unlink()
        (u / "Upstream" / "Better.lean").write_text(EXTRA, encoding="utf-8")
        (u / "Upstream.lean").write_text(
            "import Upstream.Basic\nimport Upstream.Better\n", encoding="utf-8")
        git(["add", "-A"], u)
        git(["commit", "-m", "v2: move Extra to Better, delete hard_gone"], u)

    def _make_downstream(self, with_mapping: bool):
        d = self.downstream
        (d / "Downstream").mkdir(parents=True)
        (d / "lean-toolchain").write_text(TOOLCHAIN + "\n", encoding="utf-8")
        (d / "lakefile.toml").write_text(
            'name = "downstream"\ndefaultTargets = ["Downstream"]\n\n'
            '[[require]]\nname = "upstream"\n'
            f'git = "{self.upstream}"\nrev = "main"\n\n'
            '[[lean_lib]]\nname = "Downstream"\n', encoding="utf-8")
        toml = '[churnbot]\ndependency = "upstream"\n\n'
        if with_mapping:
            toml += RENAME_TOML
        (d / "churnbot.toml").write_text(toml, encoding="utf-8")
        (d / "Downstream" / "Ext.lean").write_text(DOWNSTREAM_EXT, encoding="utf-8")
        (d / "Downstream" / "Tac.lean").write_text(DOWNSTREAM_TAC, encoding="utf-8")
        (d / "Downstream.lean").write_text(
            "import Downstream.Ext\nimport Downstream.Tac\n", encoding="utf-8")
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

    def read(self, rel):
        return (self.downstream / rel).read_text(encoding="utf-8")


@unittest.skipUnless(HAVE_LAKE, "requires lake and git on PATH")
class TestModuleRenameAndTacticRecovery(unittest.TestCase):
    """With the mapping present and aggressive mode: everything repairs."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.scenario = ScenarioV4(Path(cls.tmp.name), with_mapping=True)
        cls.scenario.upstream_to_v2()
        cls.exit_code, cls.report = cls.scenario.churnbot(
            "--mode", "aggressive", "--engine", "oneshot")

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def test_green(self):
        self.assertEqual(self.exit_code, 0, self.report)

    def test_import_rewritten_from_mapping(self):
        ext = self.scenario.read("Downstream/Ext.lean")
        self.assertIn("import Upstream.Better", ext)
        self.assertNotIn("Upstream.Extra", ext)
        self.assertIn("import-renames", self.report)

    def test_tactic_exact_recovered(self):
        tac = self.scenario.read("Downstream/Tac.lean")
        self.assertNotIn("hard_gone", tac)
        self.assertIn("  exact ", tac)            # still a tactic proof
        self.assertIn("recover-exact", self.report)

    def test_upstream_changelog_in_report(self):
        self.assertIn("upstream commit(s) in this bump", self.report)
        self.assertIn("v2: move Extra to Better", self.report)

    def test_rebuild_confirms_green(self):
        run(["lake", "build"], self.scenario.downstream)


@unittest.skipUnless(HAVE_LAKE, "requires lake and git on PATH")
class TestUnmappedModuleIsHonest(unittest.TestCase):
    """Without a mapping: honest red, with the exact config line to add."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.scenario = ScenarioV4(Path(cls.tmp.name), with_mapping=False)
        cls.scenario.upstream_to_v2()
        cls.exit_code, cls.report = cls.scenario.churnbot("--engine", "oneshot")

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def test_red_and_import_untouched(self):
        self.assertEqual(self.exit_code, 1)
        self.assertIn("import Upstream.Extra",
                      self.scenario.read("Downstream/Ext.lean"))

    def test_report_contains_the_config_hint(self):
        self.assertIn("[churnbot.module_renames]", self.report)
        self.assertIn('"Upstream.Extra"', self.report)


if __name__ == "__main__":
    unittest.main()
