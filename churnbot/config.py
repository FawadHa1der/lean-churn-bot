"""Configuration: churnbot.toml, with CLI flags taking precedence.

Example churnbot.toml, all keys optional:

    [churnbot]
    dependency = "mathlib"
    mode = "standard"          # or "conservative"
    max_rounds = 10
    cache_command = "lake exe cache get"   # "" disables; unset = auto for mathlib
    sync_toolchain = true
    exclude = ["Scratch/", "Experiments/WIP.lean"]

    [churnbot.fixers]
    unknown-simp-lemma = false   # per-fixer override on top of the mode
"""

from __future__ import annotations

import re

try:
    import tomllib
except ImportError:                       # Python < 3.11 (e.g. Apple's 3.9)
    from . import _minitoml as tomllib    # documented subset, tested
from dataclasses import dataclass, field
from pathlib import Path

MODULE_NAME_RE = re.compile(r"^[A-Za-z_«][A-Za-z0-9_.«»]*$")

from .fixers import ALL_FIXER_NAMES, MODES

CONFIG_FILENAME = "churnbot.toml"
ENGINES = ("auto", "repl", "oneshot")


class ConfigError(ValueError):
    pass


@dataclass
class Config:
    dependency: str = "mathlib"
    mode: str = "standard"
    max_rounds: int = 10
    cache_command: str | None = None   # None = auto (mathlib → `lake exe cache get`)
    sync_toolchain: bool = True
    exclude: list[str] = field(default_factory=list)
    fixer_overrides: dict[str, bool] = field(default_factory=dict)
    build_args: list[str] = field(default_factory=list)
    engine: str = "auto"               # auto | repl | oneshot
    repl_git_url: str | None = None    # None = leanprover-community/repl
    repl_cache_dir: str | None = None  # None = ~/.cache/churnbot
    blame: bool = False                # bisect the culprit commit when red
    blame_max_builds: int = 16
    module_renames: dict = field(default_factory=dict)  # old module -> new

    def validate(self) -> None:
        if self.mode not in MODES:
            raise ConfigError(
                f"unknown mode {self.mode!r}; expected one of {sorted(MODES)}")
        if self.engine not in ENGINES:
            raise ConfigError(
                f"unknown engine {self.engine!r}; expected one of {ENGINES}")
        for name in self.fixer_overrides:
            if name not in ALL_FIXER_NAMES:
                raise ConfigError(
                    f"unknown fixer {name!r} in [churnbot.fixers]; "
                    f"available: {sorted(ALL_FIXER_NAMES)}")
        if self.max_rounds < 1:
            raise ConfigError("max_rounds must be at least 1")
        for old, new in self.module_renames.items():
            if not (isinstance(new, str) and MODULE_NAME_RE.match(old)
                    and MODULE_NAME_RE.match(new)):
                raise ConfigError(
                    f"[churnbot.module_renames]: {old!r} = {new!r} does not "
                    "look like a module rename (expected dotted module names)")

    @property
    def enabled_fixers(self) -> list[str]:
        enabled = {name: name in MODES[self.mode] for name in ALL_FIXER_NAMES}
        enabled.update(self.fixer_overrides)
        return [n for n, on in enabled.items() if on]

    def effective_cache_command(self) -> str | None:
        if self.cache_command == "":
            return None
        if self.cache_command is not None:
            return self.cache_command
        return "lake exe cache get" if self.dependency == "mathlib" else None

    def is_excluded(self, path: str) -> bool:
        return any(
            path == pat or path.startswith(pat.rstrip("/") + "/")
            for pat in self.exclude
        )


def load_config(root: Path) -> Config:
    cfg_path = root / CONFIG_FILENAME
    cfg = Config()
    if not cfg_path.exists():
        return cfg
    try:
        data = tomllib.loads(cfg_path.read_text(encoding="utf-8"))
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"{CONFIG_FILENAME}: {exc}") from exc

    section = data.get("churnbot", {})
    known = {
        "dependency", "mode", "max_rounds", "cache_command",
        "sync_toolchain", "exclude", "fixers", "build_args",
        "engine", "repl_git_url", "repl_cache_dir",
        "blame", "blame_max_builds", "module_renames",
    }
    unknown = set(section) - known
    if unknown:
        raise ConfigError(f"{CONFIG_FILENAME}: unknown keys {sorted(unknown)}")

    for key in ("dependency", "mode", "max_rounds", "cache_command",
                "sync_toolchain", "exclude", "build_args",
                "engine", "repl_git_url", "repl_cache_dir",
                "blame", "blame_max_builds"):
        if key in section:
            setattr(cfg, key, section[key])
    cfg.fixer_overrides = dict(section.get("fixers", {}))
    cfg.module_renames = dict(section.get("module_renames", {}))
    cfg.validate()
    return cfg
