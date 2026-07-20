"""Engine-layer unit tests: JSON diagnostics, Try-this extraction, the REPL
session protocol (against a scripted fake REPL process), environment
caching, and REPL acquisition (against a fake git repo and a shimmed lake).

No Lean toolchain is required for any test in this file.
"""

import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from churnbot.diagnostics import Category, parse_lean_json_output
from churnbot.engine import EngineError
from churnbot.repl import (ReplAcquisitionError, ReplEngine, ReplSession,
                           acquire_repl, split_header)

# verbatim from `lake env lean --json` on Lean v4.32.0
JSON_LINE = ('{"caption":"","data":"Try this:\\n  [apply] simp only '
             '[Nat.add_zero, Nat.mul_one]","endPos":{"column":7,"line":4},'
             '"fileName":"probe.lean","isSilent":false,"keepFullRange":false,'
             '"kind":"[anonymous]","pos":{"column":2,"line":4},'
             '"severity":"information"}')


class TestJsonParsing(unittest.TestCase):
    def test_verbatim_v432_message(self):
        out = parse_lean_json_output(JSON_LINE + "\n", 0)
        self.assertEqual(len(out.diagnostics), 1)
        d = out.diagnostics[0]
        self.assertEqual(d.severity, "info")
        self.assertEqual((d.path, d.line, d.col), ("probe.lean", 4, 2))
        self.assertIs(d.category, Category.TRY_THIS)
        self.assertEqual(d.suggestions(),
                         ["simp only [Nat.add_zero, Nat.mul_one]"])

    def test_old_single_line_try_this(self):
        d = parse_lean_json_output(json.dumps({
            "severity": "information", "fileName": "a.lean",
            "pos": {"line": 2, "column": 0},
            "data": "Try this: simp only [foo]",
        }) + "\n").diagnostics[0]
        self.assertEqual(d.suggestions(), ["simp only [foo]"])

    def test_multiple_apply_items_all_returned(self):
        d = parse_lean_json_output(json.dumps({
            "severity": "information", "fileName": "a.lean",
            "pos": {"line": 2, "column": 0},
            "data": "Try this:\n  [apply] exact rfl\n  [apply] exact Eq.refl 5",
        }) + "\n").diagnostics[0]
        self.assertEqual(d.suggestions(), ["exact rfl", "exact Eq.refl 5"])

    def test_error_severity_and_kind(self):
        d = parse_lean_json_output(json.dumps({
            "severity": "error", "fileName": "a.lean", "kind": "lean.unknownIdentifier",
            "pos": {"line": 3, "column": 19}, "data": "Unknown identifier `x`",
        }) + "\n", 1).diagnostics[0]
        self.assertEqual(d.severity, "error")
        self.assertEqual(d.kind, "lean.unknownIdentifier")
        self.assertIs(d.category, Category.UNKNOWN_IDENTIFIER)

    def test_non_json_noise_ignored(self):
        out = parse_lean_json_output(
            "some linker noise\n" + JSON_LINE + "\nnot json {\n", 0)
        self.assertEqual(len(out.diagnostics), 1)

    def test_simp_no_progress_category(self):
        d = parse_lean_json_output(json.dumps({
            "severity": "error", "fileName": "a.lean",
            "pos": {"line": 4, "column": 2}, "data": "`simp` made no progress",
        }) + "\n", 1).diagnostics[0]
        self.assertIs(d.category, Category.SIMP_NO_PROGRESS)

    def test_unsolved_goals_category(self):
        d = parse_lean_json_output(json.dumps({
            "severity": "error", "fileName": "a.lean",
            "pos": {"line": 3, "column": 39},
            "data": "unsolved goals\nn : Nat\n⊢ n + 0 = n",
        }) + "\n", 1).diagnostics[0]
        self.assertIs(d.category, Category.UNSOLVED_GOALS)


class TestSplitHeader(unittest.TestCase):
    def test_imports_and_comments(self):
        header, body, n = split_header(
            "-- a comment\nimport A\nimport B.C\n\ntheorem t : True := trivial\n")
        self.assertEqual(n, 4)
        self.assertTrue(header.endswith("import B.C\n\n"))
        self.assertTrue(body.startswith("theorem t"))

    def test_block_comment_header(self):
        header, body, n = split_header(
            "/- Copyright\nblah\n-/\nimport A\nexample : True := trivial\n")
        self.assertEqual(n, 4)
        self.assertTrue(body.startswith("example"))

    def test_no_imports(self):
        header, body, n = split_header("theorem t : True := trivial\n")
        self.assertEqual((header, n), ("", 0))


FAKE_REPL = r'''"""Speaks the leanprover-community/repl wire protocol for tests.

- {"cmd": "import ..."}            -> {"env": N}   (fresh env per request)
- {"cmd": body, "env": N}          -> canned messages depending on body
Responses are pretty-printed JSON followed by a blank line, like the real
REPL.
"""
import json, sys

env_count = 0

def reply(obj):
    sys.stdout.write(json.dumps(obj, indent=2) + "\n\n")
    sys.stdout.flush()

buf = []
for line in sys.stdin:
    if line.strip() == "":
        if not buf:
            continue
        req = json.loads("".join(buf)); buf = []
        cmd = req.get("cmd", "")
        if "env" not in req:
            env_count += 1
            reply({"env": env_count})
        elif "simp?" in cmd:
            line_no = next(i for i, l in enumerate(cmd.splitlines(), 1)
                           if "simp?" in l)
            reply({"messages": [{
                "severity": "info",
                "pos": {"line": line_no, "column": 2},
                "endPos": {"line": line_no, "column": 7},
                "data": "Try this:\n  [apply] simp only [Nat.add_zero]"}],
                "env": req["env"]})
        elif "boom" in cmd:
            reply({"messages": [{
                "severity": "error", "pos": {"line": 1, "column": 0},
                "endPos": None, "data": "Type mismatch\nwith a \"quote\""}],
                "env": req["env"]})
        else:
            reply({"messages": [], "env": req["env"]})
    else:
        buf.append(line)
'''


class FakeReplMixin:
    def make_fake_repl(self) -> Path:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        script = Path(tmp.name) / "fake-repl.py"
        script.write_text(FAKE_REPL, encoding="utf-8")
        # wrapper pinned to the *running* interpreter: `#!/usr/bin/env
        # python3` may resolve to an interpreter the OS refuses to run
        # (observed live: macOS killing non-Apple pythons)
        path = Path(tmp.name) / "fake-repl"
        path.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{script}" "$@"\n',
                        encoding="utf-8")
        path.chmod(path.stat().st_mode | stat.S_IEXEC)
        return path


class TestReplSession(FakeReplMixin, unittest.TestCase):
    def session(self):
        s = ReplSession(self.make_fake_repl(), cwd=Path.cwd(),
                        timeout=20, use_lake_env=False)
        self.addCleanup(s.close)
        return s

    def test_request_response_roundtrip(self):
        s = self.session()
        self.assertEqual(s.request({"cmd": "import A"}), {"env": 1})
        self.assertEqual(s.request({"cmd": "import B"}), {"env": 2})

    def test_pretty_printed_response_with_embedded_quote(self):
        s = self.session()
        resp = s.request({"cmd": "boom", "env": 1})
        self.assertEqual(resp["messages"][0]["severity"], "error")
        self.assertIn('with a "quote"', resp["messages"][0]["data"])

    def test_dead_process_raises(self):
        s = self.session()
        s.proc.kill()
        s.proc.wait()
        with self.assertRaises(EngineError):
            s.request({"cmd": "import A"})


class TestReplEngine(FakeReplMixin, unittest.TestCase):
    def engine(self):
        binary = self.make_fake_repl()
        eng = ReplEngine.__new__(ReplEngine)
        eng.root = Path.cwd()
        eng.session = ReplSession(binary, cwd=Path.cwd(), timeout=20,
                                  use_lake_env=False)
        eng._env_cache = {}
        self.addCleanup(eng.close)
        return eng

    def test_probe_maps_positions_back_through_header(self):
        eng = self.engine()
        text = "import A\nimport B\n\nexample : x := by\n  simp?\n"
        out = eng.probe("Down/File.lean", text)
        [diag] = out.diagnostics
        self.assertEqual(diag.path, "Down/File.lean")
        # fake reports simp? on body line 2; header is 3 lines -> file line 5
        self.assertEqual(diag.line, 5)
        self.assertEqual(diag.suggestions(), ["simp only [Nat.add_zero]"])

    def test_env_cached_per_header(self):
        eng = self.engine()
        eng.probe("A.lean", "import A\n\nexample := by\n  simp?\n")
        eng.probe("B.lean", "import A\n\nexample := by\n  simp?\n")
        self.assertEqual(len(eng._env_cache), 1)
        eng.probe("C.lean", "import OTHER\n\nexample := by\n  simp?\n")
        self.assertEqual(len(eng._env_cache), 2)

    def test_probe_with_error_reports_nonzero_exit(self):
        eng = self.engine()
        out = eng.probe("A.lean", "import A\n\nboom\n")
        self.assertFalse(out.ok)


class TestAcquireRepl(unittest.TestCase):
    """acquire_repl against a local fake 'repl repo' and a shimmed lake."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.cache = self.base / "cache"
        self.repo = self.base / "fake-repl-repo"
        self._make_repo()
        self._shim_lake(succeed=True)

    def _git(self, *args):
        subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t",
                        "-c", "commit.gpgsign=false", *args],
                       cwd=self.repo, check=True, capture_output=True)

    def _make_repo(self):
        self.repo.mkdir()
        (self.repo / "lean-toolchain").write_text(
            "leanprover/lean4:v9.9.0\n", encoding="utf-8")
        self._git("init", "-b", "main")
        self._git("add", "-A")
        self._git("commit", "-m", "v9.9.0")
        self._git("tag", "v9.9.0")
        (self.repo / "lean-toolchain").write_text(
            "leanprover/lean4:v9.9.1-rc1\n", encoding="utf-8")
        self._git("add", "-A")
        self._git("commit", "-m", "bump toolchain, untagged")

    def _shim_lake(self, succeed: bool):
        bindir = self.base / "bin"
        bindir.mkdir(exist_ok=True)
        lake = bindir / "lake"
        if succeed:
            lake.write_text(
                "#!/bin/sh\nmkdir -p .lake/build/bin\n"
                "echo fake-binary > .lake/build/bin/repl\n", encoding="utf-8")
        else:
            lake.write_text("#!/bin/sh\necho 'link failed' >&2\nexit 1\n",
                            encoding="utf-8")
        lake.chmod(lake.stat().st_mode | stat.S_IEXEC)
        self.env_path = f"{bindir}:{os.environ['PATH']}"

    def acquire(self, toolchain):
        old = os.environ["PATH"]
        os.environ["PATH"] = self.env_path
        try:
            return acquire_repl(toolchain, self.cache,
                                git_url=str(self.repo))
        finally:
            os.environ["PATH"] = old

    def test_acquire_by_tag_and_cache_hit(self):
        binary = self.acquire("leanprover/lean4:v9.9.0")
        self.assertTrue(binary.exists())
        # cache hit: nuke the shim so a rebuild would fail loudly
        self._shim_lake(succeed=False)
        again = self.acquire("leanprover/lean4:v9.9.0")
        self.assertEqual(binary, again)

    def test_acquire_untagged_rev_via_toolchain_history(self):
        binary = self.acquire("leanprover/lean4:v9.9.1-rc1")
        self.assertTrue(binary.exists())

    def test_unknown_toolchain_raises_with_guidance(self):
        with self.assertRaises(ReplAcquisitionError) as ctx:
            self.acquire("leanprover/lean4:v1.0.0")
        self.assertIn("no REPL revision", str(ctx.exception))

    def test_build_failure_mentions_patch_escape_hatch(self):
        self._shim_lake(succeed=False)
        with self.assertRaises(ReplAcquisitionError) as ctx:
            self.acquire("leanprover/lean4:v9.9.0")
        self.assertIn("patches", str(ctx.exception))

    def test_local_patch_is_applied_before_build(self):
        patch_dir = self.cache / "repl" / "patches" / "v9.9.0"
        patch_dir.mkdir(parents=True)
        (patch_dir / "01-fix.patch").write_text(
            "diff --git a/PATCHED.txt b/PATCHED.txt\n"
            "new file mode 100644\n"
            "index 0000000..8bd6648\n"
            "--- /dev/null\n"
            "+++ b/PATCHED.txt\n"
            "@@ -0,0 +1 @@\n"
            "+patched\n", encoding="utf-8")
        self.acquire("leanprover/lean4:v9.9.0")
        self.assertTrue(
            (self.cache / "repl" / "src" / "PATCHED.txt").exists())


if __name__ == "__main__":
    unittest.main()
