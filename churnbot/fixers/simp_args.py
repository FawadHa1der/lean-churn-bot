"""Fixers that prune arguments from simp-family tactic argument lists.

Two situations, both diagnosed by the compiler at the exact argument:

* `This simp argument is unused:` — the `linter.unusedSimpArgs` warning.
  Removing the argument is what the linter's own hint suggests.
* `Unknown identifier `X`` *inside a simp list* — after a bump, a lemma in a
  squeezed `simp only [...]` no longer exists. Pruning it is the standard
  manual fix; if simp then fails to close the goal, the next rebuild round
  reports it and the file lands in "needs human attention" (and the round
  regression guard reverts if things got worse).

We only prune inside argument lists of simp-family tactics (simp, simp_all,
simp_arith, dsimp, simp_rw, norm_num, field_simp, fun_prop, aesop's simp
sets are out of scope). We never touch `rw`/`rewrite` lists: dropping a step
there changes the proof rather than the lemma set.

Splicing is single-line only; multi-line simp lists are skipped with a
reason. The argument may carry a `←`/`<-` direction prefix, which is removed
along with it.
"""

from __future__ import annotations

import re
from pathlib import Path

from ..diagnostics import Category, Diagnostic
from ..edits import Edit, ident_at
from . import Proposal, read_source_line

# Tactic word immediately preceding the bracket we are inside of.
SIMP_FAMILY = ("simp", "simp_all", "simp_arith", "dsimp", "simp_rw", "field_simp", "norm_num")
TACTIC_BEFORE_BRACKET_RE = re.compile(
    r"(?:^|[;<|\[(\s])(?P<tac>[A-Za-z_][A-Za-z0-9_]*)\s*"
    r"(?:\([^()]*\)\s*)*(?:only\s*)?$"
)

ARROW_PREFIXES = ("← ", "←", "<- ", "<-")


def _enclosing_simp_bracket(line_text: str, col: int) -> int | None:
    """Column of the `[` of the simp-family arg list containing `col`, else None."""
    depth = 0
    for i in range(col - 1, -1, -1):
        ch = line_text[i]
        if ch == "]":
            depth += 1
        elif ch == "[":
            if depth > 0:
                depth -= 1
                continue
            m = TACTIC_BEFORE_BRACKET_RE.search(line_text[:i])
            if m and m.group("tac") in SIMP_FAMILY:
                return i
            return None
    return None


def _splice_span(line_text: str, col: int, token: str) -> tuple[int, int] | None:
    """Span to delete for the argument at `col`, including one separator."""
    start, end = col, col + len(token)

    for arrow in ARROW_PREFIXES:
        if line_text[:start].endswith(arrow):
            start -= len(arrow)
            break

    right = end
    while right < len(line_text) and line_text[right] == " ":
        right += 1
    if right < len(line_text) and line_text[right] == ",":
        right += 1
        while right < len(line_text) and line_text[right] == " ":
            right += 1
        return start, right

    left = start
    while left > 0 and line_text[left - 1] == " ":
        left -= 1
    if left > 0 and line_text[left - 1] == ",":
        return left - 1, end

    return None  # sole argument


def _propose_prune(fixer_name: str, diag: Diagnostic, root: Path,
                   expected_token: str | None) -> Proposal:
    if not diag.has_position:
        return Proposal(fixer_name, diag, skip_reason="no source position reported")

    line_text = read_source_line(root, diag)
    if line_text is None:
        return Proposal(fixer_name, diag, skip_reason="could not read source line")

    token = ident_at(line_text, diag.col)
    if not token:
        return Proposal(fixer_name, diag,
                        skip_reason="no identifier at the reported position")
    if expected_token is not None:
        stripped = token.removeprefix("_root_.")
        if not (expected_token == stripped or expected_token.endswith("." + stripped)):
            return Proposal(
                fixer_name, diag,
                skip_reason=f"token `{token}` at position does not match "
                            f"`{expected_token}` from the message",
            )

    if _enclosing_simp_bracket(line_text, diag.col) is None:
        return Proposal(
            fixer_name, diag,
            skip_reason="not inside a single-line simp-family argument list "
                        "(multi-line lists and non-simp tactics are left to humans)",
        )

    span = _splice_span(line_text, diag.col, token)
    if span is None:
        return Proposal(
            fixer_name, diag,
            skip_reason=f"`{token}` is the only simp argument; removing it "
                        "would change the tactic's shape",
        )

    start, end = span
    edit = Edit(
        path=diag.path, line=diag.line, col_start=start, col_end=end,
        replacement="",
        description=f"removed `{token}` from simp argument list",
    )
    return Proposal(fixer_name, diag, edits=[edit])


class UnusedSimpArgFixer:
    name = "unused-simp-args"

    def applies(self, diag: Diagnostic) -> bool:
        return diag.category is Category.UNUSED_SIMP_ARG

    def propose(self, diag: Diagnostic, root: Path) -> Proposal:
        return _propose_prune(self.name, diag, root, expected_token=None)


class UnknownSimpLemmaFixer:
    name = "unknown-simp-lemma"

    def applies(self, diag: Diagnostic) -> bool:
        return diag.category is Category.UNKNOWN_IDENTIFIER

    def propose(self, diag: Diagnostic, root: Path) -> Proposal:
        return _propose_prune(self.name, diag, root,
                              expected_token=diag.unknown_identifier_name())
