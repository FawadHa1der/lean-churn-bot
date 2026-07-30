"""The repair loop: build → diagnose → fix → rebuild, to a fixed point.

Invariants:

* Success is only ever declared by `lake build` exiting 0 — never inferred.
* Every round snapshots the files it is about to touch. If a round makes the
  error count go *up*, the round is reverted and the loop stops (regression
  guard). This makes the loop safe to run unattended.
* The loop terminates when: the build is green with nothing left to fix,
  no fixer can make progress, or `max_rounds` is reached. Exactly one
  `lake build` runs per round (plus one after a revert).
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from pathlib import Path

from .config import Config
from .diagnostics import BuildOutput, Diagnostic
from .edits import (ApplyResult, Edit, apply_edits, read_text_exact,
                    write_text_exact)
from .fixers import Proposal, create_fixers
from .lake import Lake


@dataclass
class Round:
    number: int
    build: BuildOutput
    proposals: list[Proposal] = field(default_factory=list)
    apply_result: ApplyResult | None = None
    reverted: bool = False
    duration_s: float = 0.0

    @property
    def applied_edits(self) -> list[Edit]:
        return self.apply_result.applied if self.apply_result else []


@dataclass
class RepairOutcome:
    rounds: list[Round]
    final_build: BuildOutput
    snapshots: dict[str, str]          # path -> content before first edit
    excluded: list[Proposal] = field(default_factory=list)
    stop_reason: str = ""

    @property
    def green(self) -> bool:
        return self.final_build.ok

    @property
    def fixed_edits(self) -> list[Edit]:
        return [e for r in self.rounds if not r.reverted for e in r.applied_edits]

    @property
    def unfixed(self) -> list[Proposal]:
        """Skipped/unfixable proposals still present in the final build."""
        final_keys = {d.key() for d in self.final_build.diagnostics}
        latest: dict[tuple, Proposal] = {}
        for r in self.rounds:
            for p in r.proposals:
                if not p.fixable:
                    latest[p.diagnostic.key()] = p
        for p in self.excluded:
            latest[p.diagnostic.key()] = p
        return [p for k, p in latest.items() if k in final_keys]

    @property
    def remaining_other(self) -> list[Diagnostic]:
        """Final diagnostics no fixer even applies to (type errors etc.)."""
        touched = {
            p.diagnostic.key()
            for r in self.rounds for p in r.proposals
        } | {p.diagnostic.key() for p in self.excluded}
        return [
            d for d in self.final_build.diagnostics
            if d.is_file_diagnostic and d.key() not in touched
        ]


class ProgressReporter:
    """Interface for CLI progress output; the default is silent (tests)."""

    def round_started(self, number: int) -> None: ...
    def build_finished(self, build: BuildOutput) -> None: ...
    def edits_applied(self, round_: Round) -> None: ...
    def round_reverted(self, round_: Round) -> None: ...


def run_repair(root: Path, config: Config, lake: Lake,
               progress: ProgressReporter | None = None,
               dry_run: bool = False, engine=None,
               approve=None) -> RepairOutcome:
    """`approve`, when given, is called once per round with the fixable
    proposals and returns the set of edits the reviewer accepted; the rest
    are recorded as declined (interactive mode)."""
    progress = progress or ProgressReporter()
    fixers = create_fixers(config.enabled_fixers, engine, config)
    rounds: list[Round] = []
    snapshots: dict[str, str] = {}
    excluded: dict[tuple, Proposal] = {}
    seen_edits: set[Edit] = set()
    stop_reason = f"reached max_rounds ({config.max_rounds})"

    progress.round_started(1)
    build = lake.build()
    progress.build_finished(build)

    for number in range(1, config.max_rounds + 1):
        t0 = time.monotonic()
        round_ = Round(number=number, build=build)
        rounds.append(round_)

        for diag in build.diagnostics:
            if not diag.is_file_diagnostic:
                continue
            applicable = [f for f in fixers if f.applies(diag)]
            if not applicable:
                continue
            if config.is_excluded(diag.path):
                excluded[diag.key()] = Proposal(
                    applicable[0].name, diag,
                    skip_reason=f"path excluded by configuration ({diag.path})")
                continue
            # Several fixers can apply to one diagnostic (e.g. prune vs.
            # recover for an unknown identifier): take the first fixable
            # proposal; if all skip, surface every reason.
            skips: list[Proposal] = []
            for fixer in applicable:
                p = fixer.propose(diag, root)
                if p.fixable:
                    round_.proposals.append(p)
                    break
                skips.append(p)
            else:
                reasons = "; ".join(
                    f"{s.fixer}: {s.skip_reason}" for s in skips if s.skip_reason)
                round_.proposals.append(Proposal(
                    skips[0].fixer if len(skips) == 1 else "multiple fixers",
                    diag, skip_reason=reasons or "no fixer could act"))

        # Refuse edits already applied in an earlier round: if the same edit
        # is proposed again the compiler evidently still complains, and
        # reapplying can only loop.
        edits: list[Edit] = []
        for p in round_.proposals:
            for e in p.edits:
                if e in seen_edits:
                    p.edits = []
                    p.skip_reason = ("edit was already applied in an earlier "
                                     "round but the diagnostic persists")
                else:
                    edits.append(e)

        if edits and approve is not None:
            accepted = approve([p for p in round_.proposals if p.fixable])
            for p in round_.proposals:
                if p.fixable and not all(e in accepted for e in p.edits):
                    p.edits = []
                    p.skip_reason = "declined by the reviewer (interactive mode)"
            edits = [e for e in edits if e in accepted]

        if not edits:
            round_.duration_s = time.monotonic() - t0
            n_skipped = (sum(1 for p in round_.proposals if not p.fixable)
                         + len(excluded))
            if build.ok and not n_skipped:
                stop_reason = "build is green and nothing is left to fix"
            elif build.ok:
                stop_reason = (f"build is green; {n_skipped} diagnostic(s) "
                               "left for humans")
            else:
                stop_reason = "no fixer can make further progress"
            break

        if dry_run:
            round_.apply_result = ApplyResult(applied=[], rejected=[])
            round_.duration_s = time.monotonic() - t0
            stop_reason = "dry run: stopped before applying edits"
            break

        touched = {e.path for e in edits}
        for p in touched:
            snapshots.setdefault(p, read_text_exact(root / p))
        pre_round = {p: read_text_exact(root / p) for p in touched}

        round_.apply_result = apply_edits(root, edits)
        seen_edits.update(round_.apply_result.applied)
        progress.edits_applied(round_)

        progress.round_started(number + 1)
        new_build = lake.build()
        progress.build_finished(new_build)

        if len(new_build.errors) > len(build.errors):
            for p, content in pre_round.items():
                write_text_exact(root / p, content)
            round_.reverted = True
            for prop in round_.proposals:
                if prop.fixable:
                    prop.edits = []
                    prop.skip_reason = ("reverted: this round of edits "
                                        "increased the error count "
                                        f"({len(build.errors)} → "
                                        f"{len(new_build.errors)})")
            progress.round_reverted(round_)
            build = lake.build()
            round_.duration_s = time.monotonic() - t0
            stop_reason = "a repair round regressed the build and was reverted"
            break

        build = new_build
        round_.duration_s = time.monotonic() - t0

    return RepairOutcome(rounds=rounds, final_build=build, snapshots=snapshots,
                         excluded=list(excluded.values()), stop_reason=stop_reason)
