# -*- coding: utf-8 -*-
"""Prepare trusted detached Git worktrees using a reusable slot pool and isolate task artifacts."""

import asyncio
import json
import logging
import mimetypes
import os
import re
import shutil
import stat
import subprocess
import time
import uuid
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Set, Tuple

logger = logging.getLogger(__name__)


def _extended_path(path: Path) -> str:
    """Return a Windows extended-length path (\\\\?\\...) so MAX_PATH (>260) never blocks cleanup."""
    raw = os.path.abspath(str(path))
    if os.name == "nt" and not raw.startswith("\\\\?\\"):
        if raw.startswith("\\\\"):
            return "\\\\?\\UNC\\" + raw[2:]
        return "\\\\?\\" + raw
    return raw


def _is_reparse_or_link(path: str) -> bool:
    """Return True if *path* is a symlink or Windows directory junction (reparse point)."""
    try:
        st = os.lstat(path)
        if os.path.islink(path):
            return True
        if os.name == "nt":
            reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x0400)
            return bool(getattr(st, "st_file_attributes", 0) & reparse_flag)
    except OSError:
        pass
    return False


def _safe_rmtree(path: Path) -> None:
    """Recursively remove *path* safely on Windows (handles MAX_PATH, readonly, and junctions)."""
    ep = _extended_path(path)
    if not os.path.lexists(ep):
        return
    if _is_reparse_or_link(ep):
        try:
            os.rmdir(ep)
        except OSError:
            try:
                os.unlink(ep)
            except OSError:
                pass
        return
    if os.path.isdir(ep):
        try:
            entries = list(os.scandir(ep))
        except OSError:
            entries = []
        for entry in entries:
            _safe_rmtree(Path(entry.path))
        try:
            os.chmod(ep, stat.S_IWRITE)
        except OSError:
            pass
        try:
            os.rmdir(ep)
        except OSError:
            pass
    else:
        try:
            os.chmod(ep, stat.S_IWRITE)
        except OSError:
            pass
        try:
            os.unlink(ep)
        except OSError:
            pass


def _create_dir_link(target: Path, source: Path) -> None:
    """Create a directory junction on Windows or symlink on POSIX from target -> source."""
    target = Path(target)
    source = Path(source)
    if os.path.lexists(str(target)):
        # If target already points to the same source, keep it; otherwise replace link.
        if _is_reparse_or_link(str(target)):
            try:
                if target.resolve() == source.resolve():
                    return
            except OSError:
                pass
            _remove_dir_link(target)
        else:
            return
    source.mkdir(parents=True, exist_ok=True)
    if os.name == "nt":
        try:
            import _winapi
            _winapi.CreateJunction(str(source), str(target))
            return
        except Exception:
            pass
        try:
            subprocess.run(
                ["cmd.exe", "/c", "mklink", "/J", str(target), str(source)],
                check=True,
                capture_output=True,
            )
            return
        except Exception:
            pass
    try:
        os.symlink(str(source), str(target), target_is_directory=True)
    except Exception:
        pass


def _remove_dir_link(path: Path) -> None:
    """Safely remove a symlink or junction directory without deleting target contents."""
    path = Path(path)
    if not os.path.lexists(str(path)):
        return
    try:
        if path.is_symlink():
            path.unlink()
            return
    except Exception:
        pass
    if os.name == "nt" and _is_reparse_or_link(str(path)):
        try:
            os.rmdir(str(path))
            return
        except Exception:
            pass


def _safe_segment(value: str) -> str:
    segment = re.sub(r"[^A-Za-z0-9._-]+", "_", str(value)).strip("._")
    if not segment:
        raise ValueError("Invalid empty path segment")
    return segment[:100]


def assert_within(path: Path, root: Path) -> Path:
    resolved = Path(path).resolve()
    try:
        resolved.relative_to(Path(root).resolve())
    except ValueError as exc:
        raise ValueError("Path is outside the allowed task directory") from exc
    return resolved


class WorkspaceManager:
    """Manage a pool of fixed-path reusable Git worktree slots and per-task artifacts.

    Reusing fixed slot directories (``slots/s0``, ``slots/s1``, ...) keeps absolute
    paths stable across sequential tasks so Webpack/Babel/Terser disk caches stay
    warm, keeps paths short to avoid Windows MAX_PATH (260-char) overflows, and
    turns per-task checkout into a fast ``git checkout --detach --force`` instead
    of cold ``worktree add`` / ``worktree remove`` churn.
    """

    def __init__(self, data_dir: Path, projects: Mapping[str, Path], git_executable: str = ""):
        self.data_dir = Path(data_dir).resolve()
        self.workspace_root = self.data_dir / "workspaces"
        self.slot_root = self.data_dir / "slots"
        self.artifact_root = self.data_dir / "artifacts"
        self.deps_cache_root = self.data_dir / "deps_cache"
        self.workspace_root.mkdir(parents=True, exist_ok=True)
        self.slot_root.mkdir(parents=True, exist_ok=True)
        self.artifact_root.mkdir(parents=True, exist_ok=True)
        self.deps_cache_root.mkdir(parents=True, exist_ok=True)
        self.projects = {str(name): Path(path).resolve() for name, path in projects.items()}
        self.git = git_executable or os.environ.get("GIT_EXECUTABLE") or "git"
        self._repo_locks: Dict[Path, asyncio.Lock] = {}
        self._slot_lock = asyncio.Lock()
        self._active_slots: Set[str] = set()
        self._task_slots: Dict[str, str] = {}
        self._task_metadata: Dict[str, List[Dict[str, str]]] = {}

    def update_projects(self, projects: Mapping[str, Path]) -> None:
        self.projects = {str(name): Path(path).resolve() for name, path in projects.items()}

    def _run_git(self, *args: str, cwd: Path = None) -> str:
        command = [self.git, *map(str, args)]
        env = dict(os.environ)
        env.update({"GIT_TERMINAL_PROMPT": "0", "GCM_INTERACTIVE": "Never"})
        result = subprocess.run(
            command, cwd=cwd, env=env, text=True, encoding="utf-8", errors="replace",
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=120,
        )
        if result.returncode != 0:
            message = (result.stderr or result.stdout or "git command failed").strip()
            raise RuntimeError(message)
        return result.stdout.strip()

    async def _lease_slot(self, task_segment: str) -> Tuple[str, Path]:
        async with self._slot_lock:
            if task_segment in self._task_slots:
                raise ValueError("Task workspace already exists")
            idx = 0
            while f"s{idx}" in self._active_slots:
                idx += 1
            slot_name = f"s{idx}"
            self._active_slots.add(slot_name)
            self._task_slots[task_segment] = slot_name
            slot_dir = assert_within(self.slot_root / slot_name, self.slot_root)
            slot_dir.mkdir(parents=True, exist_ok=True)
            return slot_name, slot_dir

    async def _release_slot(self, task_segment: str) -> Optional[Path]:
        async with self._slot_lock:
            slot_name = self._task_slots.pop(task_segment, None)
            if slot_name:
                self._active_slots.discard(slot_name)
                return self.slot_root / slot_name
            return None

    def _slot_pointer_path(self, task_segment: str) -> Path:
        return assert_within(self.workspace_root / f"{task_segment}.slot.json", self.workspace_root)

    def _resolve_task_root(self, task_segment: str) -> Optional[Path]:
        slot_name = self._task_slots.get(task_segment)
        if slot_name:
            return assert_within(self.slot_root / slot_name, self.slot_root)
        pointer = self._slot_pointer_path(task_segment)
        if pointer.is_file():
            try:
                data = json.loads(pointer.read_text(encoding="utf-8"))
                slot_dir = data.get("slotRoot")
                if slot_dir:
                    return assert_within(Path(slot_dir), self.slot_root)
            except (OSError, json.JSONDecodeError, ValueError):
                pass
        legacy = assert_within(self.workspace_root / task_segment, self.workspace_root)
        if legacy.exists():
            return legacy
        return None

    @staticmethod
    def _needs_micro_siblings(projects: List[Dict[str, Any]], prepared: Dict[str, Any]) -> Tuple[bool, str]:
        """Return (needs_micro_siblings, host_branch) only when a micro-frontend host build is requested."""
        from git.build_cmd import (
            is_micro_frontend_context,
            is_web_frontend_project,
            resolve_branch_build_command,
        )

        for project in projects:
            if not isinstance(project, dict):
                continue
            name = str(project.get("name") or "")
            branch = str(project.get("branch") or "")
            cmd = str(
                project.get("buildCommand")
                or project.get("build_command")
                or resolve_branch_build_command(prepared, name, branch)
            )
            if is_web_frontend_project(name) and is_micro_frontend_context(
                build_command=cmd, branch=branch
            ):
                return True, branch
        return False, ""

    async def prepare(
        self, task_id: str, payload: Dict[str, Any]
    ) -> Tuple[Dict[str, Any], List[Dict[str, str]]]:
        task_segment = _safe_segment(task_id)
        prepared = json.loads(json.dumps(payload))
        task_projects = self.projects
        trusted = prepared.pop("_trusted_projects", None)
        if isinstance(trusted, dict):
            task_projects = {
                str(name): Path(path).resolve() for name, path in trusted.items()
            }
        projects = prepared.get("projects")
        if not isinstance(projects, list) or not projects:
            raise ValueError("At least one project is required")

        # Validate all requested projects BEFORE leasing a slot or running git
        validated: List[Tuple[Dict[str, Any], str, str, Path]] = []
        for project in projects:
            if not isinstance(project, dict):
                raise ValueError("Invalid project entry")
            name = str(project.get("name") or "")
            branch = str(project.get("branch") or "")
            base_repo = task_projects.get(name)
            if not base_repo:
                raise ValueError(f"Unknown project: {name}")
            if not branch or branch.startswith("-"):
                raise ValueError(f"Invalid branch for project {name}")
            validated.append((project, name, branch, base_repo))

        slot_name, slot_dir = await self._lease_slot(task_segment)
        metadata: List[Dict[str, str]] = []
        try:
            async def _prep_project(
                project: Dict[str, Any], name: str, branch: str, base_repo: Path
            ) -> Dict[str, str]:
                worktree = assert_within(slot_dir / _safe_segment(name), slot_dir)
                lock = self._repo_locks.setdefault(base_repo, asyncio.Lock())
                async with lock:
                    sha = await asyncio.to_thread(
                        self._prepare_one, base_repo, branch, worktree
                    )
                await asyncio.to_thread(self._attach_deps_cache, name, worktree)
                project["path"] = str(worktree)
                return {
                    "name": name,
                    "branch": branch,
                    "sha": sha,
                    "baseRepo": str(base_repo),
                    "worktree": str(worktree),
                }

            # Prepare requested projects concurrently (same base_repo serialized by per-repo lock)
            primary_meta = await asyncio.gather(
                *(_prep_project(proj, name, branch, base_repo) for proj, name, branch, base_repo in validated)
            )
            metadata.extend(primary_meta)

            # ONLY prepare micro-frontend sibling worktrees (yarward-micro-menu / yarward-nova-ai)
            # when this task is actually building a micro-frontend host (deploy-micro.sh / >= 3.4.4).
            # Never scan or fetch unrelated sibling repos in D:\build.
            needs_micro, host_branch = self._needs_micro_siblings(projects, prepared)
            if needs_micro:
                from git.build_cmd import MICRO_APPS

                primary_names = {item["name"].lower() for item in metadata}
                candidate_micros: Dict[str, Path] = {}
                for name_key, repo_path in task_projects.items():
                    if name_key.lower() in MICRO_APPS and name_key.lower() not in primary_names:
                        candidate_micros[name_key] = repo_path
                for item in primary_meta:
                    parent_dir = Path(item["baseRepo"]).parent
                    if parent_dir.is_dir():
                        for micro_name in MICRO_APPS:
                            if micro_name in primary_names or any(k.lower() == micro_name for k in candidate_micros):
                                continue
                            candidate = parent_dir / micro_name
                            if (candidate / ".git").exists():
                                candidate_micros[micro_name] = candidate.resolve()

                async def _prep_micro(sibling_name: str, sibling_repo: Path) -> Optional[Dict[str, str]]:
                    sibling_dir = assert_within(slot_dir / _safe_segment(sibling_name), slot_dir)
                    lock = self._repo_locks.setdefault(sibling_repo, asyncio.Lock())
                    async with lock:
                        try:
                            sha, used_branch = await asyncio.to_thread(
                                self._prepare_sibling_worktree,
                                sibling_repo,
                                host_branch,
                                sibling_dir,
                            )
                        except Exception as exc:
                            logger.warning(
                                "Failed to prepare micro-frontend worktree for %s: %s",
                                sibling_name,
                                exc,
                            )
                            return None
                    await asyncio.to_thread(self._attach_deps_cache, sibling_name, sibling_dir)
                    return {
                        "name": sibling_name,
                        "branch": used_branch,
                        "sha": sha,
                        "baseRepo": str(sibling_repo),
                        "worktree": str(sibling_dir),
                        "role": "micro-sibling",
                    }

                if candidate_micros:
                    micro_results = await asyncio.gather(
                        *(_prep_micro(s_name, s_repo) for s_name, s_repo in candidate_micros.items())
                    )
                    for m in micro_results:
                        if m:
                            metadata.append(m)

            self._task_metadata[task_segment] = metadata
            pointer_data = {
                "taskId": task_id,
                "slot": slot_name,
                "slotRoot": str(slot_dir),
                "projects": metadata,
            }
            self._slot_pointer_path(task_segment).write_text(
                json.dumps(pointer_data, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            (slot_dir / "workspace.json").write_text(
                json.dumps(metadata, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
        except Exception:
            await self.cleanup(task_id)
            raise

        prepared["isolated_workspace"] = True
        prepared["auto_pull"] = False
        prepared["restore_branch"] = False
        return prepared, [
            {"name": item["name"], "branch": item["branch"], "sha": item["sha"]}
            for item in metadata
        ]

    def _is_reusable_worktree(self, base_repo: Path, worktree: Path) -> bool:
        """Return True if *worktree* is already a valid Git worktree attached to *base_repo*."""
        if not worktree.is_dir() or not (worktree / ".git").exists():
            return False
        try:
            common = self._run_git("rev-parse", "--git-common-dir", cwd=worktree)
            common_path = Path(common)
            if not common_path.is_absolute():
                common_path = (worktree / common_path).resolve()
            else:
                common_path = common_path.resolve()
            expected = (base_repo / ".git").resolve()
            return common_path == expected
        except Exception:
            return False

    def _checkout_or_create_worktree(self, base_repo: Path, worktree: Path, sha: str) -> None:
        """Reuse an existing warm worktree slot via fast detached checkout, or create one cold."""
        if self._is_reusable_worktree(base_repo, worktree):
            # Temporarily detach node_modules junction so git clean never traverses it
            _remove_dir_link(worktree / "node_modules")
            try:
                self._run_git("checkout", "--detach", "--force", sha, cwd=worktree)
                self._run_git("reset", "--hard", sha, cwd=worktree)
                # Preserve build caches (.cache) while removing stale build outputs & untracked files
                self._run_git(
                    "clean", "-fdx", "-e", "node_modules", "-e", ".cache", "-e", "dist/.cache",
                    cwd=worktree,
                )
                return
            except Exception as exc:
                logger.warning("Warm worktree reuse failed for %s, recreating cold: %s", worktree, exc)
                try:
                    self._run_git("worktree", "remove", "--force", str(worktree), cwd=base_repo)
                except Exception:
                    pass
                _safe_rmtree(worktree)
        elif worktree.exists():
            _remove_dir_link(worktree / "node_modules")
            _safe_rmtree(worktree)

        self._run_git("worktree", "prune", cwd=base_repo)
        self._run_git("worktree", "add", "--detach", "--force", str(worktree), sha, cwd=base_repo)

    def _attach_deps_cache(self, name: str, worktree: Path) -> None:
        """Junction a persistent node_modules cache into a worktree."""
        from git.deps import compute_deps_slot_key

        slot_key = compute_deps_slot_key(worktree)
        deps_slot_dir = self.deps_cache_root / _safe_segment(name) / slot_key
        deps_slot_dir.mkdir(parents=True, exist_ok=True)
        try:
            (deps_slot_dir / ".last_accessed").write_text(
                str(int(time.time())), encoding="utf-8"
            )
        except Exception:
            pass
        _create_dir_link(worktree / "node_modules", deps_slot_dir / "node_modules")
        for cfg_name in (
            "package.json",
            "package-lock.json",
            "postcss.config.js",
            ".postcssrc",
            ".postcssrc.js",
            ".postcssrc.json",
            "babel.config.js",
            ".babelrc",
            ".browserslistrc",
        ):
            src_file = worktree / cfg_name
            if src_file.is_file():
                try:
                    shutil.copy2(src_file, deps_slot_dir / cfg_name)
                except Exception:
                    pass
        if (
            not (deps_slot_dir / "postcss.config.js").exists()
            and not (deps_slot_dir / ".postcssrc").exists()
            and not (deps_slot_dir / ".postcssrc.js").exists()
        ):
            try:
                (deps_slot_dir / "postcss.config.js").write_text(
                    "module.exports = { plugins: [require('autoprefixer')()] };\n",
                    encoding="utf-8",
                )
            except Exception:
                pass

    def _prepare_sibling_worktree(
        self, base_repo: Path, target_branch: str, worktree: Path
    ) -> Tuple[str, str]:
        """Prepare (or reuse) a detached worktree for a micro-frontend sibling repo.

        Prefers origin/<host-branch> (same as 3.5.0 hospital packs), then HEAD.
        Uses a single targeted fetch when possible instead of double-fetching.
        Returns (sha, branch_used).
        """
        sha = ""
        branch_used = (target_branch or "").strip()
        if branch_used:
            try:
                self._run_git("fetch", "--prune", "origin", branch_used, cwd=base_repo)
                sha = self._run_git(
                    "rev-parse", f"refs/remotes/origin/{branch_used}^{{commit}}", cwd=base_repo
                )
            except Exception:
                sha = ""
        if not sha:
            try:
                self._run_git("fetch", "--prune", "origin", cwd=base_repo)
            except Exception:
                pass
            sha = self._run_git("rev-parse", "HEAD", cwd=base_repo)
            try:
                current = self._run_git("rev-parse", "--abbrev-ref", "HEAD", cwd=base_repo).strip()
                branch_used = current if current and current != "HEAD" else branch_used or "HEAD"
            except Exception:
                branch_used = branch_used or "HEAD"

        self._checkout_or_create_worktree(base_repo, worktree, sha)
        return sha, branch_used

    def _prepare_one(self, base_repo: Path, branch: str, worktree: Path) -> str:
        if not (base_repo / ".git").exists():
            raise ValueError(f"Configured project is not a Git repository: {base_repo}")
        self._run_git("check-ref-format", "--branch", branch, cwd=base_repo)
        self._run_git("fetch", "--prune", "origin", branch, cwd=base_repo)
        sha = self._run_git(
            "rev-parse", f"refs/remotes/origin/{branch}^{{commit}}", cwd=base_repo
        )
        self._checkout_or_create_worktree(base_repo, worktree, sha)
        return sha

    async def collect_artifacts(
        self, task_id: str, result: Dict[str, Any]
    ) -> List[Dict[str, Any]]:
        task_segment = _safe_segment(task_id)
        task_workspace = self._resolve_task_root(task_segment)
        if task_workspace is None:
            task_workspace = assert_within(self.workspace_root / task_segment, self.workspace_root)
        destination = assert_within(
            self.artifact_root / task_segment, self.artifact_root
        )
        collected: List[Dict[str, Any]] = []
        for project in result.get("projects") or []:
            if not isinstance(project, dict) or not isinstance(project.get("artifact"), dict):
                continue
            source_value = project["artifact"].get("path")
            if not source_value:
                continue
            source = assert_within(Path(source_value), task_workspace)
            if not source.is_file():
                continue
            destination.mkdir(parents=True, exist_ok=True)
            artifact_id = uuid.uuid4().hex
            target = destination / f"{artifact_id}-{source.name}"
            try:
                os.link(str(source), str(target))
            except OSError:
                await asyncio.to_thread(shutil.copy2, source, target)
            collected.append({
                "artifactId": artifact_id,
                "name": source.name,
                "path": str(target),
                "mimeType": mimetypes.guess_type(source.name)[0] or "application/octet-stream",
                "sizeBytes": target.stat().st_size,
            })
        return collected

    async def cleanup(self, task_id: str) -> None:
        task_segment = _safe_segment(task_id)
        metadata = self._task_metadata.pop(task_segment, None)
        slot_dir = await self._release_slot(task_segment)

        # Detach node_modules junctions on the released reusable slot so idle slots
        # hold no dangling junctions (safe for temp dir deletion & concurrent GC),
        # while keeping the slot worktree directory and Webpack caches warm!
        if slot_dir and slot_dir.exists():
            if metadata:
                for item in metadata:
                    wt = item.get("worktree")
                    if wt:
                        _remove_dir_link(Path(wt) / "node_modules")
            else:
                try:
                    for sub in slot_dir.iterdir():
                        if sub.is_dir():
                            _remove_dir_link(sub / "node_modules")
                except Exception:
                    pass

        pointer = self._slot_pointer_path(task_segment)
        if pointer.is_file():
            try:
                pointer.unlink()
            except OSError:
                pass

        # Clean up any legacy ephemeral task_root directory under workspaces/<task_id>
        legacy_root = assert_within(self.workspace_root / task_segment, self.workspace_root)
        if legacy_root.exists():
            legacy_meta_path = legacy_root / "workspace.json"
            legacy_meta = []
            if legacy_meta_path.is_file():
                try:
                    legacy_meta = json.loads(legacy_meta_path.read_text(encoding="utf-8"))
                except (OSError, json.JSONDecodeError):
                    legacy_meta = []
            await self._remove_task_root(legacy_root, legacy_meta)

    async def _remove_task_root(self, task_root: Path, metadata: List[Dict[str, str]]) -> None:
        for item in reversed(metadata):
            base_repo = Path(item.get("baseRepo", ""))
            worktree = Path(item.get("worktree", ""))
            _remove_dir_link(worktree / "node_modules")
            if worktree.exists() and base_repo.exists():
                try:
                    await asyncio.to_thread(
                        self._run_git, "worktree", "remove", "--force", str(worktree),
                        cwd=base_repo,
                    )
                except Exception:
                    pass
        if task_root.exists():
            try:
                for sub in task_root.iterdir():
                    if sub.is_dir():
                        _remove_dir_link(sub / "node_modules")
            except Exception:
                pass
            await asyncio.to_thread(_safe_rmtree, task_root)

    async def prune_deps_cache(
        self, max_slots_per_project: int = 5, max_age_seconds: int = 15 * 86400
    ) -> int:
        """Prune stale dependency cache slots using an LRU policy.

        Keeps at most ``max_slots_per_project`` slots per project, removing slots
        that haven't been accessed for ``max_age_seconds``.

        Returns the number of pruned slots.
        """
        pruned_count = 0
        if not self.deps_cache_root.is_dir():
            return pruned_count

        now_epoch = time.time()
        try:
            now_mono = asyncio.get_running_loop().time()
        except RuntimeError:
            now_mono = time.monotonic()

        for project_dir in self.deps_cache_root.iterdir():
            if not project_dir.is_dir() or project_dir.name.startswith("."):
                continue

            slots: List[Tuple[Path, float, float]] = []
            for slot_dir in project_dir.iterdir():
                if not slot_dir.is_dir():
                    continue
                access_time = 0.0
                last_accessed_file = slot_dir / ".last_accessed"
                if last_accessed_file.is_file():
                    try:
                        access_time = float(last_accessed_file.read_text(encoding="utf-8").strip())
                    except Exception:
                        access_time = slot_dir.stat().st_mtime
                else:
                    access_time = slot_dir.stat().st_mtime

                # Handle both Unix epoch timestamps (>= 1e9) and legacy monotonic timestamps
                ref_now = now_epoch if access_time >= 1_000_000_000 else now_mono
                age = max(0.0, ref_now - access_time)
                slots.append((slot_dir, access_time, age))

            # Sort by access_time ascending (oldest first)
            slots.sort(key=lambda item: item[1])

            to_remove: List[Path] = []
            while len(slots) - len(to_remove) > max_slots_per_project:
                to_remove.append(slots[len(to_remove)][0])

            for slot_dir, _access_time, age in slots:
                if slot_dir not in to_remove and age > max_age_seconds:
                    to_remove.append(slot_dir)

            for target in to_remove:
                try:
                    await asyncio.to_thread(_safe_rmtree, target)
                    pruned_count += 1
                except Exception:
                    pass

        return pruned_count
