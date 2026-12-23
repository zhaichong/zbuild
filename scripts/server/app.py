# -*- coding: utf-8 -*-
"""aiohttp Web and WebSocket Application for zbuild."""

import asyncio
import json
import logging
import mimetypes
import os
import sys
import uuid
from pathlib import Path
from typing import Any, Dict, Optional, Tuple
from urllib.parse import quote, unquote

import aiohttp
from aiohttp import web

# Ensure the scripts directory is in sys.path
SCRIPTS_DIR = Path(__file__).resolve().parent.parent
PROJECT_ROOT = SCRIPTS_DIR.parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from server.runner_service import runner_service
from server.db_service import test_db_connection, execute_db_sql
from server.config_service import ConfigConflict, WebConfigService
from server.profile_store import ProfileConflict, ProfileStore
from server.security import PinnedResolver, assert_origin_allowed, resolve_safe_proxy_target
from server.task_manager import TaskManager
from server.task_store import TaskStore
from server.task_routes import register_task_routes
from server.pdm_open_api import assert_allowed_pdm_url, register_pdm_open_api_routes
from server.workspace import WorkspaceManager
from core.constants import (
    DEFAULT_PDM_CHANGE_TYPE,
    DEFAULT_PDM_DOC_TYPE,
    DEFAULT_PDM_FOLDER_URL,
    DEFAULT_PDM_PRODUCT_CATEGORY,
    DEFAULT_PDM_TEST_STAGE,
    DEFAULT_PDM_URL,
    DEFAULT_SVN_ROOT,
)
from uploaders.pdm import (
    PdmError,
    WindchillPDMClient,
    parse_pdm_folder_url,
    preflight_order_to_pdm,
    submit_order_to_pdm,
)
import server.adb_service as adb_service
import server.svn_browser as svn_browser


logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s"
)
logger = logging.getLogger("zbuild-server")

PROFILE_COOKIE = "zbuild_profile"
PROFILE_CONFIG_KEYS = (
    "mode", "server", "selected_projects", "project_branches", "hospital_name", "order_no",
    "order_notes", "create_order_dir", "upload_to_pdm", "svn_credentials", "svn_upload_directory",
    "artifact_paths", "project_artifact_paths", "local_output", "order_dir_path", "svn_locations",
    "pdm",
)


def _profile_id(value: object) -> str:
    value = str(value or "")
    return value if len(value) == 32 and all(char in "0123456789abcdef" for char in value) else uuid.uuid4().hex


def _personal_config(config: Dict[str, Any]) -> Dict[str, Any]:
    """Only values that are safe and useful to remember per browser."""
    result = {key: config.get(key) for key in PROFILE_CONFIG_KEYS if key in config}
    credentials = result.get("svn_credentials")
    if isinstance(credentials, dict):
        result["svn_credentials"] = {
            "username": credentials.get("username", ""),
            "password": credentials.get("password", ""),
        }
    server = result.get("server")
    if isinstance(server, dict):
        result["server"] = {
            "host": server.get("host", ""),
            "username": server.get("username", ""),
            "password": server.get("password", ""),
            "port": server.get("port", 22),
        }
    pdm = result.get("pdm")
    if isinstance(pdm, dict):
        result["pdm"] = {
            "enabled": pdm.get("enabled", True) is not False,
            "url": str(pdm.get("url") or DEFAULT_PDM_URL).strip(),
            "folder_url": str(pdm.get("folder_url") or DEFAULT_PDM_FOLDER_URL).strip(),
            "username": str(pdm.get("username") or "").strip(),
            "password": pdm.get("password", ""),
            "doc_type": str(pdm.get("doc_type") or DEFAULT_PDM_DOC_TYPE).strip(),
            "test_stage": str(pdm.get("test_stage") or DEFAULT_PDM_TEST_STAGE).strip(),
            "product_category": str(pdm.get("product_category") or DEFAULT_PDM_PRODUCT_CATEGORY).strip(),
            "change_type": str(pdm.get("change_type") or DEFAULT_PDM_CHANGE_TYPE).strip(),
        }
    return result


def _execution_config(system_config: Dict[str, Any], profile_config: Dict[str, Any]) -> Dict[str, Any]:
    """Build execution input without allowing browsers to replace server settings."""
    value = json.loads(json.dumps(system_config))
    # Credentials in the old shared config must never silently become another
    # browser's identity after profiles are enabled.
    value.pop("svn_credentials", None)
    value.pop("server", None)
    value.pop("pdm", None)
    for key in PROFILE_CONFIG_KEYS:
        if key == "svn_locations":
            continue
        if key in profile_config:
            value[key] = profile_config[key]

    # Merge system svn_locations with profile personal svn_locations
    system_locations = list(value.get("svn_locations") or [])
    profile_locations = profile_config.get("svn_locations") or []
    existing_urls = {unquote(str(l.get("url", "") or "")).rstrip("/") for l in system_locations if isinstance(l, dict)}
    for ploc in profile_locations:
        if isinstance(ploc, dict) and ploc.get("url"):
            norm_url = unquote(str(ploc.get("url", "") or "")).rstrip("/")
            if norm_url and norm_url not in existing_urls:
                existing_urls.add(norm_url)
                system_locations.append(ploc)
    value["svn_locations"] = system_locations

    return value


def _config_view(system_public: Dict[str, Any], profile_public: Dict[str, Any]) -> Dict[str, Any]:
    value = json.loads(json.dumps(system_public.get("config") or {}))
    # Credentials and current form data must not inherit an old shared Web
    # configuration. Artifact-directory defaults may inherit until this browser
    # saves its own choice.
    for key in PROFILE_CONFIG_KEYS:
        if key in {"artifact_paths", "project_artifact_paths", "svn_upload_directory", "local_output", "order_dir_path", "svn_locations"}:
            continue
        value.pop(key, None)
    value.update({k: v for k, v in (profile_public.get("config") or {}).items() if k != "svn_locations"})

    # Clean up legacy forced default location if present, do not force-lock items
    system_locations = [
        dict(loc) for loc in (value.get("svn_locations") or [])
        if isinstance(loc, dict) and loc.get("id") not in ("loc-default", "default-loc") and loc.get("name") not in ("默认特殊订单库", "特殊订单仓库")
    ]
    for loc in system_locations:
        loc["isSystem"] = False

    # Merge personal svn_locations from profile
    profile_locations = (profile_public.get("config") or {}).get("svn_locations") or []
    existing_urls = {unquote(str(l.get("url", "") or "")).rstrip("/") for l in system_locations if isinstance(l, dict)}
    for ploc in profile_locations:
        if isinstance(ploc, dict) and ploc.get("url"):
            if ploc.get("id") in ("loc-default", "default-loc") or ploc.get("name") in ("默认特殊订单库", "特殊订单仓库"):
                continue
            norm_url = unquote(str(ploc.get("url", "") or "")).rstrip("/")
            if norm_url and norm_url not in existing_urls:
                existing_urls.add(norm_url)
                ploc_copy = dict(ploc)
                ploc_copy["isSystem"] = False
                system_locations.append(ploc_copy)
    value["svn_locations"] = system_locations

    status = dict(system_public.get("secretStatus") or {})
    status["svnPassword"] = bool((profile_public.get("secretStatus") or {}).get("svnPassword"))
    status["serverPassword"] = bool((profile_public.get("secretStatus") or {}).get("serverPassword"))
    status["pdmPassword"] = bool((profile_public.get("secretStatus") or {}).get("pdmPassword"))
    return {"config": value, "revision": profile_public.get("revision", "0"), "secretStatus": status}


def _assert_allowed_svn_url(url: object, execution_config: Dict[str, Any]) -> None:
    """Only permit SVN endpoints administered in the server configuration or user profiles."""
    raw = unquote(str(url or "")).strip().rstrip("/")
    if not raw:
        return
    candidate = svn_browser.normalize_svn_url(raw)

    roots = [execution_config.get("svn_root", ""), DEFAULT_SVN_ROOT]
    roots.extend(
        item.get("url", "") for item in execution_config.get("svn_locations", [])
        if isinstance(item, dict)
    )
    roots.extend((execution_config.get("project_svn_roots") or {}).values())

    for root in roots:
        normalized = svn_browser.normalize_svn_url(unquote(str(root or "")).strip().rstrip("/"))
        if normalized and (candidate == normalized or candidate.startswith(normalized + "/")):
            return

    # Same SVN server host check: Allow any repository hosted on the same SVN server as DEFAULT_SVN_ROOT / svn_root
    try:
        from urllib.parse import urlparse
        cand_p = urlparse(candidate)
        for root in roots:
            normalized = svn_browser.normalize_svn_url(unquote(str(root or "")).strip().rstrip("/"))
            if not normalized:
                continue
            root_p = urlparse(normalized)
            if (
                cand_p.scheme in ("http", "https", "svn")
                and cand_p.scheme == root_p.scheme
                and cand_p.netloc.lower() == root_p.netloc.lower()
                and (root_p.path.startswith("/svn") and cand_p.path.startswith("/svn"))
            ):
                return
    except Exception:
        pass

    raise ValueError("SVN 地址不在服务端配置的目录范围内")


# ---------------------------------------------------------------------------
# Config Format Converters (Python snake_case <-> Frontend camelCase)
# ---------------------------------------------------------------------------

def _safe_max_concurrent(value: Any, default: int = 4) -> int:
    try:
        return max(1, min(8, int(value or default)))
    except (TypeError, ValueError):
        return default


def _safe_bool(value: Any, default: bool = True) -> bool:
    if value is None:
        return default
    if isinstance(value, str):
        return value.strip().lower() not in ("0", "false", "no", "off")
    return bool(value)


def py_config_to_frontend(py: Dict[str, Any]) -> Dict[str, Any]:
    if not isinstance(py, dict):
        py = {}
    server = py.get("server") or {}
    svn_creds = py.get("svn_credentials") or {}
    pdm = py.get("pdm") or {}
    tools = py.get("tools") or {}
    return {
        "rootPath": py.get("root_path", ""),
        "svnRootUrl": py.get("svn_root", ""),
        "svnUploadDirectory": py.get("svn_upload_directory", "前端"),
        "svnLocations": py.get("svn_locations") or py.get("svnLocations") or [],
        "buildCommand": py.get("build_command", "deploy.sh"),
        "buildCommands": py.get("build_commands") or {},
        "artifactPaths": py.get("artifact_paths") or ["dist"],
        "projectArtifactPaths": py.get("project_artifact_paths") or {},
        "orderDirPath": py.get("order_dir_path", ""),
        "selectedProjects": py.get("selected_projects") or py.get("selectedProjects") or [],
        "projectBranches": py.get("project_branches") or py.get("projectBranches") or {},
        "projectSvnLeaves": py.get("project_svn_leaves") or py.get("projectSvnLeaves") or {},
        "projectSvnRoots": py.get("project_svn_roots") or py.get("projectSvnRoots") or {},
        "projectServerPaths": py.get("project_server_paths") or py.get("projectServerPaths") or py.get("server_upload_paths") or {},
        "projectBuildCommands": py.get("project_build_commands") or py.get("projectBuildCommands") or py.get("build_commands") or {},
        "branchBuildCommands": py.get("branch_build_commands") or py.get("branchBuildCommands") or {},
        "tools": {
            "git": tools.get("git", ""),
            "bash": tools.get("bash", ""),
            "svn": tools.get("svn", ""),
            "node": tools.get("node", ""),
            "npm": tools.get("npm", ""),
        },
        "uploadAfterBuild": py.get("mode") == "svn",
        "uploadToServer": py.get("mode") == "server",
        "localOutputDir": py.get("local_output", ""),
        "serverUploadPaths": py.get("server_upload_paths") or {},
        "maxConcurrent": _safe_max_concurrent(py.get("max_concurrent", py.get("maxConcurrent", 4)), 4),
        "skipTypecheck": _safe_bool(py.get("skip_typecheck", py.get("skipTypecheck", True)), True),
        "buildAccel": _safe_bool(py.get("build_accel", py.get("buildAccel", True)), True),
        "batchSvnCommit": _safe_bool(py.get("batch_svn_commit", py.get("batchSvnCommit", True)), True),
        "enableDeskPet": py.get("enable_desk_pet") is not False,
        "deskPetStyle": "blob" if py.get("desk_pet_style") == "blob" else "pixel",
        "pdm": {
            "enabled": pdm.get("enabled", True) is not False,
            "url": pdm.get("url") or DEFAULT_PDM_URL,
            "folderUrl": pdm.get("folder_url") or pdm.get("folderUrl") or DEFAULT_PDM_FOLDER_URL,
            "username": pdm.get("username", ""),
            "password": pdm.get("password", ""),
            "docType": pdm.get("doc_type") or pdm.get("docType") or DEFAULT_PDM_DOC_TYPE,
            "testStage": pdm.get("test_stage") or pdm.get("testStage") or DEFAULT_PDM_TEST_STAGE,
            "productCategory": pdm.get("product_category") or pdm.get("productCategory") or DEFAULT_PDM_PRODUCT_CATEGORY,
            "changeType": pdm.get("change_type") or pdm.get("changeType") or DEFAULT_PDM_CHANGE_TYPE,
        },
        "form": {
            "hospitalName": py.get("hospital_name", ""),
            "orderNo": py.get("order_no", ""),
            "orderNotes": py.get("order_notes", ""),
            "createOrderDir": py.get("create_order_dir", False),
            "uploadToPdm": py.get("upload_to_pdm", False),
            "svnUsername": svn_creds.get("username", ""),
            "svnPassword": svn_creds.get("password", ""),
            "serverAddress": server.get("host", ""),
            "serverUsername": server.get("username", ""),
            "serverPassword": server.get("password", ""),
        },
    }


def frontend_config_to_py(fe: Dict[str, Any]) -> Dict[str, Any]:
    if not isinstance(fe, dict):
        fe = {}
    form = fe.get("form") or {}
    artifact_paths = fe.get("artifactPaths") or ["dist"]
    if isinstance(artifact_paths, str):
        artifact_paths = [s.strip() for s in artifact_paths.replace(";", ",").split(",") if s.strip()]

    tools = fe.get("tools") or {}
    pdm = fe.get("pdm") or {}
    return {
        "mode": "server" if fe.get("uploadToServer") else ("local" if fe.get("uploadAfterBuild") is False else "svn"),
        "root_path": fe.get("rootPath", ""),
        "svn_root": fe.get("svnRootUrl", ""),
        "svn_upload_directory": fe.get("svnUploadDirectory", "前端"),
        "svn_locations": fe.get("svnLocations") or [],
        "local_output": fe.get("localOutputDir", ""),
        "order_dir_path": fe.get("orderDirPath", ""),
        "create_order_dir": bool(form.get("createOrderDir")),
        "upload_to_pdm": bool(form.get("uploadToPdm")),
        "build_command": (fe.get("buildCommand") or "deploy.sh").strip(),
        "build_commands": fe.get("buildCommands") or {},
        "artifact_paths": artifact_paths if artifact_paths else ["dist"],
        "project_artifact_paths": fe.get("projectArtifactPaths") or {},
        "selected_projects": fe.get("selectedProjects") or [],
        "project_branches": fe.get("projectBranches") or {},
        "project_svn_leaves": fe.get("projectSvnLeaves") or {},
        "project_svn_roots": fe.get("projectSvnRoots") or {},
        "project_server_paths": fe.get("projectServerPaths") or fe.get("serverUploadPaths") or {},
        "project_build_commands": fe.get("projectBuildCommands") or fe.get("buildCommands") or {},
        "branch_build_commands": fe.get("branchBuildCommands") or {},
        "auto_install_deps": True,
        "auto_pull": True,
        "skip_svn_commit": False,
        "max_concurrent": _safe_max_concurrent(fe.get("maxConcurrent", fe.get("max_concurrent", 4)), 4),
        "skip_typecheck": _safe_bool(fe.get("skipTypecheck", fe.get("skip_typecheck", True)), True),
        "build_accel": _safe_bool(fe.get("buildAccel", fe.get("build_accel", True)), True),
        "batch_svn_commit": _safe_bool(fe.get("batchSvnCommit", fe.get("batch_svn_commit", True)), True),
        "node_required_version": "14.21.3",
        "tools": {
            "git": tools.get("git", ""),
            "bash": tools.get("bash", ""),
            "svn": tools.get("svn", ""),
            "node": tools.get("node", ""),
            "npm": tools.get("npm", ""),
        },
        "svn_credentials": {
            "username": form.get("svnUsername", ""),
            "password": form.get("svnPassword", ""),
        },
        "server": {
            "host": form.get("serverAddress", ""),
            "username": form.get("serverUsername", ""),
            "password": form.get("serverPassword", ""),
        },
        "hospital_name": form.get("hospitalName", ""),
        "order_no": form.get("orderNo", ""),
        "order_notes": form.get("orderNotes", ""),
        "enable_desk_pet": fe.get("enableDeskPet") is not False,
        "desk_pet_style": fe.get("deskPetStyle", "pixel"),
        "pdm": {
            "enabled": pdm.get("enabled", True) is not False,
            "url": str(pdm.get("url") or DEFAULT_PDM_URL).strip(),
            "folder_url": str(pdm.get("folderUrl") or pdm.get("folder_url") or DEFAULT_PDM_FOLDER_URL).strip(),
            "username": str(pdm.get("username") or "").strip(),
            "password": pdm.get("password", ""),
            "doc_type": str(pdm.get("docType") or pdm.get("doc_type") or DEFAULT_PDM_DOC_TYPE).strip(),
            "test_stage": str(pdm.get("testStage") or pdm.get("test_stage") or DEFAULT_PDM_TEST_STAGE).strip(),
            "product_category": str(pdm.get("productCategory") or pdm.get("product_category") or DEFAULT_PDM_PRODUCT_CATEGORY).strip(),
            "change_type": str(pdm.get("changeType") or pdm.get("change_type") or DEFAULT_PDM_CHANGE_TYPE).strip(),
        },
    }


# ---------------------------------------------------------------------------
# CORS Middleware
# ---------------------------------------------------------------------------
def _error(code: str, message: str, status: int, details: Any = None) -> web.Response:
    body: Dict[str, Any] = {"error": {"code": code, "message": message}}
    if details is not None:
        body["error"]["details"] = details
    return web.json_response(body, status=status)


@web.middleware
async def security_middleware(request: web.Request, handler):
    is_open_pdm = request.path.startswith("/api/open/pdm/")
    request["profile_id"] = _profile_id(request.cookies.get(PROFILE_COOKIE))
    if not is_open_pdm:
        try:
            assert_origin_allowed(
                request.headers.get("Origin", ""), request.scheme, request.host,
                request.app.get("allowed_origins", set()),
            )
        except ValueError as exc:
            return _error("origin_rejected", str(exc), 403)
    if request.method == "OPTIONS":
        response = web.Response(status=204)
    else:
        try:
            response = await handler(request)
        except web.HTTPException as ex:
            response = _error("http_error", ex.reason, ex.status)
        except KeyError:
            response = _error("not_found", "Resource not found", 404)
        except (ConfigConflict, ProfileConflict) as exc:
            response = _error("revision_conflict", str(exc), 409)
        except (ValueError, json.JSONDecodeError) as exc:
            response = _error("invalid_request", str(exc), 400)
        except Exception as exc:
            logger.exception("Unhandled exception in request %s", request.path)
            response = _error("internal_error", "Internal server error", 500)

    origin = request.headers.get("Origin")
    if origin:
        response.headers["Access-Control-Allow-Origin"] = origin
        response.headers["Vary"] = "Origin"
    response.headers["Access-Control-Allow-Methods"] = "GET, POST, PUT, DELETE, OPTIONS"
    response.headers["Access-Control-Allow-Headers"] = (
        "Content-Type, Authorization, X-API-Key" if is_open_pdm else "Content-Type"
    )
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    response.headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"
    response.headers["Content-Security-Policy"] = (
        "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
        "img-src 'self' data:; connect-src 'self' ws: wss:"
    )
    if request.scheme == "https":
        response.headers["Strict-Transport-Security"] = "max-age=31536000"
    if not is_open_pdm and request.cookies.get(PROFILE_COOKIE) != request["profile_id"]:
        response.set_cookie(
            PROFILE_COOKIE, request["profile_id"], httponly=True, samesite="Lax",
            secure=request.scheme == "https", max_age=365 * 24 * 60 * 60,
        )
    return response


# ---------------------------------------------------------------------------
# API Handlers
# ---------------------------------------------------------------------------

async def _execute_command(name: str, payload: Dict[str, Any]) -> Dict[str, Any]:
    result = await runner_service.execute_command(name, payload)
    if result.get("success") is False:
        reason = " ".join(str(result.get("error") or "Command failed").splitlines())
        raise web.HTTPBadGateway(reason=reason)
    return result

async def handle_health(request: web.Request) -> web.Response:
    manager = request.app.get("task_manager")
    return web.json_response({
        "status": "ok",
        "mode": "web",
        "version": "1.0.6",
        "active_runs": len(manager._active) if manager else runner_service.running_count,
        "max_concurrency": manager.max_concurrency if manager else runner_service.max_concurrency,
    })


async def handle_config_get(request: web.Request) -> web.Response:
    value = _config_view(
        request.app["config_service"].get_public(),
        request.app["profile_store"].get_public(request["profile_id"]),
    )
    value["config"] = py_config_to_frontend(value["config"])
    value["systemConfigEditable"] = False
    return web.json_response(value)


async def handle_config_save(request: web.Request) -> web.Response:
    body = await request.json()
    if not isinstance(body, dict):
        raise ValueError("Request body must be an object")
    fe_config = body.get("config") if isinstance(body, dict) and "config" in body else body
    revision = body.get("revision", "") if isinstance(body, dict) else ""
    clear_secrets = body.get("clearSecrets", []) if isinstance(body, dict) else []
    clear_secrets = [
        {"form.svnPassword": "svn_credentials.password",
         "form.serverPassword": "server.password",
         "pdm.password": "pdm.password"}.get(item, item)
        for item in clear_secrets
    ]
    py_config = frontend_config_to_py(fe_config)
    try:
        result = request.app["profile_store"].save(
            request["profile_id"], _personal_config(py_config), revision,
        )
    except Exception:
        request.app["task_store"].record_audit(
            "config.save", "failed", submitter=str(body.get("submitter") or ""),
            remote_ip=request.remote or "",
        )
        raise

    request.app["task_store"].record_audit(
        "config.save", "success", submitter=str(body.get("submitter") or ""),
        remote_ip=request.remote or "",
    )
    result = _config_view(request.app["config_service"].get_public(), result)
    result["config"] = py_config_to_frontend(result["config"])
    result["systemConfigEditable"] = False
    return web.json_response(result)


async def handle_tools_detect(request: web.Request) -> web.Response:
    payload = await request.json()
    res = await _execute_command("detect-tools", payload)
    return web.json_response({
        "tools": res.get("tools", {}),
        "status": res.get("status", {}),
    })


async def handle_tools_launch(request: web.Request) -> web.Response:
    payload = await request.json()
    return web.json_response({"success": True, "mode": "web_notice", "message": "Web模式下不支持直接调起客户端本地程序"})


async def handle_projects_discover(request: web.Request) -> web.Response:
    payload = await request.json()
    res = await _execute_command("discover", payload)
    raw_projects = res.get("projects", [])
    formatted = [
        {
            "projectName": p.get("name", ""),
            "repoPath": p.get("path", ""),
            "currentBranch": p.get("current_branch", ""),
            "branches": p.get("branches") or [],
            "defaultSvnLeaf": p.get("default_svn_leaf", ""),
            "serverUploadPath": p.get("server_upload_path", ""),
            "buildCommand": p.get("build_command", ""),
        }
        for p in raw_projects
    ]
    return web.json_response(formatted)


async def handle_projects_refresh_branches(request: web.Request) -> web.Response:
    payload = await request.json()
    res = await _execute_command("refresh-branches", payload)
    return web.json_response({
        "projectName": res.get("project_name") or payload.get("projectName") or "",
        "repoPath": payload.get("repoPath", ""),
        "currentBranch": res.get("current_branch", ""),
        "branches": res.get("branches") or [],
    })


async def handle_projects_check_local_changes(request: web.Request) -> web.Response:
    payload = await request.json()
    res = await _execute_command("check-local-changes", payload)
    changes = res.get("changes", [])
    formatted = [
        {
            "dirty": c.get("has_changes", False),
            "total": (c.get("staged_count") or 0) + (c.get("unstaged_count") or 0) + (c.get("untracked_count") or 0),
            "files": (c.get("staged") or []) + (c.get("unstaged") or []) + (c.get("untracked") or []),
            "truncated": False,
            "project": c.get("project", ""),
            "repoPath": "",
            "branch": c.get("branch", ""),
        }
        for c in changes
    ]
    return web.json_response(formatted)


async def handle_affected_detect(request: web.Request) -> web.Response:
    payload = await request.json()
    res = await _execute_command("detect-affected", payload)
    return web.json_response({
        "affectedProjects": res.get("affected_projects", []),
        "baseRef": res.get("base_ref", "main"),
        "headRef": res.get("head_ref", "HEAD"),
    })


async def handle_affected_detect_staged(request: web.Request) -> web.Response:
    payload = await request.json()
    res = await _execute_command("detect-affected-staged", payload)
    return web.json_response({
        "affectedProjects": res.get("affected_projects", []),
    })


def _merge_payload_svn_locations(payload: Dict[str, Any], execution_config: Dict[str, Any]) -> None:
    client_locs = payload.get("svnLocations") or payload.get("svn_locations")
    if isinstance(client_locs, list):
        curr_locs = list(execution_config.get("svn_locations") or [])
        curr_urls = {unquote(str(l.get("url", "") or "")).rstrip("/") for l in curr_locs if isinstance(l, dict)}
        for cl in client_locs:
            if isinstance(cl, dict) and cl.get("url"):
                norm = unquote(str(cl.get("url", "") or "")).rstrip("/")
                if norm and norm not in curr_urls:
                    curr_urls.add(norm)
                    curr_locs.append(cl)
        execution_config["svn_locations"] = curr_locs


async def handle_svn_list(request: web.Request) -> web.Response:
    payload = await request.json()
    if not isinstance(payload, dict):
        raise ValueError("Request body must be an object")

    # The web client deliberately receives a masked password.  Substitute the
    # server-side secret before invoking SVN, while preserving newly entered
    # credentials from the client.
    execution_config = request.app["execution_config"](request)
    _merge_payload_svn_locations(payload, execution_config)
    _assert_allowed_svn_url(payload.get("url"), execution_config)
    payload["svn"] = (execution_config.get("tools") or {}).get("svn", payload.get("svn", ""))
    stored_credentials = execution_config.get(
        "svn_credentials", {}
    )
    for field, stored_field in (("username", "username"), ("password", "password")):
        if payload.get(field) in (None, "", "[configured]"):
            payload[field] = stored_credentials.get(stored_field, "")

    res = await _execute_command("svn-list", payload)
    raw_entries = res.get("items") or res.get("entries") or []
    if isinstance(raw_entries, list):
        entries = []
        for e in raw_entries:
            if isinstance(e, dict):
                name = (e.get("name") or "").rstrip("/")
            else:
                name = str(e).rstrip("/")
            if name:
                entries.append(name)
    else:
        entries = []
    return web.json_response(entries)


async def handle_server_test(request: web.Request) -> web.Response:
    payload = await request.json()
    if not isinstance(payload, dict):
        raise ValueError("Request body must be an object")

    execution_config = request.app["execution_config"](request)
    server = execution_config.get("server") or {}
    for pass_field in ("serverPassword", "password"):
        if payload.get(pass_field) in (None, "", "[configured]"):
            payload[pass_field] = server.get("password", "")
    if not payload.get("serverAddress") and not payload.get("host"):
        payload["serverAddress"] = server.get("host", "")
    if not payload.get("serverUsername") and not payload.get("username"):
        payload["serverUsername"] = server.get("username", "")

    res = await _execute_command("server-test", payload)
    return web.json_response(res)


async def handle_order_deploy_list(request: web.Request) -> web.Response:
    payload = await request.json()
    if not isinstance(payload, dict):
        raise ValueError("Request body must be an object")

    execution_config = request.app["execution_config"](request)
    _merge_payload_svn_locations(payload, execution_config)
    _assert_allowed_svn_url(payload.get("svnUrl") or payload.get("url"), execution_config)
    payload["svn"] = (execution_config.get("tools") or {}).get("svn", payload.get("svn", ""))
    stored_credentials = execution_config.get(
        "svn_credentials", {}
    )
    for field, stored_field in (("svnUsername", "username"), ("svnPassword", "password"), ("username", "username"), ("password", "password")):
        if payload.get(field) in (None, "", "[configured]"):
            payload[field] = stored_credentials.get(stored_field, "")

    res = await _execute_command("order-deploy-list", payload)
    return web.json_response(res)


async def handle_order_deploy_open_file(request: web.Request) -> web.Response:
    payload = await request.json()
    if not isinstance(payload, dict):
        raise ValueError("Request body must be an object")

    execution_config = request.app["execution_config"](request)
    _merge_payload_svn_locations(payload, execution_config)
    _assert_allowed_svn_url(payload.get("fileUrl") or payload.get("url"), execution_config)
    payload["svn"] = (execution_config.get("tools") or {}).get("svn", payload.get("svn", ""))
    stored_credentials = execution_config.get(
        "svn_credentials", {}
    )
    for field, stored_field in (("svnUsername", "username"), ("svnPassword", "password"), ("username", "username"), ("password", "password")):
        if payload.get(field) in (None, "", "[configured]"):
            payload[field] = stored_credentials.get(stored_field, "")

    res = await _execute_command("order-deploy-open-file", payload)
    return web.json_response(res)


async def handle_order_dir_create(request: web.Request) -> web.Response:
    payload = await request.json()
    res = await _execute_command("create-order-dir", payload)
    if isinstance(res, dict) and res.get("success"):
        dir_path = res.get("dir", "")
        excel_path = res.get("excel", "")
        docx_path = res.get("docx", "")
        if excel_path:
            created_excels = request.app.setdefault("created_order_excels", set())
            if len(created_excels) > 200:
                created_excels.clear()
            created_excels.add(str(Path(excel_path).resolve()))
        if dir_path:
            res["zipDownloadUrl"] = f"/api/order-dir/download-zip?path={quote(dir_path)}"
        if excel_path:
            res["excelDownloadUrl"] = f"/api/order-dir/download-file?path={quote(excel_path)}"
        if docx_path:
            res["docxDownloadUrl"] = f"/api/order-dir/download-file?path={quote(docx_path)}"
    return web.json_response(res)


def _merge_request_pdm_config(request: web.Request, payload: Dict[str, Any]) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    exec_cfg = request.app["execution_config"](request)
    saved_pdm = dict(exec_cfg.get("pdm") or {})
    override_pdm = payload.get("pdm") if isinstance(payload.get("pdm"), dict) else {}
    merged_pdm = dict(saved_pdm)
    for k, v in override_pdm.items():
        if k == "password" and v in (None, "", "[configured]"):
            continue
        if v is not None:
            merged_pdm[k] = v
    pdm_url = str(merged_pdm.get("url") or DEFAULT_PDM_URL).strip()
    folder_url = str(merged_pdm.get("folder_url") or merged_pdm.get("folderUrl") or DEFAULT_PDM_FOLDER_URL).strip()
    allowed_hosts = request.app.get("pdm_allowed_hosts")
    assert_allowed_pdm_url(pdm_url, allowed_hosts)
    assert_allowed_pdm_url(folder_url, allowed_hosts)
    return exec_cfg, merged_pdm


def _validate_order_excel_path(request: web.Request, exec_cfg: Dict[str, Any], excel_raw: str) -> Path:
    resolved_excel = Path(excel_raw).resolve()
    if not resolved_excel.is_file() or resolved_excel.suffix.lower() not in (".xlsx", ".xls"):
        raise PdmError(f"提测单 Excel 文件不存在或格式不支持: {resolved_excel.name}")

    created_excels = request.app.get("created_order_excels") or set()
    if str(resolved_excel) in created_excels:
        return resolved_excel

    order_dir_base = str(exec_cfg.get("order_dir_path") or "").strip()
    if order_dir_base:
        try:
            resolved_excel.relative_to(Path(order_dir_base).resolve())
        except ValueError:
            raise web.HTTPForbidden(reason="提测单路径不在配置的提测目录范围内")
    return resolved_excel


async def handle_pdm_test(request: web.Request) -> web.Response:
    payload = await request.json()
    if not isinstance(payload, dict):
        return web.json_response({"success": False, "message": "请求参数格式错误"}, status=400)
    saved_pdm = (request.app["execution_config"](request).get("pdm") or {})
    pdm_url = str(payload.get("url") or saved_pdm.get("url") or DEFAULT_PDM_URL).strip()
    folder_url = str(payload.get("folderUrl") or payload.get("folder_url") or saved_pdm.get("folder_url") or DEFAULT_PDM_FOLDER_URL).strip()
    username = str(payload.get("username") or saved_pdm.get("username") or "").strip()
    password = payload.get("password")
    if password in (None, "", "[configured]"):
        password = saved_pdm.get("password") or ""

    def _run():
        allowed_hosts = request.app.get("pdm_allowed_hosts")
        assert_allowed_pdm_url(pdm_url, allowed_hosts)
        assert_allowed_pdm_url(folder_url, allowed_hosts)
        target = parse_pdm_folder_url(folder_url, base_url=pdm_url)
        client = WindchillPDMClient(target.base_url, username, str(password))
        return client.test_connection(target.container_oid, target.folder_oid)

    try:
        res = await asyncio.get_running_loop().run_in_executor(None, _run)
        return web.json_response(res)
    except PdmError as exc:
        return web.json_response({"success": False, "message": str(exc)})
    except Exception as exc:
        return web.json_response({"success": False, "message": f"PDM 连接测试异常: {exc}"})


async def handle_pdm_preflight(request: web.Request) -> web.Response:
    """Strictly read-only preflight inspection before irreversible PDM upload."""
    payload = await request.json()
    if not isinstance(payload, dict):
        return web.json_response({"success": False, "message": "请求参数格式错误"}, status=400)

    try:
        exec_cfg, merged_pdm = _merge_request_pdm_config(request, payload)
        excel_raw = str(payload.get("excelPath") or payload.get("excel_path") or "").strip()
        order_no = str(payload.get("orderNo") or payload.get("order_no") or "").strip()
        hospital_name = str(payload.get("hospitalName") or payload.get("hospital_name") or "").strip()
        folder_name = str(payload.get("folderName") or payload.get("folder_name") or "").strip()
        doc_name = str(payload.get("docName") or payload.get("doc_name") or "").strip() or None
        target_folder_oid = str(payload.get("targetFolderOid") or payload.get("target_folder_oid") or "").strip()

        resolved_excel: Optional[Path] = None
        if excel_raw:
            resolved_excel = _validate_order_excel_path(request, exec_cfg, excel_raw)

        def _run():
            return preflight_order_to_pdm(
                merged_pdm,
                resolved_excel,
                order_no,
                hospital_name,
                folder_name=folder_name,
                doc_name=doc_name,
                target_folder_oid=target_folder_oid,
            )

        res = await asyncio.get_running_loop().run_in_executor(None, _run)
        return web.json_response(res)
    except web.HTTPForbidden as exc:
        return web.json_response({"success": False, "message": exc.reason}, status=403)
    except PdmError as exc:
        return web.json_response({"success": False, "message": str(exc)})
    except Exception as exc:
        return web.json_response({"success": False, "message": f"PDM 只读预检异常: {exc}"})


async def handle_pdm_submit_order(request: web.Request) -> web.Response:
    payload = await request.json()
    if not isinstance(payload, dict):
        return web.json_response({"success": False, "message": "请求参数格式错误"}, status=400)

    try:
        exec_cfg, merged_pdm = _merge_request_pdm_config(request, payload)
        excel_raw = str(payload.get("excelPath") or payload.get("excel_path") or "").strip()
        order_no = str(payload.get("orderNo") or payload.get("order_no") or "").strip()
        hospital_name = str(payload.get("hospitalName") or payload.get("hospital_name") or "").strip()
        folder_name = str(payload.get("folderName") or payload.get("folder_name") or "").strip()
        doc_name = str(payload.get("docName") or payload.get("doc_name") or "").strip() or None
        target_folder_oid = str(payload.get("targetFolderOid") or payload.get("target_folder_oid") or "").strip()
        allow_duplicate_doc = bool(payload.get("allowDuplicateDoc") or payload.get("allow_duplicate_doc"))
        if not excel_raw:
            return web.json_response({"success": False, "message": "缺少提测单 Excel 文件路径"}, status=400)

        resolved_excel = _validate_order_excel_path(request, exec_cfg, excel_raw)

        def _run():
            return submit_order_to_pdm(
                merged_pdm,
                resolved_excel,
                order_no,
                hospital_name,
                folder_name=folder_name,
                doc_name=doc_name,
                target_folder_oid=target_folder_oid,
                allow_duplicate_doc=allow_duplicate_doc,
            )

        res = await asyncio.get_running_loop().run_in_executor(None, _run)
        return web.json_response(res)
    except web.HTTPForbidden as exc:
        return web.json_response({"success": False, "message": exc.reason}, status=403)
    except PdmError as exc:
        return web.json_response({"success": False, "message": str(exc)})
    except Exception as exc:
        return web.json_response({"success": False, "message": f"提交提测单到 PDM 失败: {exc}"})


async def handle_order_dir_download_file(request: web.Request) -> web.StreamResponse:
    file_path = request.query.get("path", "").strip()
    if not file_path:
        return web.Response(status=400, text="缺少文件路径参数")
    
    resolved = Path(unquote(file_path)).resolve()
    if not resolved.exists() or not resolved.is_file():
        return web.Response(status=404, text=f"目标文件不存在: {resolved.name}")

    filename = resolved.name
    encoded_filename = quote(filename)
    
    # 智能识别 MIME 类型，确保浏览器将其作为附件下载而不是文本解析
    ext = resolved.suffix.lower()
    if ext == ".xlsx":
        content_type = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    elif ext == ".docx":
        content_type = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
    elif ext == ".zip":
        content_type = "application/zip"
    else:
        content_type = "application/octet-stream"

    headers = {
        "Content-Disposition": f'attachment; filename="{encoded_filename}"; filename*=UTF-8\'\'{encoded_filename}',
        "Content-Type": content_type,
        "Access-Control-Expose-Headers": "Content-Disposition",
    }
    return web.FileResponse(resolved, headers=headers)


async def handle_order_dir_download_zip(request: web.Request) -> web.StreamResponse:
    dir_path = request.query.get("path", "").strip()
    if not dir_path:
        return web.Response(status=400, text="缺少目录路径参数")

    resolved_dir = Path(unquote(dir_path)).resolve()
    if not resolved_dir.exists() or not resolved_dir.is_dir():
        return web.Response(status=404, text=f"目标目录不存在: {resolved_dir.name}")

    import io
    import zipfile

    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as zip_file:
        for file in resolved_dir.rglob("*"):
            if file.is_file():
                arcname = file.relative_to(resolved_dir)
                zip_file.write(file, arcname)

    buffer.seek(0)
    zip_bytes = buffer.getvalue()
    zip_name = f"{resolved_dir.name}.zip"
    encoded_name = quote(zip_name)

    headers = {
        "Content-Disposition": f'attachment; filename="{encoded_name}"; filename*=UTF-8\'\'{encoded_name}',
        "Content-Type": "application/zip",
        "Content-Length": str(len(zip_bytes)),
        "Access-Control-Expose-Headers": "Content-Disposition",
    }
    return web.Response(body=zip_bytes, headers=headers)


async def handle_ztools_info(request: web.Request) -> web.Response:
    ztools_dir = Path(r"D:\build\ztools")
    installer = ztools_dir / "ztools.Setup.1.0.3.exe"
    exists = installer.exists()
    size = installer.stat().st_size if exists else 0
    return web.json_response({
        "success": True,
        "exists": exists,
        "name": "ztools",
        "version": "1.0.3",
        "fileName": installer.name,
        "filePath": str(installer),
        "dirPath": str(ztools_dir),
        "size": size,
        "downloadUrl": "/api/ztools/download",
    })


async def handle_ztools_download(request: web.Request) -> web.StreamResponse:
    installer = Path(r"D:\build\ztools\ztools.Setup.1.0.3.exe")
    if not installer.exists():
        return web.Response(status=404, text="ztools 安装程序不存在")

    filename = installer.name
    encoded_name = quote(filename)
    headers = {
        "Content-Disposition": f'attachment; filename="{encoded_name}"; filename*=UTF-8\'\'{encoded_name}',
        "Content-Type": "application/octet-stream",
        "Content-Length": str(installer.stat().st_size),
        "Access-Control-Expose-Headers": "Content-Disposition",
    }
    return web.FileResponse(installer, headers=headers)


# ---------------------------------------------------------------------------
# ADB and SVN APK Installer Handlers
# ---------------------------------------------------------------------------

async def handle_adb_devices(request: web.Request) -> web.Response:
    execution_config = request.app["execution_config"](request)
    adb_bin = (execution_config.get("tools") or {}).get("adb")
    devices = await adb_service.list_devices(adb_bin)
    return web.json_response({"success": True, "devices": devices})


async def handle_adb_connect(request: web.Request) -> web.Response:
    payload = await request.json()
    if not isinstance(payload, dict) or not payload.get("target"):
        raise ValueError("缺少 target 参数 (IP:PORT)")
    execution_config = request.app["execution_config"](request)
    adb_bin = (execution_config.get("tools") or {}).get("adb")
    result = await adb_service.connect_device(payload["target"], adb_path=adb_bin)
    return web.json_response(result)


async def handle_adb_disconnect(request: web.Request) -> web.Response:
    payload = await request.json()
    if not isinstance(payload, dict) or not payload.get("serial"):
        raise ValueError("缺少 serial 参数")
    execution_config = request.app["execution_config"](request)
    adb_bin = (execution_config.get("tools") or {}).get("adb")
    result = await adb_service.disconnect_device(payload["serial"], adb_path=adb_bin)
    return web.json_response(result)


async def handle_svn_browse(request: web.Request) -> web.Response:
    payload = await request.json()
    if not isinstance(payload, dict) or not payload.get("url"):
        raise ValueError("缺少 SVN 仓库 URL")

    execution_config = request.app["execution_config"](request)
    _merge_payload_svn_locations(payload, execution_config)
    url = payload.get("url")
    _assert_allowed_svn_url(url, execution_config)

    svn_bin = (execution_config.get("tools") or {}).get("svn", payload.get("svn", ""))
    subpath = payload.get("subpath", "")

    stored_credentials = execution_config.get("svn_credentials", {})
    username = payload.get("username")
    if username in (None, "", "[configured]"):
        username = stored_credentials.get("username", "")

    password = payload.get("password")
    if password in (None, "", "[configured]"):
        password = stored_credentials.get("password", "")

    res = await svn_browser.browse_directory(
        base_url=url,
        subpath=subpath,
        username=username,
        password=password,
        svn_bin=svn_bin,
    )
    return web.json_response(res)


async def handle_svn_search_apk(request: web.Request) -> web.Response:
    payload = await request.json()
    if not isinstance(payload, dict) or not payload.get("url"):
        raise ValueError("缺少 SVN 仓库 URL")

    execution_config = request.app["execution_config"](request)
    _merge_payload_svn_locations(payload, execution_config)
    url = payload.get("url")
    _assert_allowed_svn_url(url, execution_config)

    svn_bin = (execution_config.get("tools") or {}).get("svn", payload.get("svn", ""))
    subpath = payload.get("subpath", "")
    keyword = payload.get("keyword", "")

    stored_credentials = execution_config.get("svn_credentials", {})
    username = payload.get("username")
    if username in (None, "", "[configured]"):
        username = stored_credentials.get("username", "")

    password = payload.get("password")
    if password in (None, "", "[configured]"):
        password = stored_credentials.get("password", "")

    res = await svn_browser.search_apks_recursive(
        base_url=url,
        subpath=subpath,
        keyword=keyword,
        username=username,
        password=password,
        svn_bin=svn_bin,
    )
    return web.json_response(res)


async def handle_adb_install(request: web.Request) -> web.Response:
    payload = await request.json()
    if not isinstance(payload, dict):
        raise ValueError("Request body must be an object")

    url = payload.get("url", "")
    apk_path = payload.get("apkPath", "")
    serial = payload.get("serial", "")
    if not url or not apk_path or not serial:
        raise ValueError("参数不完整: url, apkPath, serial 为必填项")

    execution_config = request.app["execution_config"](request)
    _merge_payload_svn_locations(payload, execution_config)
    _assert_allowed_svn_url(url, execution_config)

    svn_bin = (execution_config.get("tools") or {}).get("svn", payload.get("svn", ""))
    adb_bin = (execution_config.get("tools") or {}).get("adb")

    stored_credentials = execution_config.get("svn_credentials", {})
    username = payload.get("username")
    if username in (None, "", "[configured]"):
        username = stored_credentials.get("username", "")

    password = payload.get("password")
    if password in (None, "", "[configured]"):
        password = stored_credentials.get("password", "")

    cache_dir = Path(request.app.get("data_dir", PROJECT_ROOT / ".zbuild-data")) / "apk_cache"
    logs = []
    logs.append(f"正在从 SVN 导出 APK [{apk_path}]...")

    export_res = await svn_browser.export_single_apk(
        base_url=url,
        apk_remote_path=apk_path,
        target_cache_dir=str(cache_dir),
        username=username,
        password=password,
        svn_bin=svn_bin,
    )
    if not export_res.get("success"):
        return web.json_response({
            "success": False,
            "error": f"导出 APK 失败: {export_res.get('error')}",
            "logs": logs,
        })

    local_apk = export_res["localPath"]
    logs.append(f"APK 已就绪: {export_res['filename']} ({export_res['sizeDisplay']})")

    auto_reinstall = payload.get("autoReinstallOnIncompatible", True)
    reinstall = payload.get("reinstall", True)
    launch_after = payload.get("launchAfterInstall", True)

    install_success = False
    async for step in adb_service.install_apk(
        serial=serial,
        apk_path=local_apk,
        reinstall=reinstall,
        auto_reinstall_on_incompatible=auto_reinstall,
        adb_path=adb_bin,
    ):
        logs.append(step.get("message", ""))
        if step.get("done") and step.get("success"):
            install_success = True

    if install_success and launch_after:
        logs.append("正在尝试读取应用包名并启动...")
        pkg_name = await adb_service.get_package_name_from_apk(local_apk)
        if pkg_name:
            logs.append(f"检测到应用包名: {pkg_name}，正在发送启动指令...")
            launch_res = await adb_service.launch_app(serial, pkg_name, adb_path=adb_bin)
            if launch_res.get("success"):
                logs.append("已向设备发送启动指令！")
            else:
                logs.append(f"应用启动提示: {launch_res.get('output', '')}")
        else:
            logs.append("未能解析出应用包名，已跳过自动启动。")

    return web.json_response({
        "success": install_success,
        "logs": logs,
        "filename": export_res.get("filename"),
    })


async def handle_templates_list(request: web.Request) -> web.Response:
    res = await _execute_command("template-list", {})
    return web.json_response(res.get("templates", res.get("data", res)))


async def handle_template_get(request: web.Request) -> web.Response:
    t_id = request.match_info["id"]
    res = await _execute_command("template-get", {"id": t_id})
    return web.json_response(res.get("template", res.get("data", res)))


async def handle_template_save(request: web.Request) -> web.Response:
    payload = await request.json()
    res = await _execute_command("template-save", payload)
    return web.json_response(res.get("template", res.get("data", res)))


async def handle_template_delete(request: web.Request) -> web.Response:
    t_id = request.match_info["id"]
    res = await _execute_command("template-delete", {"id": t_id})
    return web.json_response(res)


async def handle_history_list(request: web.Request) -> web.Response:
    res = await _execute_command("history-list", {})
    return web.json_response(res.get("records", res.get("data", res)))


async def handle_history_get(request: web.Request) -> web.Response:
    h_id = request.match_info["id"]
    res = await _execute_command("history-get", {"id": h_id})
    return web.json_response(res.get("record", res.get("data", res)))


async def handle_mock_query_request(request: web.Request) -> web.Response:
    payload = await request.json()
    target_url = payload.get("url", "")
    method = payload.get("method", "GET").upper()
    body = payload.get("body")

    try:
        target = resolve_safe_proxy_target(
            target_url, method, request.app.get("proxy_allowed_hosts", set())
        )
        headers = {
            "Accept": "application/json, text/plain, */*",
            "User-Agent": "zbuild-MockQueryTool/2.0",
        }
        connector = aiohttp.TCPConnector(resolver=PinnedResolver(target))
        async with aiohttp.ClientSession(connector=connector) as session:
            kwargs: Dict[str, Any] = {
                "headers": headers,
                "timeout": aiohttp.ClientTimeout(total=10),
                "allow_redirects": False,
            }
            if body is not None and method != "GET":
                if isinstance(body, (dict, list)):
                    kwargs["json"] = body
                else:
                    kwargs["data"] = str(body).encode("utf-8")
                    headers["Content-Type"] = "application/json"

            async with session.request(method, target_url, **kwargs) as resp:
                text_data = await resp.text()
                try:
                    data = json.loads(text_data)
                    return web.json_response(data, status=resp.status)
                except Exception:
                    return web.Response(
                        text=text_data,
                        status=resp.status,
                        content_type=resp.content_type or "text/plain",
                    )
    except Exception as e:
        return _error("proxy_failed", f"代理请求目标服务器失败: {e}", 502)


async def handle_db_test_connection(request: web.Request) -> web.Response:
    payload = await request.json()
    res = await asyncio.to_thread(test_db_connection, payload)
    request.app["task_store"].record_audit(
        "database.test", "success" if res.get("success") else "failed",
        submitter=str(payload.get("submitter") or ""), remote_ip=request.remote or "",
    )
    if res.get("success") is False:
        raise web.HTTPBadGateway(reason=str(res.get("error") or "Database test failed"))
    return web.json_response(res)


async def handle_db_execute_sql(request: web.Request) -> web.Response:
    payload = await request.json()
    res = await asyncio.to_thread(execute_db_sql, payload)
    request.app["task_store"].record_audit(
        "database.execute", "success" if res.get("success") else "failed",
        submitter=str(payload.get("submitter") or ""), remote_ip=request.remote or "",
    )
    if res.get("success") is False:
        raise web.HTTPBadGateway(reason=str(res.get("error") or "Database command failed"))
    return web.json_response(res)


















# ---------------------------------------------------------------------------
# SPA Static File Fallback Handler
# ---------------------------------------------------------------------------

async def handle_static_spa(request: web.Request) -> web.StreamResponse:
    dist_dir = PROJECT_ROOT / "dist"
    req_path = request.path.lstrip("/")

    if not req_path:
        target_file = dist_dir / "index.html"
    else:
        target_file = dist_dir / req_path

    # Security check: prevent directory traversal
    try:
        resolved = target_file.resolve()
        resolved.relative_to(dist_dir.resolve())
    except (OSError, ValueError):
        raise web.HTTPForbidden(reason="Invalid static asset path")

    if not resolved.exists() or resolved.is_dir():
        resolved = dist_dir / "index.html"

    if not resolved.exists():
        return web.Response(
            text="<h1>zbuild Web Server</h1><p>Frontend assets not found in dist/. Please run <code>npm run build</code> first.</p>",
            content_type="text/html",
            status=200
        )

    mime_type, _ = mimetypes.guess_type(str(resolved))
    if mime_type is None:
        mime_type = "application/octet-stream"

    return web.FileResponse(resolved)


# ---------------------------------------------------------------------------
# App Factory
# ---------------------------------------------------------------------------

def create_app(
    *, data_dir: Optional[Path] = None, task_store=None, task_manager=None,
    workspace=None, config_service=None, runner=None,
) -> web.Application:
    data_root = Path(
        data_dir or os.environ.get("ZBUILD_DATA_DIR") or (PROJECT_ROOT / ".zbuild-data")
    ).resolve()
    data_root.mkdir(parents=True, exist_ok=True)
    owned_store = task_store is None
    store = task_store or TaskStore(data_root)
    owned_profiles = True
    profile_store = ProfileStore(data_root) if owned_profiles else None
    workspace_service = workspace or WorkspaceManager(data_root, {})
    manager = task_manager or TaskManager(
        store, runner or runner_service, workspace_service,
        max_concurrency=int(os.environ.get("ZBUILD_MAX_CONCURRENCY", "4")),
    )
    config = config_service or WebConfigService(data_root / "web-config.json")
    if config_service is None and not config.path.exists():
        from core.config import load_config
        config.save(load_config(), "0")
    app = web.Application(middlewares=[security_middleware], client_max_size=50 * 1024 * 1024)
    app["task_store"] = store
    app["task_manager"] = manager
    app["workspace"] = workspace_service
    app["data_dir"] = data_root
    app["config_service"] = config
    app["profile_store"] = profile_store
    app["execution_config"] = lambda request: _execution_config(
        config.get_execution_config(), profile_store.get_execution_config(request["profile_id"])
    )
    app["allowed_origins"] = {
        value.strip() for value in os.environ.get("ZBUILD_ALLOWED_ORIGINS", "").split(",")
        if value.strip()
    }
    app["proxy_allowed_hosts"] = {
        value.strip().lower() for value in os.environ.get("ZBUILD_PROXY_ALLOWLIST", "").split(",")
        if value.strip()
    }

    async def lifecycle(application: web.Application):
        await application["task_manager"].start()
        yield
        await application["task_manager"].shutdown()
        if owned_store:
            application["task_store"].close()
        if owned_profiles:
            application["profile_store"].close()

    app.cleanup_ctx.append(lifecycle)

    # REST APIs
    app.router.add_get("/api/health", handle_health)
    app.router.add_get("/api/config", handle_config_get)
    app.router.add_put("/api/config", handle_config_save)
    app.router.add_post("/api/tools/detect", handle_tools_detect)
    app.router.add_post("/api/tools/launch", handle_tools_launch)
    app.router.add_post("/api/projects/discover", handle_projects_discover)
    app.router.add_post("/api/projects/refresh-branches", handle_projects_refresh_branches)
    app.router.add_post("/api/projects/check-local-changes", handle_projects_check_local_changes)
    app.router.add_post("/api/affected/detect", handle_affected_detect)
    app.router.add_post("/api/affected/detect-staged", handle_affected_detect_staged)
    app.router.add_post("/api/svn/list", handle_svn_list)
    app.router.add_post("/api/server/test", handle_server_test)
    app.router.add_post("/api/order-deploy/list", handle_order_deploy_list)
    app.router.add_post("/api/order-deploy/open-file", handle_order_deploy_open_file)
    app.router.add_post("/api/order-dir/create", handle_order_dir_create)
    app.router.add_get("/api/order-dir/download-file", handle_order_dir_download_file)
    app.router.add_get("/api/order-dir/download-zip", handle_order_dir_download_zip)
    app.router.add_post("/api/pdm/test", handle_pdm_test)
    app.router.add_post("/api/pdm/preflight", handle_pdm_preflight)
    app.router.add_post("/api/pdm/submit-order", handle_pdm_submit_order)
    app.router.add_get("/api/templates", handle_templates_list)
    app.router.add_get("/api/templates/{id}", handle_template_get)
    app.router.add_post("/api/templates", handle_template_save)
    app.router.add_delete("/api/templates/{id}", handle_template_delete)
    app.router.add_get("/api/history", handle_history_list)
    app.router.add_get("/api/history/{id}", handle_history_get)
    app.router.add_post("/api/mock-query/request", handle_mock_query_request)
    app.router.add_post("/api/db/test-connection", handle_db_test_connection)
    app.router.add_post("/api/db/execute-sql", handle_db_execute_sql)
    app.router.add_get("/api/ztools/info", handle_ztools_info)
    app.router.add_get("/api/ztools/download", handle_ztools_download)
    app.router.add_get("/api/adb/devices", handle_adb_devices)
    app.router.add_post("/api/adb/connect", handle_adb_connect)
    app.router.add_post("/api/adb/disconnect", handle_adb_disconnect)
    app.router.add_post("/api/svn/browse", handle_svn_browse)
    app.router.add_post("/api/svn/search-apk", handle_svn_search_apk)
    app.router.add_post("/api/adb/install", handle_adb_install)

    register_task_routes(app)
    register_pdm_open_api_routes(app)

    # Static assets and SPA fallback
    app.router.add_get("/{tail:.*}", handle_static_spa)

    return app


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 8000))
    host = os.environ.get("HOST", "0.0.0.0")
    print("=" * 60)
    print(f"  zbuild Web Server running on http://{host}:{port}")
    print(f"  Local Access: http://127.0.0.1:{port}")
    print("=" * 60)
    web.run_app(create_app(), host=host, port=port)
