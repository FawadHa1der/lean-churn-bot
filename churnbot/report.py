"""Report rendering: terminal summary, markdown PR body, JSON."""

from __future__ import annotations  # noqa: keep first — 3.9 compatibility

import difflib
import json
from collections import Counter
from pathlib import Path

from . import __version__
from .diagnostics import Diagnostic
from .edits import read_text_exact
from .repair import RepairOutcome

DISCLOSURE = (
    "*This pull request was prepared automatically by "
    "[churnbot](https://github.com/leanprover-community/mathlib4/issues/24212) "
    "v{version}. Every edit corresponds to a specific compiler diagnostic or "
    "compiler-produced `Try this:` suggestion, and the final state was "
    "verified by a full `lake build`. No AI model generated any content; "
    "churnbot never inserts `sorry`. Any proof terms found by `exact?` "
    "library search (aggressive mode only) are flagged above. Please review "
    "before merging — the \"needs human attention\" section lists what "
    "churnbot deliberately left alone.*"
)


def _diag_excerpt(diag: Diagnostic, max_lines: int = 12) -> str:
    lines = diag.full_message.splitlines()
    if len(lines) > max_lines:
        lines = lines[:max_lines] + [f"… ({len(lines) - max_lines} more lines)"]
    return "\n".join(lines)


def file_diffs(root: Path, outcome: RepairOutcome) -> dict[str, str]:
    """Unified diffs (pre-repair → current) for every file churnbot touched."""
    diffs: dict[str, str] = {}
    for path, before in sorted(outcome.snapshots.items()):
        current = read_text_exact(root / path)
        if current == before:
            continue
        diff = difflib.unified_diff(
            before.splitlines(keepends=True), current.splitlines(keepends=True),
            fromfile=f"a/{path}", tofile=f"b/{path}",
        )
        diffs[path] = "".join(diff)
    return diffs


def summary_line(outcome: RepairOutcome) -> str:
    n_fixed = len(outcome.fixed_edits)
    n_left = len(outcome.unfixed) + len(outcome.remaining_other)
    builds = sum(1 for _ in outcome.rounds) + 1
    state = "green" if outcome.green else "STILL FAILING"
    return (f"build {state} · {n_fixed} automatic fix(es) · "
            f"{n_left} left for humans · {builds} build(s)")


def _build_time_row(outcome: RepairOutcome) -> str | None:
    first = outcome.rounds[0].build.duration_s if outcome.rounds else 0.0
    final = outcome.final_build.duration_s
    if first <= 0 or final <= 0:
        return None
    delta = (final - first) / first * 100.0
    return (f"| Build time (broken → final) | {first:.0f}s → {final:.0f}s "
            f"({delta:+.0f}%) |")


def render_markdown(root: Path, outcome: RepairOutcome,
                    bump_info: dict | None = None,
                    blame=None) -> str:
    fixed_by_fixer = Counter()
    for r in outcome.rounds:
        if r.reverted:
            continue
        applied = set(r.applied_edits)
        for p in r.proposals:
            fixed_by_fixer[p.fixer] += sum(1 for e in p.edits if e in applied)

    out: list[str] = []
    title_state = "✅ build is green" if outcome.green else "🔴 build still failing"
    out.append(f"## churnbot report — {title_state}\n")

    if bump_info:
        out.append("### Bump\n")
        for k, v in bump_info.items():
            out.append(f"- **{k}:** {v}")
        out.append("")

    out.append("### Summary\n")
    out.append("| | |")
    out.append("|---|---|")
    out.append(f"| Automatic fixes | **{len(outcome.fixed_edits)}** |")
    for fixer, n in sorted(fixed_by_fixer.items()):
        if n:
            out.append(f"| &nbsp;&nbsp;↳ {fixer} | {n} |")
    out.append(f"| Needs human attention | {len(outcome.unfixed)} |")
    out.append(f"| Other remaining diagnostics | {len(outcome.remaining_other)} |")
    out.append(f"| Repair rounds | {len(outcome.rounds)} |")
    time_row = _build_time_row(outcome)
    if time_row:
        out.append(time_row)
    out.append(f"| Stopped because | {outcome.stop_reason} |")
    out.append("")

    if blame is not None:
        out.append("### 🕵️ First breaking upstream commit\n")
        if getattr(blame, "first_bad_rev", None):
            out.append(f"- **Commit:** `{blame.first_bad_rev[:12]}` — "
                       f"{blame.subject}")
            out.append(f"- **Author:** {blame.author} ({blame.date})")
            out.append(f"- **Range bisected:** `{blame.good_rev[:12]}`…"
                       f"`{blame.bad_rev[:12]}` ({blame.candidates} commits, "
                       f"{blame.builds_used} extra builds)")
            out.append("")
            out.append("*This is the first commit at which the downstream "
                       "build breaks — usually, but not necessarily, the one "
                       "behind every remaining diagnostic.*")
        else:
            out.append(f"- blame could not run: {blame}")
        out.append("")

    if fixed_by_fixer.get("recover-exact"):
        out.append("> [!IMPORTANT]")
        out.append("> Some proof terms below were found by `exact?` library "
                   "search (aggressive mode). The statements are unchanged "
                   "and the build verifies the proofs, but the terms are "
                   "machine-found — please review them specifically.\n")

    diffs = file_diffs(root, outcome)
    if diffs:
        out.append("### What churnbot changed\n")
        for path, diff in diffs.items():
            out.append(f"<details><summary><code>{path}</code></summary>\n")
            out.append("```diff")
            out.append(diff.rstrip("\n"))
            out.append("```")
            out.append("</details>\n")

    if outcome.unfixed:
        out.append("### ⚠️ Needs human attention\n")
        out.append("churnbot saw these and deliberately did not act:\n")
        for p in outcome.unfixed:
            d = p.diagnostic
            out.append(f"- **`{d.location}`** — {p.skip_reason}")
            out.append("  ```")
            for line in _diag_excerpt(d).splitlines():
                out.append(f"  {line}")
            out.append("  ```")
        out.append("")

    if outcome.remaining_other:
        out.append("### Remaining diagnostics outside churnbot's scope\n")
        for d in outcome.remaining_other:
            out.append(f"<details><summary><code>{d.location}</code> — "
                       f"{d.severity}</summary>\n")
            out.append("```")
            out.append(_diag_excerpt(d, max_lines=20))
            out.append("```")
            out.append("</details>\n")

    out.append("### Reproduce locally\n")
    out.append("```sh")
    out.append("churnbot run          # bump + repair + report")
    out.append("churnbot repair --dry-run   # preview without touching files")
    out.append("```")
    out.append("")
    out.append("---")
    out.append(DISCLOSURE.format(version=__version__))
    return "\n".join(out) + "\n"


def render_zulip(outcome: RepairOutcome, bump_info: dict | None = None,
                 blame=None) -> str:
    """A paste-ready Zulip message summarizing the run."""
    dep = (bump_info or {}).get("dependency", "the dependency")
    rev = (bump_info or {}).get("revision", "")
    state = "✅ build green" if outcome.green else "🔴 still needs hands"
    n_fixed = len(outcome.fixed_edits)
    n_left = len(outcome.unfixed) + len(outcome.remaining_other)
    lines = [
        f"**churnbot** bumped {dep}{' ' + rev if rev else ''}: {state} — "
        f"{n_fixed} automatic fix(es), {n_left} left for humans."
    ]
    if blame is not None and getattr(blame, "first_bad_rev", None):
        lines.append(f"First breaking upstream commit: "
                     f"`{blame.first_bad_rev[:12]}` — {blame.subject}")
    lines.append("Every fix is compiler-evidenced and was re-verified by a "
                 "full `lake build`; the PR report has per-file diffs and "
                 "the list of what churnbot deliberately left alone.")
    return "\n".join(lines) + "\n"


def render_json(root: Path, outcome: RepairOutcome,
                bump_info: dict | None = None) -> str:
    payload = {
        "churnbot_version": __version__,
        "green": outcome.green,
        "stop_reason": outcome.stop_reason,
        "rounds": len(outcome.rounds),
        "bump": bump_info or {},
        "fixes": [
            {
                "path": e.path, "line": e.line,
                "col_start": e.col_start, "col_end": e.col_end,
                "replacement": e.replacement, "description": e.description,
            }
            for e in outcome.fixed_edits
        ],
        "needs_human": [
            {
                "location": p.diagnostic.location,
                "severity": p.diagnostic.severity,
                "message": p.diagnostic.full_message,
                "reason": p.skip_reason,
            }
            for p in outcome.unfixed
        ],
        "other_diagnostics": [
            {
                "location": d.location,
                "severity": d.severity,
                "message": d.full_message,
            }
            for d in outcome.remaining_other
        ],
        "diffs": file_diffs(root, outcome),
    }
    return json.dumps(payload, indent=2, ensure_ascii=False) + "\n"
