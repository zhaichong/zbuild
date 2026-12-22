# -*- coding: utf-8 -*-
"""Open HTTP API for PTC Windchill PDM operations (for external tools and teammates).

Routes registered under /api/open/pdm/*:
  - GET  /api/open/pdm/docs          Interactive HTML API documentation
  - GET  /api/open/pdm/openapi.json  OpenAPI 3.0 specification (Apifox / Postman / Swagger)
  - POST /api/open/pdm/test          Test PDM credentials and target folder URL
  - POST /api/open/pdm/folders/list  List folders/documents under a PDM folder
  - POST /api/open/pdm/folders       Create (or reuse) an order/custom subfolder
  - POST /api/open/pdm/documents     Upload a file and create a document in a PDM folder
  - POST /api/open/pdm/submit-order  One-stop: ensure folder + upload/auto-generate 提测单 Excel
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import hmac
import ipaddress
import json
import logging
import os
import tempfile
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import unquote, urlsplit

from aiohttp import web

from core.constants import (
    DEFAULT_PDM_CHANGE_TYPE,
    DEFAULT_PDM_DOC_TYPE,
    DEFAULT_PDM_FOLDER_URL,
    DEFAULT_PDM_PRODUCT_CATEGORY,
    DEFAULT_PDM_TEST_STAGE,
    DEFAULT_PDM_URL,
)
from tools.order_dir import create_order_directory
from uploaders.pdm import (
    PdmError,
    WindchillPDMClient,
    build_pdm_folder_url,
    extract_windchill_base_url,
    parse_pdm_folder_url,
    preflight_order_to_pdm,
    submit_order_to_pdm,
)

logger = logging.getLogger("zbuild-pdm-open-api")

MAX_UPLOAD_BYTES = 50 * 1024 * 1024  # 50 MB
_BLOCKED_HOSTS = {"localhost", "127.0.0.1", "::1", "0.0.0.0", "metadata.google.internal", "169.254.169.254"}


def _default_allowed_pdm_hosts() -> set[str]:
    hosts = set()
    for default_url in (DEFAULT_PDM_URL, DEFAULT_PDM_FOLDER_URL):
        host = (urlsplit(default_url).hostname or "").strip().lower().rstrip(".")
        if host:
            hosts.add(host)
    extra = os.environ.get("ZBUILD_PDM_ALLOWED_HOSTS", "")
    for item in extra.split(","):
        cleaned = item.strip().lower().rstrip(".")
        if cleaned:
            hosts.add(cleaned)
    return hosts


def assert_allowed_pdm_url(raw_url: str, allowed_hosts: Optional[set[str]] = None) -> None:
    """Block loopback/link-local/metadata SSRF targets while allowing configured Windchill hosts."""
    parsed = urlsplit(str(raw_url or "").strip())
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise PdmError(f"无效的 PDM URL: {raw_url}")
    host = parsed.hostname.lower().rstrip(".")
    if host in _BLOCKED_HOSTS:
        raise PdmError("不允许访问本机或保留地址作为 PDM 目标")
    try:
        ip = ipaddress.ip_address(host)
        if ip.is_loopback or ip.is_link_local or ip.is_unspecified or ip.is_multicast:
            raise PdmError("不允许访问回环或保留 IP 作为 PDM 目标")
    except ValueError:
        pass

    explicit_hosts = allowed_hosts if allowed_hosts is not None else _default_allowed_pdm_hosts()
    if explicit_hosts and host not in explicit_hosts:
        # Allow RFC1918 private IPs directly (common for intranet Windchill servers)
        try:
            ip = ipaddress.ip_address(host)
            if not ip.is_private:
                raise PdmError(f"PDM 主机 {host} 不在允许列表内（可通过环境变量 ZBUILD_PDM_ALLOWED_HOSTS 扩展）")
        except ValueError:
            raise PdmError(f"PDM 主机 {host} 不在允许列表内（可通过环境变量 ZBUILD_PDM_ALLOWED_HOSTS 扩展）")


def _check_optional_api_key(request: web.Request) -> None:
    """If ZBUILD_PDM_API_KEY is configured on the server, require matching X-API-Key header."""
    expected = (request.app.get("pdm_api_key") or os.environ.get("ZBUILD_PDM_API_KEY") or "").strip()
    if not expected:
        return
    provided = (request.headers.get("X-API-Key") or request.query.get("apiKey") or "").strip()
    if not provided or not hmac.compare_digest(provided, expected):
        raise web.HTTPUnauthorized(reason="Invalid or missing X-API-Key")


def _extract_basic_auth(request: web.Request) -> Tuple[str, str]:
    header = (request.headers.get("Authorization") or "").strip()
    if not header.lower().startswith("basic "):
        return "", ""
    encoded = header[6:].strip()
    try:
        decoded = base64.b64decode(encoded).decode("utf-8")
    except Exception:
        return "", ""
    if ":" not in decoded:
        return "", ""
    user, pwd = decoded.split(":", 1)
    return user.strip(), pwd


def _resolve_credentials(request: web.Request, fields: Dict[str, Any]) -> Tuple[str, str]:
    basic_user, basic_pass = _extract_basic_auth(request)
    username = str(fields.get("username") or fields.get("pdmUsername") or basic_user or "").strip()
    password = str(fields.get("password") or fields.get("pdmPassword") or basic_pass or "")
    if not username or not password:
        raise PdmError("缺少 PDM 账号或密码（请通过请求参数 username/password 或 HTTP Basic Auth 传入）")
    return username, password


def _sanitize_filename(raw_name: str, default_name: str = "upload.xlsx") -> str:
    decoded = unquote(str(raw_name or ""))
    cleaned = Path(decoded.replace("\\", "/")).name.strip()
    if not cleaned or cleaned in (".", ".."):
        return default_name
    return cleaned


def _parse_bool(value: Any, default: bool = False) -> bool:
    if value is None or value == "":
        return default
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in ("1", "true", "yes", "on")


async def _parse_json_or_multipart(
    request: web.Request,
) -> Tuple[Dict[str, Any], Optional[Tuple[str, bytes]]]:
    """Parse either application/json or multipart/form-data (with optional 'file' field)."""
    content_type = (request.content_type or "").lower()
    if content_type.startswith("multipart/"):
        reader = await request.multipart()
        fields: Dict[str, Any] = {}
        uploaded_file: Optional[Tuple[str, bytes]] = None
        while True:
            part = await reader.next()
            if part is None:
                break
            name = part.name or ""
            if part.filename:
                chunks: List[bytes] = []
                total = 0
                while True:
                    chunk = await part.read_chunk(65536)
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > MAX_UPLOAD_BYTES:
                        raise PdmError(f"上传文件超过大小限制 ({MAX_UPLOAD_BYTES // (1024 * 1024)} MB)")
                    chunks.append(chunk)
                uploaded_file = (_sanitize_filename(part.filename), b"".join(chunks))
            elif name:
                text = (await part.read(decode=False)).decode("utf-8", errors="replace")
                fields[name] = text
        return fields, uploaded_file

    # JSON body (allow empty body)
    raw = await request.read()
    if not raw.strip():
        return {}, None
    try:
        data = json.loads(raw.decode("utf-8"))
    except Exception as exc:
        raise PdmError(f"JSON 请求体解析失败: {exc}") from exc
    if not isinstance(data, dict):
        raise PdmError("请求体必须为 JSON 对象")

    uploaded_file = None
    b64_content = data.get("fileBase64") or data.get("file_base64")
    if b64_content:
        try:
            file_bytes = base64.b64decode(str(b64_content), validate=True)
        except (binascii.Error, ValueError) as exc:
            raise PdmError(f"fileBase64 不是有效的 Base64 数据: {exc}") from exc
        if len(file_bytes) > MAX_UPLOAD_BYTES:
            raise PdmError(f"上传文件超过大小限制 ({MAX_UPLOAD_BYTES // (1024 * 1024)} MB)")
        fname = _sanitize_filename(str(data.get("fileName") or data.get("file_name") or "document.xlsx"))
        uploaded_file = (fname, file_bytes)
    return data, uploaded_file


def _record_audit(request: web.Request, action: str, status: str, submitter: str = "") -> None:
    store = request.app.get("task_store")
    if store:
        try:
            store.record_audit(action, status, submitter=submitter, remote_ip=request.remote or "")
        except Exception:
            pass


def _resolve_target(request: web.Request, fields: Dict[str, Any]):
    pdm_url = str(fields.get("pdmUrl") or fields.get("pdm_url") or fields.get("url") or DEFAULT_PDM_URL).strip()
    folder_url = str(fields.get("folderUrl") or fields.get("folder_url") or DEFAULT_PDM_FOLDER_URL).strip()
    allowed_hosts = request.app.get("pdm_allowed_hosts")
    assert_allowed_pdm_url(pdm_url, allowed_hosts)
    assert_allowed_pdm_url(folder_url, allowed_hosts)
    target = parse_pdm_folder_url(folder_url, base_url=pdm_url)
    return target, pdm_url, folder_url


# ---------------------------------------------------------------------------
# Open PDM Handlers
# ---------------------------------------------------------------------------

async def handle_open_pdm_test(request: web.Request) -> web.Response:
    _check_optional_api_key(request)
    fields, _ = await _parse_json_or_multipart(request)
    username = ""
    try:
        username, password = _resolve_credentials(request, fields)
        target, _, _ = _resolve_target(request, fields)

        def _run():
            client = WindchillPDMClient(target.base_url, username, password)
            return client.test_connection(target.container_oid, target.folder_oid)

        res = await asyncio.get_running_loop().run_in_executor(None, _run)
        _record_audit(request, "open_pdm.test", "success", submitter=username)
        return web.json_response(res)
    except PdmError as exc:
        _record_audit(request, "open_pdm.test", "failed", submitter=username)
        return web.json_response({"success": False, "message": str(exc)}, status=400)


async def handle_open_pdm_list_folders(request: web.Request) -> web.Response:
    _check_optional_api_key(request)
    fields, _ = await _parse_json_or_multipart(request)
    username = ""
    try:
        username, password = _resolve_credentials(request, fields)
        target, _, folder_url = _resolve_target(request, fields)
        keyword = str(fields.get("keyword") or "").strip().lower()
        only_folders = _parse_bool(fields.get("onlyFolders") if "onlyFolders" in fields else fields.get("only_folders"), False)

        def _run():
            client = WindchillPDMClient(target.base_url, username, password)
            raw_items = client.list_folder_items(target.container_oid, target.folder_oid)
            formatted = []
            for item in raw_items:
                is_folder = bool(item.get("is_folder"))
                name = str(item.get("name") or "")
                if only_folders and not is_folder:
                    continue
                if keyword and keyword not in name.lower():
                    continue
                oid = str(item.get("oid") or "")
                formatted.append({
                    "oid": oid,
                    "name": name,
                    "isFolder": is_folder,
                    "typeText": str(item.get("type_text") or ""),
                    "url": build_pdm_folder_url(target.base_url, target.container_oid, oid) if is_folder and oid else "",
                })
            return {
                "success": True,
                "folderUrl": folder_url,
                "containerOid": target.container_oid,
                "folderOid": target.folder_oid,
                "total": len(formatted),
                "items": formatted,
            }

        res = await asyncio.get_running_loop().run_in_executor(None, _run)
        _record_audit(request, "open_pdm.folders.list", "success", submitter=username)
        return web.json_response(res)
    except PdmError as exc:
        _record_audit(request, "open_pdm.folders.list", "failed", submitter=username)
        return web.json_response({"success": False, "message": str(exc)}, status=400)


async def handle_open_pdm_create_folder(request: web.Request) -> web.Response:
    _check_optional_api_key(request)
    fields, _ = await _parse_json_or_multipart(request)
    username = ""
    try:
        username, password = _resolve_credentials(request, fields)
        target, _, _ = _resolve_target(request, fields)
        folder_name = str(fields.get("folderName") or fields.get("folder_name") or "").strip()
        if not folder_name:
            order_no = str(fields.get("orderNo") or fields.get("order_no") or "").strip()
            hospital_name = str(fields.get("hospitalName") or fields.get("hospital_name") or "").strip()
            if order_no and hospital_name:
                folder_name = f"{order_no}{hospital_name}"
        if not folder_name:
            raise PdmError("请提供 folderName，或同时提供 orderNo 与 hospitalName")

        reuse_if_exists = _parse_bool(
            fields.get("reuseIfExists") if "reuseIfExists" in fields else fields.get("reuse_if_exists"),
            True,
        )

        def _run():
            client = WindchillPDMClient(target.base_url, username, password)
            existed = False
            existing_oid = client.find_subfolder(target.container_oid, target.folder_oid, folder_name)
            if existing_oid:
                if not reuse_if_exists:
                    raise PdmError(f"文件夹 [{folder_name}] 已存在 ({existing_oid})")
                folder_oid = existing_oid
                existed = True
            else:
                folder_oid = client.create_folder(target.container_oid, target.folder_oid, folder_name)
            return {
                "success": True,
                "folderOid": folder_oid,
                "folderName": folder_name,
                "folderExisted": existed,
                "folderUrl": build_pdm_folder_url(target.base_url, target.container_oid, folder_oid),
                "message": f"文件夹 [{folder_name}] {'已存在并复用' if existed else '创建成功'}",
            }

        res = await asyncio.get_running_loop().run_in_executor(None, _run)
        _record_audit(request, "open_pdm.folders.create", "success", submitter=username)
        return web.json_response(res)
    except PdmError as exc:
        _record_audit(request, "open_pdm.folders.create", "failed", submitter=username)
        return web.json_response({"success": False, "message": str(exc)}, status=400)


async def handle_open_pdm_create_document(request: web.Request) -> web.Response:
    _check_optional_api_key(request)
    fields, uploaded_file = await _parse_json_or_multipart(request)
    username = ""
    try:
        username, password = _resolve_credentials(request, fields)
        if not uploaded_file:
            raise PdmError("缺少上传文件（请使用 multipart/form-data 的 file 字段，或 JSON 的 fileBase64 + fileName）")

        # Support either full folderUrl or explicit containerOid + folderOid + pdmUrl
        if fields.get("containerOid") and fields.get("folderOid"):
            pdm_url = str(fields.get("pdmUrl") or fields.get("pdm_url") or DEFAULT_PDM_URL).strip()
            assert_allowed_pdm_url(pdm_url, request.app.get("pdm_allowed_hosts"))
            base_url = extract_windchill_base_url(pdm_url)
            container_oid = str(fields["containerOid"]).strip()
            folder_oid = str(fields["folderOid"]).strip()
        else:
            target, _, _ = _resolve_target(request, fields)
            base_url = target.base_url
            container_oid = target.container_oid
            folder_oid = target.folder_oid

        doc_name = str(fields.get("docName") or fields.get("doc_name") or "").strip() or None
        doc_type = str(fields.get("docType") or fields.get("doc_type") or DEFAULT_PDM_DOC_TYPE).strip()
        test_stage = str(fields.get("testStage") or fields.get("test_stage") or DEFAULT_PDM_TEST_STAGE).strip()
        product_category = str(
            fields.get("productCategory") or fields.get("product_category") or DEFAULT_PDM_PRODUCT_CATEGORY
        ).strip()
        change_type = str(fields.get("changeType") or fields.get("change_type") or DEFAULT_PDM_CHANGE_TYPE).strip()
        allow_duplicate_doc = _parse_bool(
            fields.get("allowDuplicateDoc") if "allowDuplicateDoc" in fields else fields.get("allow_duplicate_doc"),
            False,
        )
        filename, file_bytes = uploaded_file

        def _run():
            with tempfile.TemporaryDirectory(prefix="zbuild-pdm-doc-") as tmp_dir:
                tmp_path = Path(tmp_dir) / filename
                tmp_path.write_bytes(file_bytes)
                client = WindchillPDMClient(base_url, username, password)
                resolved_doc_name = (doc_name or tmp_path.stem).strip()
                if not allow_duplicate_doc:
                    existing_items = client.list_folder_items(container_oid, folder_oid)
                    dup_doc = next(
                        (
                            item for item in existing_items
                            if not item.get("is_folder")
                            and str(item.get("name") or "").strip() == resolved_doc_name
                        ),
                        None,
                    )
                    if dup_doc:
                        raise PdmError(
                            f"目标文件夹中已存在同名文档 [{resolved_doc_name}]，已阻止重复上传（如需强制上传请传 allowDuplicateDoc=true）"
                        )
                doc_res = client.create_test_order_document(
                    container_oid,
                    folder_oid,
                    tmp_path,
                    doc_name=doc_name,
                    doc_type=doc_type,
                    test_stage=test_stage,
                    product_category=product_category,
                    change_type=change_type,
                )
            folder_page = build_pdm_folder_url(base_url, container_oid, folder_oid)
            return {
                "success": True,
                "docOid": doc_res.get("docOid", ""),
                "docName": doc_res["docName"],
                "fileName": doc_res["fileName"],
                "folderOid": folder_oid,
                "folderUrl": folder_page,
                "message": f"文档 [{doc_res['docName']}] 创建成功",
            }

        res = await asyncio.get_running_loop().run_in_executor(None, _run)
        _record_audit(request, "open_pdm.documents.create", "success", submitter=username)
        return web.json_response(res)
    except PdmError as exc:
        _record_audit(request, "open_pdm.documents.create", "failed", submitter=username)
        return web.json_response({"success": False, "message": str(exc)}, status=400)


async def handle_open_pdm_preflight(request: web.Request) -> web.Response:
    """Strictly read-only preflight API before uploading an undeletable document to PDM."""
    _check_optional_api_key(request)
    fields, uploaded_file = await _parse_json_or_multipart(request)
    username = ""
    try:
        username, password = _resolve_credentials(request, fields)
        _, pdm_url, folder_url = _resolve_target(request, fields)

        order_no = str(fields.get("orderNo") or fields.get("order_no") or "").strip()
        hospital_name = str(fields.get("hospitalName") or fields.get("hospital_name") or "").strip()
        custom_folder_name = str(fields.get("folderName") or fields.get("folder_name") or "").strip()
        target_folder_oid = str(fields.get("targetFolderOid") or fields.get("target_folder_oid") or "").strip()
        doc_name = str(fields.get("docName") or fields.get("doc_name") or "").strip() or None
        if not custom_folder_name and (not order_no or not hospital_name):
            raise PdmError("请提供 orderNo 和 hospitalName（或提供自定义 folderName）")

        pdm_config = {
            "url": pdm_url,
            "folder_url": folder_url,
            "username": username,
            "password": password,
            "doc_type": str(fields.get("docType") or fields.get("doc_type") or DEFAULT_PDM_DOC_TYPE).strip(),
            "test_stage": str(fields.get("testStage") or fields.get("test_stage") or DEFAULT_PDM_TEST_STAGE).strip(),
            "product_category": str(
                fields.get("productCategory") or fields.get("product_category") or DEFAULT_PDM_PRODUCT_CATEGORY
            ).strip(),
            "change_type": str(fields.get("changeType") or fields.get("change_type") or DEFAULT_PDM_CHANGE_TYPE).strip(),
        }

        def _run():
            with tempfile.TemporaryDirectory(prefix="zbuild-pdm-preflight-") as tmp_dir:
                excel_path: Optional[Path] = None
                if uploaded_file:
                    filename, file_bytes = uploaded_file
                    excel_path = Path(tmp_dir) / filename
                    excel_path.write_bytes(file_bytes)
                return preflight_order_to_pdm(
                    pdm_config,
                    excel_path,
                    order_no,
                    hospital_name,
                    folder_name=custom_folder_name,
                    doc_name=doc_name,
                    target_folder_oid=target_folder_oid,
                )

        res = await asyncio.get_running_loop().run_in_executor(None, _run)
        _record_audit(request, "open_pdm.preflight", "success", submitter=username)
        return web.json_response(res)
    except PdmError as exc:
        _record_audit(request, "open_pdm.preflight", "failed", submitter=username)
        return web.json_response({"success": False, "message": str(exc)}, status=400)


async def handle_open_pdm_submit_order(request: web.Request) -> web.Response:
    """One-stop API: ensure order folder exists and upload (or auto-generate) 提测单 Excel."""
    _check_optional_api_key(request)
    fields, uploaded_file = await _parse_json_or_multipart(request)
    username = ""
    try:
        username, password = _resolve_credentials(request, fields)
        _, pdm_url, folder_url = _resolve_target(request, fields)

        order_no = str(fields.get("orderNo") or fields.get("order_no") or "").strip()
        hospital_name = str(fields.get("hospitalName") or fields.get("hospital_name") or "").strip()
        custom_folder_name = str(fields.get("folderName") or fields.get("folder_name") or "").strip()
        target_folder_oid = str(fields.get("targetFolderOid") or fields.get("target_folder_oid") or "").strip()
        allow_duplicate_doc = _parse_bool(
            fields.get("allowDuplicateDoc") if "allowDuplicateDoc" in fields else fields.get("allow_duplicate_doc"),
            False,
        )
        if not custom_folder_name and (not order_no or not hospital_name):
            raise PdmError("请提供 orderNo 和 hospitalName（或提供自定义 folderName 与上传文件）")

        order_notes = str(fields.get("orderNotes") or fields.get("order_notes") or "").strip()
        raw_projects = fields.get("projects")
        if isinstance(raw_projects, str) and raw_projects.strip():
            try:
                raw_projects = json.loads(raw_projects)
            except Exception:
                raw_projects = []
        projects = raw_projects if isinstance(raw_projects, list) else []

        doc_name = str(fields.get("docName") or fields.get("doc_name") or "").strip() or None
        pdm_config = {
            "url": pdm_url,
            "folder_url": folder_url,
            "username": username,
            "password": password,
            "doc_type": str(fields.get("docType") or fields.get("doc_type") or DEFAULT_PDM_DOC_TYPE).strip(),
            "test_stage": str(fields.get("testStage") or fields.get("test_stage") or DEFAULT_PDM_TEST_STAGE).strip(),
            "product_category": str(
                fields.get("productCategory") or fields.get("product_category") or DEFAULT_PDM_PRODUCT_CATEGORY
            ).strip(),
            "change_type": str(fields.get("changeType") or fields.get("change_type") or DEFAULT_PDM_CHANGE_TYPE).strip(),
        }

        def _run():
            with tempfile.TemporaryDirectory(prefix="zbuild-pdm-order-") as tmp_dir:
                generated_excel = False
                if uploaded_file:
                    filename, file_bytes = uploaded_file
                    excel_path = Path(tmp_dir) / filename
                    excel_path.write_bytes(file_bytes)
                else:
                    if not order_no or not hospital_name:
                        raise PdmError("未上传文件时，必须提供 orderNo 与 hospitalName 以自动生成标准提测单 Excel")
                    gen = create_order_directory(
                        order_dir_base=tmp_dir,
                        order_no=order_no,
                        hospital_name=hospital_name,
                        projects=projects,
                        order_notes=order_notes,
                    )
                    if not gen.get("success") or not gen.get("excel"):
                        raise PdmError(f"自动生成提测单 Excel 失败: {gen.get('message')}")
                    excel_path = Path(str(gen["excel"]))
                    generated_excel = True

                kwargs: Dict[str, Any] = {}
                if custom_folder_name:
                    kwargs["folder_name"] = custom_folder_name
                if doc_name:
                    kwargs["doc_name"] = doc_name
                if target_folder_oid:
                    kwargs["target_folder_oid"] = target_folder_oid
                if allow_duplicate_doc:
                    kwargs["allow_duplicate_doc"] = True
                res = submit_order_to_pdm(pdm_config, excel_path, order_no, hospital_name, **kwargs)

                res["generatedExcel"] = generated_excel
                return res

        res = await asyncio.get_running_loop().run_in_executor(None, _run)
        _record_audit(request, "open_pdm.submit_order", "success", submitter=username)
        return web.json_response(res)
    except PdmError as exc:
        _record_audit(request, "open_pdm.submit_order", "failed", submitter=username)
        return web.json_response({"success": False, "message": str(exc)}, status=400)


# ---------------------------------------------------------------------------
# OpenAPI Spec & Human-Readable Docs
# ---------------------------------------------------------------------------

def build_openapi_spec(server_origin: str) -> Dict[str, Any]:
    return {
        "openapi": "3.0.3",
        "info": {
            "title": "zbuild PDM Open API (Windchill)",
            "version": "1.0.0",
            "description": (
                "面向内部团队与其他系统开放的 Windchill PDM 提测单自动化接口。"
                "支持 HTTP Basic Auth 或请求体 username/password 认证（不复用服务端个人配置密码）。"
            ),
        },
        "servers": [{"url": server_origin}],
        "components": {
            "securitySchemes": {
                "basicAuth": {"type": "http", "scheme": "basic"},
                "apiKey": {"type": "apiKey", "in": "header", "name": "X-API-Key"},
            }
        },
        "paths": {
            "/api/open/pdm/test": {
                "post": {
                    "summary": "测试 PDM 账号认证与目标文件夹连通性",
                    "requestBody": {
                        "required": True,
                        "content": {
                            "application/json": {
                                "schema": {
                                    "type": "object",
                                    "properties": {
                                        "username": {"type": "string", "description": "PDM 账号（也可通过 Basic Auth 传入）"},
                                        "password": {"type": "string", "description": "PDM 密码（也可通过 Basic Auth 传入）"},
                                        "pdmUrl": {"type": "string", "default": DEFAULT_PDM_URL},
                                        "folderUrl": {"type": "string", "default": DEFAULT_PDM_FOLDER_URL},
                                    },
                                }
                            }
                        },
                    },
                    "responses": {"200": {"description": "连接成功返回目标文件夹标题与 OID"}},
                }
            },
            "/api/open/pdm/preflight": {
                "post": {
                    "summary": "只读预检（不上传、不建目录，检查同名目录/同名文档与表单下拉项合法性）",
                    "requestBody": {
                        "required": True,
                        "content": {
                            "application/json": {
                                "schema": {
                                    "type": "object",
                                    "required": ["orderNo", "hospitalName"],
                                    "properties": {
                                        "username": {"type": "string"},
                                        "password": {"type": "string"},
                                        "orderNo": {"type": "string", "example": "2026-2417"},
                                        "hospitalName": {"type": "string", "example": "宣城市中心医院"},
                                        "folderName": {"type": "string"},
                                        "docName": {"type": "string"},
                                        "targetFolderOid": {"type": "string"},
                                        "folderUrl": {"type": "string", "default": DEFAULT_PDM_FOLDER_URL},
                                        "testStage": {"type": "string", "default": DEFAULT_PDM_TEST_STAGE},
                                        "productCategory": {"type": "string", "default": DEFAULT_PDM_PRODUCT_CATEGORY},
                                        "changeType": {"type": "string", "default": DEFAULT_PDM_CHANGE_TYPE},
                                    },
                                }
                            }
                        },
                    },
                    "responses": {"200": {"description": "只读预检结果（含候选目录、已有文档与风险提醒）"}},
                }
            },
            "/api/open/pdm/folders/list": {
                "post": {
                    "summary": "列出 PDM 目标文件夹下的子文件夹/文档",
                    "requestBody": {
                        "required": True,
                        "content": {
                            "application/json": {
                                "schema": {
                                    "type": "object",
                                    "properties": {
                                        "username": {"type": "string"},
                                        "password": {"type": "string"},
                                        "pdmUrl": {"type": "string", "default": DEFAULT_PDM_URL},
                                        "folderUrl": {"type": "string", "default": DEFAULT_PDM_FOLDER_URL},
                                        "keyword": {"type": "string", "description": "按名称模糊过滤"},
                                        "onlyFolders": {"type": "boolean", "default": False},
                                    },
                                }
                            }
                        },
                    },
                    "responses": {"200": {"description": "文件夹列表"}},
                }
            },
            "/api/open/pdm/folders": {
                "post": {
                    "summary": "新建（或幂等复用）PDM 子文件夹",
                    "requestBody": {
                        "required": True,
                        "content": {
                            "application/json": {
                                "schema": {
                                    "type": "object",
                                    "properties": {
                                        "username": {"type": "string"},
                                        "password": {"type": "string"},
                                        "folderName": {"type": "string", "description": "文件夹名（可不填，改传 orderNo + hospitalName）"},
                                        "orderNo": {"type": "string", "example": "2026-2417"},
                                        "hospitalName": {"type": "string", "example": "宣城市中心医院"},
                                        "folderUrl": {"type": "string", "default": DEFAULT_PDM_FOLDER_URL},
                                        "reuseIfExists": {"type": "boolean", "default": True},
                                    },
                                }
                            }
                        },
                    },
                    "responses": {"200": {"description": "创建或复用后的 folderOid 与 folderUrl"}},
                }
            },
            "/api/open/pdm/documents": {
                "post": {
                    "summary": "上传文件并在指定 PDM 文件夹下创建文档",
                    "requestBody": {
                        "required": True,
                        "content": {
                            "multipart/form-data": {
                                "schema": {
                                    "type": "object",
                                    "required": ["file"],
                                    "properties": {
                                        "file": {"type": "string", "format": "binary"},
                                        "username": {"type": "string"},
                                        "password": {"type": "string"},
                                        "folderUrl": {"type": "string", "description": "目标订单文件夹完整 URL"},
                                        "containerOid": {"type": "string"},
                                        "folderOid": {"type": "string"},
                                        "docName": {"type": "string", "description": "留空默认取文件名（不含后缀）"},
                                        "docType": {"type": "string", "default": DEFAULT_PDM_DOC_TYPE},
                                        "testStage": {"type": "string", "default": DEFAULT_PDM_TEST_STAGE},
                                        "productCategory": {"type": "string", "default": DEFAULT_PDM_PRODUCT_CATEGORY},
                                        "changeType": {"type": "string", "default": DEFAULT_PDM_CHANGE_TYPE},
                                        "allowDuplicateDoc": {"type": "boolean", "default": False, "description": "默认 false：目标文件夹已有同名文档时阻止上传"},
                                    },
                                }
                            },
                            "application/json": {
                                "schema": {
                                    "type": "object",
                                    "required": ["fileBase64", "fileName"],
                                    "properties": {
                                        "fileBase64": {"type": "string"},
                                        "fileName": {"type": "string"},
                                        "username": {"type": "string"},
                                        "password": {"type": "string"},
                                        "folderUrl": {"type": "string"},
                                        "docName": {"type": "string"},
                                        "docType": {"type": "string", "default": DEFAULT_PDM_DOC_TYPE},
                                        "testStage": {"type": "string", "default": DEFAULT_PDM_TEST_STAGE},
                                        "productCategory": {"type": "string", "default": DEFAULT_PDM_PRODUCT_CATEGORY},
                                        "changeType": {"type": "string", "default": DEFAULT_PDM_CHANGE_TYPE},
                                        "allowDuplicateDoc": {"type": "boolean", "default": False, "description": "默认 false：目标文件夹已有同名文档时阻止上传"},
                                    },
                                }
                            },
                        },
                    },
                    "responses": {"200": {"description": "文档创建结果"}},
                }
            },
            "/api/open/pdm/submit-order": {
                "post": {
                    "summary": "一站式提交提测单（自动建/复用订单文件夹 + 上传或自动生成 Excel 提测单）",
                    "requestBody": {
                        "required": True,
                        "content": {
                            "multipart/form-data": {
                                "schema": {
                                    "type": "object",
                                    "required": ["orderNo", "hospitalName"],
                                    "properties": {
                                        "file": {"type": "string", "format": "binary", "description": "可选：自定义提测单文件；不传则按模板自动生成标准 Excel"},
                                        "username": {"type": "string"},
                                        "password": {"type": "string"},
                                        "orderNo": {"type": "string", "example": "2026-2417"},
                                        "hospitalName": {"type": "string", "example": "宣城市中心医院"},
                                        "folderName": {"type": "string", "description": "可选：自定义订单文件夹名"},
                                        "docName": {"type": "string", "description": "可选：自定义文档名称"},
                                        "targetFolderOid": {"type": "string", "description": "可选：从 /preflight 获取的已有订单文件夹 OID，用于显式复用"},
                                        "allowDuplicateDoc": {"type": "boolean", "default": False, "description": "默认 false：目标文件夹已有同名文档时阻止上传"},
                                        "orderNotes": {"type": "string", "description": "不传 file 时自动写入提测单 B12 更改内容"},
                                        "folderUrl": {"type": "string", "default": DEFAULT_PDM_FOLDER_URL},
                                        "testStage": {"type": "string", "default": DEFAULT_PDM_TEST_STAGE},
                                        "productCategory": {"type": "string", "default": DEFAULT_PDM_PRODUCT_CATEGORY},
                                        "changeType": {"type": "string", "default": DEFAULT_PDM_CHANGE_TYPE},
                                    },
                                }
                            },
                            "application/json": {
                                "schema": {
                                    "type": "object",
                                    "required": ["orderNo", "hospitalName"],
                                    "properties": {
                                        "username": {"type": "string"},
                                        "password": {"type": "string"},
                                        "orderNo": {"type": "string", "example": "2026-2417"},
                                        "hospitalName": {"type": "string", "example": "宣城市中心医院"},
                                        "folderName": {"type": "string", "description": "可选：自定义订单文件夹名"},
                                        "docName": {"type": "string", "description": "可选：自定义文档名称"},
                                        "targetFolderOid": {"type": "string", "description": "可选：从 /preflight 获取的已有订单文件夹 OID，用于显式复用"},
                                        "allowDuplicateDoc": {"type": "boolean", "default": False, "description": "默认 false：目标文件夹已有同名文档时阻止上传"},
                                        "orderNotes": {"type": "string", "example": "1、看板首页模版修改"},
                                        "fileBase64": {"type": "string", "description": "可选：自定义文件的 Base64"},
                                        "fileName": {"type": "string", "description": "配合 fileBase64 使用"},
                                        "folderUrl": {"type": "string", "default": DEFAULT_PDM_FOLDER_URL},
                                        "testStage": {"type": "string", "default": DEFAULT_PDM_TEST_STAGE},
                                        "productCategory": {"type": "string", "default": DEFAULT_PDM_PRODUCT_CATEGORY},
                                        "changeType": {"type": "string", "default": DEFAULT_PDM_CHANGE_TYPE},
                                    },
                                }
                            },
                        },
                    },
                    "responses": {"200": {"description": "包含 folderOid、folderUrl、docName、docOid"}},
                }
            },
        },
    }


async def handle_open_pdm_openapi(request: web.Request) -> web.Response:
    origin = f"{request.scheme}://{request.host}"
    return web.json_response(build_openapi_spec(origin))


async def handle_open_pdm_docs(request: web.Request) -> web.Response:
    origin = f"{request.scheme}://{request.host}"
    html = f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>zbuild PDM Open API 文档</title>
  <style>
    body {{ font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, "PingFang SC", "Microsoft YaHei", sans-serif; background: #f8fafc; color: #0f172a; margin: 0; padding: 32px 20px; line-height: 1.6; }}
    .wrap {{ max-width: 960px; margin: 0 auto; }}
    .card {{ background: #fff; border: 1px solid #e2e8f0; border-radius: 14px; padding: 22px 24px; margin-bottom: 18px; box-shadow: 0 1px 2px rgba(15,23,42,.04); }}
    h1 {{ margin: 0 0 8px; font-size: 24px; }}
    h2 {{ margin: 0 0 10px; font-size: 16px; display: flex; align-items: center; gap: 8px; }}
    .badge {{ display: inline-block; padding: 2px 8px; border-radius: 6px; font-size: 12px; font-weight: 700; font-family: ui-monospace, Consolas, monospace; }}
    .post {{ background: #eef2ff; color: #4338ca; border: 1px solid #c7d2fe; }}
    .get {{ background: #ecfdf5; color: #047857; border: 1px solid #a7f3d0; }}
    code {{ background: #f1f5f9; padding: 2px 6px; border-radius: 4px; font-family: ui-monospace, Consolas, monospace; font-size: 13px; }}
    pre {{ background: #0f172a; color: #e2e8f0; padding: 14px 16px; border-radius: 10px; overflow-x: auto; font-size: 12.5px; line-height: 1.55; margin: 10px 0 0; }}
    pre code {{ background: transparent; padding: 0; color: inherit; }}
    .muted {{ color: #64748b; font-size: 13px; }}
    a {{ color: #4f46e5; text-decoration: none; }}
    a:hover {{ text-decoration: underline; }}
    table {{ width: 100%; border-collapse: collapse; font-size: 13px; margin-top: 8px; }}
    th, td {{ text-align: left; padding: 8px 10px; border-bottom: 1px solid #e2e8f0; }}
    th {{ background: #f8fafc; color: #475569; }}
  </style>
</head>
<body>
  <div class="wrap">
    <div class="card">
      <h1>zbuild PDM Open API</h1>
      <p class="muted">提供给内部其他系统 / 脚本直接调用 Windchill PDM 能力（查目录、建订单文件夹、上传提测单文档）。OpenAPI 3.0 描述文件：<a href="{origin}/api/open/pdm/openapi.json" target="_blank"><code>{origin}/api/open/pdm/openapi.json</code></a>（可直接导入 Apifox / Postman）。</p>
      <table>
        <thead><tr><th>认证方式</th><th>说明</th></tr></thead>
        <tbody>
          <tr><td><code>Authorization: Basic ...</code> 或请求体 <code>username</code> / <code>password</code></td><td>每次请求传入调用方自己的 Windchill PDM 账号密码（接口无状态，不会读取 zbuild 页面中保存的个人密码）。</td></tr>
          <tr><td><code>X-API-Key</code>（可选）</td><td>仅当服务端设置了环境变量 <code>ZBUILD_PDM_API_KEY</code> 时需要传入。</td></tr>
        </tbody>
      </table>
    </div>

    <div class="card">
      <h2><span class="badge post">POST</span> <code>/api/open/pdm/preflight</code> 只读预检（强烈建议提交前调用）</h2>
      <p class="muted"><strong>100% 只读</strong>（不建目录、不传文件）：校验账号、检查同订单号已有文件夹（兼容带 <code>-</code> / 空格变体）、列出目标目录内已有文档与重名风险，并在线核对文档类型与业务下拉框选项。由于 PDM 文件上传后无法删除，建议自动化脚本先调 <code>/preflight</code> 确认 <code>canSubmit=true</code> 再调用 <code>/submit-order</code>。</p>
      <pre><code>curl -X POST "{origin}/api/open/pdm/preflight" \\
  -u "你的PDM账号:你的PDM密码" \\
  -H "Content-Type: application/json" \\
  -d '{{"orderNo":"2026-2417","hospitalName":"宣城市中心医院"}}'</code></pre>
    </div>

    <div class="card">
      <h2><span class="badge post">POST</span> <code>/api/open/pdm/submit-order</code> 一站式提交提测单（推荐）</h2>
      <p class="muted">自动在目标目录（默认「2026年提测单」，可通过 <code>folderUrl</code> 覆盖）下查找或新建订单文件夹，并上传提测单文档。内置防重保护：目标文件夹已存在同名文档时默认返回 400 拦截（确需强传请传 <code>allowDuplicateDoc=true</code>）；若同订单号存在多个候选文件夹，请先调 <code>/preflight</code> 后传 <code>targetFolderOid</code> 指定复用。支持 3 种模式：① multipart 上传文件；② JSON 传 <code>fileBase64</code>；③ 不传文件，仅传 <code>orderNo + hospitalName + orderNotes</code> 自动按标准模板生成 Excel 并提交。</p>
      <pre><code># 方式 1：multipart 上传本地 Excel 提测单
curl -X POST "{origin}/api/open/pdm/submit-order" \\
  -u "你的PDM账号:你的PDM密码" \\
  -F "orderNo=2026-2417" \\
  -F "hospitalName=宣城市中心医院" \\
  -F "file=@2026-2417-宣城市中心医院医院提测单.xlsx"

# 方式 2：纯 JSON（不传文件，服务端自动套标准模板生成 Excel 并提交）
curl -X POST "{origin}/api/open/pdm/submit-order" \\
  -u "你的PDM账号:你的PDM密码" \\
  -H "Content-Type: application/json" \\
  -d '{{"orderNo":"2026-2417","hospitalName":"宣城市中心医院","orderNotes":"1、看板首页模版修改"}}'</code></pre>
    </div>

    <div class="card">
      <h2><span class="badge post">POST</span> <code>/api/open/pdm/folders</code> 创建 / 复用订单文件夹</h2>
      <pre><code>curl -X POST "{origin}/api/open/pdm/folders" \\
  -u "你的PDM账号:你的PDM密码" \\
  -H "Content-Type: application/json" \\
  -d '{{"orderNo":"2026-2417","hospitalName":"宣城市中心医院","reuseIfExists":true}}'</code></pre>
    </div>

    <div class="card">
      <h2><span class="badge post">POST</span> <code>/api/open/pdm/documents</code> 向指定文件夹上传文件创建文档</h2>
      <pre><code>curl -X POST "{origin}/api/open/pdm/documents" \\
  -u "你的PDM账号:你的PDM密码" \\
  -F "folderUrl=http://yarwardpdm.com.cn:8080/Windchill/app/#ptc1/tcomp/infoPage?ContainerOid=OR%3Awt.pdmlink.PDMLinkProduct%3A40252576&amp;oid=OR%3Awt.folder.SubFolder%3A177680081&amp;u8=1" \\
  -F "file=@提测单.xlsx"</code></pre>
    </div>

    <div class="card">
      <h2><span class="badge post">POST</span> <code>/api/open/pdm/folders/list</code> 查询目录内容 &amp; <code>/api/open/pdm/test</code> 连接测试</h2>
      <pre><code>curl -X POST "{origin}/api/open/pdm/folders/list" \\
  -u "你的PDM账号:你的PDM密码" \\
  -H "Content-Type: application/json" \\
  -d '{{"keyword":"2026-2417","onlyFolders":true}}'

curl -X POST "{origin}/api/open/pdm/test" \\
  -u "你的PDM账号:你的PDM密码" \\
  -H "Content-Type: application/json" \\
  -d '{{}}'</code></pre>
    </div>
  </div>
</body>
</html>"""
    return web.Response(text=html, content_type="text/html", charset="utf-8")


def register_pdm_open_api_routes(app: web.Application) -> None:
    app.router.add_get("/api/open/pdm/docs", handle_open_pdm_docs)
    app.router.add_get("/api/open/pdm/openapi.json", handle_open_pdm_openapi)
    app.router.add_post("/api/open/pdm/test", handle_open_pdm_test)
    app.router.add_post("/api/open/pdm/preflight", handle_open_pdm_preflight)
    app.router.add_post("/api/open/pdm/folders/list", handle_open_pdm_list_folders)
    app.router.add_post("/api/open/pdm/folders", handle_open_pdm_create_folder)
    app.router.add_post("/api/open/pdm/documents", handle_open_pdm_create_document)
    app.router.add_post("/api/open/pdm/submit-order", handle_open_pdm_submit_order)
