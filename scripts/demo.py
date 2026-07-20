#!/usr/bin/env python3
"""A self-contained, two-act churnbot demonstration (~2 minutes).

Act 1 — the classics: upstream renames lemmas behind `@[deprecated]`
aliases, deletes one, adds a prose-only deprecation; churnbot repairs the
fallout from build diagnostics alone.

Act 2 — the suggestion engine: upstream deletes simp lemmas and *changes a
statement under the same name*; churnbot re-squeezes the broken `simp only`
calls by asking the elaborator (`simp?`) through the REPL/one-shot engine,
and (aggressive mode) recovers a deleted term proof via `exact?`.

Requires elan/lake; does NOT require mathlib or network access.

Act 3 — honest failure, with forensics: upstream hard-deletes a lemma
churnbot refuses to guess at; `--blame` bisects the commit range through
real builds and names the exact upstream commit that broke the project.

Usage:  python3 scripts/demo.py [--keep] [--act1] [--act2] [--act3]
        (act flags select a subset; default runs all three)
        --keep   leave the generated projects on disk and print their path
"""

import os
import subprocess
import sys
import tempfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from tests.e2e.test_e2e import Scenario, HAVE_LAKE           # noqa: E402
from tests.e2e.test_e2e_v2 import ScenarioV2, UPSTREAM_V1, UPSTREAM_V2, git  # noqa: E402

BOLD, DIM, CYAN, RESET = "\x1b[1m", "\x1b[2m", "\x1b[36m", "\x1b[0m"


def say(text: str) -> None:
    print(f"\n{BOLD}{CYAN}▸ {text}{RESET}", flush=True)


def show_file(path: Path, title: str) -> None:
    print(f"{DIM}┌── {title} ──{RESET}")
    for line in path.read_text(encoding="utf-8").splitlines():
        print(f"{DIM}│{RESET} {line}")
    print(f"{DIM}└──{RESET}", flush=True)


def churnbot(scenario_dir: Path, report: Path, *extra) -> int:
    env = dict(os.environ, FORCE_COLOR="1")
    return subprocess.call(
        [sys.executable, "-m", "churnbot", "run",
         "--dir", str(scenario_dir), "--out", str(report), *extra],
        cwd=REPO_ROOT, env=env)


def act1(base: Path) -> int:
    say("ACT 1 — Setting up: `upstream` v1 (a git-hosted Lean library) and "
        "a `downstream` project that builds green against it …")
    scenario = Scenario(base, with_broken_file=False)
    show_file(scenario.downstream / "Downstream" / "Uses.lean",
              "downstream/Downstream/Uses.lean (before)")

    say("Upstream ships v2: lemmas renamed behind @[deprecated] aliases, "
        "one lemma deleted, one deprecated with a prose-only message.")
    scenario.upstream_to_v2()

    say("Now the one command a downstream maintainer would run: churnbot run")
    code = churnbot(scenario.downstream, base / "report.md")

    say("What churnbot did to the source:")
    show_file(scenario.downstream / "Downstream" / "Uses.lean",
              "downstream/Downstream/Uses.lean (after)")

    say("The report it would attach to the pull request:")
    print((base / "report.md").read_text(encoding="utf-8"))
    return code


def act2(base: Path) -> int:
    say("ACT 2 — A nastier bump: upstream deletes simp lemmas and *changes "
        "a statement under the same name*. Textual fixes can't help; "
        "churnbot must ask the elaborator.")
    scenario = ScenarioV2(base, with_broken_file=True)
    show_file(scenario.downstream / "Downstream" / "Uses.lean",
              "downstream/Downstream/Uses.lean (before)")
    show_file(scenario.downstream / "Downstream" / "Broken.lean",
              "downstream/Downstream/Broken.lean (before)")
    scenario.upstream_to_v2()

    say("churnbot run --mode aggressive  (simp?-re-squeezing via the REPL "
        "engine, plus exact? recovery of the deleted term proof)")
    code = churnbot(scenario.downstream, base / "report.md",
                    "--mode", "aggressive")

    say("Re-squeezed simp calls:")
    show_file(scenario.downstream / "Downstream" / "Uses.lean",
              "downstream/Downstream/Uses.lean (after)")
    say("Recovered term proof (flagged for review in the report):")
    show_file(scenario.downstream / "Downstream" / "Broken.lean",
              "downstream/Downstream/Broken.lean (after)")

    say("The report:")
    print((base / "report.md").read_text(encoding="utf-8"))
    return code


def act3(base: Path) -> int:
    say("ACT 3 — When churnbot CAN'T fix it, it names the culprit. Upstream "
        "lands a benign commit, then a breaking refactor that hard-deletes a "
        "lemma downstream uses as a whole term proof.")
    scenario = ScenarioV2(base, with_broken_file=True)
    up = scenario.upstream

    basic = up / "Upstream" / "Basic.lean"
    basic.write_text(UPSTREAM_V1 + "\n-- benign housekeeping, changes nothing\n",
                     encoding="utf-8")
    git(["add", "-A"], up)
    git(["commit", "-m", "chore: housekeeping (harmless)"], up)
    basic.write_text(UPSTREAM_V2, encoding="utf-8")
    git(["add", "-A"], up)
    git(["commit", "-m", "refactor: remove hard_gone and friends"], up)

    say("churnbot run --blame  (standard mode: the deleted term proof is "
        "deliberately NOT guessed at — instead, bisect the range)")
    code = churnbot(scenario.downstream, base / "report.md", "--blame")

    say("The report's verdict:")
    report = (base / "report.md").read_text(encoding="utf-8")
    print(report)
    if code != 1 or "First breaking upstream commit" not in report:
        print("unexpected act 3 outcome", file=sys.stderr)
        return 1
    # exit 1 is act 3's *correct* result: an honest red, with a named culprit
    return 0


def main() -> int:
    if not HAVE_LAKE:
        print("This demo needs `lake` and `git` on PATH. Install elan first:\n"
              "  https://leanprover-community.github.io/get_started.html")
        return 2

    keep = "--keep" in sys.argv
    only = [a for a in ("--act1", "--act2", "--act3") if a in sys.argv]
    all_acts = {"--act1": act1, "--act2": act2, "--act3": act3}
    acts = [all_acts[a] for a in only] if only else [act1, act2, act3]

    tmp = tempfile.mkdtemp(prefix="churnbot-demo-") if keep else None
    ctx = tempfile.TemporaryDirectory(prefix="churnbot-demo-") if not keep else None
    base = Path(tmp) if keep else Path(ctx.name)

    try:
        code = 0
        for i, act in enumerate(acts):
            act_dir = base / f"act{i + 1}"
            act_dir.mkdir(parents=True, exist_ok=True)
            code = act(act_dir) or code
        if keep:
            say(f"Demo projects kept at: {base}")
        return code
    finally:
        if ctx is not None:
            ctx.cleanup()


if __name__ == "__main__":
    sys.exit(main())
