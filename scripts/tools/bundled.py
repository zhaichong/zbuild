# -*- coding: utf-8 -*-
"""Bundled tool path resolution.

Provides paths to bundled runtimes (Python, Git, Bash, SVN, Node, npm)
that ship alongside the Electron application, and helpers to set up
shims so that child processes pick up the bundled versions.
"""

import logging
import os
import re
import shutil
import threading
from pathlib import Path
from typing import Optional

from core.constants import APP_DIR
from tools.exec import run_process

logger = logging.getLogger(__name__)

REQUIRED_NODE_VERSION = "14.21.3"

# ---------------------------------------------------------------------------
# Root paths
# ---------------------------------------------------------------------------

def runtime_root() -> Path:
    """Return the root directory for bundled runtimes.

    Search order:
    1. ZBUILD_RESOURCES_DIR env var (set by Electron's buildEnv() to
       process.resourcesPath) — correct in the packaged / distributed app.
    2. APP_DIR.parent / "resources" / "runtime" — legacy fallback.
    3. APP_DIR / "runtime" — development fallback.
    """
    resources_env = os.environ.get("ZBUILD_RESOURCES_DIR", "")
    if resources_env:
        packaged = Path(resources_env) / "runtime"
        if packaged.is_dir():
            return packaged
    packaged = APP_DIR.parent / "resources" / "runtime"
    if packaged.is_dir():
        return packaged
    return APP_DIR / "runtime"


# ---------------------------------------------------------------------------
# Individual tool paths
# ---------------------------------------------------------------------------

def bundled_python() -> Optional[str]:
    """Path to the bundled Python executable, or None."""
    root = runtime_root()
    if os.name == "nt":
        candidates = [root / "python" / "python.exe", root / "python.exe"]
    else:
        candidates = [root / "python" / "bin" / "python3", root / "python"]
    for c in candidates:
        if c.is_file():
            return str(c)
    return None


def bundled_git() -> Optional[str]:
    """Path to the bundled Git executable, or None."""
    root = runtime_root()
    if os.name == "nt":
        candidates = [
            root / "git" / "cmd" / "git.exe",
            root / "git" / "bin" / "git.exe",
        ]
    else:
        candidates = [root / "git" / "bin" / "git", root / "git"]
    for c in candidates:
        if c.is_file():
            return str(c)
    return None


def bundled_bash() -> Optional[str]:
    """Path to the bundled Bash executable, or None."""
    root = runtime_root()
    if os.name == "nt":
        candidates = [
            root / "git" / "bin" / "bash.exe",
            root / "git" / "usr" / "bin" / "bash.exe",
            root / "bash" / "bash.exe",
        ]
    else:
        candidates = [root / "bash" / "bash", "/bin/bash"]
    for c in candidates:
        if c.is_file():
            return str(c)
    return None


def bundled_svn() -> Optional[str]:
    """Path to the bundled SVN executable, or None."""
    root = runtime_root()
    if os.name == "nt":
        candidates = [
            root / "svn" / "svn.exe",
            root / "svn" / "bin" / "svn.exe",
        ]
    else:
        candidates = [root / "svn" / "bin" / "svn", root / "svn"]
    for c in candidates:
        if c.is_file():
            return str(c)
    return None


def find_node14_dir() -> Optional[Path]:
    """Find the directory containing a Node.js 14 installation.

    Checks:
    1. Bundled node in runtime_root() / 'node'
    2. Volta Node 14 image directory (e.g. AppData/Local/Volta/tools/image/node/14.*)
    3. NVM Node 14 directory (e.g. AppData/Roaming/nvm/v14.* or NVM_HOME/v14.*)
    """
    # 1. Bundled runtime
    root = runtime_root()
    cand = root / "node"
    if (cand / "node.exe").is_file() or (cand / "bin" / "node").is_file() or (cand / "node").is_file():
        return cand

    # 2. Volta image directory
    if os.name == "nt":
        volta_node_dir = Path.home() / "AppData" / "Local" / "Volta" / "tools" / "image" / "node"
    else:
        volta_node_dir = Path.home() / ".volta" / "tools" / "image" / "node"
    if volta_node_dir.is_dir():
        v14_dirs = [d for d in volta_node_dir.iterdir() if d.is_dir() and d.name.startswith("14.")]
        if v14_dirs:
            v14_dirs.sort(key=lambda d: [int(p) if p.isdigit() else 0 for p in d.name.split(".")], reverse=True)
            return v14_dirs[0]

    # 3. NVM directory
    if os.name == "nt":
        nvm_dir = Path(os.environ.get("NVM_HOME", Path.home() / "AppData" / "Roaming" / "nvm"))
    else:
        nvm_dir = Path.home() / ".nvm" / "versions" / "node"
    if nvm_dir.is_dir():
        v14_dirs = [d for d in nvm_dir.iterdir() if d.is_dir() and (d.name.startswith("v14.") or d.name.startswith("14."))]
        if v14_dirs:
            v14_dirs.sort(key=lambda d: [int(p) if p.isdigit() else 0 for p in d.name.lstrip("v").split(".")], reverse=True)
            return v14_dirs[0]

    return None


def find_node22_dir() -> Optional[Path]:
    """Find the directory containing a Node.js 22 installation.

    Checks:
    1. Volta Node 22 image directory (e.g. AppData/Local/Volta/tools/image/node/22.*)
    2. Bundled node22 in runtime_root() / 'node22' or runtime_root() / 'node-22'
    3. NVM Node 22 directory (e.g. AppData/Roaming/nvm/v22.* or NVM_HOME/v22.*)
    4. System Node if version 22
    """
    # 1. Volta image directory
    if os.name == "nt":
        volta_node_dir = Path.home() / "AppData" / "Local" / "Volta" / "tools" / "image" / "node"
    else:
        volta_node_dir = Path.home() / ".volta" / "tools" / "image" / "node"
    if volta_node_dir.is_dir():
        v22_dirs = [d for d in volta_node_dir.iterdir() if d.is_dir() and d.name.startswith("22.")]
        if v22_dirs:
            v22_dirs.sort(key=lambda d: [int(p) if p.isdigit() else 0 for p in d.name.split(".")], reverse=True)
            return v22_dirs[0]

    # 2. Bundled runtime node22
    root = runtime_root()
    for name in ("node22", "node-22"):
        cand = root / name
        if (cand / "node.exe").is_file() or (cand / "bin" / "node").is_file() or (cand / "node").is_file():
            return cand

    # 3. NVM directory
    if os.name == "nt":
        nvm_dir = Path(os.environ.get("NVM_HOME", Path.home() / "AppData" / "Roaming" / "nvm"))
    else:
        nvm_dir = Path.home() / ".nvm" / "versions" / "node"
    if nvm_dir.is_dir():
        v22_dirs = [d for d in nvm_dir.iterdir() if d.is_dir() and (d.name.startswith("v22.") or d.name.startswith("22."))]
        if v22_dirs:
            v22_dirs.sort(key=lambda d: [int(p) if p.isdigit() else 0 for p in d.name.lstrip("v").split(".")], reverse=True)
            return v22_dirs[0]

    # 4. Global Node.js directory if version 22
    sys_node = shutil.which("node")
    if sys_node:
        try:
            r = run_process([sys_node, "--version"])
            if r.returncode == 0 and r.stdout.strip().lstrip("v").startswith("22."):
                return Path(sys_node).parent
        except Exception:
            pass

    return None


def bundled_node(version: str = "14") -> Optional[str]:
    """Path to the Node.js executable for the requested version ('14' or '22'), or None."""
    if str(version).startswith("22"):
        node22_dir = find_node22_dir()
        if node22_dir:
            if os.name == "nt":
                for c in [node22_dir / "node.exe", node22_dir / "bin" / "node.exe"]:
                    if c.is_file():
                        return str(c)
            else:
                for c in [node22_dir / "bin" / "node", node22_dir / "node"]:
                    if c.is_file():
                        return str(c)
        sys_node = shutil.which("node")
        if sys_node:
            try:
                r = run_process([sys_node, "--version"])
                if r.returncode == 0 and r.stdout.strip().lstrip("v").startswith("22."):
                    return sys_node
            except Exception:
                pass
        return None

    node14_dir = find_node14_dir()
    if node14_dir:
        if os.name == "nt":
            for c in [node14_dir / "node.exe", node14_dir / "bin" / "node.exe"]:
                if c.is_file():
                    return str(c)
        else:
            for c in [node14_dir / "bin" / "node", node14_dir / "node"]:
                if c.is_file():
                    return str(c)

    root = runtime_root()
    if os.name == "nt":
        candidates = [
            root / "node" / "node.exe",
            root / "node" / "bin" / "node.exe",
        ]
    else:
        candidates = [root / "node" / "bin" / "node", root / "node"]
    for c in candidates:
        if c.is_file():
            return str(c)
    return None


def _node14_cli_js(tool: str) -> Optional[str]:
    """Return path to Node 14's bundled ``npm-cli.js`` / ``npx-cli.js``, or None.

    Prefer invoking these via ``node <cli.js>`` rather than the stock
    ``npm.cmd`` / ``npm`` wrappers.  Those wrappers re-resolve the global
    ``prefix`` and will silently switch to a newer npm (e.g. Volta Node 22's
    npm 10) when one is installed globally — which then crashes on Node 14
    (``SyntaxError: Unexpected token &&=``).
    """
    node14_dir = find_node14_dir()
    if not node14_dir:
        return None
    name = "npm-cli.js" if tool == "npm" else "npx-cli.js"
    cand = node14_dir / "node_modules" / "npm" / "bin" / name
    return str(cand) if cand.is_file() else None


def _stock_npm_path() -> Optional[str]:
    """Path to the stock npm launcher next to Node 14 (may global-prefix redirect)."""
    node14_dir = find_node14_dir()
    if node14_dir:
        if os.name == "nt":
            for c in [node14_dir / "npm.cmd", node14_dir / "npm", node14_dir / "bin" / "npm.cmd"]:
                if c.is_file():
                    return str(c)
        else:
            for c in [node14_dir / "bin" / "npm", node14_dir / "npm"]:
                if c.is_file():
                    return str(c)

    root = runtime_root()
    if os.name == "nt":
        candidates = [
            root / "node" / "npm.cmd",
            root / "node" / "npm",
            root / "node" / "bin" / "npm.cmd",
        ]
    else:
        candidates = [root / "node" / "bin" / "npm", root / "npm"]
    for c in candidates:
        if c.is_file():
            return str(c)
    return None


def _stock_npx_path() -> Optional[str]:
    """Path to the stock npx launcher next to Node 14 (may global-prefix redirect)."""
    node14_dir = find_node14_dir()
    if node14_dir:
        if os.name == "nt":
            for c in [node14_dir / "npx.cmd", node14_dir / "npx", node14_dir / "bin" / "npx.cmd"]:
                if c.is_file():
                    return str(c)
        else:
            for c in [node14_dir / "bin" / "npx", node14_dir / "npx"]:
                if c.is_file():
                    return str(c)

    root = runtime_root()
    if os.name == "nt":
        candidates = [
            root / "node" / "npx.cmd",
            root / "node" / "npx",
            root / "node" / "bin" / "npx.cmd",
        ]
    else:
        candidates = [root / "node" / "bin" / "npx", root / "node"]
    for c in candidates:
        if c.is_file():
            return str(c)
    return None


def bundled_npm(version: str = "14") -> Optional[str]:
    """Path to a safe npm entrypoint for the requested Node version ('14' or '22')."""
    if str(version).startswith("22"):
        node22_dir = find_node22_dir()
        if node22_dir:
            if os.name == "nt":
                for c in [node22_dir / "npm.cmd", node22_dir / "npm", node22_dir / "bin" / "npm.cmd"]:
                    if c.is_file():
                        return str(c)
            else:
                for c in [node22_dir / "bin" / "npm", node22_dir / "npm"]:
                    if c.is_file():
                        return str(c)
        sys_npm = shutil.which("npm")
        if sys_npm:
            return sys_npm
        return "npm"

    if not bundled_node("14") and not _stock_npm_path() and not shutil.which("volta"):
        return None
    shim = node_shim_dir()
    if os.name == "nt":
        cand = shim / "npm.cmd"
    else:
        cand = shim / "npm"
    return str(cand) if cand.is_file() else _stock_npm_path()


def bundled_npx(version: str = "14") -> Optional[str]:
    """Path to a safe npx entrypoint for the requested Node version ('14' or '22')."""
    if str(version).startswith("22"):
        node22_dir = find_node22_dir()
        if node22_dir:
            if os.name == "nt":
                for c in [node22_dir / "npx.cmd", node22_dir / "npx", node22_dir / "bin" / "npx.cmd"]:
                    if c.is_file():
                        return str(c)
            else:
                for c in [node22_dir / "bin" / "npx", node22_dir / "npx"]:
                    if c.is_file():
                        return str(c)
        sys_npx = shutil.which("npx")
        if sys_npx:
            return sys_npx
        return "npx"

    if not bundled_node("14") and not _stock_npx_path() and not shutil.which("volta"):
        return None
    shim = node_shim_dir()
    if os.name == "nt":
        cand = shim / "npx.cmd"
    else:
        cand = shim / "npx"
    return str(cand) if cand.is_file() else _stock_npx_path()


# ---------------------------------------------------------------------------
# Node shim directory
# ---------------------------------------------------------------------------

def npm_isolated_prefix_dir() -> Path:
    """Directory used as npm global prefix during builds.

    Kept empty of a foreign ``node_modules/npm`` so stock npm launchers cannot
    re-route onto Volta/system npm 10+ while Node 14 is the runtime.
    """
    prefix = APP_DIR / "tmp" / "npm-global-prefix"
    prefix.mkdir(parents=True, exist_ok=True)
    return prefix


_SHIM_LOCK = threading.Lock()


def _write_if_changed(path: Path, data: bytes, *, executable: bool = False) -> None:
    """Atomically write *data* to *path* only when content differs."""
    try:
        if path.is_file() and path.read_bytes() == data:
            return
    except OSError:
        pass
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    try:
        tmp.write_bytes(data)
        if executable:
            try:
                tmp.chmod(0o755)
            except Exception:
                pass
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass


def node_shim_dir() -> Path:
    """Return (and create) a directory containing node/npm/npx shims for Node 14.

    Creates both .cmd wrappers (for Windows cmd/powershell) and POSIX shell scripts
    (for Git Bash / MSYS2 / Unix shell) so that whenever deploy.sh or npm is run,
    Node 14 and npm 6 are unconditionally used.

    Thread-safe and idempotent: existing up-to-date shims are not rewritten,
    preventing race conditions during concurrent builds.
    """
    shim_dir = APP_DIR / "tmp" / "node-shims"
    with _SHIM_LOCK:
        shim_dir.mkdir(parents=True, exist_ok=True)

        node = bundled_node()
        npm_cli = _node14_cli_js("npm")
        npx_cli = _node14_cli_js("npx")
        stock_npm = _stock_npm_path()
        stock_npx = _stock_npx_path()

        if node:
            _write_if_changed(
                shim_dir / "node.cmd",
                f'@echo off\r\n"{node}" %*\r\n'.encode("utf-8"),
            )
            if npm_cli:
                _write_if_changed(
                    shim_dir / "npm.cmd",
                    f'@echo off\r\n"{node}" "{npm_cli}" %*\r\n'.encode("utf-8"),
                )
            elif stock_npm:
                _write_if_changed(
                    shim_dir / "npm.cmd",
                    f'@echo off\r\n"{stock_npm}" %*\r\n'.encode("utf-8"),
                )
            if npx_cli:
                _write_if_changed(
                    shim_dir / "npx.cmd",
                    f'@echo off\r\n"{node}" "{npx_cli}" %*\r\n'.encode("utf-8"),
                )
            elif stock_npx:
                _write_if_changed(
                    shim_dir / "npx.cmd",
                    f'@echo off\r\n"{stock_npx}" %*\r\n'.encode("utf-8"),
                )

            node_posix = str(node).replace("\\", "/")
            _write_if_changed(
                shim_dir / "node",
                f'#!/bin/sh\nexec "{node_posix}" "$@"\n'.encode("utf-8"),
                executable=True,
            )

            if npm_cli:
                npm_cli_posix = npm_cli.replace("\\", "/")
                _write_if_changed(
                    shim_dir / "npm",
                    f'#!/bin/sh\nexec "{node_posix}" "{npm_cli_posix}" "$@"\n'.encode("utf-8"),
                    executable=True,
                )
            elif stock_npm:
                npm_posix = str(stock_npm).replace("\\", "/")
                _write_if_changed(
                    shim_dir / "npm",
                    f'#!/bin/sh\nexec "{npm_posix}" "$@"\n'.encode("utf-8"),
                    executable=True,
                )

            if npx_cli:
                npx_cli_posix = npx_cli.replace("\\", "/")
                _write_if_changed(
                    shim_dir / "npx",
                    f'#!/bin/sh\nexec "{node_posix}" "{npx_cli_posix}" "$@"\n'.encode("utf-8"),
                    executable=True,
                )
            elif stock_npx:
                npx_posix = str(stock_npx).replace("\\", "/")
                _write_if_changed(
                    shim_dir / "npx",
                    f'#!/bin/sh\nexec "{npx_posix}" "$@"\n'.encode("utf-8"),
                    executable=True,
                )
        elif shutil.which("volta"):
            _write_if_changed(shim_dir / "node.cmd", b'@echo off\r\nvolta run --node 14 node %*\r\n')
            _write_if_changed(shim_dir / "npm.cmd", b'@echo off\r\nvolta run --node 14 --npm 6 npm %*\r\n')
            _write_if_changed(shim_dir / "npx.cmd", b'@echo off\r\nvolta run --node 14 --npm 6 npx %*\r\n')
            for tool, args in [("node", "--node 14 node"), ("npm", "--node 14 --npm 6 npm"), ("npx", "--node 14 --npm 6 npx")]:
                _write_if_changed(
                    shim_dir / tool,
                    f'#!/bin/sh\nexec volta run {args} "$@"\n'.encode("utf-8"),
                    executable=True,
                )

    return shim_dir


def ensure_node_command_shims() -> str:
    """Ensure node shims exist and return the shim directory path."""
    return str(node_shim_dir())


# ---------------------------------------------------------------------------
# Existing bundled tool lookup
# ---------------------------------------------------------------------------

def existing_bundled_tool(name: str) -> Optional[str]:
    """Return the path to a bundled tool by name, or None.

    Supported names: python, git, bash, svn, node, npm, npx.
    """
    dispatch = {
        "python": bundled_python,
        "git": bundled_git,
        "bash": bundled_bash,
        "svn": bundled_svn,
        "node": bundled_node,
        "npm": bundled_npm,
        "npx": bundled_npx,
    }
    fn = dispatch.get(name)
    if fn is None:
        return None
    return fn()


# ---------------------------------------------------------------------------
# PATH helpers
# ---------------------------------------------------------------------------

def path_with_bundled_node(existing_path: Optional[str] = None) -> str:
    """Return a PATH string with the bundled Node directory prepended."""
    node = bundled_node()
    if not node:
        return existing_path or os.environ.get("PATH", "")
    node_dir = str(Path(node).parent)
    base = existing_path or os.environ.get("PATH", "")
    return f"{node_dir}{os.pathsep}{base}"


# ---------------------------------------------------------------------------
# Package manager resolution
# ---------------------------------------------------------------------------

def package_manager_executable(project_dir: Path, version: str = "14") -> str:
    """Determine the package manager executable for a project matching *version*."""
    npm = bundled_npm(version)
    return npm or "npm"


# ---------------------------------------------------------------------------
# Node version checks
# ---------------------------------------------------------------------------

def bundled_node_version() -> Optional[str]:
    """Return the version string of the bundled Node, or None."""
    node = bundled_node()
    if not node:
        return None
    try:
        r = run_process([node, "--version"])
        return r.stdout.strip().lstrip("v")
    except Exception:
        return None


def bundled_node_major_version() -> Optional[int]:
    """Return the major version number of the bundled Node, or None."""
    ver = bundled_node_version()
    if not ver:
        return None
    match = re.match(r"(\d+)", ver)
    return int(match.group(1)) if match else None


def ensure_required_node_version() -> bool:
    """Check that the bundled (or system) Node meets the required version.

    Returns True if the requirement is satisfied, False otherwise.
    """
    ver = bundled_node_version()
    if not ver:
        # Try system node
        try:
            r = run_process(["node", "--version"])
            ver = r.stdout.strip().lstrip("v")
        except Exception:
            return False

    required_parts = [int(x) for x in REQUIRED_NODE_VERSION.split(".")]
    actual_parts = [int(x) for x in ver.split(".")[:3]]

    return actual_parts >= required_parts
