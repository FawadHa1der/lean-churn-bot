"""`churnbot init`: one-command onboarding for a downstream project."""

from __future__ import annotations

from pathlib import Path

CONFIG_TEMPLATE = """\
# churnbot configuration — every key is optional; these are the defaults.
# Docs: https://github.com/FawadHa1der/lean-churn-bot (context)

[churnbot]
dependency = "mathlib"
mode = "standard"          # conservative | standard | aggressive
max_rounds = 10
sync_toolchain = true      # copy the dependency's lean-toolchain on bump
engine = "auto"            # auto | repl | oneshot (for resqueeze/recovery)
blame = false              # bisect the culprit upstream commit when still red
# cache_command = "lake exe cache get"   # "" disables
# exclude = ["Vendored/", "Wip.lean"]    # paths churnbot must never touch

# [churnbot.fixers]        # per-fixer overrides on top of the mode
# unknown-simp-lemma = false

# [churnbot.module_renames] # fix `bad import` errors when upstream moves files
# "Mathlib.Old.Place" = "Mathlib.New.Place"
"""

WORKFLOW_TEMPLATE = """\
name: churnbot weekly mathlib bump

on:
  schedule:
    - cron: "0 6 * * 1"     # Mondays 06:00 UTC
  workflow_dispatch: {}

permissions:
  contents: write
  pull-requests: write

jobs:
  bump:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - uses: actions/cache@v4
        with:
          path: ~/.cache/churnbot
          key: churnbot-repl-${{ runner.os }}-${{ hashFiles('lean-toolchain') }}
          restore-keys: churnbot-repl-${{ runner.os }}-
      # Pin to a tag/commit of churnbot once published; @main while young.
      - uses: your-org/lean-churn-bot@main
        with:
          dependency: mathlib
          mode: standard
          engine: auto
          pr-branch: churnbot/mathlib-bump
          labels: churnbot,dependencies
          # token: ${{ secrets.CHURNBOT_PAT }}   # so CI runs on the bump PR
"""


def write_scaffold(root: Path, workflow: bool) -> list[tuple[str, str]]:
    """Write missing scaffolding files. Returns (relative_path, status)
    where status is 'created' or 'exists' — existing files are never
    overwritten."""
    results: list[tuple[str, str]] = []

    def put(rel: str, content: str) -> None:
        target = root / rel
        if target.exists():
            results.append((rel, "exists"))
            return
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        results.append((rel, "created"))

    put("churnbot.toml", CONFIG_TEMPLATE)
    if workflow:
        put(".github/workflows/churnbot.yml", WORKFLOW_TEMPLATE)
    return results
