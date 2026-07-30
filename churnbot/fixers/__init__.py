"""Fixer registry.

A fixer inspects one diagnostic and either proposes edits or explains why it
won't touch it. The contract every fixer must honor:

1. Only edit what a compiler diagnostic (or a compiler-produced `Try this:`
   suggestion) points at.
2. When in doubt, skip with a reason — a skipped diagnostic lands in the
   "needs human attention" section of the report; a wrong edit erodes trust.
3. Never assume an edit worked: the repair loop rebuilds after every round.

Several fixers may apply to the same diagnostic (e.g. an unknown identifier
can be pruned from a simp list *or* recovered via library search); the
repair loop tries them in registry order and takes the first fixable
proposal.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol

from ..diagnostics import Diagnostic
from ..edits import Edit, read_text_exact


@dataclass
class Proposal:
    fixer: str
    diagnostic: Diagnostic
    edits: list[Edit] = field(default_factory=list)
    skip_reason: str | None = None

    @property
    def fixable(self) -> bool:
        return bool(self.edits)


class Fixer(Protocol):
    name: str

    def applies(self, diag: Diagnostic) -> bool: ...
    def propose(self, diag: Diagnostic, root: Path) -> Proposal: ...


def read_source_line(root: Path, diag: Diagnostic) -> str | None:
    """The source line a positioned diagnostic points at, without EOL."""
    if not diag.has_position:
        return None
    try:
        lines = read_text_exact(root / diag.path).splitlines()
    except OSError:
        return None
    if not 1 <= diag.line <= len(lines):
        return None
    return lines[diag.line - 1]


from .deprecations import DeprecationFixer                      # noqa: E402
from .simp_args import UnusedSimpArgFixer, UnknownSimpLemmaFixer  # noqa: E402
from .resqueeze import RecoverExactFixer, ResqueezeFixer        # noqa: E402
from .imports import ImportRenameFixer                          # noqa: E402

# Factories: name -> callable(engine, config) -> Fixer. Order matters — for
# a diagnostic several fixers apply to, earlier entries are tried first.
FIXER_FACTORIES = {
    "deprecations": lambda engine, config: DeprecationFixer(),
    "unused-simp-args": lambda engine, config: UnusedSimpArgFixer(),
    "unknown-simp-lemma": lambda engine, config: UnknownSimpLemmaFixer(),
    "import-renames": lambda engine, config: ImportRenameFixer(
        getattr(config, "module_renames", None)),
    "resqueeze": lambda engine, config: ResqueezeFixer(engine),
    "recover-exact": lambda engine, config: RecoverExactFixer(engine),
}

ALL_FIXER_NAMES = tuple(FIXER_FACTORIES)

# Fixers that need a suggestion engine to do anything.
ENGINE_FIXERS = ("resqueeze", "recover-exact")

# import-renames appears in every mode: it acts only on the explicit
# [churnbot.module_renames] the user wrote, so it is as conservative as
# configuration itself — with no mappings it never fires.
MODES: dict[str, tuple[str, ...]] = {
    # Only follow explicit `deprecated ... Use X instead` compiler guidance
    # (and explicit user-declared module renames).
    "conservative": ("deprecations", "import-renames"),
    # + linter-endorsed simp-list maintenance and `simp?` re-squeezing —
    # still compiler-evidenced, still rebuild-verified.
    "standard": ("deprecations", "import-renames", "unused-simp-args",
                 "unknown-simp-lemma", "resqueeze"),
    # + library-search recovery of deleted proofs (`exact?`), in both
    # `:= term` and `exact <ident>` tactic positions: the statement is
    # unchanged and the build verifies the proof, but the proof term is
    # machine-found, so this stays opt-in.
    "aggressive": ("deprecations", "import-renames", "unused-simp-args",
                   "unknown-simp-lemma", "resqueeze", "recover-exact"),
}


def create_fixers(names: list[str], engine=None, config=None) -> list[Fixer]:
    return [FIXER_FACTORIES[n](engine, config)
            for n in ALL_FIXER_NAMES if n in names]
