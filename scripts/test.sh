#!/usr/bin/env bash
# Run churnbot's test suite.
#   scripts/test.sh          unit tests only (no Lean needed, <1s)
#   scripts/test.sh --e2e    unit tests + end-to-end against a real toolchain
set -euo pipefail
cd "$(dirname "$0")/.."

echo "── unit tests ──────────────────────────────────────────"
python3 -m unittest discover -s tests -v 2>&1 | tail -n 3

if [[ "${1:-}" == "--e2e" ]]; then
  echo "── end-to-end: v1 fixers (real lake/lean) ──────────────"
  python3 -m unittest tests.e2e.test_e2e -v 2>&1 | tail -n 5
  echo "── end-to-end: v2 suggestion engine (real lake/lean) ───"
  python3 -m unittest tests.e2e.test_e2e_v2 -v 2>&1 | tail -n 5
  echo "── end-to-end: v3 blame + interactive (real lake/lean) ─"
  python3 -m unittest tests.e2e.test_e2e_v3 -v 2>&1 | tail -n 5
  echo "── end-to-end: v4 import renames + tactic recovery ─────"
  python3 -m unittest tests.e2e.test_e2e_v4 -v 2>&1 | tail -n 5
  # Full REPL clone→build acquisition (slow once): CHURNBOT_E2E_ACQUIRE=1 scripts/test.sh --e2e
fi
