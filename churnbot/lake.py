"""Thin wrapper around lake/elan invocations."""

from __future__ import annotations

import os
import shutil
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path

from .diagnostics import BuildOutput, parse_lake_output


class LakeError(RuntimeError):
    pass


@dataclass
class CommandResult:
    argv: list[str]
    exit_code: int
    output: str  # combined stdout+stderr


def _run(argv: list[str], cwd: Path, timeout: int) -> CommandResult:
    env = dict(os.environ, NO_COLOR="1")
    try:
        proc = subprocess.run(
            argv, cwd=cwd, env=env, timeout=timeout,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
        )
    except FileNotFoundError as exc:
        raise LakeError(f"command not found: {argv[0]}") from exc
    except subprocess.TimeoutExpired as exc:
        raise LakeError(f"`{' '.join(argv)}` timed out after {timeout}s") from exc
    return CommandResult(argv, proc.returncode, proc.stdout or "")


class Lake:
    """Runs lake commands in a project directory.

    `lake_cmd` is a full argv prefix (default ["lake"]); tests substitute a
    fake to drive the repair loop deterministically.
    """

    def __init__(self, root: Path, lake_cmd: list[str] | None = None,
                 build_args: list[str] | None = None, timeout: int = 7200):
        self.root = root
        self.lake_cmd = lake_cmd or ["lake"]
        self.build_args = build_args or []
        self.timeout = timeout

    def available(self) -> bool:
        return shutil.which(self.lake_cmd[0]) is not None

    def build(self) -> BuildOutput:
        t0 = time.monotonic()
        res = _run([*self.lake_cmd, "build", *self.build_args],
                   self.root, self.timeout)
        out = parse_lake_output(res.output, res.exit_code)
        out.duration_s = time.monotonic() - t0
        return out

    def update(self, dependency: str) -> CommandResult:
        return _run([*self.lake_cmd, "update", dependency], self.root, self.timeout)

    def run_shell(self, command: str) -> CommandResult:
        return _run(["sh", "-c", command], self.root, self.timeout)

    # -- mathlib-style conveniences ------------------------------------------

    def dependency_toolchain(self, dependency: str) -> str | None:
        p = self.root / ".lake" / "packages" / dependency / "lean-toolchain"
        return p.read_text(encoding="utf-8").strip() if p.exists() else None

    def sync_toolchain(self, dependency: str) -> tuple[str, str] | None:
        """Copy the dependency's pinned toolchain over ours if they differ.

        Returns (old, new) when a change was made. Keeping the toolchains in
        step is how mathlib downstream projects are expected to bump.
        """
        dep_tc = self.dependency_toolchain(dependency)
        if dep_tc is None:
            return None
        ours = self.root / "lean-toolchain"
        current = ours.read_text(encoding="utf-8").strip() if ours.exists() else ""
        if current == dep_tc:
            return None
        ours.write_text(dep_tc + "\n", encoding="utf-8")
        return (current, dep_tc)
