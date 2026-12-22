# -*- coding: utf-8 -*-
"""Build cache with content-hash deduplication.

Inspired by Turborepo's caching strategy: computes a hash of the
input files (commit SHA + deploy.sh + package.json) and uses it
to skip redundant rebuilds.
"""

import hashlib
import json
import logging
import os
import shutil
import time
from pathlib import Path
from typing import Optional, Union

from core.constants import APP_DIR, DATA_DIR
from git.build import get_commit_sha
from git.build_cmd import MICRO_APPS, is_micro_frontend_context

logger = logging.getLogger(__name__)

CACHE_DIR = DATA_DIR / "tmp" / "build-cache"
LEGACY_CACHE_DIR = APP_DIR / "tmp" / "build-cache"
ARCHIVE_GLOBS = ("*.tar.gz", "*.tgz", "*.tar", "*.zip")


class BuildCache:
    """Content-hash based build cache.

    The cache key is a SHA-256 hash of:
    - Current commit SHA
    - deploy.sh contents
    - package.json contents
    - Lock file contents (if present)
    - Sibling micro-frontend commits, but only for composite micro builds

    Cached artifacts are stored in ``CACHE_DIR/{hash}/``.
    """

    def __init__(self, cache_dir: Optional[Path] = None) -> None:
        self.cache_dir = cache_dir or CACHE_DIR
        self.cache_dir.mkdir(parents=True, exist_ok=True)

    # ------------------------------------------------------------------
    # Hash computation
    # ------------------------------------------------------------------

    def compute_input_hash(
        self,
        project_path: Union[Path, str],
        build_command: str = "deploy.sh",
        target_branch: str = "",
    ) -> str:
        """Compute a content hash from the project's build inputs."""
        digest, _summary = self.compute_input_fingerprint(
            project_path, build_command=build_command, target_branch=target_branch
        )
        return digest

    def compute_input_fingerprint(
        self,
        project_path: Union[Path, str],
        build_command: str = "deploy.sh",
        target_branch: str = "",
    ) -> tuple:
        """Return ``(sha256_hex, human_summary)`` for the project's build inputs.

        Combines commit SHA, build command/script, package.json, and lock file
        into a single SHA-256 hash.

        For composite / micro-frontend builds (e.g. yarward-web-frontend with
        deploy-micro.sh or branch 3.5.0), also incorporates the Commit SHA and
        manifests of sibling micro-frontend projects (yarward-micro-menu,
        yarward-nova-ai) so that sub-project commits immediately invalidate
        the parent build cache. Regular (non-micro) builds ignore those siblings.
        """
        project = Path(project_path)
        h = hashlib.sha256()
        labels = []

        sha = get_commit_sha(project)
        h.update(f"commit:{sha}\n".encode())
        labels.append(f"commit={sha[:8] if sha else '-'}")

        cmd_str = (build_command or "deploy.sh").strip()
        h.update(f"build_command:{cmd_str}\n".encode())
        labels.append(f"cmd={cmd_str}")

        normalized_cmd = cmd_str[2:] if cmd_str.startswith(("./", ".\\")) else cmd_str
        script_file = project / normalized_cmd
        if script_file.is_file():
            self._hash_text_file(h, f"script:{normalized_cmd}", script_file)
        elif (project / "deploy.sh").is_file():
            self._hash_text_file(h, "deploy.sh", project / "deploy.sh")

        pkg_json = project / "package.json"
        if pkg_json.is_file():
            self._hash_text_file(h, "package.json", pkg_json)

        for lock_name in ("package-lock.json", "pnpm-lock.yaml", "yarn.lock"):
            lock_file = project / lock_name
            if lock_file.is_file():
                self._hash_text_file(h, lock_name, lock_file)
                break

        sibling_names = []
        if is_micro_frontend_context(build_command=cmd_str, branch=target_branch):
            parent_dir = project.resolve().parent
            if parent_dir.is_dir():
                for sibling_name in sorted(MICRO_APPS):
                    sibling_dir = parent_dir / sibling_name
                    if sibling_dir.is_dir() and (sibling_dir / ".git").exists():
                        sub_sha = get_commit_sha(sibling_dir)
                        h.update(f"sibling:{sibling_name}:commit:{sub_sha}\n".encode())
                        sibling_names.append(f"{sibling_name}:{sub_sha[:8] if sub_sha else '-'}")
                        sub_pkg = sibling_dir / "package.json"
                        if sub_pkg.is_file():
                            self._hash_text_file(h, f"sibling:{sibling_name}:pkg", sub_pkg)

        if sibling_names:
            labels.append("siblings=" + ",".join(sibling_names))
        else:
            labels.append("siblings=none")

        return h.hexdigest(), " ".join(labels)

    @staticmethod
    def _hash_text_file(h, label: str, path: Path) -> None:
        data = path.read_bytes().replace(b"\r\n", b"\n").replace(b"\r", b"\n")
        h.update(f"{label}:{len(data)}\n".encode())
        h.update(data)
        h.update(b"\n")

    # ------------------------------------------------------------------
    # Cache operations
    # ------------------------------------------------------------------

    def get_cached_artifact(self, input_hash: str) -> Optional[Path]:
        """Return the cached artifact path if it exists, or None."""
        roots = [self.cache_dir]
        try:
            if LEGACY_CACHE_DIR.resolve() != Path(self.cache_dir).resolve():
                roots.append(LEGACY_CACHE_DIR)
        except OSError:
            roots.append(LEGACY_CACHE_DIR)

        for root in roots:
            artifact_dir = root / input_hash
            if not artifact_dir.is_dir():
                continue
            found = self._find_archive(artifact_dir)
            if found:
                try:
                    (artifact_dir / ".last_accessed").write_text(str(int(time.time())), encoding="utf-8")
                except OSError:
                    pass
                logger.info("Cache hit for %s", input_hash[:12])
                return found

        return None

    @staticmethod
    def _find_archive(artifact_dir: Path) -> Optional[Path]:
        found: list = []
        for pattern in ARCHIVE_GLOBS:
            found.extend(artifact_dir.glob(pattern))
        if not found:
            return None
        found.sort(key=lambda p: p.stat().st_mtime, reverse=True)
        return found[0]

    def store_artifact(self, input_hash: str, artifact_path: Path) -> Path:
        """Store an artifact in the cache using an instant hardlink when possible.

        Returns the path to the cached copy.
        """
        artifact_dir = self.cache_dir / input_hash
        artifact_dir.mkdir(parents=True, exist_ok=True)

        dest = artifact_dir / artifact_path.name
        if not dest.exists():
            try:
                os.link(str(artifact_path), str(dest))
            except OSError:
                shutil.copy2(str(artifact_path), str(dest))
            logger.info("Cached artifact: %s -> %s", artifact_path.name, input_hash[:12])

        # Store metadata + access timestamp for LRU eviction
        meta = {
            "input_hash": input_hash,
            "artifact_name": artifact_path.name,
            "size_bytes": artifact_path.stat().st_size,
            "stored_at": int(time.time()),
        }
        meta_path = artifact_dir / "cache-meta.json"
        meta_path.write_text(json.dumps(meta, indent=2), encoding="utf-8")
        try:
            (artifact_dir / ".last_accessed").write_text(str(int(time.time())), encoding="utf-8")
        except OSError:
            pass

        return dest

    def prune(self, max_entries: int = 30, max_bytes: int = 4 * 1024 * 1024 * 1024) -> int:
        """Evict least-recently-used cache entries when count or total bytes exceed budget."""
        if not self.cache_dir.is_dir():
            return 0
        entries = []
        total_bytes = 0
        for entry in self.cache_dir.iterdir():
            if not entry.is_dir():
                continue
            ts = 0.0
            la = entry / ".last_accessed"
            if la.is_file():
                try:
                    ts = float(la.read_text(encoding="utf-8").strip())
                except Exception:
                    ts = entry.stat().st_mtime
            else:
                ts = entry.stat().st_mtime
            size = sum(f.stat().st_size for f in entry.rglob("*") if f.is_file())
            total_bytes += size
            entries.append((entry, ts, size))

        entries.sort(key=lambda item: item[1])  # oldest first
        removed = 0
        while entries and (len(entries) > max_entries or total_bytes > max_bytes):
            entry, _ts, size = entries.pop(0)
            shutil.rmtree(entry, ignore_errors=True)
            total_bytes -= size
            removed += 1
        return removed

    def has_cache(self, input_hash: str) -> bool:
        """Return True if a cached artifact exists for this hash."""
        return self.get_cached_artifact(input_hash) is not None

    def clear(self) -> int:
        """Remove all cached artifacts. Returns the number of entries removed."""
        count = 0
        for entry in self.cache_dir.iterdir():
            if entry.is_dir():
                shutil.rmtree(entry)
                count += 1
        logger.info("Cache cleared: %d entries removed", count)
        return count
