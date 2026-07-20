"""The REPL backend: acquisition, session protocol, and suggestion engine.

Acquisition
-----------
leanprover-community/repl tags a release per Lean toolchain (v4.32.0, …).
`acquire_repl` reads the project's `lean-toolchain`, checks a per-toolchain
binary cache, and otherwise clones the repo, checks out the matching
revision (tag first, then a scan of `lean-toolchain` history), builds it
with lake, and caches the binary. Everything is overridable: the git URL
(mirror/fork), the cache directory, and local patches — if the checkout
needs fixing for a toolchain, drop a `*.patch` file in the cache's
`patches/<version>/` directory and it is applied before building.

Protocol
--------
The REPL speaks JSON over stdin/stdout. Requests are one JSON object
followed by a blank line; responses are (possibly pretty-printed) JSON
terminated by a blank line:

    {"cmd": "import Mathlib.Tactic"}          →  {"env": 0}
    {"cmd": "example : ... := by simp?", "env": 0}
                                              →  {"messages": [...], "env": 1}

Engine
------
`ReplEngine.probe(rel_path, text)` splits the text into header (imports)
and body, creates one REPL environment per distinct header (cached), then
submits only the body — so N probes against the same imports pay for the
imports once. Body diagnostics are mapped back to real file coordinates.

The REPL is a *suggestion source only*: it is known to be less strict than
a batch build in corner cases (repl#44), which churnbot tolerates by
design — every fix is re-verified by the real `lake build`.
"""

from __future__ import annotations

import json
import queue
import shutil
import subprocess
import sys
import threading
from pathlib import Path

from .diagnostics import BuildOutput, Diagnostic
from .engine import EngineError

REPL_GIT_URL = "https://github.com/leanprover-community/repl"


def default_cache_dir() -> Path:
    return Path.home() / ".cache" / "churnbot"


def _run(argv, cwd, timeout=3600):
    proc = subprocess.run(argv, cwd=cwd, timeout=timeout, text=True,
                          stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    return proc.returncode, proc.stdout or ""


class ReplAcquisitionError(EngineError):
    pass


def project_toolchain(root: Path) -> str | None:
    p = root / "lean-toolchain"
    return p.read_text(encoding="utf-8").strip() if p.exists() else None


def _find_matching_rev(clone: Path, toolchain: str) -> str:
    """Tag matching the toolchain version, else newest rev whose
    lean-toolchain content matches."""
    version = toolchain.rsplit(":", 1)[-1]          # leanprover/lean4:v4.32.0
    code, out = _run(["git", "tag", "--list", version], clone)
    if code == 0 and out.strip():
        return version
    code, out = _run(["git", "log", "--all", "--format=%H", "--", "lean-toolchain"], clone)
    if code != 0:
        raise ReplAcquisitionError(f"git log failed in REPL clone: {out}")
    for rev in out.split():
        code, content = _run(["git", "show", f"{rev}:lean-toolchain"], clone)
        if code == 0 and content.strip() == toolchain:
            return rev
    raise ReplAcquisitionError(
        f"no REPL revision found for toolchain {toolchain!r}; "
        "the repl repo may not support it yet")


def _apply_patches(clone: Path, patch_dir: Path, log) -> None:
    if not patch_dir.is_dir():
        return
    for patch in sorted(patch_dir.glob("*.patch")):
        code, out = _run(["git", "apply", str(patch)], clone)
        if code != 0:
            raise ReplAcquisitionError(f"patch {patch.name} failed:\n{out}")
        log(f"applied local REPL patch {patch.name}")


def acquire_repl(toolchain: str, cache_dir: Path | None = None,
                 git_url: str = REPL_GIT_URL, log=lambda s: None) -> Path:
    """Return a path to a REPL binary built for `toolchain`, caching it."""
    cache = cache_dir or default_cache_dir()
    version = toolchain.rsplit(":", 1)[-1]
    binary = cache / "repl" / version / "repl"
    if binary.exists():
        return binary

    if shutil.which("git") is None:
        raise ReplAcquisitionError("git is required to acquire the REPL")
    clone = cache / "repl" / "src"
    if not (clone / ".git").exists():
        clone.parent.mkdir(parents=True, exist_ok=True)
        log(f"cloning {git_url} …")
        code, out = _run(["git", "clone", "--quiet", git_url, str(clone)],
                         cache)
        if code != 0:
            raise ReplAcquisitionError(f"git clone failed:\n{out.strip()}")
    else:
        _run(["git", "fetch", "--tags", "--quiet"], clone)

    rev = _find_matching_rev(clone, toolchain)
    for cmd in (["git", "reset", "--hard", "--quiet"],
                ["git", "checkout", "--quiet", rev]):
        code, out = _run(cmd, clone)
        if code != 0:
            raise ReplAcquisitionError(f"git {cmd[1]} {rev} failed:\n{out}")

    _apply_patches(clone, cache / "repl" / "patches" / version, log)

    log(f"building REPL at {rev} (first time for {version}; this is cached) …")
    code, out = _run(["lake", "build"], clone)
    built = clone / ".lake" / "build" / "bin" / "repl"
    if code != 0 or not built.exists():
        if _macos_link_fallback(clone, log):
            code = 0
        else:
            tail = "\n".join(out.splitlines()[-25:])
            raise ReplAcquisitionError(
                f"REPL build failed for {toolchain}:\n{tail}\n"
                "(You can drop fix-up patches in "
                f"{cache / 'repl' / 'patches' / version}/*.patch and retry, "
                "or use --engine oneshot.)")
    binary.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(built, binary)
    return binary


def _macos_link_fallback(clone: Path, log) -> bool:
    """Retry a failed final link with the system clang.

    On some macOS installations the Lean toolchain's bundled clang is
    stalled or killed by Gatekeeper assessment ("Killed: 9"), so
    `lake build` compiles every module but dies at the executable link.
    lake leaves the linker response file behind; Apple's own clang can
    finish the job once the `-fuse-ld=lld` flag (lld is not shipped by
    Apple) is dropped. Discovered on a real machine; kept because others
    will hit it too.
    """
    if sys.platform != "darwin":
        return False
    rsp = clone / ".lake" / "build" / "bin" / "repl.rsp"
    built = clone / ".lake" / "build" / "bin" / "repl"
    if built.exists() or not rsp.exists() or shutil.which("/usr/bin/clang") is None:
        return False
    log("bundled clang failed; retrying the link with the system clang "
        "(macOS Gatekeeper workaround) …")
    filtered = rsp.read_text(encoding="utf-8").replace('"-fuse-ld=lld"', "") \
                                              .replace("-fuse-ld=lld", "")
    alt = rsp.with_suffix(".churnbot.rsp")
    alt.write_text(filtered, encoding="utf-8")
    code, out = _run(["/usr/bin/clang", f"@{alt}", "-o", str(built)], clone)
    if code != 0 or not built.exists():
        log(f"system-clang link also failed:\n" + "\n".join(out.splitlines()[-8:]))
        return False
    return True


class ReplSession:
    """One running REPL process; blank-line-delimited JSON in and out."""

    def __init__(self, binary: Path, cwd: Path, timeout: int = 600,
                 use_lake_env: bool = True):
        argv = (["lake", "env", str(binary)] if use_lake_env else [str(binary)])
        try:
            self.proc = subprocess.Popen(
                argv, cwd=cwd, text=True, bufsize=1,
                stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
            )
        except FileNotFoundError as exc:
            raise EngineError(f"cannot start REPL: {exc}") from exc
        self.timeout = timeout
        self._lines: queue.Queue[str | None] = queue.Queue()
        self._reader = threading.Thread(target=self._pump, daemon=True)
        self._reader.start()

    def _pump(self) -> None:
        assert self.proc.stdout is not None
        for line in self.proc.stdout:
            self._lines.put(line)
        self._lines.put(None)

    def request(self, payload: dict) -> dict:
        if self.proc.poll() is not None:
            raise EngineError("REPL process exited unexpectedly")
        assert self.proc.stdin is not None
        self.proc.stdin.write(json.dumps(payload, ensure_ascii=False) + "\n\n")
        self.proc.stdin.flush()

        buf: list[str] = []
        while True:
            try:
                line = self._lines.get(timeout=self.timeout)
            except queue.Empty:
                raise EngineError(f"REPL response timed out ({self.timeout}s)")
            if line is None:
                raise EngineError(
                    "REPL closed the stream mid-response"
                    + (f" (exit {self.proc.poll()})" if self.proc.poll() is not None else ""))
            if line.strip() == "" and buf:
                try:
                    return json.loads("".join(buf))
                except ValueError:
                    buf.append(line)      # blank line inside a string literal
                    continue
            elif line.strip() != "":
                buf.append(line)

    def close(self) -> None:
        try:
            if self.proc.poll() is None:
                self.proc.terminate()
                self.proc.wait(timeout=10)
        except Exception:
            self.proc.kill()
        finally:
            for stream in (self.proc.stdin, self.proc.stdout):
                try:
                    if stream:
                        stream.close()
                except Exception:
                    pass


def split_header(text: str) -> tuple[str, str, int]:
    """(header, body, header_line_count): the leading import/comment block."""
    lines = text.splitlines(keepends=True)
    n = 0
    in_block_comment = False
    for line in lines:
        stripped = line.strip()
        if in_block_comment:
            n += 1
            if "-/" in stripped:
                in_block_comment = False
            continue
        if stripped == "" or stripped.startswith(("import ", "--")):
            n += 1
        elif stripped.startswith("/-"):
            n += 1
            if "-/" not in stripped:
                in_block_comment = True
        else:
            break
    return "".join(lines[:n]), "".join(lines[n:]), n


class ReplEngine:
    """Suggestion engine backed by a persistent REPL session.

    One environment is created per distinct header (import block) and
    reused across probes; body diagnostics are shifted back into real file
    coordinates.
    """

    name = "repl"

    def __init__(self, root: Path, binary: Path, timeout: int = 600):
        self.root = root
        self.session = ReplSession(binary, cwd=root, timeout=timeout)
        self._env_cache: dict[str, int] = {}

    def _env_for_header(self, header: str) -> int:
        if header not in self._env_cache:
            resp = self.session.request({"cmd": header or "-- empty header"})
            if "env" not in resp:
                raise EngineError(f"REPL could not process imports: {resp}")
            self._env_cache[header] = resp["env"]
        return self._env_cache[header]

    def probe(self, rel_path: str, modified_text: str) -> BuildOutput:
        header, body, offset = split_header(modified_text)
        env = self._env_for_header(header)
        resp = self.session.request({"cmd": body, "env": env})

        diagnostics: list[Diagnostic] = []
        for msg in resp.get("messages", []):
            data_lines = str(msg.get("data", "")).splitlines() or [""]
            pos = msg.get("pos") or {}
            line = pos.get("line")
            diagnostics.append(Diagnostic(
                severity={"info": "info"}.get(msg.get("severity"),
                                              msg.get("severity", "info")),
                path=rel_path,
                line=(line + offset) if isinstance(line, int) else None,
                col=pos.get("column"),
                message=data_lines[0],
                body=data_lines[1:],
            ))
        has_error = any(d.severity == "error" for d in diagnostics)
        return BuildOutput(exit_code=1 if has_error else 0,
                           diagnostics=diagnostics, raw=json.dumps(resp))

    def close(self) -> None:
        self.session.close()
