"""Minimal TOML-subset parser, used only when `tomllib` is unavailable
(Python < 3.11 — e.g. the Apple-shipped /usr/bin/python3, sometimes the only
interpreter macOS security policy will run).

Supports exactly what churnbot.toml documents: `[table]` and nested
`[table.sub]` headers, string / integer / boolean values, single-line arrays
of strings, and `#` comments. Anything else raises, mirroring tomllib's
error contract closely enough for config.py.
"""

from __future__ import annotations

import re

_HEADER_RE = re.compile(r"^\[(?P<name>[A-Za-z0-9_.\-]+)\]$")
_KEY_RE = re.compile(r'^(?P<key>[A-Za-z0-9_\-]+|"[^"]+")\s*=\s*(?P<value>.+)$')


class TOMLDecodeError(ValueError):
    pass


def _parse_scalar(raw: str, lineno: int):
    raw = raw.strip()
    if raw.startswith('"') and raw.endswith('"') and len(raw) >= 2:
        return raw[1:-1].replace('\\"', '"').replace("\\\\", "\\")
    if raw == "true":
        return True
    if raw == "false":
        return False
    if re.fullmatch(r"[+-]?\d+", raw):
        return int(raw)
    raise TOMLDecodeError(
        f"line {lineno}: unsupported value {raw!r} (churnbot's minimal TOML "
        "reader handles strings, integers, booleans and string arrays; "
        "run under Python ≥ 3.11 for full TOML)")


def _strip_comment(line: str) -> str:
    out = []
    in_str = False
    for ch in line:
        if ch == '"':
            in_str = not in_str
        if ch == "#" and not in_str:
            break
        out.append(ch)
    return "".join(out)


def loads(text: str) -> dict:
    root: dict = {}
    table = root
    for lineno, raw_line in enumerate(text.splitlines(), start=1):
        line = _strip_comment(raw_line).strip()
        if not line:
            continue
        header = _HEADER_RE.match(line)
        if header:
            table = root
            for part in header.group("name").split("."):
                table = table.setdefault(part, {})
                if not isinstance(table, dict):
                    raise TOMLDecodeError(f"line {lineno}: {part!r} is not a table")
            continue
        kv = _KEY_RE.match(line)
        if not kv:
            raise TOMLDecodeError(f"line {lineno}: cannot parse {raw_line.strip()!r}")
        key = kv.group("key").strip('"')
        value = kv.group("value").strip()
        if value.startswith("["):
            if not value.endswith("]"):
                raise TOMLDecodeError(
                    f"line {lineno}: multi-line arrays are not supported by "
                    "the minimal TOML reader")
            items = [v.strip() for v in value[1:-1].split(",") if v.strip()]
            table[key] = [_parse_scalar(v, lineno) for v in items]
        else:
            table[key] = _parse_scalar(value, lineno)
    return root
