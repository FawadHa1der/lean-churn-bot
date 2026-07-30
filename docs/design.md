# churnbot design notes

## Problem

Downstream Lean projects (FLT, PhysLean, iris-lean, PNT+, course repos, …)
break on every mathlib bump, mostly in mechanical ways: identifiers renamed
behind `@[deprecated]` aliases, lemmas pruned from `simp` sets, arguments the
`unusedSimpArgs` linter now flags. The repair work is compiler-guided but
human-executed. churnbot executes it, and *only* it.

## Architecture (v0.3)

```
lake build (text)        lean --json / REPL (suggestion probes)
      │                        │
      ▼                        ▼
diagnostics.py           engine.py   OneshotEngine (lake env lean --json)
      │                  repl.py     ReplEngine + acquisition (clone/build/
      │                        │     cache leanprover-community/repl)
      │   ┌────────────────────┘
      ▼   ▼
fixers/            per-diagnostic proposals: Edit list, or a skip reason
      │            deprecations.py, simp_args.py (read diagnostics only)
      │            resqueeze.py (Resqueeze + RecoverExact; probe the engine)
      ▼
edits.py           span edits in Lean's coordinate system (1-based lines,
      │            0-based codepoint columns); pure-text core shared by
      │            file writes, dry-run diffs and interactive preview
      ▼
repair.py          the loop: build → propose → [approve] → apply → rebuild,
      │            to fixed point; snapshots + regression + seen-edit guards
      ▼
report.py          terminal summary, markdown PR body, JSON, Zulip snippet
blame.py           still red? bisect the dependency range, name the commit
cli.py / action.yml / scaffold.py (init) / _minitoml.py (py3.9 fallback)
```

**Division of labor — who writes the Lean?** Every replacement expression
churnbot splices in is authored by the Lean toolchain itself: deprecation
`Use `X` instead` hints, and `Try this:` output from `simp?` / `exact?`.
The Python side never composes Lean syntax — it locates compiler-reported
spans, splices compiler-authored text, and re-verifies with `lake build`.
Lean decides *what* to write; Python only decides *where* it goes.

## The output grammar is empirical

There is no stable machine interface to `lake build` diagnostics today, so
the parser implements a grammar captured from real toolchains (v4.32.0 at
the time of writing) and pins it with verbatim fixtures:

```
✖ [3/5] Building LakeProbe.B (117ms)          job marker (✖ ✔ ⚠, [n/m])
trace: .> LEAN_PATH=… lean … --json           trace block — skipped
warning: Path/File.lean:3:19: `old` has been deprecated: Use `new` instead
error: Path/File.lean:6:2: Type mismatch      multi-line message follows
  fun x => x                                   …continuation lines
error: Path/File.lean: bad import 'X.Y'       file diagnostic, no position
error: Lean exited with code 1                build-level, no file
Build completed successfully (5 jobs).        summary — closes any block
```

Rules discovered empirically and encoded in tests:

* Columns are **0-based Unicode codepoints** (verified with non-ASCII
  identifiers); lines are 1-based.
* Deprecation replacement is machine-readable **only** in the exact shape
  ``[Uu]se `Name` instead`` — custom `@[deprecated "…"]` messages are prose
  and must not be pattern-matched loosely.
* The `unusedSimpArgs` warning positions at the argument itself; its
  Hint/Note lines (with combining-char strikethrough art) are message body.
* `lake` replays cached logs on incremental builds → diagnostics must be
  deduplicated by (severity, path, line, col, message).
* `error(kind):` tags appear in direct `lean` output but not (currently)
  through lake; the parser accepts both.

If lake ever grows `--log-format=json`, `diagnostics.py` is the only module
that needs replacing — everything downstream consumes structured
`Diagnostic` values. (Upstream RFC material.)

## Safety rules, and why

1. **Suffix rule for renames.** The deprecation message names the constant
   fully qualified; the source may say `bar` (`open Foo` in scope), `Foo.bar`
   or `_root_.Foo.bar`. We rewrite only if the written token is a suffix of
   the deprecated name — dot-notation (`h.symm` for `Eq.symm`) fails this
   check by construction and is skipped instead of mangled.
2. **Fully-qualified replacements.** Preserving the user's qualification
   level would require resolving what's in scope at that position (a job for
   the elaborator, not a bot). FQNs are always unambiguous modulo shadowing,
   and the rebuild catches shadowing.
3. **Never prune `rw` lists.** Removing a rewrite step changes the proof
   term; removing a `simp` *lemma* changes only the lemma set, and the
   rebuild decides whether the goal still closes.
4. **Single-line splices only.** Multi-line simp lists would need real
   syntax trees; a wrong splice is worse than a skipped fix.
5. **Regression guard.** Deprecation aliases can be subtly wrong; simp sets
   interact. If a round increases the error count, revert it, stop, report.
6. **Seen-edit guard.** If a diagnostic persists after its edit was applied
   (pathological alias chains, macro-expanded positions), the identical edit
   is refused on later rounds and the loop terminates instead of spinning.
7. **The compiler is the oracle.** No fix is counted until a full
   `lake build` ran afterwards. `RepairOutcome.green` is literally
   `exit_code == 0`.


## v2: the suggestion engine

v1 could only *read* the compiler; v2 can *ask it questions*. The unit is a
probe: substitute a suggestion tactic into a copy of the file, elaborate,
harvest the `Try this:` info message the tactic emits, splice its text back.

```
ResqueezeFixer    ──┐          churnbot/engine.py (protocol + OneshotEngine)
                    ├─ probe ──┤
RecoverExactFixer ──┘          churnbot/repl.py   (acquisition + ReplEngine)
                               (both fixers live in fixers/resqueeze.py)
```

* **OneshotEngine** runs `lake env lean --json <scratch>` — structured JSON
  diagnostics, no setup, full import cost per probe.
* **ReplEngine** drives a toolchain-matched build of
  leanprover-community/repl (blank-line-delimited JSON over stdio, verified
  against the real binary). `split_header` separates the import block from
  the body; one REPL environment is created per distinct header and shared
  across probes, with body line numbers mapped back to file coordinates.
* **Acquisition** (`acquire_repl`): tag matching the toolchain version,
  else a `git log -- lean-toolchain` content scan; local
  `patches/<version>/*.patch` applied before building (escape hatch for
  unsupported toolchains); on macOS a failed link is retried with the
  system clang minus `-fuse-ld=lld` — the toolchain's bundled clang can be
  stalled/killed by Gatekeeper assessment (observed in production, on the
  machine this was developed on).

Probe-result trust rules (same philosophy as v1, one level up):

1. A suggestion is accepted only if the probe shows a `Try this:` at the
   probed line AND no error at that line — partial simplification with
   leftover goals is rejected up front.
2. `resqueeze` tries a ladder: bare `simp?` first, then `simp?` seeded with
   the surviving arguments; `at h` clauses ride along through both.
3. `unsolved goals` anchors at the `by`, so the fixer only acts when it can
   *uniquely* identify a single-line simp-family call in that block —
   multi-tactic ambiguity goes to the humans.
4. `recover-exact` only replaces an unknown identifier that is the entire
   right-hand side of a `:=` proof, is only enabled in aggressive mode, and
   its edits are labeled machine-found in the report.
5. The REPL is a suggestion source, never a verifier (repl#44): every
   applied edit still has to survive the real `lake build`.

Python compatibility: officially ≥ 3.11; runs on 3.9 (Apple's system
python) via a bundled minimal-TOML fallback — added after macOS system
policy started refusing every non-Apple python mid-development, which is
exactly the kind of environment a rescue tool should survive.

## v0.3: forensics and review UX

* **blame** (`churnbot/blame.py`): binary search over the dependency's
  commit range (`git rev-list --first-parent`, manifest-rev rewrite +
  forced checkout per probe, full state restore in a finally). The
  predicate is build success; the report says exactly what that means.
* **Interactive review**: the repair loop takes an `approve` callback; the
  CLI implementation renders per-edit before/after lines and prompts
  `[Y]/n/a/q`. Declines become "declined by the reviewer" skips in the
  report — the loop semantics (seen-edit guard, regression guard) are
  unchanged.
* **Dry-run diffs**: `apply_edits_to_text` (the pure core file writes also
  use) renders exactly what round 1 would do — preview and reality cannot
  drift.
* Build-time deltas in every report (broken → final); `churnbot init`
  scaffolding; `--zulip-out`; the Action mirrors the report into
  `$GITHUB_STEP_SUMMARY`.

## v0.4: import renames, tactic recovery, upstream context

* **import-renames** (`fixers/imports.py`): `bad import 'X'` rewritten from
  the user's explicit `[churnbot.module_renames]` map. The compiler cannot
  know where a module went, so this fixer acts only on user authority —
  which is why it lives in *every* mode, including conservative: with no
  mappings it never fires, and an unmapped move is skipped with the exact
  config line to add. Cascaded bad-imports (files importing the broken
  file) name modules that aren't in the map, skip harmlessly, and resolve
  when the loop rebuilds.
* **recover-exact, tactic position**: `exact <goneIdent>` as a whole
  tactic is now recoverable alongside `:= <goneIdent>` term proofs — the
  probe swaps the tactic for `exact?` and keeps the tactic form. Same
  aggressive-mode gate, same flagging.
* **Upstream changelog**: the bump records `git log --first-parent
  --oneline old..new` from the dependency checkout (best-effort, capped at
  50) and the report renders it as a collapsible Bump subsection — the
  reviewer sees what the bump absorbs without leaving the PR.

## Considered for v0.4 and rejected (bug-proneness over usefulness)

* **Per-diagnostic blame** ("first commit where *this* error appears"):
  line numbers and message details drift across upstream revisions, and an
  earlier-breaking revision can mask the target diagnostic entirely —
  confident misattribution would cost more trust than the feature earns.
  Whole-build blame stays, with its predicate stated plainly.
* **Auto-guessed import renames** (matching moved modules by filename or
  contents): a wrong import rewrite that still compiles is exactly the
  silent-semantic-drift failure churnbot promises not to have.
* **Cross-invocation pickled REPL environments** (repl#95): staleness
  invalidation against `.olean` state is a real bug farm; within-run env
  sharing already captures most of the win.
* **Lean-side multi-line simp surgery**: still the right v-next idea, but
  it means shipping compiled Lean per toolchain — deferred until the
  Python loop has real-world mileage.
