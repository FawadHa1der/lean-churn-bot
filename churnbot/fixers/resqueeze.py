"""Engine-backed fixers: re-squeeze broken simp calls, recover lost terms.

Both work by *probing*: substitute a suggestion tactic into a copy of the
file, elaborate it through the suggestion engine, and harvest the compiler's
own `Try this:` answer. The probe result is never trusted blindly — an edit
is only proposed when the probe shows a suggestion AND no error at the
probed position, and like every churnbot edit it must then survive the real
`lake build`.

ResqueezeFixer (mode: standard)
    Trigger: "`simp` made no progress" at a simp call, or "unsolved goals"
    at a `by` whose block contains exactly one simp-family call.
    Probe:   replace `simp only [...]` (keeping any `at h` clause) with
             `simp?`; on failure, retry keeping the surviving arguments.
    This automates exactly the maintenance move a human makes when a
    squeezed simp set rots after a bump.

RecoverExactFixer (mode: aggressive, opt-in)
    Trigger: unknown identifier as the entire right-hand side of a
    `:=`-term proof (the "lemma deleted upstream without an alias" case).
    Probe:   replace the term with `by exact?`; if library search finds a
    proof, splice the found term in. The *statement* is unchanged and the
    proof is compiler-verified, but the proof term is machine-found — the
    report flags these separately, and the fixer stays off unless the
    project opts into aggressive mode.
"""

from __future__ import annotations

import re
from pathlib import Path

from ..diagnostics import Category, Diagnostic
from ..edits import Edit, ident_at, read_text_exact
from ..engine import EngineError, SuggestionEngine
from . import Proposal, read_source_line

# a whole simp-family tactic invocation occupying the rest of a line
SIMP_CALL_RE = re.compile(
    r"^(?P<tac>simp_all|simp_arith|dsimp|simp)"
    r"(?P<cfg>\s*\([^()]*\))?"
    r"(?P<only>\s+only)?"
    r"\s*\[(?P<args>[^\]]*)\]"
    r"(?P<at>\s+at\s+[^;]+?)?"
    r"\s*$"
)

QUERY_OF = {"simp": "simp?", "simp_all": "simp_all?", "dsimp": "dsimp?",
            "simp_arith": "simp? +arith"}

TERM_RHS_RE = re.compile(r":=\s*$")
# a whole `exact <ident>` tactic occupying its own line (tactic position)
EXACT_TACTIC_RE = re.compile(r"^\s*exact\s+$")


def _read_lines(root: Path, rel_path: str) -> list[str] | None:
    try:
        return read_text_exact(root / rel_path).splitlines()
    except OSError:
        return None


def _try_this_at(probe, line: int) -> list[str]:
    """Suggestions from any Try-this info on the given (1-based) line."""
    out: list[str] = []
    for d in probe.diagnostics:
        if d.line == line and d.category is Category.TRY_THIS:
            out.extend(d.suggestions())
    return out


def _errors_at(probe, line: int) -> list[Diagnostic]:
    return [d for d in probe.diagnostics
            if d.severity == "error" and d.line == line]


def _substitute(lines: list[str], line: int, col_start: int, col_end: int,
                replacement: str) -> str:
    text_line = lines[line - 1]
    new_line = text_line[:col_start] + replacement + text_line[col_end:]
    return "\n".join([*lines[: line - 1], new_line, *lines[line:]]) + "\n"


class ResqueezeFixer:
    name = "resqueeze"

    def __init__(self, engine: SuggestionEngine | None):
        self.engine = engine

    def applies(self, diag: Diagnostic) -> bool:
        return diag.category in (Category.SIMP_NO_PROGRESS,
                                 Category.UNSOLVED_GOALS)

    # -- locating the simp call ------------------------------------------

    def _locate(self, diag: Diagnostic, lines: list[str]
                ) -> tuple[int, int, re.Match] | None:
        """(line, col) of the simp call to re-squeeze, with its match."""
        if not 1 <= diag.line <= len(lines):
            return None
        text = lines[diag.line - 1]

        if diag.category is Category.SIMP_NO_PROGRESS:
            m = SIMP_CALL_RE.match(text[diag.col:])
            return (diag.line, diag.col, m) if m else None

        # unsolved goals: anchored at `by`
        after_by = text[diag.col:]
        if not after_by.startswith("by"):
            return None
        inline = after_by[2:].lstrip()
        if inline:
            col = diag.col + 2 + (len(after_by) - 2 - len(inline))
            m = SIMP_CALL_RE.match(inline)
            return (diag.line, col, m) if m else None

        # block form: the indented lines that follow
        base_indent = len(text) - len(text.lstrip())
        candidates = []
        for i in range(diag.line + 1, len(lines) + 1):
            block_line = lines[i - 1]
            if block_line.strip() == "":
                continue
            indent = len(block_line) - len(block_line.lstrip())
            if indent <= base_indent:
                break
            m = SIMP_CALL_RE.match(block_line.strip())
            if m:
                candidates.append((i, indent, m))
        if len(candidates) == 1:
            i, indent, m = candidates[0]
            return (i, indent, m)
        return None

    # -- probing ----------------------------------------------------------

    def propose(self, diag: Diagnostic, root: Path) -> Proposal:
        if self.engine is None:
            return Proposal(self.name, diag,
                            skip_reason="no suggestion engine available")
        if not diag.has_position:
            return Proposal(self.name, diag, skip_reason="no source position")
        lines = _read_lines(root, diag.path)
        if lines is None:
            return Proposal(self.name, diag, skip_reason="could not read file")

        located = self._locate(diag, lines)
        if located is None:
            return Proposal(
                self.name, diag,
                skip_reason="could not uniquely locate a single-line "
                            "simp-family call for this failure (multi-line "
                            "lists and multi-tactic blocks are left to humans)")
        line, col, m = located
        call_len = len(m.group(0).rstrip())
        at_clause = m.group("at") or ""
        query_base = QUERY_OF[m.group("tac")]

        surviving = [a.strip() for a in (m.group("args") or "").split(",")
                     if a.strip()]
        attempts = [f"{query_base}{at_clause}"]
        if surviving:
            attempts.append(f"{query_base} [{', '.join(surviving)}]{at_clause}")

        for attempt in attempts:
            probe_text = _substitute(lines, line, col, col + call_len, attempt)
            try:
                probe = self.engine.probe(diag.path, probe_text)
            except EngineError as exc:
                return Proposal(self.name, diag,
                                skip_reason=f"probe failed: {exc}")
            if _errors_at(probe, line):
                continue
            suggestions = _try_this_at(probe, line)
            if not suggestions:
                continue
            replacement = suggestions[0]
            edit = Edit(
                path=diag.path, line=line, col_start=col,
                col_end=col + call_len, replacement=replacement,
                description=f"re-squeezed `{m.group(0).strip()}` → "
                            f"`{replacement}` (via {attempt.split()[0]})",
            )
            return Proposal(self.name, diag, edits=[edit])

        return Proposal(
            self.name, diag,
            skip_reason="the suggestion tactic could not close this goal "
                        "either — the proof needs a human")


class RecoverExactFixer:
    name = "recover-exact"

    def __init__(self, engine: SuggestionEngine | None):
        self.engine = engine

    def applies(self, diag: Diagnostic) -> bool:
        return diag.category is Category.UNKNOWN_IDENTIFIER

    def propose(self, diag: Diagnostic, root: Path) -> Proposal:
        if self.engine is None:
            return Proposal(self.name, diag,
                            skip_reason="no suggestion engine available")
        if not diag.has_position:
            return Proposal(self.name, diag, skip_reason="no source position")
        line_text = read_source_line(root, diag)
        if line_text is None:
            return Proposal(self.name, diag, skip_reason="could not read file")

        token = ident_at(line_text, diag.col)
        expected = diag.unknown_identifier_name()
        stripped = token.removeprefix("_root_.")
        if not token or not expected or not (
                expected == stripped or expected.endswith("." + stripped)):
            return Proposal(self.name, diag,
                            skip_reason="token at position does not match "
                                        "the unknown identifier")
        before = line_text[: diag.col]
        after = line_text[diag.col + len(token):]
        is_term_rhs = TERM_RHS_RE.search(before) and not after.strip()
        is_exact_tactic = EXACT_TACTIC_RE.match(before) and not after.strip()
        if not (is_term_rhs or is_exact_tactic):
            return Proposal(
                self.name, diag,
                skip_reason="unknown identifier is neither the entire "
                            "right-hand side of a `:=` proof nor a whole "
                            "`exact <name>` tactic; library-search recovery "
                            "only handles whole-proof replacement")

        lines = _read_lines(root, diag.path)
        if lines is None:
            return Proposal(self.name, diag, skip_reason="could not read file")
        if is_term_rhs:
            span_start, span_end = diag.col, diag.col + len(token)
            probe_repl = "by exact?"
        else:  # tactic form: replace the whole `exact <token>` tactic
            span_start = line_text.index("exact", 0, diag.col)
            span_end = diag.col + len(token)
            probe_repl = "exact?"
        probe_text = _substitute(lines, diag.line, span_start, span_end,
                                 probe_repl)
        try:
            probe = self.engine.probe(diag.path, probe_text)
        except EngineError as exc:
            return Proposal(self.name, diag, skip_reason=f"probe failed: {exc}")

        if _errors_at(probe, diag.line):
            return Proposal(self.name, diag,
                            skip_reason="library search (`exact?`) found no "
                                        "replacement proof")
        suggestions = [s for s in _try_this_at(probe, diag.line)
                       if s.startswith("exact ")]
        if not suggestions:
            return Proposal(self.name, diag,
                            skip_reason="library search (`exact?`) found no "
                                        "replacement proof")
        if is_term_rhs:
            replacement = suggestions[0][len("exact "):].strip()
        else:
            replacement = suggestions[0].strip()   # keep the tactic form
        edit = Edit(
            path=diag.path, line=diag.line, col_start=span_start,
            col_end=span_end, replacement=replacement,
            description=f"`{token}` (deleted upstream) → `{replacement}` — "
                        "proof found by `exact?` library search; statement "
                        "unchanged, please review",
        )
        return Proposal(self.name, diag, edits=[edit])
