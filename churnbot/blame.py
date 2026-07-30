"""`churnbot blame`: name the upstream commit that broke you.

After a bump breaks a downstream project in a way churnbot can't (or
shouldn't) fix, the next question is always human: *which upstream change
did this?* churnbot already knows the dependency's old and new revisions
from the bump, and the dependency checkout under `.lake/packages/<dep>` is a
real git clone — so it can binary-search the commit range, rebuilding the
project at each midpoint, and report the first commit at which the build
breaks, with its subject and author, straight into the PR report.

Mechanics: for each candidate revision we rewrite the dependency's `rev` in
`lake-manifest.json` and check the revision out in the package directory,
then run `lake build`. State is restored to the bumped revision afterwards
(try/finally), so blame never changes the outcome of the run it annotates.

Honest scope: the predicate is "does the downstream build succeed at this
upstream revision" — it names the first commit that broke the *build*,
which is usually but not necessarily the commit behind the one diagnostic
you care about (if several breakages landed in the range, the earliest
wins). The report says how many builds were spent and on which range.
"""

from __future__ import annotations

import json
import subprocess
from dataclasses import dataclass, field
from pathlib import Path


class BlameError(RuntimeError):
    pass


@dataclass
class BlameResult:
    first_bad_rev: str
    subject: str
    author: str
    date: str
    good_rev: str
    bad_rev: str
    candidates: int
    builds_used: int
    log: list = field(default_factory=list)   # (rev, ok) pairs, test order


def _git(pkg_dir: Path, *args: str) -> str:
    proc = subprocess.run(["git", "-C", str(pkg_dir), *args],
                          text=True, timeout=600,
                          stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    if proc.returncode != 0:
        raise BlameError(f"git {' '.join(args)} failed:\n{proc.stdout.strip()}")
    return proc.stdout


def manifest_rev(root: Path, dependency: str) -> str | None:
    """The pinned rev of `dependency` in lake-manifest.json, if present."""
    manifest = root / "lake-manifest.json"
    if not manifest.exists():
        return None
    data = json.loads(manifest.read_text(encoding="utf-8"))
    for pkg in data.get("packages", []):
        if pkg.get("name") == dependency:
            return pkg.get("rev")
    return None


def set_manifest_rev(root: Path, dependency: str, rev: str) -> None:
    manifest = root / "lake-manifest.json"
    data = json.loads(manifest.read_text(encoding="utf-8"))
    for pkg in data.get("packages", []):
        if pkg.get("name") == dependency:
            pkg["rev"] = rev
            break
    else:
        raise BlameError(f"dependency {dependency!r} not found in lake-manifest.json")
    manifest.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")


def commit_log(root: Path, dependency: str, old: str, new: str,
               cap: int = 50) -> list[str]:
    """Oneline first-parent log of the bumped range, newest first, capped.
    Returns [] when the package isn't a git checkout or git fails —
    changelog display is best-effort and must never break a run."""
    pkg_dir = root / ".lake" / "packages" / dependency
    if not (pkg_dir / ".git").exists():
        return []
    try:
        out = _git(pkg_dir, "log", "--first-parent", "--oneline",
                   "--no-decorate", f"{old}..{new}")
    except BlameError:
        return []
    lines = [line for line in out.splitlines() if line.strip()]
    if len(lines) > cap:
        lines = lines[:cap] + [f"… and {len(lines) - cap} more commits"]
    return lines


def commit_range(pkg_dir: Path, good: str, bad: str) -> list[str]:
    """Commits after `good` up to `bad`, oldest first (first-parent line)."""
    out = _git(pkg_dir, "rev-list", "--first-parent", "--reverse",
               f"{good}..{bad}")
    return [line.strip() for line in out.splitlines() if line.strip()]


def bisect(candidates: list[str], is_good, log=None) -> tuple[int, int]:
    """Index of the first bad candidate (candidates[-1] is known bad).

    `is_good(rev) -> bool`. Returns (index, probes_used). Standard binary
    search over a good→bad monotone range; non-monotone histories give the
    usual git-bisect caveat (you find *a* transition, documented honestly).
    """
    lo, hi = 0, len(candidates) - 1     # invariant: first bad is in [lo, hi]
    probes = 0
    while lo < hi:
        mid = (lo + hi) // 2
        probes += 1
        ok = is_good(candidates[mid])
        if log is not None:
            log.append((candidates[mid], ok))
        if ok:
            lo = mid + 1
        else:
            hi = mid
    return lo, probes


def run_blame(root: Path, lake, dependency: str, good_rev: str,
              bad_rev: str, max_builds: int = 16,
              progress=lambda s: None) -> BlameResult:
    """Find the first commit in (good_rev, bad_rev] that breaks the build.

    Assumes the project currently sits at `bad_rev` (the just-bumped, broken
    state); it is restored to exactly that state before returning.
    """
    pkg_dir = root / ".lake" / "packages" / dependency
    if not (pkg_dir / ".git").exists():
        raise BlameError(
            f"{pkg_dir} is not a git checkout; blame needs a git dependency")

    candidates = commit_range(pkg_dir, good_rev, bad_rev)
    if not candidates:
        raise BlameError(
            f"no commits between {good_rev[:12]} and {bad_rev[:12]} "
            "(same revision, or not an ancestor)")
    needed = max(1, (len(candidates) - 1).bit_length())
    if needed > max_builds:
        raise BlameError(
            f"range has {len(candidates)} commits (~{needed} builds needed), "
            f"over the budget of {max_builds}; raise blame_max_builds "
            "in churnbot.toml to allow it")

    log: list = []

    def checkout_and_build(rev: str) -> bool:
        progress(f"testing upstream {rev[:12]} …")
        set_manifest_rev(root, dependency, rev)
        _git(pkg_dir, "checkout", "--quiet", "--force", rev)
        return lake.build().ok

    try:
        idx, probes = bisect(candidates, checkout_and_build, log)
    finally:
        set_manifest_rev(root, dependency, bad_rev)
        _git(pkg_dir, "checkout", "--quiet", "--force", bad_rev)

    first_bad = candidates[idx]
    show = _git(pkg_dir, "show", "--no-patch",
                "--format=%s%n%an%n%ad", "--date=short", first_bad)
    subject, author, date = (show.splitlines() + ["", "", ""])[:3]
    return BlameResult(
        first_bad_rev=first_bad, subject=subject, author=author, date=date,
        good_rev=good_rev, bad_rev=bad_rev,
        candidates=len(candidates), builds_used=probes, log=log,
    )
