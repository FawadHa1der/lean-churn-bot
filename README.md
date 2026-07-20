# churnbot 🩹

**Automatic repair for downstream Lean 4 projects after a dependency bump —
mathlib or any other actively-developed Lake dependency.**

Every Lean project that depends on mathlib pays a recurring tax: bump the
dependency, watch the build break on renamed lemmas and stale `simp` sets,
fix a hundred mechanical papercuts by hand. Mathlib's own tracking issue
[#24212](https://github.com/leanprover-community/mathlib4/issues/24212) asks
for tooling "to drive automatic tactic replacements"; downstream maintainers
ship LLM-generated deprecation chores by hand today. churnbot automates
exactly — and *only* — the mechanical part:

```
$ churnbot run
● lake update mathlib …
● Round 1  lake build …
  build failing · 1 error(s) · 5 warning(s)
  🩹 deprecations: 4 fix(es) applied
  🩹 unknown-simp-lemma: 1 fix(es) applied
  ⏭ 1 left for humans
● Round 2  lake build …
  build green · 0 error(s) · 1 warning(s)
✅ build green · 5 automatic fix(es) · 1 left for humans · 3 build(s)
```

## The contract

churnbot is built around one rule, stated here so you can hold it to it:

> **Every edit corresponds to a specific compiler diagnostic, and no result
> is trusted until `lake build` confirms it.**

Concretely:

* **It never writes proofs.** No `sorry`, no tactic invention, no LLM. The
  only rewrites are the ones the compiler itself spells out.
* **It re-verifies every round.** Fix → rebuild → fix → rebuild, to a fixed
  point. "Success" is `lake build` exiting 0, nothing less.
* **It has a regression guard.** If a round of edits *increases* the error
  count, the round is reverted, the loop stops, and the report says so.
* **It skips loudly, not silently.** Anything it declines to touch (custom
  deprecation messages, dot-notation rewrites, multi-line simp lists, sole
  simp arguments) is listed under *needs human attention* with the exact
  compiler message and the reason it was skipped.

## What it fixes

| Fixer | Trigger (compiler diagnostic) | Action | Mode |
|---|---|---|---|
| `deprecations` | `` `Old.name` has been deprecated: Use `New.name` instead `` | Rename the identifier at the reported position | conservative+ |
| `unused-simp-args` | `This simp argument is unused:` (the `linter.unusedSimpArgs` warning) | Remove that argument from the simp list | standard+ |
| `unknown-simp-lemma` | `Unknown identifier` **inside a `simp only [...]` list** | Prune the vanished lemma (never in `rw` — that would change the proof) | standard+ |
| `resqueeze` | `` `simp` made no progress `` / `unsolved goals` at a simp call | Ask the elaborator via `simp?` and splice in its own `Try this:` answer — the move a human makes when a squeezed simp set rots | standard+ |
| `recover-exact` | `Unknown identifier` as the entire RHS of a `:=` term proof | `exact?` library search for a replacement proof; statement unchanged, term machine-found and flagged for review | aggressive only |

Modes: `conservative` ⊂ `standard` (default) ⊂ `aggressive`.
Individual fixers can be toggled in `churnbot.toml`.

## The suggestion engine (v2)

The last two fixers *probe*: they substitute `simp?`/`exact?` into a copy of
the file, elaborate it, and harvest the compiler's `Try this:` answer. Two
interchangeable backends do the elaboration:

* **oneshot** — `lake env lean --json` on a scratch copy. Zero setup; pays
  full import elaboration per probe.
* **repl** — a toolchain-matched build of
  [leanprover-community/repl](https://github.com/leanprover-community/repl),
  acquired automatically: churnbot reads your `lean-toolchain`, checks its
  cache (`~/.cache/churnbot`), and otherwise clones the repo, checks out the
  release matching your toolchain (tag first, then a `lean-toolchain`
  history scan), builds it, and caches the binary. Imports are then loaded
  **once** as a REPL environment and shared across all probes — the
  difference between minutes and seconds when a bump breaks many files.

`--engine auto` (default) uses the REPL when acquirable and falls back to
oneshot with a printed reason; `--engine repl|oneshot` forces a backend.
`churnbot setup-repl` pre-builds the binary (wire it to a CI cache keyed on
your toolchain). Two escape hatches ship for rough edges: local patches
(`~/.cache/churnbot/repl/patches/<version>/*.patch` are applied before
building — for toolchains the repl repo doesn't cleanly support) and an
automatic macOS link fallback (on machines where Gatekeeper stalls the
toolchain's bundled clang, the final link is retried with the system clang;
found on a real machine, kept for the next person).

REPL output is treated strictly as a *suggestion source* — it is known to be
less strict than a batch build in corner cases
([repl#44](https://github.com/leanprover-community/repl/issues/44)) — so
nothing it says bypasses the `lake build` verification loop.

## 🕵️ `churnbot blame`: who broke me?

When a bump breaks something churnbot can't fix, the next question is
human: *which upstream change did this?* churnbot knows the dependency's
old and new revisions from the bump, and the checkout under
`.lake/packages/` is a real git clone — so with `--blame` (or
`blame = true` in the config) a still-red run bisects the commit range,
rebuilding at each midpoint, and puts the answer in the PR report:

> **First breaking upstream commit**
> `abc123def456` — refactor: remove `Foo.hard_gone`
> A. Author (2026-07-01) · range `111…`…`222…` (9 commits, 4 extra builds)

There is also a standalone `churnbot blame --good REV` for ad-hoc forensics.
Honest scope: the predicate is "does the build succeed at this revision," so
it names the first commit that broke the *build* — with several breakages in
one range, the earliest wins. The build budget is capped
(`blame_max_builds`, default 16 ≈ a 65k-commit range) and the project is
always restored to the bumped state afterwards.

## Reviewing churnbot's work

* `churnbot repair --dry-run` prints the **full unified diff** of what
  round 1 would change — nothing is modified.
* `churnbot repair --interactive` shows every proposed edit as a one-line
  before/after and asks `[Y]es / [n]o / [a]ll / [q]uit`. Declined fixes are
  recorded in the report as "declined by the reviewer". The best way to
  build trust on a repo churnbot has never touched.
* `churnbot init [--workflow]` writes a commented `churnbot.toml` (and the
  CI workflow) — one-command onboarding, never overwrites existing files.
* Every report includes the **build-time delta** (broken → final), and
  `--zulip-out FILE` emits a paste-ready summary for the community Zulip.
  In CI, the report also lands on the Actions run-summary page.

Safety details that matter:

* Deprecation rewrites only happen when the source token is a *suffix* of
  the deprecated name (handles `open` shortening). Dot-notation like
  `h.symm` never matches and is left to you — textual replacement there
  would be wrong.
* Columns are treated as 0-based Unicode codepoints, which is what Lean
  emits — verified end-to-end with non-ASCII identifiers in the test suite.
* Replacements are written fully qualified. Correct, occasionally more
  verbose than idiomatic; the diff is yours to polish.

## Not mathlib-specific

Everything churnbot keys on is a **Lean-core or Lake convention**: the
`@[deprecated]` attribute, the `unusedSimpArgs` linter, `simp?`/`exact?`
`Try this:` output, `lake update` / `lake-manifest.json`, `lean-toolchain`
sync, and git dependencies (for blame). `dependency = "mathlib"` is merely
the default — point it at batteries, aesop, cslib, verso, iris-lean, or
your own library, exactly as churnbot's own test suite does (its e2e tests
never touch mathlib at all). Library authors can equally recommend churnbot
to *their* downstream users. Two practical notes off-mathlib: the automatic
cache step only exists for mathlib (`cache_command` is configurable), and
the deprecation fixer is only as strong as upstream's `@[deprecated]`-alias
hygiene — where aliases are missing, the re-squeeze/recovery/blame layers
carry the load instead.

## Quickstart (CLI)

Requires Python ≥ 3.11 and [elan](https://leanprover-community.github.io/get_started.html).
No Python dependencies — the standard library only. (Best-effort
compatibility down to Python 3.9 — Apple's system python — via a bundled
minimal-TOML fallback; the full test suite runs on 3.9 in CI.)

```sh
git clone <this repo> && cd lean-churn-bot

# point --dir at your downstream Lean project:
python3 -m churnbot doctor  --dir ~/my-lean-project    # environment check
python3 -m churnbot run     --dir ~/my-lean-project    # bump + repair + report
python3 -m churnbot repair  --dir ~/my-lean-project --dry-run   # preview only
```

`run` = `lake update mathlib` → sync `lean-toolchain` from mathlib →
`lake exe cache get` → repair loop → report (`--out report.md`, `--json`
for machines).

## Quickstart (GitHub Action)

Copy [`examples/churnbot.yml`](examples/churnbot.yml) into
`.github/workflows/` of your project. Every Monday (and on demand) it opens
a PR with **two commits** — the bump, then the repairs — titled either
`chore: bump mathlib (build green ✅)` or `… (needs human attention 🔴)`,
with the full report as the PR body. It updates the same branch on
subsequent runs rather than piling up PRs.

## See it work in 60 seconds

No mathlib download needed — the demo builds a miniature upstream library
(as a real git repo), a downstream project pinned to v1, then ships an
upstream v2 with renames-behind-`@[deprecated]`-aliases, a deleted lemma,
and a prose-only deprecation:

```sh
python3 scripts/demo.py
```

Transcript from a real run (Lean v4.32.0):

```
▸ Upstream ships v2: lemmas renamed behind @[deprecated] aliases, one lemma
  deleted, one deprecated with a prose-only message.

▸ Now the one command a downstream maintainer would run: churnbot run
● lake update upstream …
● Round 1  lake build …
  build failing · 1 error(s) · 5 warning(s)
  🩹 deprecations: 4 fix(es) applied
  🩹 unknown-simp-lemma: 1 fix(es) applied
  ⏭ 1 left for humans
● Round 2  lake build …
  build green · 0 error(s) · 1 warning(s)
✅ build green · 5 automatic fix(es) · 1 left for humans · 3 build(s)
```

and the corresponding source diff, produced by churnbot:

```diff
-example : 3 = 3 := Upstream.old_top
+example : 3 = 3 := Upstream.new_top

 open Upstream in
-example : 2 = 2 := old_thm
+example : 2 = 2 := Upstream.new_thm

 example (n : Nat) : n + 0 = n := by
-  simp only [Upstream.add_zero', Upstream.foo_simp]
+  simp only [Upstream.add_zero]

 example : 3 = 3 := by
-  have hé : 3 = 3 := Upstream.old_top
+  have hé : 3 = 3 := Upstream.new_top
```

The prose-only deprecation was *not* touched; it appears in the report under
*needs human attention* with the compiler's message.

**Act 2** of the same demo shows the suggestion engine on a nastier bump —
deleted simp lemmas and a *statement changed under the same name* — where no
textual fix can help. churnbot asks the elaborator instead (transcript from
a real run, REPL engine):

```
● Round 1  lake build …
  build failing · 6 error(s) · 0 warning(s)
  🩹 recover-exact: 1 fix(es) applied
  🩹 resqueeze: 3 fix(es) applied
● Round 2  lake build …
  build green · 0 error(s) · 0 warning(s)
✅ build green · 4 automatic fix(es) · 0 left for humans · 3 build(s)
```

```diff
 example (n : Nat) : n + 0 = n := by
-  simp only [Upstream.combo_simp]
+  simp only [Nat.add_zero]

-example (n : Nat) : (n + 0) * 1 = n := by simp only [Upstream.strong_simp]
+example (n : Nat) : (n + 0) * 1 = n := by simp only [Nat.add_zero, Nat.mul_one]

 example (n : Nat) (h : n + 0 = 7) : n = 7 := by
-  simp only [Upstream.at_lemma] at h
+  simp only [Nat.add_zero] at h
   exact h
```

Every replacement above is the compiler's own `Try this:` output, spliced in
verbatim and re-verified by the rebuild.

## Tests

158 tests at three levels; the whole suite is designed to be independently
reproducible by anyone in a couple of minutes:

```sh
scripts/test.sh          # 129 unit tests, ~3s, no Lean required
scripts/test.sh --e2e    # + 29 end-to-end tests against a real toolchain
CHURNBOT_E2E_ACQUIRE=1 scripts/test.sh --e2e   # + full REPL clone→build acquisition
```

* **Unit** — the diagnostic parser is tested against *verbatim captured*
  `lake build` / `lean --json` output (`tests/fixtures/`), not hand-typed
  approximations; the edit engine against unicode/CRLF/overlap edge cases;
  every fixer against its skip conditions as well as its fixes; the REPL
  wire protocol against a scripted fake REPL process; acquisition (tag
  matching, toolchain-history scan, patches, build failure) against a fake
  git repo and a shimmed lake.
* **Integration** — the repair loop runs against a scripted fake compiler
  covering multi-round convergence, staged diagnostic discovery, the
  regression guard, fixer fallthrough, and termination on pathological
  suggestions.
* **End-to-end** — real `lake update`, real builds, real REPL sessions,
  real edits, on miniature upstream/downstream pairs (`tests/e2e/`):
  deprecation repair to green; honest exit-1 on a hard deletion; all three
  re-squeeze shapes (sole-argument deletion, statement drift, `at h`)
  repaired to green **by both engines with byte-identical results**;
  aggressive-mode `exact?` recovery; standard mode proven to leave the same
  case alone; blame bisecting a real git history through real builds and
  naming the breaking commit (not the benign one beside it); the
  interactive prompt loop driven through real stdin; and (gated) the full
  REPL clone→checkout→build→protocol acquisition path into an empty cache.

## Configuration

`churnbot.toml` in your project root (everything optional):

```toml
[churnbot]
dependency = "mathlib"
mode = "standard"                 # or "conservative"
max_rounds = 10
cache_command = "lake exe cache get"   # "" disables
sync_toolchain = true
exclude = ["Vendored/", "Wip.lean"]    # never touch these paths

[churnbot.fixers]
unknown-simp-lemma = false        # per-fixer override
```

## Limitations (honest ones)

* **Hard renames without `@[deprecated]` aliases are not fixable.** churnbot
  has no rename database; it acts only on compiler evidence. Mathlib is
  disciplined about leaving aliases, which is exactly why this works as well
  as it does. What it can't fix, it reports.
* **The output grammar is empirical.** The parser is built from (and tested
  against) verbatim output of Lean v4.32/current lake. Older toolchains that
  format diagnostics differently may parse incompletely — fixtures and PRs
  welcome. A future `lake build --log-format=json` would make this obsolete,
  and that would be a good thing.
* **Deprecations surfaced via macros** can report positions where the
  written token doesn't match the deprecated name; churnbot skips these
  (correctly, but they land on the human pile).
* **Multi-line `simp only [...]` lists are not pruned or re-squeezed** —
  single-line splices only. Skipped with a reason, never mangled. Same for
  `unsolved goals` in tactic blocks with more than one simp call: the fixer
  refuses to guess which one to re-squeeze.
* **`simp` nondeterminism**: removing an "unused" simp argument trusts the
  linter on the platform where churnbot ran. The rebuild verifies it there;
  cross-platform simp-set divergence is out of scope (use `conservative`
  mode if this worries you).
* **Re-squeezed simp sets and `exact?`-found terms are the compiler's
  answers, not the original author's intent.** A re-squeeze can silently
  change *how* a goal closes even though it closes; an `exact?` term proves
  the unchanged statement but may be an unidiomatic proof (we've watched it
  pick `Nat.digitChar_eq_five.mp rfl` over `rfl`). This is why
  `recover-exact` is aggressive-mode-only and every such edit is flagged in
  the report.
* **The REPL binary is toolchain-coupled.** Acquisition handles released
  toolchains the repl repo supports; brand-new nightlies may have no
  matching revision (the error says so; the patches directory and
  `--engine oneshot` are the escape hatches — oneshot always works).
* **Import churn (`bad import 'Mathlib.X'`) is detected and reported but not
  auto-fixed** — module moves carry no machine-readable forwarding address.
* **Windows is untested.** Development and CI run on macOS/Linux; the
  diagnostic-path parsing assumes POSIX-style paths. Lean CI in this
  ecosystem is overwhelmingly Linux, but if you run churnbot on Windows,
  reports (good or bad) are welcome.
* **It has not yet been run against a real FLT-sized mathlib bump**; the
  e2e suite is a faithful miniature, not the real ocean. If you try it on a
  real project, open an issue with the report — that's the most valuable
  contribution possible right now.

## Anticipated objections, answered up front

**"A green build isn't the same as the proof I meant."** Correct, and
churnbot's scope is drawn around that: statements are never altered, proof
*content* is only touched where the compiler itself supplies the
replacement, and the two places where a proof's route can genuinely change
(re-squeezed simp sets, `exact?` terms) are mode-gated, flagged in the
report, and reviewable per-edit in `--interactive` mode. If you trust
nothing else, run `conservative` mode: pure deprecation renames, which
resolve to the same declarations by construction.

**"Lean's output format will drift and this will silently rot."** The
parser is pinned by verbatim fixtures, a weekly canary CI job runs the e2e
suite against the *latest stable* toolchain to catch format drift the week
it ships, and the module boundary is drawn so that a future structured
`lake` output replaces one file (`diagnostics.py`). We consider upstream
structured build output the correct long-term fix and would happily
deprecate our own parser in its favor.

**"Is this AI slop?"** No model is involved. Every replacement string is
authored by the Lean toolchain (deprecation hints, `Try this:` output);
churnbot is deterministic plumbing around the compiler, and every PR footer
says exactly that. It is compatible-by-construction with mathlib's AI
contribution policy because there is nothing generative to disclose.

**"Bot PRs are noise."** churnbot updates one branch in place (no PR
piles), runs on your schedule, only ever acts on repos that installed it,
and its PR is designed to be *shorter to review than the manual bump would
have been to write* — two commits, per-file diffs, and an explicit list of
what it deliberately didn't touch.

**"It doesn't fix the hard breakage."** True, and it says so — that part of
the design is the point. For what it can't fix, it ships the next-best
thing: `blame` names the upstream commit responsible, so the human starts
at the cause instead of the symptom.

**"Automation like this lets upstream break people carelessly."** The
opposite incentive applies: every churnbot report quantifies downstream
breakage and names breaking commits, making churn *visible* — data that
today evaporates into maintainers' private mornings.

## Why the community can trust this (acceptance criteria)

Design choices mapped to observed Lean-community norms:

1. **Compiler-evidenced edits only** — same philosophy as the
   `linter.unusedSimpArgs` hints and `update_deprecations`-style prototypes
   discussed in [mathlib4#24212](https://github.com/leanprover-community/mathlib4/issues/24212).
2. **No AI-generated content** — PRs disclose churnbot authorship in the
   body; compliant with mathlib's AI contribution policy by construction
   (there is nothing generative to disclose).
3. **Two-commit PRs** (bump, then repairs) so reviewers can see the
   mechanical diff in isolation.
4. **Zero dependencies, stdlib Python** — reviewable in one sitting;
   the same choice queueboard and other community CI tooling made.
5. **Apache-2.0**, matching mathlib.
6. **Everything reproducible** — the demo and e2e suite run on any machine
   with elan in about a minute, no mathlib download, no network beyond the
   toolchain.

## Design

See [docs/design.md](docs/design.md) for the architecture (diagnostic
parser → fixers → repair loop → report), the empirical output-grammar notes,
and the reasoning behind each safety rule.

## License

Apache-2.0.
