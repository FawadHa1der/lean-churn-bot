"""Text edits addressed by (line, column) in Lean's coordinate system.

Lean reports 1-based lines and 0-based columns counted in Unicode codepoints.
Python strings index by codepoint, so slicing lines directly is correct —
no UTF-8/UTF-16 conversion is needed (verified empirically in the e2e suite
with non-ASCII identifiers).

Edits are applied bottom-up within each file so earlier edits never shift
the coordinates of later ones. Overlapping edits are rejected, not merged:
the repair loop simply picks the survivors up on the next round.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path


def read_text_exact(path: Path) -> str:
    """Read without universal-newline translation (CRLF stays CRLF)."""
    with path.open("r", encoding="utf-8", newline="") as f:
        return f.read()


def write_text_exact(path: Path, text: str) -> None:
    with path.open("w", encoding="utf-8", newline="") as f:
        f.write(text)


# Characters that may appear inside a Lean identifier as typically written
# in sources. Deliberately generous: correctness is guarded by the fixers'
# suffix checks and, ultimately, by the rebuild.
_IDENT_EXTRA = set("_'!?.«»₀₁₂₃₄₅₆₇₈₉ₐₑᵢⱼₖₗₘₙₒₚᵣₛₜᵤᵥₓ′″‴")


def is_ident_char(ch: str) -> bool:
    return ch.isalnum() or ch in _IDENT_EXTRA


def ident_at(line_text: str, col: int) -> str:
    """The identifier token starting at codepoint column `col` (may be '')."""
    end = col
    while end < len(line_text) and is_ident_char(line_text[end]):
        end += 1
    return line_text[col:end]


@dataclass(frozen=True)
class Edit:
    path: str          # package-root-relative, as reported by lake
    line: int          # 1-based
    col_start: int     # 0-based, codepoints, inclusive
    col_end: int       # 0-based, codepoints, exclusive
    replacement: str
    description: str   # human-readable, for the report

    def overlaps(self, other: "Edit") -> bool:
        if self.path != other.path or self.line != other.line:
            return False
        return self.col_start < other.col_end and other.col_start < self.col_end


@dataclass
class ApplyResult:
    applied: list[Edit]
    rejected: list[tuple[Edit, str]]  # (edit, reason)


def apply_edits_to_text(text: str, file_edits: list[Edit]
                        ) -> tuple[str, list[Edit], list[tuple[Edit, str]]]:
    """Pure-text core: (new_text, applied, rejected). All edits must target
    the same file; overlap resolution and bottom-up application happen here
    so file writes, dry-run previews and interactive prompts agree exactly."""
    applied: list[Edit] = []
    rejected: list[tuple[Edit, str]] = []
    lines = text.splitlines(keepends=True)

    accepted: list[Edit] = []
    for e in sorted(file_edits, key=lambda e: (e.line, e.col_start)):
        if any(e.overlaps(a) for a in accepted):
            rejected.append((e, "overlaps another edit this round"))
        else:
            accepted.append(e)

    for e in sorted(accepted, key=lambda e: (e.line, e.col_start), reverse=True):
        if not 1 <= e.line <= len(lines):
            rejected.append((e, f"line {e.line} out of range"))
            continue
        raw = lines[e.line - 1]
        eol = raw[len(raw.rstrip("\r\n")):]
        content = raw[: len(raw) - len(eol)] if eol else raw
        if e.col_end > len(content):
            rejected.append((e, "column span out of range (file changed?)"))
            continue
        lines[e.line - 1] = (
            content[: e.col_start] + e.replacement + content[e.col_end:] + eol
        )
        applied.append(e)

    return "".join(lines), applied, rejected


def group_edits(edits: list[Edit]) -> dict:
    """Deduplicated edits grouped by path, insertion order preserved."""
    by_path: dict[str, list[Edit]] = {}
    for e in dict.fromkeys(edits):
        by_path.setdefault(e.path, []).append(e)
    return by_path


def apply_edits(root: Path, edits: list[Edit]) -> ApplyResult:
    """Apply edits to files under `root`, bottom-up per file."""
    applied: list[Edit] = []
    rejected: list[tuple[Edit, str]] = []

    for path, file_edits in group_edits(edits).items():
        target = root / path
        try:
            text = read_text_exact(target)
        except OSError as exc:
            rejected.extend((e, f"cannot read file: {exc}") for e in file_edits)
            continue

        new_text, ok, bad = apply_edits_to_text(text, file_edits)
        rejected.extend(bad)
        if ok:
            write_text_exact(target, new_text)
            applied.extend(ok)

    return ApplyResult(applied=applied, rejected=rejected)
