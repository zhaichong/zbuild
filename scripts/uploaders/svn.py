# -*- coding: utf-8 -*-
"""SVN uploader (Buildkite plugin pattern).

Handles the full SVN workflow: ensure the remote directory exists,
check out a working copy, copy the artifact in, and commit.
All SVN commands include authentication credentials.
"""

import logging
import os
import shutil
import tempfile
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple
from urllib.parse import quote, unquote, urlsplit, urlunsplit

from core.constants import DATA_DIR, DEFAULT_SVN_ROOT, UPGRADE_DOC_NAME, UPGRADE_DOC_PATH
from core.errors import UploadError
from tools.exec import run_process
from uploaders.base import BaseUploader, UploadResult


# ---------------------------------------------------------------------------
# URL helpers
# ---------------------------------------------------------------------------

def convert_visualsvn_url(url: str) -> str:
    """Convert VisualSVN Server Web Client URL to real SVN repository URL.

    Examples:
        https://192.168.30.124/!/#%E6%99%BA%E6%85%A7%E7%97%85%E6%88%BF%E9%80%9A%E7%94%A8%E7%89%88
        -> https://192.168.30.124/svn/智慧病房通用版

        https://192.168.30.124/!/#智慧病房通用版/view/head/subdir
        -> https://192.168.30.124/svn/智慧病房通用版/subdir
    """
    if not url:
        return ""
    raw = str(url).strip()
    if "#" in raw:
        try:
            split = urlsplit(raw)
            path = split.path.rstrip("/")
            frag = unquote(split.fragment).strip("/")
            if path.endswith("/!") or "/!/" in path or path in ("/!", "", "/"):
                parts = [p for p in frag.replace("\\", "/").split("/") if p]
                if parts:
                    repo_name = parts[0]
                    subparts = parts[1:]
                    if len(subparts) >= 2 and subparts[0] == "view":
                        subparts = subparts[2:]
                    real_path = "/svn/" + "/".join([repo_name] + subparts)
                    return urlunsplit((split.scheme, split.netloc, real_path, "", "")).rstrip("/")
            elif frag:
                parts = [p for p in frag.replace("\\", "/").split("/") if p]
                if parts:
                    repo_name = parts[0]
                    subparts = parts[1:]
                    if len(subparts) >= 2 and subparts[0] == "view":
                        subparts = subparts[2:]
                    base_p = path if path.startswith("/svn") else f"/svn{path}"
                    real_path = f"{base_p.rstrip('/')}/" + "/".join([repo_name] + subparts)
                    return urlunsplit((split.scheme, split.netloc, real_path, "", "")).rstrip("/")
        except Exception:
            pass

    if "/!/" in raw:
        try:
            split = urlsplit(raw)
            path = split.path.replace("/!/", "/svn/").replace("/!", "/svn")
            return urlunsplit((split.scheme, split.netloc, path, split.query, "")).rstrip("/")
        except Exception:
            pass

    return raw


def join_svn_url(root: str, *segments: str) -> str:
    """Join SVN URL with proper encoding, avoiding double slashes."""
    clean_root = convert_visualsvn_url(root)
    decoded_segments = [unquote(segment).strip() for segment in segments]
    if any(
        part in (".", "..")
        for segment in decoded_segments
        for part in segment.replace(chr(92), "/").split("/")
    ):
        raise ValueError("SVN path segments cannot contain '.' or '..'")
    split = urlsplit(clean_root.rstrip("/"))
    root_parts = [p for p in unquote(split.path).split("/") if p]
    all_parts = root_parts + [s.strip().strip("/") for s in segments if s.strip()]
    encoded_path = "/" + "/".join(quote(unquote(part), safe="") for part in all_parts)
    return urlunsplit((split.scheme, split.netloc, encoded_path, "", ""))


# ---------------------------------------------------------------------------
# SVN auth args
# ---------------------------------------------------------------------------

def svn_args(
    username: str,
    password: str,
    *,
    config_dir: Optional[str] = None,
) -> List[str]:
    """Return common SVN CLI arguments for non-interactive authentication.

    Password handling
    -----------------
    SVN has no portable "password from file" flag. When *config_dir* is set we
    use an isolated config directory (no global auth cache pollution). The
    password is still passed via ``--password`` for the duration of the command
    (visible briefly in the process list on some OSes); logs redact it.

    Certificate trust
    -----------------
    By default, self-signed internal SVN servers are accepted (hospital LAN).
    Set ``ZBUILD_SVN_STRICT=1`` to require valid certificates.
    """
    args = ["--non-interactive"]
    strict = os.environ.get("ZBUILD_SVN_STRICT", "").strip().lower() in {"1", "true", "yes"}
    if not strict:
        args.extend([
            "--trust-server-cert-failures",
            "unknown-ca,cn-mismatch,expired,not-yet-valid,other",
            "--trust-server-cert",
        ])
    if config_dir:
        args.extend(["--config-dir", config_dir])
        # Private config-dir may cache auth for multi-step ops without re-exporting
        # credentials to the user profile. Still pass password when provided.
    else:
        args.append("--no-auth-cache")
    if username and username.strip():
        args.extend(["--username", username.strip()])
    if password and password.strip():
        # Prefer not to leave secrets in argv longer than needed; callers using
        # an isolated config_dir still must pass once to seed the session.
        args.extend(["--password", password.strip()])
    return args


def _svn_temp_dir() -> str:
    """Return a local data-dir temporary directory for SVN config/checkout dirs."""
    tmp_dir = DATA_DIR / "tmp" / "svn-tmp"
    tmp_dir.mkdir(parents=True, exist_ok=True)
    return str(tmp_dir)


def _svn_exe(config: Dict[str, Any]) -> str:
    """Return the SVN executable path from config or system."""
    return config.get("svn_exe") or (config.get("tools") or {}).get("svn") or "svn"


def find_svnmucc(svn_exe: str = "svn") -> Optional[str]:
    """Locate ``svnmucc`` adjacent to *svn_exe* (or on PATH when *svn_exe* is resolved)."""
    if svn_exe and svn_exe != "svn":
        p = Path(svn_exe)
        for cand_name in ("svnmucc.exe", "svnmucc"):
            cand = p.parent / cand_name
            if cand.is_file():
                return str(cand)
    found = shutil.which("svnmucc")
    if found:
        return found
    return None


def _as_log_fn(log):
    """Normalize *log* into a callable accepting a single message string."""
    if log is None or callable(log):
        return log
    info = getattr(log, "info", None)
    if callable(info):
        return lambda msg: info("%s", msg)
    return None


def _get_svn_creds(config: Dict[str, Any]) -> Tuple[str, str]:
    """Extract SVN credentials from config."""
    svn_creds = config.get("svn_credentials", {})
    username = svn_creds.get("username", "")
    password = svn_creds.get("password", "")
    return username, password


# ---------------------------------------------------------------------------
# SVN operations
# ---------------------------------------------------------------------------

def svn_info(svn: str, url: str, username: str, password: str) -> bool:
    """Check if an SVN URL exists (svn info)."""
    exe = svn or "svn"
    r = run_process([exe, "info", url, *svn_args(username, password)], timeout=30)
    return r.returncode == 0


def list_svn_contents(
    svn_url: str,
    svn_exe: str = "svn",
    username: str = "",
    password: str = "",
) -> List[Dict[str, str]]:
    """List the contents of an SVN directory.

    Returns a list of dicts with 'name', 'kind' (file/dir), and 'rev'.
    """
    exe = svn_exe or "svn"
    svn_url = join_svn_url(svn_url)
    auth = svn_args(username, password)
    
    # 1. 尝试使用 --xml 获取结构化目录列表
    try:
        r = run_process([exe, "list", "--xml", svn_url, *auth], timeout=30)
        if r.returncode == 0 and r.stdout.strip():
            entries: List[Dict[str, str]] = []
            try:
                import xml.etree.ElementTree as ET
                root = ET.fromstring(r.stdout)
                for entry_elem in root.findall(".//entry"):
                    name_elem = entry_elem.find("name")
                    kind = entry_elem.get("kind", "file")
                    rev = entry_elem.get("revision", "")
                    if name_elem is not None and name_elem.text:
                        entries.append({
                            "name": name_elem.text.rstrip("/"),
                            "kind": kind,
                            "rev": rev,
                        })
                if entries:
                    return entries
            except Exception as exc:
                logging.warning("Failed to parse SVN list XML: %s", exc)

        # 如果 --xml 无输出或失败，回退到普通文本 svn list
        r_plain = run_process([exe, "list", svn_url, *auth], timeout=30)
        if r_plain.returncode == 0 and r_plain.stdout.strip():
            entries = []
            for line in r_plain.stdout.strip().splitlines():
                clean_name = line.strip().rstrip("/")
                if clean_name:
                    entries.append({
                        "name": clean_name,
                        "kind": "dir" if line.strip().endswith("/") else "file",
                        "rev": "",
                    })
            return entries

        detail = (r_plain.stderr or r_plain.stdout or r.stderr or r.stdout).strip()
        logging.warning("SVN list returned exit code %d. stderr: %s", r.returncode, detail)
        raise UploadError(detail or f"svn list failed with exit code {r.returncode}")
    except Exception as exc:
        if isinstance(exc, UploadError):
            raise
        logging.error("SVN list execution error: %s", exc)
        raise UploadError(f"SVN list execution error: {exc}") from exc


def ensure_svn_path(
    svn: str,
    root: str,
    segments: List[str],
    username: str,
    password: str,
    log=None,
) -> str:
    """Ensure the SVN directory path exists, creating missing segments.

    Fast path: checks the deepest target URL first (1 RTT instead of N RTTs when
    the target directory already exists).
    """
    log = _as_log_fn(log)
    if not segments:
        return join_svn_url(root)

    full_url = join_svn_url(root, *segments)
    if svn_info(svn, full_url, username, password):
        if log:
            log(f"SVN目录已存在：{full_url}")
        return full_url

    current: List[str] = []
    for segment in segments:
        current.append(segment)
        url = join_svn_url(root, *current)
        if svn_info(svn, url, username, password):
            if log:
                log(f"SVN目录已存在：{url}")
            continue
        if log:
            log(f"创建SVN目录：{url}")
        result = run_process(
            [svn, "mkdir", url, "-m", f"Create remote folder {url}", *svn_args(username, password)],
            timeout=30,
        )
        if result.returncode != 0:
            raise RuntimeError(result.stderr or result.stdout or f"svn mkdir failed: {url}")
    return full_url


def _is_same_project_artifact(old_name: str, new_name: str, project_name: str = "") -> bool:
    """Check if old_name is an older artifact from the same project as new_name."""
    if old_name == new_name:
        return False
    if not old_name.endswith(".tar.gz"):
        return False

    def _get_prefixes(name: str) -> Tuple[str, str]:
        base = name[:-7] if name.endswith(".tar.gz") else name
        prefix = base.split("_", 1)[0].lower()
        short = prefix
        if short.startswith("yarward-"):
            short = short[len("yarward-"):]
        if short.endswith("-frontend"):
            short = short[:-len("-frontend")]
        return prefix, short

    target_prefixes = set()
    if project_name:
        p_clean = project_name.lower().strip()
        target_prefixes.add(p_clean)
        short_p = p_clean
        if short_p.startswith("yarward-"):
            short_p = short_p[len("yarward-"):]
        if short_p.endswith("-frontend"):
            short_p = short_p[:-len("-frontend")]
        if short_p:
            target_prefixes.add(short_p)

    new_p, new_s = _get_prefixes(new_name)
    if new_p:
        target_prefixes.add(new_p)
    if new_s:
        target_prefixes.add(new_s)

    old_p, old_s = _get_prefixes(old_name)
    return (old_p in target_prefixes) or (bool(old_s) and old_s in target_prefixes)


def upload_artifact_svnmucc(
    artifact_path: Path,
    svn_url: str,
    svn_exe: str = "svn",
    svnmucc_exe: str = "",
    username: str = "",
    password: str = "",
    commit_message: str = "",
    log=None,
    project_name: str = "",
) -> UploadResult:
    """Zero-checkout atomic SVN upload using ``svnmucc``.

    Avoids downloading existing packages from the hospital order directory:
    1. ``svn list`` (metadata-only, <0.2s) to find old artifacts for the same project
       and check whether the upgrade doc already exists.
    2. Single atomic ``svnmucc`` commit executing ``rm`` (old artifacts) + ``put``
       (new artifact + optional upgrade doc).
    """
    log = _as_log_fn(log)
    start_time = time.time()
    mucc = svnmucc_exe or find_svnmucc(svn_exe)
    if not mucc:
        return UploadResult(success=False, target_url=svn_url, message="svnmucc not available")

    cfg_dir = tempfile.mkdtemp(prefix="zbuild-svn-cfg-", dir=_svn_temp_dir())
    try:
        auth = svn_args(username, password, config_dir=cfg_dir)
        parent_url = svn_url.rsplit("/", 1)[0] if "/" in svn_url else svn_url
        dest_name = artifact_path.name
        file_size = artifact_path.stat().st_size

        # 1. List existing remote directory entries (metadata only, zero checkout!)
        existing_names: List[str] = []
        list_r = run_process([svn_exe, "list", parent_url, *auth], timeout=30)
        if list_r.returncode == 0:
            existing_names = [
                line.strip().rstrip("/")
                for line in (list_r.stdout or "").splitlines()
                if line.strip() and not line.strip().endswith("/")
            ]
        else:
            # Remote folder may not exist yet — let caller fall back or create it
            err = (list_r.stderr or list_r.stdout or "").strip()
            return UploadResult(
                success=False,
                target_url=svn_url,
                message=f"svn list failed before svnmucc: {err}",
                duration_seconds=time.time() - start_time,
            )

        actions: List[str] = []
        for old_name in existing_names:
            if _is_same_project_artifact(old_name, dest_name, project_name):
                if log:
                    log(f"发现历史产物，准备原子替换清理: {old_name}")
                actions.extend(["rm", join_svn_url(parent_url, old_name)])

        # Put the new artifact directly (svnmucc put overwrites if target already exists)
        actions.extend(["put", str(artifact_path), svn_url])

        # Optionally include upgrade doc if missing on remote
        if UPGRADE_DOC_PATH.exists():
            if UPGRADE_DOC_NAME in existing_names:
                if log:
                    log(f"升级说明已存在，跳过上传: {UPGRADE_DOC_NAME}")
            else:
                actions.extend(["put", str(UPGRADE_DOC_PATH), join_svn_url(parent_url, UPGRADE_DOC_NAME)])
                if log:
                    log(f"补充上传升级说明: {UPGRADE_DOC_NAME}")

        commit_msg = commit_message or f"上传构建产物: {dest_name}"
        if log:
            log(f"⚡ 正在使用 svnmucc 零检出原子提交 ({file_size / 1024 / 1024:.2f} MB): {dest_name} ...")

        # svnmucc does not accept --trust-server-cert on older versions if combined weirdly,
        # SlikSvn 1.14 supports standard svn_args (--non-interactive --trust-server-cert-failures ...)
        cmd = [mucc, "-m", commit_msg, *auth, *actions]
        r = run_process(cmd, timeout=120)
        if r.returncode != 0:
            err_msg = (r.stderr or r.stdout or "").strip()
            if log:
                log(f"svnmucc 提交失败: {err_msg}")
            return UploadResult(
                success=False,
                target_url=svn_url,
                message=f"svnmucc failed: {err_msg}",
                duration_seconds=time.time() - start_time,
            )

        commit_out = (r.stdout or "").strip()
        rev_info = ""
        for line in commit_out.splitlines():
            if line.strip():
                if log:
                    log(f"SVN: {line.strip()}")
                if "revision" in line.lower() or "r" in line.lower() or "版本" in line:
                    rev_info = f" ({line.strip()})"

        return UploadResult(
            success=True,
            target_url=svn_url,
            message=f"⚡ 已通过 svnmucc 原子提交到 SVN: {dest_name}{rev_info}",
            bytes_uploaded=file_size,
            duration_seconds=time.time() - start_time,
        )
    except Exception as exc:
        return UploadResult(
            success=False,
            target_url=svn_url,
            message=f"svnmucc error: {exc}",
            duration_seconds=time.time() - start_time,
        )
    finally:
        if cfg_dir and Path(cfg_dir).exists():
            shutil.rmtree(cfg_dir, ignore_errors=True)


def upload_artifact(
    artifact_path: Path,
    svn_url: str,
    svn_exe: str = "svn",
    username: str = "",
    password: str = "",
    skip_commit: bool = False,
    commit_message: str = "",
    log=None,
    project_name: str = "",
    use_svnmucc: Optional[bool] = None,
) -> UploadResult:
    """Upload an artifact to SVN.

    Uses zero-checkout atomic ``svnmucc`` automatically when an explicit resolved
    ``svn_exe`` with a sibling ``svnmucc`` is available (or ``use_svnmucc=True``)
    and ``skip_commit`` is False; falls back seamlessly to the classic checkout
    workflow otherwise.
    """
    log = _as_log_fn(log)
    if not skip_commit and use_svnmucc is not False:
        should_try_mucc = (use_svnmucc is True) or (
            svn_exe != "svn" and Path(svn_exe).is_file()
        )
        if should_try_mucc:
            mucc_exe = find_svnmucc(svn_exe)
            if mucc_exe:
                mucc_res = upload_artifact_svnmucc(
                    artifact_path=artifact_path,
                    svn_url=svn_url,
                    svn_exe=svn_exe,
                    svnmucc_exe=mucc_exe,
                    username=username,
                    password=password,
                    commit_message=commit_message,
                    log=log,
                    project_name=project_name,
                )
                if mucc_res.success:
                    return mucc_res
                if log:
                    log(f"svnmucc 不可用或失败，自动回退到标准 SVN 检出提交: {mucc_res.message}")

    start_time = time.time()
    work_dir = None
    # Isolated config-dir: auth material stays out of the user profile; multi-step
    # ops share one dir so we do not write credentials into ~/.subversion.
    cfg_dir = tempfile.mkdtemp(prefix="zbuild-svn-cfg-", dir=_svn_temp_dir())

    def _auth(with_password: bool = True) -> List[str]:
        return svn_args(
            username,
            password if with_password else "",
            config_dir=cfg_dir,
        )

    try:
        # Create a temporary working directory
        work_dir = tempfile.mkdtemp(prefix="zbuild-svn-", dir=_svn_temp_dir())
        parent_url = svn_url.rsplit("/", 1)[0] if "/" in svn_url else svn_url

        if log:
            log(f"正在检出 SVN 目录: {parent_url} ...")

        # Checkout the parent directory
        r = run_process(
            [svn_exe, "checkout", parent_url, work_dir, *_auth(True)],
            timeout=60,
        )
        if r.returncode != 0:
            # Directory might not exist, try creating it
            try:
                leaf_segment = parent_url.rsplit("/", 1)[-1]
                ensure_svn_path(svn_exe, parent_url.rsplit("/", 1)[0], [leaf_segment], username, password, log)
            except Exception:
                pass
            r = run_process(
                [svn_exe, "checkout", parent_url, work_dir, *_auth(True)],
                timeout=60,
            )
            if r.returncode != 0:
                err_msg = r.stderr or r.stdout
                if log:
                    log(f"SVN 检出失败: {err_msg}")
                return UploadResult(
                    success=False,
                    message=f"SVN checkout failed: {err_msg}",
                )

        if log:
            log("SVN 目录检出成功")

        dest_name = artifact_path.name
        dest_path = Path(work_dir) / dest_name

        # Remove old artifacts with the SAME project prefix
        for old_artifact in list(Path(work_dir).glob("*.tar.gz")):
            if _is_same_project_artifact(old_artifact.name, dest_name, project_name):
                if log:
                    log(f"发现历史产物，准备清理: {old_artifact.name}")
                # Check SVN status before deleting
                status = run_process([svn_exe, "status", str(old_artifact)], cwd=work_dir)
                status_text = status.stdout.strip()
                if status.returncode == 0 and status_text.startswith("?"):
                    # Unversioned file, just delete
                    old_artifact.unlink()
                    continue
                if status.returncode == 0 and status_text.startswith("!"):
                    # Already missing, skip
                    continue
                # Versioned file - use svn delete (with auth)
                remove = run_process(
                    [svn_exe, "delete", str(old_artifact), *_auth(True)],
                    cwd=work_dir,
                )
                if remove.returncode != 0 and "is not under version control" not in (remove.stderr or remove.stdout):
                    raise RuntimeError(remove.stderr or remove.stdout)
                if remove.returncode != 0 and old_artifact.exists():
                    old_artifact.unlink()
                if log:
                    log(f"已清理历史产物: {old_artifact.name}")

        # Copy the artifact into the working copy
        shutil.copy2(str(artifact_path), str(dest_path))
        file_size = dest_path.stat().st_size
        if log:
            log(f"已写入最新构建产物: {dest_name} ({file_size / 1024 / 1024:.2f} MB)")

        # Copy upgrade documentation if available
        if UPGRADE_DOC_PATH.exists():
            upgrade_target = Path(work_dir) / UPGRADE_DOC_NAME
            if upgrade_target.exists():
                if log:
                    log(f"升级说明已存在，跳过上传: {UPGRADE_DOC_NAME}")
            else:
                shutil.copy2(str(UPGRADE_DOC_PATH), str(upgrade_target))
                if log:
                    log(f"补充上传升级说明: {UPGRADE_DOC_NAME}")
        else:
            if log:
                log(f"未找到升级说明文件，跳过补充: {UPGRADE_DOC_PATH}")

        if skip_commit:
            if log:
                log("已配置跳过提交 (skip_svn_commit=True)")
            return UploadResult(
                success=True,
                target_url=svn_url,
                message="文件已复制到工作副本（未提交）",
                bytes_uploaded=file_size,
                duration_seconds=time.time() - start_time,
            )

        # SVN add + commit
        if log:
            log("正在添加文件到 SVN (svn add)...")
        r = run_process(
            [svn_exe, "add", ".", "--force", *_auth(True)],
            cwd=work_dir,
        )
        if r.returncode != 0:
            err_msg = r.stderr or r.stdout
            if log:
                log(f"SVN add 失败: {err_msg}")
            return UploadResult(
                success=False,
                target_url=svn_url,
                message=f"SVN add failed: {err_msg}",
                duration_seconds=time.time() - start_time,
            )

        commit_msg = commit_message or f"上传构建产物: {dest_name}"
        if log:
            log(f"正在提交到 SVN: {commit_msg} ...")

        r = run_process(
            [svn_exe, "commit", ".", "-m", commit_msg, *_auth(True)],
            cwd=work_dir,
            timeout=120,
        )
        if r.returncode != 0:
            err_msg = r.stderr or r.stdout
            if log:
                log(f"SVN commit 失败: {err_msg}")
            return UploadResult(
                success=False,
                target_url=svn_url,
                message=f"SVN commit failed: {err_msg}",
                duration_seconds=time.time() - start_time,
            )

        commit_out = (r.stdout or "").strip()
        if log:
            if commit_out:
                for line in commit_out.splitlines():
                    if line.strip():
                        log(f"SVN: {line.strip()}")
            else:
                log("SVN: 提交完成（工作副本无文件变更）")

        rev_info = ""
        for line in commit_out.splitlines():
            if "revision" in line.lower() or "版本" in line:
                rev_info = f" ({line.strip()})"
                break

        return UploadResult(
            success=True,
            target_url=svn_url,
            message=f"已成功提交到 SVN: {dest_name}{rev_info}",
            bytes_uploaded=file_size,
            duration_seconds=time.time() - start_time,
        )

    except Exception as exc:
        if log:
            log(f"SVN 上传异常: {exc}")
        return UploadResult(
            success=False,
            target_url=svn_url,
            message=f"SVN upload error: {exc}",
            duration_seconds=time.time() - start_time,
        )
    finally:
        # Clean up working directory and isolated SVN config-dir (may hold auth)
        if work_dir and Path(work_dir).exists():
            shutil.rmtree(work_dir, ignore_errors=True)
        if cfg_dir and Path(cfg_dir).exists():
            shutil.rmtree(cfg_dir, ignore_errors=True)


def resolve_project_svn_target(
    artifact: Path,
    config: Dict[str, Any],
    project_name: str = "",
    branch: str = "",
) -> Dict[str, Any]:
    """Resolve SVN repository root, path segments, URLs, branch, and commit message."""
    hospital_name = config.get("hospital_name", "")
    order_no = config.get("order_no", "")

    # All packages for an order normally share one directory ("前端" by
    # default).  A project-specific leaf is retained only for legacy
    # configurations that have not enabled the unified directory setting.
    svn_leaf = ""
    proj_branch = branch or ""
    proj_svn_root = config.get("project_svn_roots", {}).get(project_name)
    for proj in config.get("projects", []):
        if proj.get("name") == project_name:
            svn_leaf = proj.get("svn_leaf", project_name)
            if not proj_branch:
                proj_branch = proj.get("branch", "")
            if proj.get("svn_root"):
                proj_svn_root = proj.get("svn_root")
            break
    svn_root = proj_svn_root or config.get("svn_root", DEFAULT_SVN_ROOT)
    if not svn_leaf and project_name:
        svn_leaf = project_name
    if not svn_leaf:
        svn_leaf = artifact.stem.replace(".tar", "")
    unified_directory = str(config.get("svn_upload_directory") or "").strip()
    if unified_directory:
        svn_leaf = unified_directory

    # Build SVN URL with hospital/order hierarchy:
    # svn_root/hospital_name/order_no/svn_leaf/artifact
    path_segments: List[str] = []
    if hospital_name:
        path_segments.append(hospital_name)
    if order_no:
        path_segments.append(order_no)
    if svn_leaf:
        path_segments.append(svn_leaf)

    dir_url = join_svn_url(svn_root, *path_segments) if path_segments else join_svn_url(svn_root)
    svn_url = join_svn_url(dir_url, artifact.name)

    timestamp = time.strftime("%Y-%m-%d %H:%M:%S")
    commit_msg = (
        f"Auto upload {project_name} branch {proj_branch} "
        f"hospital {hospital_name} order {order_no} at {timestamp}"
    )

    return {
        "svn_root": svn_root,
        "path_segments": path_segments,
        "dir_url": dir_url,
        "svn_url": svn_url,
        "proj_branch": proj_branch,
        "commit_msg": commit_msg,
    }


def upload_artifacts_batch_svnmucc(
    items: List[Dict[str, Any]],
    config: Dict[str, Any],
    log=None,
) -> Dict[str, UploadResult]:
    """Upload multiple project artifacts in one atomic ``svnmucc`` commit per target directory.

    Each item in *items* contains ``{"project_name": str, "artifact": Path, "branch": str}``.
    Returns a mapping ``project_name -> UploadResult``. When ``svnmucc`` is unavailable or
    execution fails, returns failed ``UploadResult`` entries so callers can fall back to
    per-project uploads transparently.
    """
    log_fn = _as_log_fn(log)
    if not items:
        return {}

    svn_exe = _svn_exe(config)
    mucc = find_svnmucc(svn_exe)
    if not mucc:
        return {
            str(item.get("project_name", "")): UploadResult(
                success=False,
                message="svnmucc not available",
            )
            for item in items
        }

    username, password = _get_svn_creds(config)
    hospital_name = config.get("hospital_name", "")
    order_no = config.get("order_no", "")

    if not username or not password:
        if log_fn:
            log_fn("警告：SVN 凭据未配置，批量上传可能会失败")

    results: Dict[str, UploadResult] = {}
    groups: Dict[Tuple[str, Tuple[str, ...], str], List[Dict[str, Any]]] = {}

    for item in items:
        proj_name = str(item.get("project_name", ""))
        artifact = Path(item["artifact"])
        branch = str(item.get("branch", "") or "")
        target = resolve_project_svn_target(artifact, config, proj_name, branch=branch)
        if not artifact.is_file():
            results[proj_name] = UploadResult(
                success=False,
                target_url=target["svn_url"],
                message=f"产物文件不存在: {artifact}",
            )
            continue

        group_key = (
            target["svn_root"],
            tuple(target["path_segments"]),
            target["dir_url"],
        )
        groups.setdefault(group_key, []).append({
            "project_name": proj_name,
            "artifact": artifact,
            "branch": branch,
            "target": target,
            "file_size": artifact.stat().st_size,
        })

    for (svn_root, path_segments_tuple, dir_url), group_entries in groups.items():
        group_start = time.time()
        path_segments = list(path_segments_tuple)

        # 1. Ensure target directory exists ONCE per group
        if path_segments:
            try:
                ensure_svn_path(svn_exe, svn_root, path_segments, username, password, log_fn)
            except Exception as exc:
                err_msg = f"SVN目录创建失败: {exc}"
                if log_fn:
                    log_fn(err_msg)
                elapsed = time.time() - group_start
                for entry in group_entries:
                    results[entry["project_name"]] = UploadResult(
                        success=False,
                        target_url=entry["target"]["svn_url"],
                        message=err_msg,
                        duration_seconds=elapsed,
                    )
                continue

        cfg_dir = tempfile.mkdtemp(prefix="zbuild-svn-cfg-", dir=_svn_temp_dir())
        try:
            auth = svn_args(username, password, config_dir=cfg_dir)

            # 2. List remote directory ONCE per group
            list_r = run_process([svn_exe, "list", dir_url, *auth], timeout=30)
            if list_r.returncode != 0:
                err = (list_r.stderr or list_r.stdout or "").strip()
                elapsed = time.time() - group_start
                for entry in group_entries:
                    results[entry["project_name"]] = UploadResult(
                        success=False,
                        target_url=entry["target"]["svn_url"],
                        message=f"svn list failed before batch svnmucc: {err}",
                        duration_seconds=elapsed,
                    )
                continue

            existing_names = [
                line.strip().rstrip("/")
                for line in (list_r.stdout or "").splitlines()
                if line.strip() and not line.strip().endswith("/")
            ]

            # 3. Build deduplicated rm + put actions + optional upgrade doc
            actions: List[str] = []
            new_dest_names: Set[str] = {entry["artifact"].name for entry in group_entries}
            seen_rm: Set[str] = set()

            for entry in group_entries:
                dest_name = entry["artifact"].name
                proj_name = entry["project_name"]
                for old_name in existing_names:
                    if old_name in seen_rm or old_name in new_dest_names:
                        continue
                    if _is_same_project_artifact(old_name, dest_name, proj_name):
                        seen_rm.add(old_name)
                        if log_fn:
                            log_fn(f"发现历史产物，准备批量原子替换清理: {old_name}")
                        actions.extend(["rm", join_svn_url(dir_url, old_name)])

            for entry in group_entries:
                actions.extend(["put", str(entry["artifact"]), entry["target"]["svn_url"]])

            if UPGRADE_DOC_PATH.exists():
                if UPGRADE_DOC_NAME in existing_names:
                    if log_fn:
                        log_fn(f"升级说明已存在，跳过上传: {UPGRADE_DOC_NAME}")
                else:
                    actions.extend(["put", str(UPGRADE_DOC_PATH), join_svn_url(dir_url, UPGRADE_DOC_NAME)])
                    if log_fn:
                        log_fn(f"补充上传升级说明: {UPGRADE_DOC_NAME}")

            # 4. Single atomic svnmucc commit for the entire group
            timestamp = time.strftime("%Y-%m-%d %H:%M:%S")
            proj_summary = ", ".join(
                f"{e['project_name']}({e['target']['proj_branch']})"
                if e["target"]["proj_branch"]
                else e["project_name"]
                for e in group_entries
            )
            commit_msg = (
                f"Auto batch upload [{len(group_entries)}]: {proj_summary} "
                f"hospital {hospital_name} order {order_no} at {timestamp}"
            )
            total_bytes = sum(e["file_size"] for e in group_entries)
            if log_fn:
                log_fn(
                    f"⚡ 正在使用 svnmucc 批量原子提交 {len(group_entries)} 个产物 "
                    f"({total_bytes / 1024 / 1024:.2f} MB) 到 {dir_url} ..."
                )

            cmd = [mucc, "-m", commit_msg, *auth, *actions]
            timeout = max(120, 60 * len(group_entries))
            r = run_process(cmd, timeout=timeout)
            elapsed = time.time() - group_start

            if r.returncode != 0:
                err_msg = (r.stderr or r.stdout or "").strip()
                if log_fn:
                    log_fn(f"svnmucc 批量提交失败: {err_msg}")
                for entry in group_entries:
                    results[entry["project_name"]] = UploadResult(
                        success=False,
                        target_url=entry["target"]["svn_url"],
                        message=f"svnmucc batch failed: {err_msg}",
                        duration_seconds=elapsed,
                    )
                continue

            commit_out = (r.stdout or "").strip()
            rev_info = ""
            for line in commit_out.splitlines():
                if line.strip():
                    if log_fn:
                        log_fn(f"SVN: {line.strip()}")
                    if "revision" in line.lower() or "r" in line.lower() or "版本" in line:
                        rev_info = f" ({line.strip()})"

            for entry in group_entries:
                dest_name = entry["artifact"].name
                results[entry["project_name"]] = UploadResult(
                    success=True,
                    target_url=entry["target"]["svn_url"],
                    message=(
                        f"⚡ 已通过 svnmucc 批量原子提交到 SVN "
                        f"(共 {len(group_entries)} 个产物): {dest_name}{rev_info}"
                    ),
                    bytes_uploaded=entry["file_size"],
                    duration_seconds=elapsed,
                )
        except Exception as exc:
            elapsed = time.time() - group_start
            if log_fn:
                log_fn(f"svnmucc 批量提交异常: {exc}")
            for entry in group_entries:
                results[entry["project_name"]] = UploadResult(
                    success=False,
                    target_url=entry["target"]["svn_url"],
                    message=f"svnmucc batch error: {exc}",
                    duration_seconds=elapsed,
                )
        finally:
            if cfg_dir and Path(cfg_dir).exists():
                shutil.rmtree(cfg_dir, ignore_errors=True)

    return results


class SvnUploader(BaseUploader):
    """Upload artifacts to SVN.

    The SVN URL is constructed from the config's ``svn_root`` and the
    project's ``svn_leaf`` name.  All SVN commands include authentication.
    """

    max_retries = 2

    def upload(
        self,
        artifact: Path,
        config: Dict[str, Any],
        log: Any = None,
        project_name: str = "",
    ) -> UploadResult:
        log_fn = _as_log_fn(log)
        svn_exe = _svn_exe(config)
        skip_commit = config.get("skip_svn_commit", False)
        username, password = _get_svn_creds(config)

        if not username or not password:
            if log_fn:
                log_fn("警告：SVN 凭据未配置，上传可能会失败")

        target = resolve_project_svn_target(artifact, config, project_name)
        svn_root = target["svn_root"]
        path_segments = target["path_segments"]
        svn_url = target["svn_url"]
        commit_msg = target["commit_msg"]

        # Ensure the directory path exists
        if path_segments:
            try:
                ensure_svn_path(svn_exe, svn_root, path_segments, username, password, log_fn)
            except Exception as exc:
                if log_fn:
                    log_fn(f"SVN 目录创建失败: {exc}")
                return UploadResult(
                    success=False,
                    message=f"SVN目录创建失败: {exc}",
                )

        if log_fn:
            log_fn(f"SVN 上传目标: {svn_url}")

        return upload_artifact(
            artifact, svn_url, svn_exe,
            username=username,
            password=password,
            skip_commit=skip_commit,
            commit_message=commit_msg,
            log=log_fn,
            project_name=project_name,
        )
