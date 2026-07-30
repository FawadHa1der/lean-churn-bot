"""Fix `bad import 'X'` errors from a user-declared module-rename map.

When upstream moves or renames a module, downstream gets

    error: Downstream/Uses.lean: bad import 'Upstream.Extra'

with no machine-readable forwarding address — the compiler cannot know where
the module went. So this fixer acts only on explicit user authority:

    [churnbot.module_renames]
    "Upstream.Extra" = "Upstream.Better"

Mappings are typically written once per bump (upstream release notes name
the moves) and are shareable across a whole ecosystem of downstream repos.
Unmapped bad imports are skipped with the exact config line to add, and
like every churnbot edit the rewrite is verified by the rebuild.

Cascades resolve naturally: when `A.lean` has a bad import, every file
importing `A` also reports a bad import of `A` itself — those diagnostics
name modules that are not in the map (they still exist!), get skipped this
round, and disappear once the root cause is fixed and the loop rebuilds.
"""

from __future__ import annotations

import re
from pathlib import Path

from ..diagnostics import BAD_IMPORT_RE, Category, Diagnostic
from ..edits import Edit, read_text_exact
from . import Proposal

IMPORT_LINE_RE = re.compile(
    r"^(?P<prefix>\s*import\s+)(?P<module>[A-Za-z0-9_.«»]+)\s*(?:--.*)?$")


class ImportRenameFixer:
    name = "import-renames"

    def __init__(self, renames: dict | None):
        self.renames = renames or {}

    def applies(self, diag: Diagnostic) -> bool:
        return diag.category is Category.BAD_IMPORT

    def propose(self, diag: Diagnostic, root: Path) -> Proposal:
        m = BAD_IMPORT_RE.match(diag.message)
        if not m:   # defensive; applies() matched on the same regex family
            return Proposal(self.name, diag,
                            skip_reason="unrecognized bad-import message")
        module = m.group("module")

        new = self.renames.get(module)
        if new is None:
            return Proposal(
                self.name, diag,
                skip_reason="no rename mapping for this module — if upstream "
                            "moved it, add to churnbot.toml:\n"
                            "    [churnbot.module_renames]\n"
                            f'    "{module}" = "<new module name>"')

        try:
            lines = read_text_exact(root / diag.path).splitlines()
        except OSError:
            return Proposal(self.name, diag, skip_reason="could not read file")

        edits = []
        for lineno, text in enumerate(lines, start=1):
            lm = IMPORT_LINE_RE.match(text)
            if lm and lm.group("module") == module:
                col = len(lm.group("prefix"))
                edits.append(Edit(
                    path=diag.path, line=lineno,
                    col_start=col, col_end=col + len(module),
                    replacement=new,
                    description=f"import `{module}` → `{new}` "
                                "(from [churnbot.module_renames])",
                ))
        if not edits:
            return Proposal(
                self.name, diag,
                skip_reason=f"could not find a plain `import {module}` line "
                            "in the file (unusual formatting is left to humans)")
        return Proposal(self.name, diag, edits=edits)
