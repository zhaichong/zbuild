# -*- coding: utf-8 -*-
"""PTC Windchill PDM HTTP client for creating order folders and uploading 提测单 documents."""

from __future__ import annotations

import base64
import html as html_lib
import http.cookiejar
import json
import logging
import mimetypes
import random
import re
import urllib.error
import urllib.parse
import urllib.request
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

DEFAULT_PDM_URL = "http://yarwardpdm.com.cn:8080/Windchill/app/#ptc1/homepage"
DEFAULT_PDM_FOLDER_URL = (
    "http://yarwardpdm.com.cn:8080/Windchill/app/#ptc1/tcomp/infoPage"
    "?ContainerOid=OR%3Awt.pdmlink.PDMLinkProduct%3A40252576"
    "&oid=OR%3Awt.folder.SubFolder%3A177680081&u8=1"
)
DEFAULT_PDM_DOC_TYPE = "wt.doc.WTDocument|cn.com.ticedan"
DEFAULT_PDM_TEST_STAGE = "特殊订单"
DEFAULT_PDM_PRODUCT_CATEGORY = "智慧病房"
DEFAULT_PDM_CHANGE_TYPE = "计算机软件更改"

_FOLDER_PROCESSOR = "com.ptc.windchill.enterprise.folder.forms.CreateFolderFormProcessor"
_DOC_PROCESSOR = "com.ptc.windchill.enterprise.doc.forms.CreateDocFormProcessor"
_FOLDER_TABLE_ID = "table__folderbrowser_PDM_TABLE"


class PdmError(RuntimeError):
    """Raised when a Windchill PDM operation fails."""


@dataclass(frozen=True)
class PdmFolderTarget:
    """Parsed Windchill base URL, product ContainerOid, and parent folder OID."""

    base_url: str
    container_oid: str
    folder_oid: str


def extract_windchill_base_url(url: str) -> str:
    """Normalize any Windchill URL to its web-app base URL (e.g. http://host:8080/Windchill)."""
    raw = str(url or "").strip()
    if not raw:
        raise PdmError("PDM 地址不能为空")
    parsed = urllib.parse.urlparse(raw)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise PdmError(f"无效的 PDM URL: {raw}")

    path = parsed.path or ""
    # Strip trailing /app, /ptc1, /servlet, /netmarkets segments while preserving context path (/Windchill)
    m = re.match(r"^(/.*?)(?:/(?:app|ptc1|servlet|netmarkets)(?:/.*)?)$", path)
    if m and m.group(1):
        context_path = m.group(1).rstrip("/")
    else:
        trimmed = path.rstrip("/")
        context_path = trimmed if trimmed else "/Windchill"
    return f"{parsed.scheme}://{parsed.netloc}{context_path}"


def parse_pdm_folder_url(folder_url: str, base_url: str = "") -> PdmFolderTarget:
    """Parse ContainerOid and SubFolder oid from a Windchill folder URL (supports #ptc1/... hash URLs)."""
    raw = str(folder_url or "").strip()
    if not raw:
        raise PdmError("未配置 PDM 提测单目标文件夹 URL")

    parsed = urllib.parse.urlparse(raw)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise PdmError(f"无效的 PDM 文件夹 URL: {raw}")

    resolved_base = extract_windchill_base_url(base_url) if str(base_url or "").strip() else extract_windchill_base_url(raw)

    # Windchill SPA places query params after fragment: #ptc1/tcomp/infoPage?ContainerOid=...&oid=...
    query_sources = []
    if parsed.fragment and "?" in parsed.fragment:
        query_sources.append(parsed.fragment.split("?", 1)[1])
    if parsed.query:
        query_sources.append(parsed.query)

    params: Dict[str, str] = {}
    for qs in query_sources:
        for k, vals in urllib.parse.parse_qs(qs, keep_blank_values=True).items():
            if vals:
                params[k] = urllib.parse.unquote(vals[0])

    container_oid = (params.get("ContainerOid") or params.get("containerOid") or "").strip()
    folder_oid = (params.get("oid") or params.get("OID") or "").strip()

    if not container_oid or not folder_oid:
        raise PdmError(
            "无法从 PDM 文件夹 URL 解析 ContainerOid 或 oid，请粘贴 Windchill 文件夹页面的完整地址"
        )

    return PdmFolderTarget(
        base_url=resolved_base,
        container_oid=container_oid,
        folder_oid=folder_oid,
    )


def build_pdm_folder_url(base_url: str, container_oid: str, folder_oid: str) -> str:
    """Build a direct browser-openable Windchill folder URL."""
    qs = urllib.parse.urlencode({
        "ContainerOid": container_oid,
        "oid": folder_oid,
        "u8": "1",
    })
    return f"{base_url.rstrip('/')}/app/#ptc1/tcomp/infoPage?{qs}"


def _parse_html_inputs(fragment: str, *, include_disabled: bool = False) -> List[Tuple[str, str]]:
    """Extract (name, value) pairs from HTML <input> tags (including JS-escaped HTML fragments)."""
    unesc = fragment.replace(r'\"', '"').replace(r"\/", "/")
    pairs: List[Tuple[str, str]] = []
    for tag in re.findall(r"<input\b[^>]*>", unesc, re.IGNORECASE | re.DOTALL):
        is_disabled = bool(re.search(r'\bdisabled(?:\s*=\s*(?:["\']?(?:true|disabled)["\']?))?(?=[\s/>])', tag, re.IGNORECASE))
        if is_disabled and not include_disabled:
            continue

        type_m = re.search(r'\btype\s*=\s*["\']?([^"\'\s>]+)', tag, re.IGNORECASE)
        inp_type = (type_m.group(1) if type_m else "text").lower()
        if inp_type in ("button", "submit", "reset", "image", "file"):
            continue
        if inp_type in ("checkbox", "radio"):
            if not re.search(r"\bchecked\b", tag, re.IGNORECASE):
                continue

        name_m = re.search(r'\bname\s*=\s*(?:"([^"]*)"|\'([^\']*)\')', tag, re.IGNORECASE)
        if not name_m:
            continue
        name = html_lib.unescape(name_m.group(1) if name_m.group(1) is not None else name_m.group(2))
        if not name:
            continue

        val_m = re.search(r'\bvalue\s*=\s*(?:"([^"]*)"|\'([^\']*)\')', tag, re.IGNORECASE)
        if val_m:
            value = html_lib.unescape(val_m.group(1) if val_m.group(1) is not None else val_m.group(2))
        else:
            value = "on" if inp_type == "checkbox" else ""
        pairs.append((name, value))
    return pairs


def _parse_html_selects(fragment: str) -> Dict[str, Dict[str, Any]]:
    """Parse <select> elements into {id_or_name: {id, name, selected, options}}."""
    unesc = fragment.replace(r'\"', '"').replace(r"\/", "/")
    result: Dict[str, Dict[str, Any]] = {}
    for m in re.finditer(r"<select\b([^>]*)>(.*?)</select>", unesc, re.IGNORECASE | re.DOTALL):
        attrs, body = m.group(1), m.group(2)
        id_m = re.search(r'\bid\s*=\s*(?:"([^"]*)"|\'([^\']*)\')', attrs, re.IGNORECASE)
        name_m = re.search(r'\bname\s*=\s*(?:"([^"]*)"|\'([^\']*)\')', attrs, re.IGNORECASE)
        sel_id = (id_m.group(1) if id_m and id_m.group(1) is not None else (id_m.group(2) if id_m else "")) or ""
        sel_name = (name_m.group(1) if name_m and name_m.group(1) is not None else (name_m.group(2) if name_m else "")) or ""
        if not sel_name:
            continue

        options: List[Tuple[str, str]] = []
        selected_val = ""
        for om in re.finditer(r"<option\b([^>]*)>(.*?)</option>", body, re.IGNORECASE | re.DOTALL):
            o_attrs, o_label = om.group(1), html_lib.unescape(re.sub(r"<[^>]+>", "", om.group(2))).strip()
            ov_m = re.search(r'\bvalue\s*=\s*(?:"([^"]*)"|\'([^\']*)\')', o_attrs, re.IGNORECASE)
            ov = html_lib.unescape(ov_m.group(1) if ov_m and ov_m.group(1) is not None else (ov_m.group(2) if ov_m else ""))
            options.append((ov, o_label))
            if re.search(r"\bselected\b", o_attrs, re.IGNORECASE):
                selected_val = ov

        entry = {
            "id": sel_id,
            "name": sel_name,
            "selected": selected_val,
            "options": options,
        }
        if sel_id:
            result[sel_id] = entry
        result[sel_name] = entry
    return result


def _parse_form_action(page_html: str) -> str:
    """Extract mainform action URL from a Windchill page."""
    m = re.search(r'<form\b[^>]*\bname\s*=\s*["\']mainform["\'][^>]*>', page_html, re.IGNORECASE)
    if not m:
        m = re.search(r"<form\b[^>]*>", page_html, re.IGNORECASE)
    if not m:
        raise PdmError("Windchill 页面缺少 mainform 表单")
    act_m = re.search(r'\baction\s*=\s*(?:"([^"]*)"|\'([^\']*)\')', m.group(0), re.IGNORECASE)
    if not act_m:
        raise PdmError("Windchill mainform 缺少 action 属性")
    return html_lib.unescape(act_m.group(1) if act_m.group(1) is not None else act_m.group(2))


def _merge_url_params(action_url: str, page_query_params: Dict[str, str]) -> str:
    """Mirror PTC.wizard.setURLForSubmit: append page query params (except CSRF_NONCE/soid) to form action."""
    parsed = urllib.parse.urlparse(action_url)
    existing = urllib.parse.parse_qsl(parsed.query, keep_blank_values=True)
    existing_keys = {k for k, _ in existing}
    merged = list(existing)
    for k, v in page_query_params.items():
        if k in ("CSRF_NONCE", "soid"):
            continue
        if k not in existing_keys:
            merged.append((k, v))
            existing_keys.add(k)
    new_query = urllib.parse.urlencode(merged)
    return urllib.parse.urlunparse(parsed._replace(query=new_query))


def _encode_multipart(
    fields: List[Tuple[str, str]],
    files: List[Tuple[str, str, bytes, str]],
) -> Tuple[bytes, str]:
    """Build a multipart/form-data request body without external dependencies."""
    boundary = f"----zbuildPDM{uuid.uuid4().hex}"
    chunks: List[bytes] = []
    for name, value in fields:
        chunks.append(f"--{boundary}\r\n".encode("utf-8"))
        chunks.append(f'Content-Disposition: form-data; name="{name}"\r\n\r\n'.encode("utf-8"))
        chunks.append(str(value).encode("utf-8"))
        chunks.append(b"\r\n")

    for field_name, filename, content, content_type in files:
        safe_filename = filename.replace('"', "_")
        chunks.append(f"--{boundary}\r\n".encode("utf-8"))
        chunks.append(
            f'Content-Disposition: form-data; name="{field_name}"; filename="{safe_filename}"\r\n'.encode("utf-8")
        )
        chunks.append(f"Content-Type: {content_type}\r\n\r\n".encode("utf-8"))
        chunks.append(content)
        chunks.append(b"\r\n")

    chunks.append(f"--{boundary}--\r\n".encode("utf-8"))
    return b"".join(chunks), f"multipart/form-data; boundary={boundary}"


def _extract_windchill_error(response_text: str) -> Optional[str]:
    """Inspect a Windchill ptc1/action response for error/failure messages."""
    text = response_text or ""
    # Windchill JCA wizard returns JS calling setFormStatus / addErrorMessage / showMessageDialog / status:"FAILURE"
    status_fail = bool(re.search(r'"status"\s*:\s*"?(?:FAILURE|FAILED|ERROR)"?', text, re.IGNORECASE))
    if not status_fail and "status = \"FAILURE\"" in text:
        status_fail = True

    patterns = [
        r'addErrorMessage\s*\(\s*["\']([^"\']+)["\']',
        r'"message"\s*:\s*"([^"]+)"',
        r'"exceptionMessage"\s*:\s*"([^"]+)"',
        r'PTC\.messaging\.showInlineMessage\([^,]+,\s*["\']error["\']\s*,\s*["\']([^"\']+)["\']',
        r'alert\s*\(\s*["\']([^"\']*(?:失败|错误|异常|已存在|重复|必填|拒绝|不允许|Error|Exception|cannot|already exists)[^"\']*)["\']\s*\)',
    ]
    for pat in patterns:
        m = re.search(pat, text, re.IGNORECASE)
        if m:
            msg = m.group(1)
            try:
                msg = json.loads(f'"{msg}"')
            except Exception:
                msg = html_lib.unescape(msg)
            msg = msg.strip()
            if msg and (status_fail or any(k in msg for k in ("失败", "错误", "异常", "已存在", "必填", "Error", "Exception", "already exists"))):
                return msg

    if "<title>Windchill  错误</title>" in text or "General purpose Windchill error" in text:
        m = re.search(r"<p[^>]*>(.*?)</p>", text, re.IGNORECASE | re.DOTALL)
        detail = re.sub(r"<[^>]+>", "", m.group(1)).strip() if m else "Windchill 服务器返回错误页面"
        return detail or "Windchill 服务器返回错误页面"

    if status_fail:
        return "Windchill 表单提交返回失败状态"
    return None


def _parse_cache_descriptor_response(raw: str) -> Dict[str, Any]:
    """Parse Windchill GetCacheDescriptorServlet pseudo-JSON (single-quoted JS object)."""
    text = (raw or "").strip()
    if not text:
        raise PdmError("Windchill GetCacheDescriptorServlet 返回空响应")
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        # Windchill returns JS literal with single quotes: {'uploadUrl':'...', 'masterUrl':'...', 'cacheDescriptors':['...']}
        import ast
        try:
            data = ast.literal_eval(text)
            if isinstance(data, dict):
                return data
        except Exception as e:
            raise PdmError(f"解析 Windchill 缓存描述符失败: {e}") from e
    raise PdmError("Windchill 缓存描述符格式异常")


class WindchillPDMClient:
    """Pure-HTTP Windchill client supporting Basic Auth, CSRF nonce, folder CRUD, and document upload."""

    def __init__(
        self,
        base_url: str,
        username: str,
        password: str,
        timeout: int = 30,
        opener: Optional[urllib.request.OpenerDirector] = None,
    ) -> None:
        self.base_url = extract_windchill_base_url(base_url)
        self.username = str(username or "").strip()
        self.password = str(password or "")
        self.timeout = timeout
        if not self.username or not self.password:
            raise PdmError("PDM 账号和密码不能为空")

        token = base64.b64encode(f"{self.username}:{self.password}".encode("utf-8")).decode("ascii")
        self._auth_header = f"Basic {token}"
        self._cookie_jar = http.cookiejar.CookieJar()
        self._opener = opener or urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(self._cookie_jar)
        )
        self._session_warmed = False

    def _request(
        self,
        url_or_path: str,
        *,
        data: Optional[bytes] = None,
        headers: Optional[Dict[str, str]] = None,
        method: Optional[str] = None,
    ) -> Tuple[int, str]:
        if url_or_path.startswith("http://") or url_or_path.startswith("https://"):
            full_url = url_or_path
        else:
            full_url = f"{self.base_url}/{url_or_path.lstrip('/')}"

        req_headers = {
            "Authorization": self._auth_header,
            "Accept-Language": "zh-CN,zh;q=0.9",
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) zbuild-pdm/1.0",
        }
        if headers:
            req_headers.update(headers)

        req = urllib.request.Request(full_url, data=data, headers=req_headers, method=method)
        try:
            with self._opener.open(req, timeout=self.timeout) as resp:
                body = resp.read().decode("utf-8", errors="replace")
                return getattr(resp, "status", 200), body
        except urllib.error.HTTPError as exc:
            err_body = ""
            try:
                err_body = exc.read().decode("utf-8", errors="replace") if exc.fp else ""
            except Exception:
                pass
            if exc.code == 401:
                raise PdmError("PDM 认证失败（401），请检查 PDM 账号和密码") from exc
            if exc.code == 403:
                raise PdmError("PDM 权限不足（403），当前账号无权访问目标文件夹或创建内容") from exc
            raise PdmError(f"PDM 请求失败 (HTTP {exc.code}): {full_url} {err_body[:240]}") from exc
        except urllib.error.URLError as exc:
            raise PdmError(f"无法连接 PDM 服务器 ({self.base_url}): {exc.reason}") from exc

    def _ensure_session(self) -> None:
        if self._session_warmed:
            return
        self._request("/app/")
        self._session_warmed = True

    def test_connection(self, container_oid: str, folder_oid: str) -> Dict[str, Any]:
        """Verify PDM authentication and inspect the configured target parent folder (read-only)."""
        self._ensure_session()
        qs = urllib.parse.urlencode({
            "ContainerOid": container_oid,
            "oid": folder_oid,
            "u8": "1",
        })
        _, page_html = self._request(f"/ptc1/tcomp/infoPage?{qs}")
        err = _extract_windchill_error(page_html)
        if err:
            raise PdmError(err)

        title = ""
        m = re.search(r"PTC\.navigation\.setPageTitle\(['\"]([^'\"]+)['\"]\)", page_html)
        if m:
            raw_title = m.group(1)
            try:
                title = bytes(raw_title, "utf-8").decode("unicode_escape")
            except Exception:
                title = raw_title

        return {
            "success": True,
            "title": title or folder_oid,
            "baseUrl": self.base_url,
            "containerOid": container_oid,
            "folderOid": folder_oid,
            "message": f"PDM 连接成功：{title or folder_oid}",
        }

    def list_folder_items(self, container_oid: str, folder_oid: str) -> List[Dict[str, Any]]:
        """List folders and documents inside a Windchill folder via folderbrowser_table + ptc1/ds."""
        self._ensure_session()
        qs = urllib.parse.urlencode({
            "ContainerOid": container_oid,
            "oid": folder_oid,
            "u8": "1",
        })
        _, tbl_html = self._request(f"/ptc1/comp/folderbrowser_table?{qs}")
        chunk_m = re.search(r"PTC\.ExtJSONTableConfig\.chunk\s*=\s*(\{[^}]+\})", tbl_html)
        if not chunk_m:
            return []
        chunk = json.loads(chunk_m.group(1))
        chunk_id = chunk.get("id")
        if not chunk_id:
            return []

        items: List[Dict[str, Any]] = []
        seen_oids = set()
        for _ in range(40):
            _, ds_text = self._request(f"/ptc1/ds?ids={urllib.parse.quote(str(chunk_id))}&jsonSupport=true")
            ds_text = ds_text.strip()
            if not ds_text:
                break
            try:
                payload = json.loads(ds_text)
            except json.JSONDecodeError:
                break
            chunk_list = payload if isinstance(payload, list) else [payload]
            completed = False
            for part in chunk_list:
                if not isinstance(part, dict):
                    continue
                for row in part.get("data") or []:
                    if not isinstance(row, dict):
                        continue
                    oid = str(row.get("oid") or "").strip()
                    if not oid or oid in seen_oids:
                        continue
                    seen_oids.add(oid)
                    name_field = row.get("name")
                    if isinstance(name_field, dict):
                        name = str(
                            name_field.get("label")
                            or name_field.get("comparable")
                            or name_field.get("tooltip")
                            or ""
                        ).strip()
                    else:
                        name = str(name_field or "").strip()
                    type_gui = (row.get("type_icon") or {}).get("gui") or {}
                    type_text = str(type_gui.get("text") or type_gui.get("comparable") or "").strip()
                    is_folder = "wt.folder.SubFolder" in oid or type_text == "文件夹"
                    items.append({
                        "oid": oid,
                        "name": name,
                        "is_folder": is_folder,
                        "type_text": type_text,
                    })
                if part.get("transmissionState") == "COMPLETED":
                    completed = True
            if completed:
                break
        return items

    def find_subfolder(self, container_oid: str, parent_oid: str, folder_name: str) -> Optional[str]:
        """Find an existing subfolder by exact name (returns its OR:wt.folder.SubFolder:... OID)."""
        target = folder_name.strip()
        for item in self.list_folder_items(container_oid, parent_oid):
            if item.get("is_folder") and item.get("name", "").strip() == target:
                return str(item["oid"])
        return None

    def create_folder(self, container_oid: str, parent_oid: str, folder_name: str) -> str:
        """Create a new subfolder under parent_oid and return its SubFolder OID."""
        self._ensure_session()
        clean_name = folder_name.strip()
        if not clean_name:
            raise PdmError("PDM 文件夹名称不能为空")

        page_params = {
            "ContainerOid": container_oid,
            "u8": "1",
            "wizardActionClass": _FOLDER_PROCESSOR,
            "wizardActionMethod": "execute",
            "tableID": _FOLDER_TABLE_ID,
            "actionName": "create",
            "portlet": "poppedup",
            "context": f"comp$folderbrowser_table${parent_oid}$",
            "oid": parent_oid,
        }
        _, page_html = self._request(f"/ptc1/folder/create?{urllib.parse.urlencode(page_params)}")
        err = _extract_windchill_error(page_html)
        if err:
            raise PdmError(f"打开 PDM 新建文件夹表单失败: {err}")

        action_url = _merge_url_params(_parse_form_action(page_html), page_params)
        fields = _parse_html_inputs(page_html, include_disabled=False)

        # Enable wizard-specific fields as PTC.wizard.enableWizardSpecificFields() does
        unesc = page_html.replace(r'\"', '"')
        name_field_m = re.search(r'name="([^"]*___name_col_name___textbox)"', unesc)
        if not name_field_m:
            raise PdmError("未在 PDM 新建文件夹表单中找到名称字段")
        name_field = name_field_m.group(1)

        post_pairs: List[Tuple[str, str]] = []
        seen_single = set()
        for k, v in fields:
            if k == "dialogButton":
                if k in seen_single:
                    continue
                seen_single.add(k)
                post_pairs.append((k, "okButton"))
            elif k == name_field:
                post_pairs.append((k, clean_name))
                seen_single.add(name_field)
            else:
                post_pairs.append((k, v))

        if name_field not in seen_single:
            post_pairs.append((name_field, clean_name))
        if "dialogButton" not in seen_single:
            post_pairs.append(("dialogButton", "okButton"))

        post_pairs.extend([
            ("wizardActionClass", _FOLDER_PROCESSOR),
            ("wizardActionMethod", "execute"),
            ("FormProcessorDelegate", "com.ptc.core.components.forms.NamePropertyProcessor"),
        ])

        _, resp_html = self._request(
            action_url,
            data=urllib.parse.urlencode(post_pairs).encode("utf-8"),
            headers={"Content-Type": "application/x-www-form-urlencoded; charset=UTF-8"},
        )
        err = _extract_windchill_error(resp_html)
        if err:
            raise PdmError(f"PDM 新建文件夹 [{clean_name}] 失败: {err}")

        # Try extracting the newly created SubFolder OID from the wizard response first
        created_oids = [
            oid for oid in re.findall(r"OR:wt\.folder\.SubFolder:\d+", resp_html)
            if oid != parent_oid
        ]
        if created_oids:
            return created_oids[0]

        # Authoritative fallback: verify folder exists in parent folder listing and fetch its OID
        found_oid = self.find_subfolder(container_oid, parent_oid, clean_name)
        if found_oid:
            return found_oid
        raise PdmError(f"PDM 新建文件夹 [{clean_name}] 已提交但未能在目标目录中检索到该文件夹")

    def upload_file_to_cache(self, file_path: Path) -> str:
        """Upload a local file to Windchill's cache vault and return its cachedContentDescriptor."""
        self._ensure_session()
        file_path = Path(file_path)
        if not file_path.is_file():
            raise PdmError(f"待上传的提测单文件不存在: {file_path}")

        filename = file_path.name
        file_bytes = file_path.read_bytes()
        content_type = mimetypes.guess_type(filename)[0] or "application/octet-stream"

        desc_qs = urllib.parse.urlencode({
            "fileCount": "1",
            "contentIdentities": str(len(filename)),
            "random": f"{random.random():.16f}",
        })
        _, raw_desc = self._request(f"/servlet/GetCacheDescriptorServlet?{desc_qs}")
        desc_data = _parse_cache_descriptor_response(raw_desc)
        upload_url = str(desc_data.get("uploadUrl") or "").strip()
        master_url = str(desc_data.get("masterUrl") or "").strip()
        descriptors = desc_data.get("cacheDescriptors") or []
        if not upload_url or not master_url or not descriptors:
            raise PdmError(f"Windchill 缓存上传描述符不完整: {desc_data}")

        descriptor_str = descriptors[0] if isinstance(descriptors, list) else str(descriptors)

        body, multipart_ct = _encode_multipart(
            fields=[
                ("Master_URL", urllib.parse.quote(master_url, safe=":/?&=%")),
                ("CacheDescriptor_array", urllib.parse.quote(str(descriptor_str), safe=":,")),
            ],
            files=[
                ("primaryFilepathInput", filename, file_bytes, content_type),
            ],
        )
        _, upload_resp = self._request(
            upload_url,
            data=body,
            headers={"Content-Type": multipart_ct},
        )

        # Decode HTML-encoded response as ptc.jquery.fileupload.js finishFileUpload() does
        decoded = html_lib.unescape(upload_resp)
        resp_inputs = _parse_html_inputs(decoded, include_disabled=True)

        for name, val in resp_inputs:
            if name == "uploadFeedback" and val.strip():
                raise PdmError(f"Windchill 文件缓存上传失败: {val.strip()}")

        # Windchill's finishFileUpload reads ret = formResult[2:] and sets cachedContentDescriptor = ret[0].value
        for name, val in resp_inputs:
            if name in ("cachedContentDescriptor", "primaryFilepathInput") or "cachedContent" in name or ":" in val:
                if name not in ("uploadFeedback", "Master_URL") and val.strip():
                    return val.strip()

        if len(resp_inputs) >= 3 and resp_inputs[2][1].strip():
            return resp_inputs[2][1].strip()

        # Fallback: Windchill's cache server sometimes returns the descriptor passed in if upload succeeded cleanly
        if "uploadFeedback" in decoded:
            return str(descriptor_str)
        raise PdmError("Windchill 文件缓存上传响应中未找到 cachedContentDescriptor")

    def create_test_order_document(
        self,
        container_oid: str,
        folder_oid: str,
        excel_path: Path,
        *,
        doc_name: Optional[str] = None,
        doc_type: str = DEFAULT_PDM_DOC_TYPE,
        test_stage: str = DEFAULT_PDM_TEST_STAGE,
        product_category: str = DEFAULT_PDM_PRODUCT_CATEGORY,
        change_type: str = DEFAULT_PDM_CHANGE_TYPE,
    ) -> Dict[str, Any]:
        """Upload the Excel test order file and create a 提测单 WTDocument inside folder_oid."""
        self._ensure_session()
        excel_path = Path(excel_path)
        filename = excel_path.name
        resolved_doc_name = (doc_name or excel_path.stem).strip()

        # 1. Upload file to Windchill cache server first
        cached_descriptor = self.upload_file_to_cache(excel_path)

        # 2. Open document/create wizard in the target order folder
        page_params = {
            "ContainerOid": container_oid,
            "u8": "1",
            "wizardActionClass": _DOC_PROCESSOR,
            "wizardActionMethod": "execute",
            "tableID": _FOLDER_TABLE_ID,
            "actionName": "create",
            "portlet": "poppedup",
            "context": f"comp$folderbrowser_table${folder_oid}$",
            "oid": folder_oid,
        }
        _, doc_html = self._request(f"/ptc1/document/create?{urllib.parse.urlencode(page_params)}")
        err = _extract_windchill_error(doc_html)
        if err:
            raise PdmError(f"打开 PDM 创建文档表单失败: {err}")

        action_url = _merge_url_params(_parse_form_action(doc_html), page_params)
        base_inputs = _parse_html_inputs(doc_html, include_disabled=False)

        ct_m = re.search(r'<select[^>]*id="createType"[^>]*name="([^"]+)"', doc_html, re.IGNORECASE)
        if not ct_m:
            raise PdmError("未在 PDM 创建文档表单中找到文档类型下拉框 (createType)")
        create_type_field = ct_m.group(1)

        # Find dynamic primary attachment field names
        pf_m = re.search(r'name="(___PRIMARY_FILE_wt\.content\.ApplicationData:[^"]+_cachedContentDescriptor___textbox)"', doc_html)
        if not pf_m:
            raise PdmError("未在 PDM 创建文档表单中找到主内容文件字段")
        cached_field_name = pf_m.group(1)
        filepath_field_name = cached_field_name.replace("cachedContentDescriptor", "filePath")
        filename_field_name = cached_field_name.replace("cachedContentDescriptor", "fileName")

        # Update itemTypeInstanceId to selected 提测单 type
        attr_req_pairs: List[Tuple[str, str]] = []
        updated_iti = ""
        for k, v in base_inputs:
            if k == "itemTypeInstanceId":
                updated_iti = v.replace("WCTYPE|wt.doc.WTDocument", f"WCTYPE|{doc_type}", 1)
                attr_req_pairs.append((k, updated_iti))
            else:
                attr_req_pairs.append((k, v))
        attr_req_pairs.append((create_type_field, doc_type))
        attr_req_pairs.append(("portlet", "component"))

        # 3. Load dynamic attributesTable for 提测单 in the target folder
        attr_qs = urllib.parse.urlencode({
            "ContainerOid": container_oid,
            "oid": folder_oid,
            "u8": "1",
        })
        _, attr_html = self._request(
            f"/ptc1/tcomp/attributesTable?{attr_qs}",
            data=urllib.parse.urlencode(attr_req_pairs).encode("utf-8"),
            headers={
                "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
                "X-Requested-With": "XMLHttpRequest",
            },
        )

        attr_inputs = _parse_html_inputs(attr_html, include_disabled=False)
        attr_selects = _parse_html_selects(attr_html)

        # Locate the document Name textbox in attributesTable
        unesc_attr = attr_html.replace(r'\"', '"')
        doc_name_m = re.search(r'name="([^"]*___name_col_name___textbox)"', unesc_attr)
        if not doc_name_m:
            raise PdmError("未能从 Windchill 加载提测单属性表单（缺少名称字段）")
        doc_name_field = doc_name_m.group(1)

        # Build final wizard submission payload
        skip_base_keys = {
            "dialogButton",
            create_type_field,
            cached_field_name,
            filepath_field_name,
            filename_field_name,
            "___primary0contentSourceList___combobox",
            "Upload_Preference",
            "lastSelectedType",
        }
        # Avoid sending duplicate empty CSRF_NONCE (doc_html has a second empty hidden input id="CSRF_NONCE")
        csrf_value = ""
        for k, v in base_inputs:
            if k == "CSRF_NONCE" and v:
                csrf_value = v
                break

        final_pairs: List[Tuple[str, str]] = []
        for k, v in base_inputs:
            if k in skip_base_keys:
                continue
            if k == "CSRF_NONCE":
                continue
            if k == "itemTypeInstanceId" and updated_iti:
                final_pairs.append((k, updated_iti))
            else:
                final_pairs.append((k, v))

        if csrf_value:
            final_pairs.append(("CSRF_NONCE", csrf_value))

        # Add attributesTable inputs (skipping duplicate jca/CSRF fields)
        jca_skip = {
            "CSRF_NONCE", "openerCompContext", "openerElemAddress", "openerActionClass",
            "openerActionMethod", "openerExecuteLocation", "current", "selectedInOpener",
            "nmwindowname", "compContext", "elemAddress", "actionClass", "actionMethod",
            "popupCompContext", "popupElemAddress", "popupActionClass", "popupActionMethod",
            "nmwidth", "nmheight", "xposition", "yposition", "refreshedFromPopup",
            "onPageAction", "executeLocation", "popupExecuteLocation",
        }
        name_set = False
        for k, v in attr_inputs:
            if k in jca_skip:
                continue
            if k == doc_name_field:
                final_pairs.append((k, resolved_doc_name))
                name_set = True
            else:
                final_pairs.append((k, v))

        if not name_set:
            final_pairs.append((doc_name_field, resolved_doc_name))

        # Populate business dropdowns (use configured fixed values, falling back to Windchill's preselected option)
        business_values = {
            "ceshileixing_jieduan": test_stage,
            "chanpinfenlei": product_category,
            "EC_Type": change_type,
        }
        added_select_names = set()
        for sel_id, desired_val in business_values.items():
            sel_info = attr_selects.get(sel_id)
            if not sel_info:
                continue
            chosen = desired_val or sel_info.get("selected", "")
            final_pairs.append((sel_info["name"], chosen))
            added_select_names.add(sel_info["name"])

        # Preserve any other selects from attributesTable with their default selected value
        for sel_info in attr_selects.values():
            sname = sel_info["name"]
            if sname not in added_select_names:
                final_pairs.append((sname, sel_info.get("selected", "")))
                added_select_names.add(sname)

        # Primary attachment fields + wizard action parameters
        final_pairs.extend([
            (create_type_field, doc_type),
            ("lastSelectedType", doc_type),
            ("___primary0contentSourceList___combobox", "FILE"),
            ("Upload_Preference", "HTML5"),
            (filename_field_name, filename),
            (filepath_field_name, filename),
            (cached_field_name, cached_descriptor),
            ("dialogButton", "okButton"),
            ("wizardActionClass", _DOC_PROCESSOR),
            ("wizardActionMethod", "execute"),
            ("FormProcessorDelegate", "com.ptc.windchill.enterprise.attachments.forms.PrimaryAttachmentSubFormProcessor"),
            ("FormProcessorDelegate", "com.ptc.core.components.forms.KeepCheckedOutDelegate"),
        ])

        _, submit_resp = self._request(
            action_url,
            data=urllib.parse.urlencode(final_pairs).encode("utf-8"),
            headers={"Content-Type": "application/x-www-form-urlencoded; charset=UTF-8"},
        )
        err = _extract_windchill_error(submit_resp)
        if err:
            raise PdmError(f"PDM 创建提测单文档失败: {err}")

        doc_oids = re.findall(r"(?:OR|VR):wt\.doc\.WTDocument:\d+", submit_resp)
        return {
            "success": True,
            "docName": resolved_doc_name,
            "fileName": filename,
            "docOid": doc_oids[0] if doc_oids else "",
        }


def submit_order_to_pdm(
    pdm_config: Dict[str, Any],
    excel_path: Path,
    order_no: str,
    hospital_name: str,
    log_fn: Optional[Callable[[str, str], None]] = None,
) -> Dict[str, Any]:
    """High-level helper: ensure order folder exists under configured PDM folder and upload 提测单 Excel."""

    def _log(msg: str, level: str = "info") -> None:
        if log_fn:
            log_fn(msg, level)
        else:
            logger.info(msg)

    pdm_url = str(pdm_config.get("url") or DEFAULT_PDM_URL).strip()
    folder_url = str(pdm_config.get("folder_url") or pdm_config.get("folderUrl") or DEFAULT_PDM_FOLDER_URL).strip()
    username = str(pdm_config.get("username") or "").strip()
    password = str(pdm_config.get("password") or "")
    doc_type = str(pdm_config.get("doc_type") or pdm_config.get("docType") or DEFAULT_PDM_DOC_TYPE).strip()
    test_stage = str(pdm_config.get("test_stage") or pdm_config.get("testStage") or DEFAULT_PDM_TEST_STAGE).strip()
    product_category = str(
        pdm_config.get("product_category") or pdm_config.get("productCategory") or DEFAULT_PDM_PRODUCT_CATEGORY
    ).strip()
    change_type = str(pdm_config.get("change_type") or pdm_config.get("changeType") or DEFAULT_PDM_CHANGE_TYPE).strip()

    if not username or not password:
        raise PdmError("未配置 PDM 账号或密码，请先在「系统设置 → 发布与上传」中配置 PDM 凭据")

    clean_order = str(order_no or "").strip()
    clean_hosp = str(hospital_name or "").strip()
    if not clean_order or not clean_hosp:
        raise PdmError("订单号和医院名称不能为空，无法创建 PDM 订单文件夹")

    target = parse_pdm_folder_url(folder_url, base_url=pdm_url)
    order_folder_name = f"{clean_order}{clean_hosp}"

    client = WindchillPDMClient(target.base_url, username, password)
    _log(f"[PDM] 正在检查目标文件夹中是否已存在订单目录: {order_folder_name} ...", "info")

    existing_oid = client.find_subfolder(target.container_oid, target.folder_oid, order_folder_name)
    folder_existed = bool(existing_oid)
    if existing_oid:
        order_folder_oid = existing_oid
        _log(f"[PDM] 订单文件夹已存在，直接复用: {order_folder_name}", "info")
    else:
        _log(f"[PDM] 正在新建订单文件夹: {order_folder_name} ...", "info")
        order_folder_oid = client.create_folder(target.container_oid, target.folder_oid, order_folder_name)
        _log(f"[PDM] 已创建订单文件夹: {order_folder_name}", "info")

    _log(f"[PDM] 正在上传提测单文件并创建文档: {Path(excel_path).name} ...", "info")
    doc_res = client.create_test_order_document(
        target.container_oid,
        order_folder_oid,
        Path(excel_path),
        doc_type=doc_type,
        test_stage=test_stage,
        product_category=product_category,
        change_type=change_type,
    )

    result_folder_url = build_pdm_folder_url(target.base_url, target.container_oid, order_folder_oid)
    msg = f"已提交提测单 [{doc_res['docName']}] 到 PDM 文件夹 [{order_folder_name}]"
    _log(f"[PDM] {msg}", "success")

    return {
        "success": True,
        "folderOid": order_folder_oid,
        "folderName": order_folder_name,
        "folderExisted": folder_existed,
        "folderUrl": result_folder_url,
        "docName": doc_res["docName"],
        "docOid": doc_res.get("docOid", ""),
        "fileName": doc_res["fileName"],
        "message": msg,
    }
