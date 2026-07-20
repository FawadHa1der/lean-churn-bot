"""Rename deprecated identifiers to their compiler-suggested replacements.

Handles the message shapes:

    `Old.name` has been deprecated: Use `New.name` instead     (Lean ≥ ~4.30)
    `Old.name` has been deprecated, use `New.name` instead     (older)
    `Old.name` has been deprecated: <custom free text>         (reported, not fixed)

Safety rule: we only rewrite when the token as written in the source is the
deprecated name or a suffix of it (`bar` or `Foo.bar` for deprecated
`A.Foo.bar` — the shortened forms `open` makes possible). Dot-notation like
`h.symm` resolves to a constant whose name does NOT textually contain
`h.symm`, so it fails the suffix check and is reported for a human instead
of being mangled.

The replacement is written fully qualified. That is always unambiguous
modulo shadowing, and the rebuild round catches the rare shadowing case.
It can be more verbose than idiomatic; the report says so.
"""

from __future__ import annotations

from pathlib import Path

from ..diagnostics import Category, Diagnostic
from ..edits import Edit, ident_at
from . import Proposal, read_source_line

ROOT_PREFIX = "_root_."


def _written_matches(token: str, deprecated: str) -> bool:
    stripped = token.removeprefix(ROOT_PREFIX)
    return deprecated == stripped or deprecated.endswith("." + stripped)


class DeprecationFixer:
    name = "deprecations"

    def applies(self, diag: Diagnostic) -> bool:
        return diag.category is Category.DEPRECATION

    def propose(self, diag: Diagnostic, root: Path) -> Proposal:
        names = diag.deprecation_names()
        if names is None:  # applies() said yes, so this is defensive
            return Proposal(self.name, diag, skip_reason="unrecognized deprecation message")
        old, new = names

        if new is None:
            return Proposal(
                self.name, diag,
                skip_reason="deprecation has a custom message with no "
                            "machine-readable replacement",
            )
        if not diag.has_position:
            return Proposal(self.name, diag, skip_reason="no source position reported")

        line_text = read_source_line(root, diag)
        if line_text is None:
            return Proposal(self.name, diag, skip_reason="could not read source line")

        token = ident_at(line_text, diag.col)
        if not token:
            return Proposal(
                self.name, diag,
                skip_reason="no identifier at the reported position "
                            "(source drifted since the build?)",
            )
        if not _written_matches(token, old):
            return Proposal(
                self.name, diag,
                skip_reason=f"written form `{token}` is not a suffix of the "
                            f"deprecated name `{old}` (dot-notation or macro); "
                            "not safe to rewrite textually",
            )

        replacement = new
        if token.startswith(ROOT_PREFIX):
            replacement = ROOT_PREFIX + new

        edit = Edit(
            path=diag.path,
            line=diag.line,
            col_start=diag.col,
            col_end=diag.col + len(token),
            replacement=replacement,
            description=f"`{token}` → `{replacement}` (deprecated)",
        )
        return Proposal(self.name, diag, edits=[edit])
