"""Parsing of `lake build` output into structured diagnostics.

The text grammar implemented here was captured empirically from real
toolchains (Lean v4.32.0 / current lake) and is exercised against verbatim
fixtures in tests/fixtures/. The shapes we handle:

    ✖ [3/5] Building LakeProbe.B (117ms)                       <- job marker
    trace: .> LEAN_PATH=... lean ... --json                    <- trace block
    warning: LakeProbe/B.lean:3:19: `oldName` has been deprecated: Use `newName` instead
    error: LakeProbe/B.lean:6:2: Type mismatch                 <- multi-line message
      fun x => x
    has type
      Nat → Nat
    ...
    error: LakeProbe/B.lean: bad import 'LakeProbe.Gone'       <- no line:col
    error: Lean exited with code 1                             <- no file at all
    Some required targets logged failures:
    - LakeProbe.B
    error: build failed

Positions: lines are 1-based, columns are 0-based and counted in Unicode
*codepoints* (verified empirically against v4.32.0).
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from enum import Enum


ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")

# `error(lean.unknownIdentifier): ...` appears in direct `lean` output;
# plain `error: ...` in lake output. Accept both.
DIAG_START_RE = re.compile(
    r"^(?P<sev>error|warning|info)(?:\((?P<kind>[^)]*)\))?:\s(?P<rest>.*)$"
)

# `<path>.lean:<line>:<col>: <msg>`  or  `<path>.lean: <msg>` (bad import)
FILE_LOC_RE = re.compile(
    r"^(?P<path>\S[^:]*\.lean):(?:(?P<line>\d+):(?P<col>\d+):)?\s?(?P<msg>.*)$"
)

# `✖ [3/5] Building Foo (117ms)`, `✔ [1/5] ...`, `⚠ [2/7] ...`, `[3/5] ...`
JOB_MARKER_RE = re.compile(r"^(?:\S{1,2}\s)?\[\d+/\d+\]\s")

SUMMARY_PREFIXES = (
    "Some required targets logged failures:",
    "Some builds logged failures:",
    "Build completed successfully",
)

# --- message classification -------------------------------------------------

# v4.32:  `oldName` has been deprecated: Use `newName` instead
# older:  `oldName` has been deprecated, use `newName` instead
# custom: `oldName` has been deprecated: <free text>
DEPRECATION_RE = re.compile(
    r"^`?(?P<old>[^`\s]+)`? has been deprecated(?P<tail>.*)$"
)
DEPRECATION_REPLACEMENT_RE = re.compile(
    r"[:,]\s*[Uu]se\s+`(?P<new>[^`]+)`\s+instead\.?\s*$"
)

UNUSED_SIMP_RE = re.compile(r"^This simp argument is unused:")
UNKNOWN_IDENT_RE = re.compile(
    r"^[Uu]nknown (?:identifier|constant)\s+[`']?(?P<name>[^`'\s]+)[`']?"
)
BAD_IMPORT_RE = re.compile(r"^bad import '(?P<module>[^']+)'")

# v4.32: "`simp` made no progress"; older: "simp made no progress"
SIMP_NO_PROGRESS_RE = re.compile(r"^`?(?P<tac>d?simp(?:_all|_arith)?)`? made no progress")
UNSOLVED_GOALS_RE = re.compile(r"^unsolved goals\b")

# `simp?` / `exact?` emit an info message whose data is
#   "Try this:\n  [apply] simp only [Nat.add_zero]"   (v4.32)
# older toolchains used the single-line "Try this: simp only [...]".
TRY_THIS_HEAD_RE = re.compile(r"^Try this:\s*(?P<inline>.*)$")
TRY_THIS_ITEM_RE = re.compile(r"^\s*(?:\[apply\]\s*)?(?P<text>\S.*)$")


class Category(Enum):
    DEPRECATION = "deprecation"
    UNUSED_SIMP_ARG = "unused simp argument"
    UNKNOWN_IDENTIFIER = "unknown identifier"
    BAD_IMPORT = "bad import"
    SIMP_NO_PROGRESS = "simp made no progress"
    UNSOLVED_GOALS = "unsolved goals"
    TRY_THIS = "try-this suggestion"
    OTHER = "other"


@dataclass
class Diagnostic:
    severity: str                      # "error" | "warning" | "info"
    message: str                       # first line of the message
    kind: str | None = None            # e.g. "lean.unknownIdentifier", if given
    path: str | None = None            # package-root-relative, None for e.g. "build failed"
    line: int | None = None            # 1-based
    col: int | None = None             # 0-based, codepoints
    body: list[str] = field(default_factory=list)  # continuation lines, verbatim

    @property
    def is_file_diagnostic(self) -> bool:
        return self.path is not None

    @property
    def has_position(self) -> bool:
        return self.path is not None and self.line is not None

    @property
    def full_message(self) -> str:
        return "\n".join([self.message, *self.body]).rstrip()

    @property
    def location(self) -> str:
        if not self.is_file_diagnostic:
            return "<build>"
        if self.line is None:
            return self.path
        return f"{self.path}:{self.line}:{self.col}"

    @property
    def category(self) -> Category:
        if DEPRECATION_RE.match(self.message):
            return Category.DEPRECATION
        if UNUSED_SIMP_RE.match(self.message):
            return Category.UNUSED_SIMP_ARG
        if UNKNOWN_IDENT_RE.match(self.message):
            return Category.UNKNOWN_IDENTIFIER
        if BAD_IMPORT_RE.match(self.message):
            return Category.BAD_IMPORT
        if SIMP_NO_PROGRESS_RE.match(self.message):
            return Category.SIMP_NO_PROGRESS
        if UNSOLVED_GOALS_RE.match(self.message):
            return Category.UNSOLVED_GOALS
        if TRY_THIS_HEAD_RE.match(self.message):
            return Category.TRY_THIS
        return Category.OTHER

    def suggestions(self) -> list[str]:
        """Suggested replacement texts from a `Try this:` info message."""
        head = TRY_THIS_HEAD_RE.match(self.message)
        if not head:
            return []
        out: list[str] = []
        if head.group("inline").strip():
            out.append(head.group("inline").strip())
        for line in self.body:
            if not line.strip():
                continue
            m = TRY_THIS_ITEM_RE.match(line)
            if m:
                out.append(m.group("text").strip())
        return out

    def deprecation_names(self) -> tuple[str, str | None] | None:
        """For a deprecation diagnostic, return (old_name, new_name_or_None)."""
        m = DEPRECATION_RE.match(self.message)
        if not m:
            return None
        old = m.group("old")
        repl = DEPRECATION_REPLACEMENT_RE.search(m.group("tail"))
        return old, (repl.group("new") if repl else None)

    def unknown_identifier_name(self) -> str | None:
        m = UNKNOWN_IDENT_RE.match(self.message)
        return m.group("name") if m else None

    def key(self) -> tuple:
        """Stable identity for deduplication across cached-log replays."""
        return (self.severity, self.path, self.line, self.col, self.message)


@dataclass
class BuildOutput:
    exit_code: int
    diagnostics: list[Diagnostic]
    raw: str
    duration_s: float = 0.0

    @property
    def ok(self) -> bool:
        return self.exit_code == 0

    @property
    def errors(self) -> list[Diagnostic]:
        return [d for d in self.diagnostics if d.severity == "error" and d.is_file_diagnostic]

    @property
    def warnings(self) -> list[Diagnostic]:
        return [d for d in self.diagnostics if d.severity == "warning" and d.is_file_diagnostic]


def parse_lake_output(text: str, exit_code: int = 0) -> BuildOutput:
    """Parse the combined stdout+stderr of `lake build`."""
    diagnostics: list[Diagnostic] = []
    current: Diagnostic | None = None
    in_trace = False
    seen: set[tuple] = set()

    def close() -> None:
        nonlocal current
        if current is not None:
            k = current.key()
            if k not in seen:      # lake replays cached logs; keep one copy
                seen.add(k)
                diagnostics.append(current)
            current = None

    for raw_line in text.splitlines():
        line = ANSI_RE.sub("", raw_line)

        if JOB_MARKER_RE.match(line) or line.startswith(SUMMARY_PREFIXES):
            close()
            in_trace = False
            continue

        m = DIAG_START_RE.match(line)
        if m:
            close()
            in_trace = False
            sev, kind, rest = m.group("sev"), m.group("kind"), m.group("rest")
            if sev == "info" and rest.startswith((".>", ">")):
                in_trace = True
                continue
            loc = FILE_LOC_RE.match(rest)
            if loc:
                current = Diagnostic(
                    severity=sev,
                    kind=kind,
                    path=loc.group("path").removeprefix("./"),
                    line=int(loc.group("line")) if loc.group("line") else None,
                    col=int(loc.group("col")) if loc.group("col") else None,
                    message=loc.group("msg"),
                )
            else:
                current = Diagnostic(severity=sev, kind=kind, message=rest)
            continue

        if line.startswith("trace:"):
            close()
            in_trace = True
            continue

        if in_trace:
            continue

        if current is not None:
            current.body.append(raw_line)

    close()
    return BuildOutput(exit_code=exit_code, diagnostics=diagnostics, raw=text)


_JSON_SEVERITY = {"error": "error", "warning": "warning", "information": "info"}


def parse_lean_json_output(text: str, exit_code: int = 0) -> BuildOutput:
    """Parse `lean --json` output: one JSON object per line, e.g.

        {"severity":"information","pos":{"line":4,"column":2},
         "endPos":{"line":4,"column":7},"fileName":"probe.lean",
         "data":"Try this:\\n  [apply] simp only [Nat.add_zero]", ...}

    Positions here use the same convention as the text output (1-based
    lines, 0-based codepoint columns). Non-JSON lines (panics, linker
    noise) are ignored.
    """
    import json

    diagnostics: list[Diagnostic] = []
    seen: set[tuple] = set()
    for line in text.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        if "severity" not in obj or "data" not in obj:
            continue
        data_lines = str(obj["data"]).splitlines() or [""]
        pos = obj.get("pos") or {}
        kind = obj.get("kind")
        diag = Diagnostic(
            severity=_JSON_SEVERITY.get(obj["severity"], obj["severity"]),
            kind=None if kind in (None, "[anonymous]") else kind,
            path=obj.get("fileName"),
            line=pos.get("line"),
            col=pos.get("column"),
            message=data_lines[0],
            body=data_lines[1:],
        )
        if diag.key() not in seen:
            seen.add(diag.key())
            diagnostics.append(diag)
    return BuildOutput(exit_code=exit_code, diagnostics=diagnostics, raw=text)
