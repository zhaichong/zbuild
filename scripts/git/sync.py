# -*- coding: utf-8 -*-
"""Git sync operations: pull latest, commit info."""

import logging
import subprocess
from pathlib import Path
from typing import Dict, Optional, Tuple, Union

from tools.exec import run_process
from git.branches import safe_git

logger = logging.getLogger(__name__)


def pull_latest(project_path: Union[Path, str]) -> Tuple[bool, str]:
    """Pull the latest code for the current branch.

    If there are local uncommitted changes (e.g. vue.config.js modified by
    deploy.sh), they are automatically stashed before the pull and restored
    afterwards so that the rebase does not fail.

    Returns (success, message).
    """
    git = safe_git(project_path)
    stashed = False

    try:
        # Check for unstaged / staged changes
        status_r = run_process(git + ["status", "--porcelain"], timeout=10)
        if status_r.returncode == 0 and status_r.stdout.strip():
            # There are local modifications – stash them first
            stash_r = run_process(
                git + ["stash", "push", "-u", "-m", "zbuild-auto-stash"],
                timeout=30,
            )
            if stash_r.returncode == 0 and "No local changes" not in stash_r.stdout:
                stashed = True
                logger.debug("Auto-stashed local changes before pull: %s", stash_r.stdout.strip())

        r = run_process(
            git + ["pull", "--rebase"],
            timeout=60,
        )
        if r.returncode == 0:
            output = r.stdout.strip()
            if stashed:
                # Restore stashed changes
                pop_r = run_process(git + ["stash", "pop"], timeout=30)
                if pop_r.returncode != 0:
                    logger.warning("Failed to restore stash: %s", pop_r.stderr.strip())
            if "Already up to date" in output:
                return True, "Already up to date"
            return True, output
        else:
            err = r.stderr.strip() or r.stdout.strip()
            if stashed:
                # Try to restore even on failure
                run_process(git + ["stash", "pop"], timeout=30)
            return False, err
    except subprocess.TimeoutExpired:
        return False, "Pull timed out after 60 seconds"
    except Exception as exc:
        return False, str(exc)



MICRO_FRONTEND_SIBLINGS = frozenset({"yarward-micro-menu", "yarward-nova-ai"})


def sync_micro_frontend_siblings(
    project_path: Union[Path, str],
    target_branch: str = "",
    on_line: Optional[callable] = None,
    *,
    build_command: str = "",
    isolated_workspace: bool = False,
) -> None:
    """Detect and synchronize sibling micro-frontend repositories (e.g. yarward-micro-menu, yarward-nova-ai).

    Only executes when building the micro-frontend host (``yarward-web-frontend``) in a
    micro-frontend context (``deploy-micro.sh`` or branch >= 3.4.4) and NOT already
    managed by an isolated workspace (where WorkspaceManager already checked out exact
    detached sibling worktrees).
    """
    if isolated_workspace:
        return

    project = Path(project_path).resolve()
    from git.build_cmd import is_micro_frontend_context, is_web_frontend_project

    if not is_web_frontend_project(project.name):
        return
    if not is_micro_frontend_context(build_command=build_command, branch=target_branch):
        return

    parent_dir = project.parent
    if not parent_dir.is_dir():
        return

    targets = [
        (sibling_name, parent_dir / sibling_name)
        for sibling_name in MICRO_FRONTEND_SIBLINGS
        if (parent_dir / sibling_name / ".git").exists()
    ]
    if not targets:
        return

    def _sync_one(sibling_name: str, sibling_dir: Path) -> None:
        # Skip detached worktrees (e.g. managed by WorkspaceManager)
        git = safe_git(sibling_dir)
        head_ref = run_process(git + ["rev-parse", "--abbrev-ref", "HEAD"], timeout=10)
        if head_ref.returncode == 0 and head_ref.stdout.strip() == "HEAD":
            return

        if on_line:
            on_line(f"🔄 正在同步微前端依赖工程最新代码: {sibling_name} ...")
        logger.info("Synchronizing sibling micro-frontend repo: %s (target_branch=%s)", sibling_dir, target_branch)

        try:
            stashed = False
            status_r = run_process(git + ["status", "--porcelain"], timeout=10)
            if status_r.returncode == 0 and status_r.stdout.strip():
                stash_r = run_process(git + ["stash", "push", "-u", "-m", "zbuild-auto-stash"], timeout=30)
                if stash_r.returncode == 0 and "No local changes" not in stash_r.stdout:
                    stashed = True

            # Fetch only the target branch if specified, else default fetch
            if target_branch:
                fetch_r = run_process(git + ["fetch", "--prune", "origin", target_branch], timeout=60)
                if fetch_r.returncode != 0:
                    run_process(git + ["fetch", "--prune", "origin"], timeout=60)
            else:
                run_process(git + ["fetch", "--prune", "origin"], timeout=60)

            branch_to_use = ""
            if target_branch:
                chk = run_process(git + ["rev-parse", "--verify", f"origin/{target_branch}"], timeout=10)
                if chk.returncode == 0:
                    branch_to_use = target_branch

            if branch_to_use:
                run_process(git + ["checkout", branch_to_use], timeout=30)
                run_process(git + ["pull", "--rebase"], timeout=60)
                if on_line:
                    on_line(f"✔ 微前端工程 {sibling_name} 已对齐最新分支 {branch_to_use}")
            else:
                run_process(git + ["pull", "--rebase"], timeout=60)
                if on_line:
                    on_line(f"✔ 微前端工程 {sibling_name} 已更新至最新代码")

            if stashed:
                run_process(git + ["stash", "pop"], timeout=30)

        except Exception as exc:
            logger.warning("Failed to auto-sync sibling repo %s: %s", sibling_name, exc)
            if on_line:
                on_line(f"⚠️ 微前端工程 {sibling_name} 自动同步跳过: {exc}")

    if len(targets) == 1:
        _sync_one(*targets[0])
    else:
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(max_workers=len(targets)) as pool:
            list(pool.map(lambda pair: _sync_one(*pair), targets))


def latest_commit_info(project_path: Union[Path, str]) -> Dict[str, str]:
    """Return info about the latest commit.

    Returns dict with keys: sha, author, date, message.
    """
    info: Dict[str, str] = {"sha": "", "author": "", "date": "", "message": ""}
    try:
        r = run_process(
            safe_git(project_path) + [
                "log", "-1", "--format=%H%n%an%n%ai%n%s"
            ],
        )
        if r.returncode == 0:
            lines = r.stdout.strip().split("\n")
            if len(lines) >= 4:
                info["sha"] = lines[0]
                info["author"] = lines[1]
                info["date"] = lines[2]
                info["message"] = lines[3]
            elif len(lines) >= 1:
                info["sha"] = lines[0]
    except Exception:
        pass
    return info
