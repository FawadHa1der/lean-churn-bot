"""churnbot command-line interface.

Exit codes:
    0  success (build green; repairs may or may not have been needed)
    1  build still failing after repair (report was still generated)
    2  environment / configuration / usage error
"""

from __future__ import annotations

import argparse
import os
import shutil
import sys
from pathlib import Path

import difflib

from . import __version__
from .blame import BlameError, commit_log, manifest_rev, run_blame
from .config import Config, ConfigError, load_config
from .diagnostics import BuildOutput
from .edits import (apply_edits_to_text, group_edits, read_text_exact,
                    write_text_exact)
from .engine import OneshotEngine
from .fixers import ENGINE_FIXERS
from .lake import Lake, LakeError
from .repair import ProgressReporter, RepairOutcome, Round, run_repair
from .repl import (REPL_GIT_URL, ReplAcquisitionError, ReplEngine,
                   acquire_repl, default_cache_dir, project_toolchain)
from .report import (render_json, render_markdown, render_pr_body,
                     render_zulip, summary_line)


class Style:
    def __init__(self, enabled: bool):
        c = lambda code: (lambda s: f"\x1b[{code}m{s}\x1b[0m") if enabled else (lambda s: s)
        self.bold, self.dim = c("1"), c("2")
        self.red, self.green, self.yellow, self.cyan = c("31"), c("32"), c("33"), c("36")


class CliProgress(ProgressReporter):
    def __init__(self, style: Style, verbose: bool):
        self.s = style
        self.verbose = verbose

    def round_started(self, number: int) -> None:
        print(f"{self.s.bold('●')} Round {number}  {self.s.dim('lake build …')}",
              flush=True)

    def build_finished(self, build: BuildOutput) -> None:
        n_err = len(build.errors)
        n_warn = len(build.warnings)
        state = self.s.green("green") if build.ok else self.s.red("failing")
        print(f"  build {state} · {n_err} error(s) · {n_warn} warning(s)")
        if self.verbose and not build.ok:
            for d in build.errors[:10]:
                print(self.s.dim(f"    {d.location}: {d.message}"))

    def edits_applied(self, round_: Round) -> None:
        by_desc: dict[str, int] = {}
        applied = set(round_.applied_edits)
        for p in round_.proposals:
            for e in p.edits:
                if e in applied:
                    by_desc[p.fixer] = by_desc.get(p.fixer, 0) + 1
        for fixer, n in sorted(by_desc.items()):
            print(f"  {self.s.cyan('🩹')} {fixer}: {n} fix(es) applied")
        skipped = [p for p in round_.proposals if not p.fixable]
        if skipped:
            print(f"  {self.s.yellow('⏭')} {len(skipped)} left for humans")

    def round_reverted(self, round_: Round) -> None:
        print(self.s.red("  ↩ round reverted: edits increased the error count"))


def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="churnbot",
        description="Repair a downstream Lean project after a dependency bump. "
                    "Every fix is compiler-evidenced and rebuild-verified.",
    )
    p.add_argument("--version", action="version", version=f"churnbot {__version__}")
    sub = p.add_subparsers(dest="command", required=True)

    def common(sp: argparse.ArgumentParser) -> None:
        sp.add_argument("--dir", type=Path, default=Path("."),
                        help="project root (default: current directory)")
        sp.add_argument("--mode",
                        choices=("conservative", "standard", "aggressive"),
                        help="fixer set (default from churnbot.toml, else standard)")
        sp.add_argument("--max-rounds", type=int, help="repair round budget")
        sp.add_argument("--json", action="store_true",
                        help="print a machine-readable JSON report to stdout")
        sp.add_argument("--out", type=Path, metavar="FILE",
                        help="write the markdown report to FILE")
        sp.add_argument("--no-color", action="store_true")
        sp.add_argument("--verbose", action="store_true",
                        help="echo error locations during builds")

    run_p = sub.add_parser("run", help="bump the dependency, repair, report")
    bump_p = sub.add_parser("bump", help="bump the dependency only (lake update + toolchain sync)")
    repair_p = sub.add_parser("repair", help="repair the current state, no bump")
    doctor_p = sub.add_parser("doctor", help="check the environment and configuration")
    setup_p = sub.add_parser(
        "setup-repl",
        help="pre-build the toolchain-matched REPL binary (useful in CI, "
             "so later runs hit the cache)")
    blame_p = sub.add_parser(
        "blame",
        help="bisect the dependency's commit range to name the first "
             "upstream commit that breaks this project")
    init_p = sub.add_parser(
        "init", help="write a commented churnbot.toml (and, with "
                     "--workflow, a GitHub Actions workflow) into the project")

    for sp in (run_p, bump_p, repair_p, doctor_p, setup_p, blame_p, init_p):
        common(sp)
    for sp in (run_p, repair_p):
        sp.add_argument("--engine", choices=("auto", "repl", "oneshot"),
                        help="suggestion engine for resqueeze/recovery fixers "
                             "(default: auto — use the REPL when available, "
                             "fall back to one-shot elaboration)")
        sp.add_argument("--interactive", action="store_true",
                        help="review every proposed fix at a prompt before "
                             "it is applied")
        sp.add_argument("--zulip-out", type=Path, metavar="FILE",
                        help="also write a paste-ready Zulip summary to FILE")
        sp.add_argument("--pr-body", type=Path, metavar="FILE",
                        help="also write a GitHub-safe report to FILE, "
                             "guaranteed under the 64K PR-body limit "
                             "(diffs/lists degrade gracefully; --out keeps "
                             "the full version)")
    run_p.add_argument("--blame", action="store_true",
                       help="if the build is still red after repair, bisect "
                            "the bumped range and name the first upstream "
                            "commit that breaks the build")
    blame_p.add_argument("--good", metavar="REV",
                         help="last known-good dependency revision "
                              "(default: requires a preceding `churnbot run`)")
    blame_p.add_argument("--bad", metavar="REV",
                         help="known-bad revision (default: the currently "
                              "pinned one from lake-manifest.json)")
    init_p.add_argument("--workflow", action="store_true",
                        help="also write .github/workflows/churnbot.yml")
    for sp in (run_p, bump_p):
        sp.add_argument("--dependency", help="lake dependency to bump (default: mathlib)")
        sp.add_argument("--no-cache", action="store_true",
                        help="skip the cache command after bumping")
        sp.add_argument("--cache-command", metavar="CMD",
                        help="command to fetch build caches after the bump "
                             "(default: `lake exe cache get` for mathlib; "
                             "pass an empty string to disable)")
    for sp in (run_p, repair_p):
        sp.add_argument("--dry-run", action="store_true",
                        help="show what round 1 would change; modify nothing")
    return p


def _load(args: argparse.Namespace) -> Config:
    cfg = load_config(args.dir)
    if getattr(args, "mode", None):
        cfg.mode = args.mode
    if getattr(args, "max_rounds", None):
        cfg.max_rounds = args.max_rounds
    if getattr(args, "dependency", None):
        cfg.dependency = args.dependency
    if getattr(args, "cache_command", None) is not None:
        cfg.cache_command = args.cache_command
    if getattr(args, "engine", None):
        cfg.engine = args.engine
    cfg.validate()
    return cfg


def _make_engine(root: Path, cfg: Config, style: Style):
    """Build the suggestion engine, or None when no enabled fixer needs one."""
    if not any(f in cfg.enabled_fixers for f in ENGINE_FIXERS):
        return None
    cache_dir = Path(cfg.repl_cache_dir) if cfg.repl_cache_dir else default_cache_dir()
    if cfg.engine in ("auto", "repl"):
        toolchain = project_toolchain(root)
        if toolchain is None:
            if cfg.engine == "repl":
                raise LakeError(
                    "--engine repl needs a lean-toolchain file to pick the "
                    "matching REPL version")
            print(style.dim("  no lean-toolchain file; using one-shot probes"))
        else:
            try:
                binary = acquire_repl(
                    toolchain, cache_dir,
                    cfg.repl_git_url or REPL_GIT_URL,
                    log=lambda s: print(style.dim(f"  repl: {s}"), flush=True))
                print(style.dim(f"  suggestion engine: repl ({toolchain})"))
                return ReplEngine(root, binary)
            except ReplAcquisitionError as exc:
                if cfg.engine == "repl":
                    raise LakeError(str(exc))
                print(style.yellow(f"  repl unavailable ({exc}); "
                                   "falling back to one-shot probes"))
    print(style.dim("  suggestion engine: oneshot (lake env lean)"))
    return OneshotEngine(root)


def _do_bump(root: Path, cfg: Config, lake: Lake, style: Style,
             skip_cache: bool) -> dict:
    info: dict = {"dependency": cfg.dependency}
    old_rev = manifest_rev(root, cfg.dependency)
    print(f"{style.bold('●')} lake update {cfg.dependency} …", flush=True)
    res = lake.update(cfg.dependency)
    if res.exit_code != 0:
        tail = "\n".join(res.output.splitlines()[-15:])
        raise LakeError(f"lake update failed (exit {res.exit_code}):\n{tail}")
    info["lake update"] = "ok"
    new_rev = manifest_rev(root, cfg.dependency)
    if old_rev and new_rev:
        info["old_rev"], info["new_rev"] = old_rev, new_rev
        if old_rev != new_rev:
            info["revision"] = f"`{old_rev[:12]}` → `{new_rev[:12]}`"
            info["_commits"] = commit_log(root, cfg.dependency,
                                          old_rev, new_rev)

    if cfg.sync_toolchain:
        change = lake.sync_toolchain(cfg.dependency)
        if change:
            old, new = change
            info["toolchain"] = f"`{old or '(none)'}` → `{new}`"
            print(f"  toolchain synced: {old or '(none)'} → {new}")

    cache_cmd = None if skip_cache else cfg.effective_cache_command()
    if cache_cmd:
        print(f"{style.bold('●')} {cache_cmd} …", flush=True)
        res = lake.run_shell(cache_cmd)
        info["cache"] = "ok" if res.exit_code == 0 else f"failed (exit {res.exit_code}, continuing)"
        if res.exit_code != 0:
            print(style.yellow(f"  cache command failed (exit {res.exit_code}); "
                               "continuing — the build will just be slower"))
    return info


def _print_dry_run_diffs(root: Path, outcome: RepairOutcome,
                         style: Style) -> int:
    """Render the diffs round 1 would apply; returns the edit count."""
    proposals = [p for r in outcome.rounds for p in r.proposals if p.fixable]
    all_edits = [e for p in proposals for e in p.edits]
    for path, file_edits in group_edits(all_edits).items():
        try:
            before = read_text_exact(root / path)
        except OSError:
            continue
        after, _, _ = apply_edits_to_text(before, file_edits)
        diff = difflib.unified_diff(
            before.splitlines(keepends=True), after.splitlines(keepends=True),
            fromfile=f"a/{path}", tofile=f"b/{path}")
        for line in diff:
            line = line.rstrip("\n")
            if line.startswith("+") and not line.startswith("+++"):
                print(style.green(line))
            elif line.startswith("-") and not line.startswith("---"):
                print(style.red(line))
            elif line.startswith("@@"):
                print(style.cyan(line))
            else:
                print(style.dim(line))
    return len(all_edits)


def _interactive_approver(root: Path, style: Style):
    state = {"rest": None}   # None → keep asking; "yes"/"no" → decided

    def approve(proposals) -> set:
        accepted: set = set()
        for p in proposals:
            for e in p.edits:
                if state["rest"] == "yes":
                    accepted.add(e)
                    continue
                if state["rest"] == "no":
                    continue
                try:
                    old_line = read_text_exact(
                        root / e.path).splitlines()[e.line - 1]
                except (OSError, IndexError):
                    old_line = ""
                new_line = (old_line[: e.col_start] + e.replacement
                            + old_line[e.col_end:])
                print(f"\n{style.bold(f'{e.path}:{e.line}')}  "
                      f"{style.dim('(' + p.fixer + ')')}")
                print(style.red(f"  - {old_line}"))
                print(style.green(f"  + {new_line}"))
                while True:
                    try:
                        ans = input("  apply? [Y]es / [n]o / [a]ll / [q]uit: ")
                    except EOFError:
                        ans = "q"
                    ans = ans.strip().lower()
                    if ans in ("", "y", "n", "a", "q"):
                        break
                if ans in ("", "y"):
                    accepted.add(e)
                elif ans == "a":
                    state["rest"] = "yes"
                    accepted.add(e)
                elif ans == "q":
                    state["rest"] = "no"
        return accepted

    return approve


def _finish(root: Path, outcome: RepairOutcome, bump_info: dict | None,
            args: argparse.Namespace, style: Style, blame=None) -> int:
    md = render_markdown(root, outcome, bump_info, blame=blame)
    if args.out:
        args.out.write_text(md, encoding="utf-8")
        print(style.dim(f"report written to {args.out}"))
    if getattr(args, "pr_body", None):
        body = render_pr_body(root, outcome, bump_info, blame=blame)
        args.pr_body.write_text(body, encoding="utf-8")
        print(style.dim(f"PR body ({len(body):,} chars, GitHub-safe) "
                        f"written to {args.pr_body}"))
    if getattr(args, "zulip_out", None):
        args.zulip_out.write_text(render_zulip(outcome, bump_info, blame),
                                  encoding="utf-8")
        print(style.dim(f"zulip summary written to {args.zulip_out}"))
    if args.json:
        print(render_json(root, outcome, bump_info), end="")

    line = summary_line(outcome)
    mark = style.green("✅") if outcome.green else style.red("🔴")
    print(f"{mark} {line}")
    if blame is not None and getattr(blame, "first_bad_rev", None):
        print(f"   🕵️ first breaking upstream commit: "
              f"{style.bold(blame.first_bad_rev[:12])} — {blame.subject}")
    if getattr(args, "dry_run", False):
        n = _print_dry_run_diffs(root, outcome, style)
        print(style.yellow(f"   (dry run — nothing was modified; {n} fix(es) "
                           "would be applied in round 1)"))
    return 0 if outcome.green else 1


def _cmd_doctor(root: Path, cfg: Config, lake: Lake, style: Style) -> int:
    ok = True

    def check(label: str, passed: bool, hint: str = "") -> None:
        nonlocal ok
        mark = style.green("✓") if passed else style.red("✗")
        print(f" {mark} {label}" + (f"  {style.dim(hint)}" if hint and not passed else ""))
        ok = ok and passed

    check("lake on PATH", lake.available(), "install elan: https://leanprover-community.github.io/get_started.html")
    check("lakefile present", any((root / n).exists()
          for n in ("lakefile.toml", "lakefile.lean")), f"no lakefile in {root}")
    if not (root / "lean-toolchain").exists():
        print(f" {style.yellow('•')} no lean-toolchain file "
              f"{style.dim('(elan default will be used; fine for libraries)')}")
    manifest = root / "lake-manifest.json"
    check("lake-manifest.json present", manifest.exists(), "run `lake update` once first")
    if manifest.exists():
        check(f"dependency '{cfg.dependency}' in manifest",
              f'"{cfg.dependency}"' in manifest.read_text(encoding="utf-8"),
              f"configured dependency {cfg.dependency!r} not found — "
              "set [churnbot].dependency in churnbot.toml")
    check("git on PATH", shutil.which("git") is not None,
          "needed by lake update for git dependencies")
    print(f"   mode={cfg.mode} fixers={', '.join(cfg.enabled_fixers)} "
          f"max_rounds={cfg.max_rounds}")
    if any(f in cfg.enabled_fixers for f in ENGINE_FIXERS):
        toolchain = project_toolchain(root)
        cache_dir = (Path(cfg.repl_cache_dir) if cfg.repl_cache_dir
                     else default_cache_dir())
        cached = (toolchain is not None and
                  (cache_dir / "repl" / toolchain.rsplit(":", 1)[-1] / "repl").exists())
        state = ("cached" if cached else
                 "will be built on first use (or run `churnbot setup-repl`)")
        print(f"   engine={cfg.engine} · repl binary: {state}")
    return 0 if ok else 2


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    use_color = (not args.no_color and sys.stdout.isatty()) or bool(os.environ.get("FORCE_COLOR"))
    style = Style(use_color)

    root = args.dir.resolve()
    if not root.is_dir():
        print(f"error: {root} is not a directory", file=sys.stderr)
        return 2

    try:
        cfg = _load(args)
    except ConfigError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    lake = Lake(root, build_args=cfg.build_args)
    progress = CliProgress(style, args.verbose)

    try:
        if args.command == "doctor":
            return _cmd_doctor(root, cfg, lake, style)

        if not lake.available():
            print("error: `lake` not found on PATH — install elan first "
                  "(churnbot doctor for details)", file=sys.stderr)
            return 2

        if args.command == "setup-repl":
            toolchain = project_toolchain(root)
            if toolchain is None:
                print("error: no lean-toolchain file — cannot pick a REPL "
                      "version", file=sys.stderr)
                return 2
            cache_dir = (Path(cfg.repl_cache_dir) if cfg.repl_cache_dir
                         else default_cache_dir())
            binary = acquire_repl(
                toolchain, cache_dir, cfg.repl_git_url or REPL_GIT_URL,
                log=lambda s: print(style.dim(f"  repl: {s}"), flush=True))
            print(f"{style.green('✅')} REPL ready for {toolchain}: {binary}")
            return 0

        if args.command == "init":
            from .scaffold import write_scaffold
            for rel, status in write_scaffold(root, args.workflow):
                mark = style.green("✓") if status == "created" else style.yellow("•")
                print(f" {mark} {rel} ({status})")
            print(style.dim("next: `churnbot doctor`, then `churnbot repair "
                            "--dry-run` to see what it would do today"))
            return 0

        if args.command == "blame":
            bad = args.bad or manifest_rev(root, cfg.dependency)
            if not args.good or not bad:
                print("error: blame needs --good REV (and a pinned bad "
                      "revision in lake-manifest.json or --bad REV)",
                      file=sys.stderr)
                return 2
            result = run_blame(root, lake, cfg.dependency, args.good, bad,
                               cfg.blame_max_builds,
                               progress=lambda s: print(style.dim(f"  {s}"),
                                                        flush=True))
            print(f"{style.bold('🕵️ first breaking commit:')} "
                  f"{result.first_bad_rev[:12]} — {result.subject}")
            print(f"   {result.author} ({result.date}) · "
                  f"{result.candidates} commits bisected in "
                  f"{result.builds_used} builds")
            return 0

        bump_info = None
        if args.command in ("run", "bump"):
            bump_info = _do_bump(root, cfg, lake, style, args.no_cache)

        if args.command == "bump":
            print(f"{style.green('✅')} bump complete — run `churnbot repair` next")
            return 0

        engine = _make_engine(root, cfg, style)
        approve = (_interactive_approver(root, style)
                   if getattr(args, "interactive", False) else None)
        try:
            outcome = run_repair(root, cfg, lake, progress,
                                 dry_run=getattr(args, "dry_run", False),
                                 engine=engine, approve=approve)
        finally:
            if engine is not None:
                engine.close()

        blame_result = None
        if (args.command == "run" and not outcome.green
                and (getattr(args, "blame", False) or cfg.blame)
                and not getattr(args, "dry_run", False)
                and bump_info is not None
                and bump_info.get("old_rev") and bump_info.get("new_rev")
                and bump_info["old_rev"] != bump_info["new_rev"]):
            print(f"{style.bold('●')} still red — bisecting "
                  f"{cfg.dependency} to find the breaking commit …",
                  flush=True)
            # Bisect against the PRISTINE pre-repair tree: the repaired tree
            # may reference names that only exist late in the range, which
            # would make early revisions fail artificially and blame point
            # at the wrong commit. Restore the repairs afterwards.
            repaired = {p: read_text_exact(root / p)
                        for p in outcome.snapshots}
            try:
                for p, content in outcome.snapshots.items():
                    write_text_exact(root / p, content)
                blame_result = run_blame(
                    root, lake, cfg.dependency,
                    bump_info["old_rev"], bump_info["new_rev"],
                    cfg.blame_max_builds,
                    progress=lambda s: print(style.dim(f"  {s}"), flush=True))
            except BlameError as exc:
                print(style.yellow(f"  blame could not run: {exc}"))
            finally:
                for p, content in repaired.items():
                    write_text_exact(root / p, content)

        return _finish(root, outcome, bump_info, args, style,
                       blame=blame_result)

    except (LakeError, ReplAcquisitionError, BlameError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print("\ninterrupted", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
