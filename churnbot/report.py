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
    "[churnbot](https://github.com/FawadHa1der/lean-churn-bot) "
    "v{version}. Every edit corresponds to a specific compiler diagnostic or "
    "compiler-produced `Try this:` suggestion, and the final state was "
    "verified by a full `lake build`. No AI model generated any content; "
    "churnbot never inserts `sorry`. Any proof terms found by `exact?` "
    "library search (aggressive mode only) are flagged above. Please review "
    "before merging — the \"needs human attention\" section lists what "
    "churnbot deliberately left alone.*"
)


# GitHub rejects PR bodies over 65536 characters; target below it to leave
# headroom for anything the forge or templates append.
GITHUB_BODY_LIMIT = 65536
PR_BODY_TARGET = 60000


def _diag_excerpt(diag: Diagnostic, max_lines: int = 12,
                  max_chars: int = 2000) -> str:
    lines = diag.full_message.splitlines()
    if len(lines) > max_lines:
        lines = lines[:max_lines] + [f"… ({len(lines) - max_lines} more lines)"]
    text = "\n".join(lines)
    if len(text) > max_chars:
        text = text[:max_chars] + "… (truncated)"
    return text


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


def _fmt_secs(s: float) -> str:
    return f"{s:.1f}s" if s < 10 else f"{s:.0f}s"


def _build_time_row(outcome: RepairOutcome) -> str | None:
    first = outcome.rounds[0].build.duration_s if outcome.rounds else 0.0
    final = outcome.final_build.duration_s
    if first <= 0 or final <= 0:
        return None
    delta = (final - first) / first * 100.0
    return (f"| Build time (broken → final) | {_fmt_secs(first)} → "
            f"{_fmt_secs(final)} ({delta:+.0f}%) |")


def render_markdown(root: Path, outcome: RepairOutcome,
                    bump_info: dict | None = None,
                    blame=None,
                    diff_budget: int | None = None,
                    max_human: int | None = None,
                    max_other: int | None = None) -> str:
    """Render the report. The three optional caps exist so `render_pr_body`
    can degrade gracefully toward GitHub's body-size limit; the default
    (uncapped) render is the full local report."""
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
            if k.startswith("_") or k in ("old_rev", "new_rev"):
                continue                       # internal bookkeeping
            out.append(f"- **{k}:** {v}")
        commits = bump_info.get("_commits") or []
        if commits:
            out.append("")
            out.append(f"<details><summary>{len(commits)} upstream "
                       "commit(s) in this bump</summary>\n")
            out.append("```")
            out.extend(commits)
            out.append("```")
            out.append("</details>")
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
                       "build (in its pre-repair state) breaks — usually, "
                       "but not necessarily, the one behind every remaining "
                       "diagnostic.*")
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
        included, omitted = _select_diffs(diffs, diff_budget)
        for path, diff in included:
            out.append(f"<details><summary><code>{path}</code></summary>\n")
            out.append("```diff")
            out.append(diff.rstrip("\n"))
            out.append("```")
            out.append("</details>\n")
        for path, diff in omitted:
            n = sum(1 for line in diff.splitlines()
                    if line[:1] in "+-" and line[:3] not in ("+++", "---"))
            out.append(f"- `{path}` — diff omitted for size ({n} changed "
                       "lines; see this PR's *Files changed* tab)")
        if omitted:
            out.append("")

    if outcome.unfixed:
        out.append("### ⚠️ Needs human attention\n")
        out.append("churnbot saw these and deliberately did not act:\n")
        shown = outcome.unfixed[:max_human] if max_human else outcome.unfixed
        for p in shown:
            d = p.diagnostic
            out.append(f"- **`{d.location}`** — {p.skip_reason}")
            out.append("  ```")
            for line in _diag_excerpt(d).splitlines():
                out.append(f"  {line}")
            out.append("  ```")
        if len(shown) < len(outcome.unfixed):
            out.append(f"- *…and {len(outcome.unfixed) - len(shown)} more — "
                       "full list in the CI run summary, or locally via "
                       "`churnbot repair --dry-run`.*")
        out.append("")

    if outcome.remaining_other:
        out.append("### Remaining diagnostics outside churnbot's scope\n")
        shown_other = (outcome.remaining_other[:max_other] if max_other
                       else outcome.remaining_other)
        for d in shown_other:
            out.append(f"<details><summary><code>{d.location}</code> — "
                       f"{d.severity}</summary>\n")
            out.append("```")
            out.append(_diag_excerpt(d, max_lines=20))
            out.append("```")
            out.append("</details>\n")
        if len(shown_other) < len(outcome.remaining_other):
            out.append(f"- *…and "
                       f"{len(outcome.remaining_other) - len(shown_other)} "
                       "more diagnostics not shown.*\n")

    out.append("### Reproduce locally\n")
    out.append("```sh")
    out.append("churnbot run          # bump + repair + report")
    out.append("churnbot repair --dry-run   # preview without touching files")
    out.append("```")
    out.append("")
    out.append("---")
    out.append(DISCLOSURE.format(version=__version__))
    return "\n".join(out) + "\n"


def _select_diffs(diffs: dict, budget: int | None):
    """(included, omitted) diff items under a total-character budget.
    Smallest diffs first, so many small files beat one giant one."""
    items = sorted(diffs.items(), key=lambda kv: len(kv[1]))
    if budget is None:
        return items, []
    included, omitted, used = [], [], 0
    for path, diff in items:
        if used + len(diff) <= budget:
            included.append((path, diff))
            used += len(diff)
        else:
            omitted.append((path, diff))
    return included, omitted


def render_pr_body(root: Path, outcome: RepairOutcome,
                   bump_info: dict | None = None, blame=None,
                   limit: int = PR_BODY_TARGET) -> str:
    """A report guaranteed to fit in a GitHub PR body (< 64K).

    Degrades in stages — diffs shrink first (they are redundant with the
    PR's own "Files changed" tab), then the diagnostic lists are capped —
    and hard-truncates as a last resort, so the length guarantee is
    unconditional.
    """
    ladder = (
        dict(),
        dict(diff_budget=30_000),
        dict(diff_budget=0),
        dict(diff_budget=0, max_human=20, max_other=20),
        dict(diff_budget=0, max_human=5, max_other=5),
    )
    md = ""
    for caps in ladder:
        md = render_markdown(root, outcome, bump_info, blame=blame, **caps)
        if len(md) <= limit:
            return md
    notice = ("\n\n---\n*Report truncated to fit GitHub's PR body limit — "
              "the full report is in the CI run summary, or locally via "
              "`churnbot repair --dry-run`.*\n")
    return md[: limit - len(notice)] + notice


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
