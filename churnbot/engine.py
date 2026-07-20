"""Suggestion engines: ask the elaborator questions about modified sources.

The v2 fixers (`resqueeze`, `recover-exact`) work by *probing*: take the real
file, substitute a suggestion tactic (`simp?`, `exact?`) at the broken spot,
elaborate the modified text, and harvest the `Try this:` answer. Two
interchangeable backends implement `probe()`:

* `OneshotEngine` (this module) — writes the modified text to a scratch file
  and runs `lake env lean --json` on it. Zero setup, works everywhere lake
  works; costs a full elaboration (including imports) per probe.
* `ReplEngine` (churnbot.repl) — drives a toolchain-matched build of
  leanprover-community/repl, caching the imports as a REPL environment so
  each probe only pays for the file body. Much faster when a bump breaks
  many sites; requires acquiring the REPL binary once.

Both return the same structured diagnostics, so fixers are backend-agnostic.
Engine output is only ever a *suggestion source* — every applied fix is
still verified by the real `lake build` (see repair.py). This matters
doubly for REPL output, which is known to be less strict than a batch
build (leanprover-community/repl#44).
"""

from __future__ import annotations

import os
import subprocess
import uuid
from pathlib import Path
from typing import Protocol

from .diagnostics import BuildOutput, parse_lean_json_output


class EngineError(RuntimeError):
    pass


class SuggestionEngine(Protocol):
    name: str

    def probe(self, rel_path: str, modified_text: str) -> BuildOutput:
        """Elaborate `modified_text` in place of the file at `rel_path`."""
        ...

    def close(self) -> None: ...


class OneshotEngine:
    """`lake env lean --json` on a scratch copy inside the project root."""

    name = "oneshot"

    def __init__(self, root: Path, timeout: int = 1800):
        self.root = root
        self.timeout = timeout

    def probe(self, rel_path: str, modified_text: str) -> BuildOutput:
        scratch = self.root / f".churnbot-probe-{uuid.uuid4().hex[:8]}.lean"
        try:
            scratch.write_text(modified_text, encoding="utf-8")
            env = dict(os.environ, NO_COLOR="1")
            try:
                proc = subprocess.run(
                    ["lake", "env", "lean", "--json", scratch.name],
                    cwd=self.root, env=env, timeout=self.timeout,
                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                )
            except FileNotFoundError as exc:
                raise EngineError("`lake` not found on PATH") from exc
            except subprocess.TimeoutExpired as exc:
                raise EngineError(
                    f"probe timed out after {self.timeout}s") from exc
            out = parse_lean_json_output(proc.stdout or "", proc.returncode)
            for d in out.diagnostics:      # report positions as the real file
                if d.path == scratch.name:
                    d.path = rel_path
            return out
        finally:
            scratch.unlink(missing_ok=True)

    def close(self) -> None:
        pass
