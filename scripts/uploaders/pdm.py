# -*- coding: utf-8 -*-
"""PTC Windchill PDM HTTP client for creating order folders and uploading 提测单 documents."""

from __future__ import annotations

import base64
import html as html_lib
import http.client
import http.cookiejar
import ipaddress
import json
import logging
import mimetypes
import os
import random
import re
import socket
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


def _parse_html_textareas(fragment: str) -> List[Tuple[str, str]]:
    """Extract enabled (name, value) pairs from HTML <textarea> tags."""
    unesc = fragment.replace(r'\"', '"').replace(r"\/", "/")
    pairs: List[Tuple[str, str]] = []
    for m in re.finditer(r"<textarea\b([^>]*)>(.*?)</textarea>", unesc, re.IGNORECASE | re.DOTALL):
        attrs, body = m.group(1), m.group(2)
        if re.search(r'\bdisabled(?:\s*=\s*(?:["\']?(?:true|disabled)["\']?))?(?=[\s/>]|$)', attrs, re.IGNORECASE):
            continue
        name_m = re.search(r'\bname\s*=\s*(?:"([^"]*)"|\'([^\']*)\')', attrs, re.IGNORECASE)
        if not name_m:
            continue
        name = html_lib.unescape(name_m.group(1) if name_m.group(1) is not None else name_m.group(2))
        if not name:
            continue
        pairs.append((name, html_lib.unescape(body)))
    return pairs


def _parse_ext_json_chunk(tbl_html: str) -> Optional[Dict[str, Any]]:
    """Parse PTC.ExtJSONTableConfig.chunk = {...} supporting nested inline data objects."""
    marker = re.search(r"PTC\.ExtJSONTableConfig\.chunk\s*=\s*", tbl_html)
    if not marker:
        return None
    brace_pos = tbl_html.find("{", marker.end())
    if brace_pos < 0:
        return None
    try:
        obj, _ = json.JSONDecoder().raw_decode(tbl_html, brace_pos)
        return obj if isinstance(obj, dict) else None
    except json.JSONDecodeError as exc:
        logger.warning("Failed to decode PTC.ExtJSONTableConfig.chunk: %s", exc)
        return None


def _extract_chunk_rows(
    part: Dict[str, Any],
    items: List[Dict[str, Any]],
    seen_oids: set[str],
) -> None:
    """Append normalized folder/document rows from a Windchill ExtJSON chunk."""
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
                name_field.get("tooltip")
                or name_field.get("label")
                or name_field.get("comparable")
                or ""
            ).strip()
        else:
            name = str(name_field or "").strip()
        type_gui = (row.get("type_icon") or {}).get("gui") or {}
        type_text = str(type_gui.get("text") or type_gui.get("comparable") or "").strip()
        state_field = row.get("state")
        if isinstance(state_field, dict):
            state_gui = state_field.get("gui") or {}
            state_text = str(
                state_gui.get("comparable") or state_field.get("label") or ""
            ).strip()
        else:
            state_text = str(state_field or "").strip()
        number_field = row.get("number")
        if isinstance(number_field, dict):
            num_gui = number_field.get("gui") or {}
            number_text = str(
                num_gui.get("comparable") or number_field.get("label") or ""
            ).strip()
        else:
            number_text = str(number_field or "").strip()
        is_folder = "wt.folder.SubFolder" in oid or type_text == "文件夹"
        items.append({
            "oid": oid,
            "name": name,
            "is_folder": is_folder,
            "type_text": type_text,
            "state": state_text,
            "number": number_text,
        })


def _normalize_folder_match_key(name: str) -> str:
    """Normalize folder names by removing whitespace and separator dashes for fuzzy matching."""
    text = str(name or "").strip().lower()
    text = text.replace("（", "(").replace("）", ")")
    return re.sub(r"[\s\-_—–]+", "", text)


def _encode_uri_js(value: str) -> str:
    """Mirror JavaScript encodeURI() used by Windchill ptc.jquery.fileupload.js."""
    return urllib.parse.quote(str(value), safe=";/?:@&=+$,#-_.!~*'()")


def _resolve_select_value(sel_info: Dict[str, Any], desired: str, field_label: str) -> str:
    """Resolve and validate a dropdown selection against actual Windchill <option> values/labels."""
    options: List[Tuple[str, str]] = sel_info.get("options") or []
    wanted = str(desired or "").strip()
    if not wanted:
        return str(sel_info.get("selected") or "")
    for ov, _ol in options:
        if ov == wanted:
            return ov
    for ov, ol in options:
        if ol == wanted:
            return ov
    if options:
        valid_preview = "、".join(ol or ov for ov, ol in options if ov or ol)
        raise PdmError(
            f"PDM 下拉字段 [{field_label}] 的值「{wanted}」不在 Windchill 允许选项内（可选：{valid_preview}）"
        )
    return wanted


def _dedup_form_pairs(
    pairs: List[Tuple[str, str]],
    *,
    single_keys: Optional[set[str]] = None,
    dedup_kv_keys: Optional[set[str]] = None,
) -> List[Tuple[str, str]]:
    """Remove duplicate single-valued keys and duplicate (key, value) pairs while preserving order."""
    single = single_keys or set()
    dedup_kv = dedup_kv_keys or set()
    seen_single: set[str] = set()
    seen_kv: set[Tuple[str, str]] = set()
    result: List[Tuple[str, str]] = []
    for k, v in pairs:
        if k in single:
            if k in seen_single:
                continue
            seen_single.add(k)
        if k in dedup_kv:
            kv = (k, v)
            if kv in seen_kv:
                continue
            seen_kv.add(kv)
        result.append((k, v))
    return result


def _extract_upload_cache_descriptor(upload_resp: str) -> str:
    """Extract cachedContentDescriptor strictly matching ptc.jquery.fileupload.js finishFileUpload()."""
    decoded = html_lib.unescape(upload_resp or "")
    decoded_compact = re.sub(r"[\r\n]+", "", decoded)
    if not decoded_compact.strip():
        raise PdmError("Windchill 文件缓存上传返回空响应")

    # Isolate the <form> element just as ptc.jquery.fileupload.js getForm() does
    form_m = re.search(r"<form\b[^>]*>(.*?)</form>", decoded_compact, re.IGNORECASE | re.DOTALL)
    form_fragment = form_m.group(1) if form_m else decoded_compact
    resp_inputs = _parse_html_inputs(form_fragment, include_disabled=True)

    for name, val in resp_inputs:
        if name == "uploadFeedback" and val.strip():
            raise PdmError(f"Windchill 文件缓存上传失败: {val.strip()}")

    err = _extract_windchill_error(decoded)
    if err:
        raise PdmError(f"Windchill 文件缓存上传失败: {err}")

    # Windchill's finishFileUpload reads ret = formResult[2:] and uses ret[0].value
    tail_inputs = resp_inputs[2:] if len(resp_inputs) >= 3 else []
    for name, val in tail_inputs:
        cleaned = val.strip()
        if cleaned and not cleaned.lower().startswith(("http://", "https://")):
            if name in ("cachedContentDescriptor", "primaryFilepathInput") or "cachedContent" in name:
                return cleaned
    for _name, val in tail_inputs:
        cleaned = val.strip()
        if cleaned and not cleaned.lower().startswith(("http://", "https://")):
            return cleaned

    # Fallback ONLY for explicitly named descriptor inputs (never arbitrary index 0/1 URLs or un-uploaded descriptors)
    for name, val in resp_inputs:
        cleaned = val.strip()
        if name in ("cachedContentDescriptor", "primaryFilepathInput") or "cachedContent" in name:
            if cleaned and not cleaned.lower().startswith(("http://", "https://")):
                return cleaned

    raise PdmError(
        "Windchill 文件缓存上传未返回有效的 cachedContentDescriptor（已中止创建文档，避免生成无附件空文档）"
    )


def _extract_windchill_error(response_text: str) -> Optional[str]:
    """Inspect a Windchill ptc1/action response for error/failure messages."""
    text = response_text or ""
    # Windchill JCA wizard returns JS calling setFormStatus / addErrorMessage / showMessageDialog / status:"FAILURE"
    status_fail = bool(
        re.search(r"""["']status["']\s*:\s*["']?(?:FAILURE|FAILED|ERROR)["']?""", text, re.IGNORECASE)
    )
    if not status_fail and re.search(r"""status\s*=\s*["']FAILURE["']""", text, re.IGNORECASE):
        status_fail = True

    patterns = [
        r'addErrorMessage\s*\(\s*["\']([^"\']+)["\']',
        r'JCAAlert\s*\(\s*["\']([^"\']+)["\']',
        r'["\']message["\']\s*:\s*["\']([^"\']+)["\']',
        r'["\']exceptionMessage["\']\s*:\s*["\']([^"\']+)["\']',
        r'PTC\.messaging\.showInlineMessage\([^,]+,\s*["\']error["\']\s*,\s*["\']([^"\']+)["\']',
        r'alert\s*\(\s*["\']([^"\']*(?:失败|错误|异常|已存在|重复|必填|拒绝|不允许|权限|安全|Error|Exception|cannot|already exists)[^"\']*)["\']\s*\)',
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
            if msg and (
                status_fail
                or any(
                    k in msg
                    for k in (
                        "失败", "错误", "异常", "已存在", "重复", "必填", "权限", "安全",
                        "Error", "Exception", "already exists", "WTException",
                    )
                )
            ):
                return msg

    if "A potential security problem was detected" in text or "检测到潜在的安全问题" in text:
        return "Windchill CSRF 安全校验失败，请重试"
    if "Login Authorization Failed" in text:
        return "PDM 认证失败（401），请检查 PDM 账号和密码"
    if "<title>Windchill  错误</title>" in text or "<title>Windchill 错误</title>" in text or "General purpose Windchill error" in text:
        m = re.search(r"<p[^>]*>(.*?)</p>", text, re.IGNORECASE | re.DOTALL)
        detail = re.sub(r"<[^>]+>", "", m.group(1)).strip() if m else "Windchill 服务器返回错误页面"
        return detail or "Windchill 服务器返回错误页面"
    if re.search(r"wt\.util\.WTException|java\.lang\.[A-Za-z]+Exception", text):
        m = re.search(r"((?:wt\.util\.WTException|java\.lang\.[A-Za-z]+Exception)[^\r\n<]{0,200})", text)
        return m.group(1).strip() if m else "Windchill 返回服务端异常"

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


_FAKE_IP_NET = ipaddress.ip_network("198.18.0.0/15")
_DEFAULT_PDM_HOST_FALLBACKS: Dict[str, str] = {
    "yarwardpdm.com.cn": "192.168.30.118",
}


def _resolve_connect_host(host: str) -> str:
    """Fall back to a known intranet IP when DNS fails or returns a Clash/TUN Fake-IP."""
    fallback = _DEFAULT_PDM_HOST_FALLBACKS.get(str(host or "").strip().lower())
    if not fallback:
        return host
    try:
        resolved_ip = socket.gethostbyname(host)
        if ipaddress.ip_address(resolved_ip) in _FAKE_IP_NET:
            return fallback
    except Exception:
        return fallback
    return host


class _DirectHTTPConnection(http.client.HTTPConnection):
    """HTTPConnection that bypasses proxy Fake-IP DNS for known intranet PDM hosts."""

    def connect(self) -> None:
        orig_host = self.host
        target_host = _resolve_connect_host(orig_host)
        if target_host == orig_host:
            super().connect()
            return
        self.host = target_host
        try:
            super().connect()
        finally:
            self.host = orig_host


class _DirectHTTPHandler(urllib.request.HTTPHandler):
    def http_open(self, req: urllib.request.Request):
        return self.do_open(_DirectHTTPConnection, req)


def _diagnose_connection_issue(full_url: str) -> str:
    """Return a concise diagnostic hint for intranet DNS / Clash TUN fake-ip issues."""
    try:
        host = (urllib.parse.urlparse(full_url).hostname or "").strip()
        if not host:
            return ""
        resolved_ip = socket.gethostbyname(host)
        ip_obj = ipaddress.ip_address(resolved_ip)
        if ip_obj in _FAKE_IP_NET:
            return (
                f"（域名 {host} 被解析为代理虚拟 IP {resolved_ip}，说明部署机开启了 Clash/TUN fake-ip 拦截内网域名；"
                f"请将 {host} 加入代理直连与 fake-ip-filter 规则，或关闭部署机代理 TUN 模式）"
            )
        if resolved_ip != host:
            return f"（目标解析 IP: {resolved_ip}；请确认部署机可直连该内网地址且未被代理 TUN/防火墙拦截）"
    except Exception:
        pass
    return ""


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
        if opener is not None:
            self._opener = opener
        else:
            use_proxy = os.environ.get("ZBUILD_PDM_USE_PROXY", "").strip().lower() in ("1", "true", "yes")
            handlers: List[Any] = [urllib.request.HTTPCookieProcessor(self._cookie_jar)]
            if not use_proxy:
                # Intranet Windchill servers (e.g. yarwardpdm.com.cn -> 192.168.x.x) must bypass
                # Windows system / env HTTP proxies (Clash/V2Ray), which otherwise return HTTP 502,
                # and fall back to known intranet IPs if TUN fake-ip hijacks DNS.
                handlers.insert(0, _DirectHTTPHandler())
                handlers.insert(0, urllib.request.ProxyHandler({}))
            self._opener = urllib.request.build_opener(*handlers)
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
        is_idempotent_get = data is None and (method is None or method.upper() == "GET")
        max_attempts = 2 if is_idempotent_get else 1
        last_conn_err: Optional[Exception] = None

        for attempt in range(max_attempts):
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
                if exc.code == 502:
                    hint = _diagnose_connection_issue(full_url) or "（常见原因：部署机开启了系统代理/Clash 拦截了内网域名，或 PDM 后端网关不可达）"
                    raise PdmError(f"PDM 网关错误 (HTTP 502): {full_url}{hint}") from exc
                raise PdmError(f"PDM 请求失败 (HTTP {exc.code}): {full_url} {err_body[:240]}") from exc
            except (http.client.RemoteDisconnected, ConnectionResetError) as exc:
                last_conn_err = exc
                if attempt + 1 < max_attempts:
                    continue
                hint = _diagnose_connection_issue(full_url) or "（常见原因：部署机代理 TUN 模式拦截了内网域名，或网络防火墙直接断开了连接）"
                raise PdmError(f"PDM 连接被远端断开 ({full_url}): {exc}{hint}") from exc
            except urllib.error.URLError as exc:
                hint = _diagnose_connection_issue(full_url)
                raise PdmError(f"无法连接 PDM 服务器 ({self.base_url}): {exc.reason}{hint}") from exc
            except (http.client.HTTPException, ConnectionError, TimeoutError, OSError) as exc:
                hint = _diagnose_connection_issue(full_url)
                raise PdmError(f"PDM 网络异常 ({full_url}): {exc}{hint}") from exc

        raise PdmError(f"PDM 连接失败 ({full_url}): {last_conn_err}")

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
        """List folders and documents inside a Windchill folder via folderbrowser_table + ptc1/ds.

        Supports both inline COMPLETED chunks (common for small/order folders) and
        streamed OPEN chunks polled via /ptc1/ds (common for large parent folders).
        """
        self._ensure_session()
        qs = urllib.parse.urlencode({
            "ContainerOid": container_oid,
            "oid": folder_oid,
            "u8": "1",
        })
        _, tbl_html = self._request(f"/ptc1/comp/folderbrowser_table?{qs}")
        err = _extract_windchill_error(tbl_html)
        if err:
            raise PdmError(f"读取 PDM 目录列表失败: {err}")

        chunk = _parse_ext_json_chunk(tbl_html)
        if not chunk:
            return []

        items: List[Dict[str, Any]] = []
        seen_oids: set[str] = set()
        _extract_chunk_rows(chunk, items, seen_oids)

        if chunk.get("transmissionState") == "COMPLETED":
            return items

        chunk_id = chunk.get("id")
        if not chunk_id:
            return items

        for _ in range(150):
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
                _extract_chunk_rows(part, items, seen_oids)
                if part.get("transmissionState") == "COMPLETED" or part.get("resultState") == "CANCELLED":
                    completed = True
            if completed:
                break
        return items

    def find_order_folders(
        self,
        container_oid: str,
        parent_oid: str,
        order_no: str,
        hospital_name: str,
        custom_folder_name: str = "",
    ) -> Dict[str, Any]:
        """Find exact, normalized, and same-orderNo candidate subfolders in parent_oid (read-only)."""
        clean_order = str(order_no or "").strip()
        clean_hosp = str(hospital_name or "").strip()
        target_name = str(custom_folder_name or "").strip() or f"{clean_order}{clean_hosp}"
        target_norm = _normalize_folder_match_key(target_name)
        order_lower = clean_order.lower()

        folders = [
            item for item in self.list_folder_items(container_oid, parent_oid)
            if item.get("is_folder")
        ]

        exact_match: Optional[Dict[str, Any]] = None
        normalized_match: Optional[Dict[str, Any]] = None
        order_candidates: List[Dict[str, Any]] = []

        for item in folders:
            fname = str(item.get("name") or "").strip()
            if fname == target_name and exact_match is None:
                exact_match = item
            elif target_norm and _normalize_folder_match_key(fname) == target_norm and normalized_match is None:
                normalized_match = item
            if order_lower and fname.lower().startswith(order_lower):
                order_candidates.append(item)

        best_match = exact_match or normalized_match
        if best_match is None and len(order_candidates) == 1:
            # Single existing folder for the exact same order number (e.g. hospital suffix/parentheses diff)
            best_match = order_candidates[0]

        return {
            "targetName": target_name,
            "exactMatch": exact_match,
            "normalizedMatch": normalized_match,
            "bestMatch": best_match,
            "candidates": order_candidates,
            "totalFoldersInParent": len(folders),
        }

    def find_subfolder(self, container_oid: str, parent_oid: str, folder_name: str) -> Optional[str]:
        """Find an existing subfolder by exact or separator-normalized name (returns SubFolder OID)."""
        target = folder_name.strip()
        target_norm = _normalize_folder_match_key(target)
        normalized_oid: Optional[str] = None
        for item in self.list_folder_items(container_oid, parent_oid):
            if not item.get("is_folder"):
                continue
            fname = item.get("name", "").strip()
            if fname == target:
                return str(item["oid"])
            if normalized_oid is None and target_norm and _normalize_folder_match_key(fname) == target_norm:
                normalized_oid = str(item["oid"])
        return normalized_oid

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
        all_fields = _parse_html_inputs(page_html, include_disabled=True)
        textareas = _parse_html_textareas(page_html)

        unesc = page_html.replace(r'\"', '"')
        name_field_m = re.search(r'name="([^"]*___name_col_name___textbox)"', unesc)
        if not name_field_m:
            raise PdmError("未在 PDM 新建文件夹表单中找到名称字段")
        name_field = name_field_m.group(1)

        csrf_value = next((v for k, v in fields if k == "CSRF_NONCE" and v), "")

        post_pairs: List[Tuple[str, str]] = []
        name_set = False
        for k, v in fields:
            if k == "CSRF_NONCE":
                continue
            if k == "dialogButton":
                continue
            if k == name_field:
                post_pairs.append((k, clean_name))
                name_set = True
            else:
                post_pairs.append((k, v))

        if csrf_value:
            post_pairs.append(("CSRF_NONCE", csrf_value))
        if not name_set:
            post_pairs.append((name_field, clean_name))

        for k, v in textareas:
            post_pairs.append((k, v))

        post_pairs.append(("dialogButton", "okButton"))

        # Mirror PTC.wizard.enableWizardSpecificFields(): enable disabled wizardAction* / wizardValidationKey / FormProcessorDelegate
        wizard_enabled = [
            (k, v)
            for k, v in all_fields
            if k in ("wizardValidationKey", "wizardActionClass", "wizardActionMethod")
            or "FormProcessorDelegate" in k
        ]
        post_pairs.extend(wizard_enabled)
        if not any(k == "wizardActionClass" for k, _ in post_pairs):
            post_pairs.append(("wizardActionClass", _FOLDER_PROCESSOR))
        if not any(k == "wizardActionMethod" for k, _ in post_pairs):
            post_pairs.append(("wizardActionMethod", "execute"))
        if not any(k == "FormProcessorDelegate" and v == "com.ptc.core.components.forms.NamePropertyProcessor" for k, v in post_pairs):
            post_pairs.append(("FormProcessorDelegate", "com.ptc.core.components.forms.NamePropertyProcessor"))

        post_pairs = _dedup_form_pairs(
            post_pairs,
            single_keys={"CSRF_NONCE", "dialogButton", "wizardActionClass", "wizardActionMethod", "wizardValidationKey"},
            dedup_kv_keys={"FormProcessorDelegate"},
        )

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
        if not file_bytes:
            raise PdmError(f"待上传的提测单文件为空（0 字节），已拒绝上传: {filename}")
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

        descriptor_str = (
            ",".join(str(d) for d in descriptors)
            if isinstance(descriptors, list)
            else str(descriptors)
        )

        body, multipart_ct = _encode_multipart(
            fields=[
                ("Master_URL", _encode_uri_js(master_url)),
                ("CacheDescriptor_array", _encode_uri_js(descriptor_str)),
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
        return _extract_upload_cache_descriptor(upload_resp)

    def _prepare_document_form(
        self,
        container_oid: str,
        folder_oid: str,
        *,
        doc_type: str = DEFAULT_PDM_DOC_TYPE,
        test_stage: str = DEFAULT_PDM_TEST_STAGE,
        product_category: str = DEFAULT_PDM_PRODUCT_CATEGORY,
        change_type: str = DEFAULT_PDM_CHANGE_TYPE,
    ) -> Dict[str, Any]:
        """Strictly read-only: load document/create + resetItemTypeInstanceId + attributesTable and validate all fields."""
        self._ensure_session()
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
        all_doc_inputs = _parse_html_inputs(doc_html, include_disabled=True)
        doc_selects = _parse_html_selects(doc_html)

        ct_m = re.search(r'<select[^>]*id="createType"[^>]*name="([^"]+)"', doc_html, re.IGNORECASE)
        if not ct_m:
            raise PdmError("未在 PDM 创建文档表单中找到文档类型下拉框 (createType)")
        create_type_field = ct_m.group(1)

        ct_select = doc_selects.get("createType") or doc_selects.get(create_type_field)
        if ct_select and ct_select.get("options"):
            resolved_doc_type = _resolve_select_value(ct_select, doc_type, "文档类型")
        else:
            resolved_doc_type = doc_type

        pf_m = re.search(
            r'name="(___PRIMARY_FILE_wt\.content\.ApplicationData:[^"]+_cachedContentDescriptor___textbox)"',
            doc_html,
        )
        if not pf_m:
            raise PdmError("未在 PDM 创建文档表单中找到主内容文件字段")
        cached_field_name = pf_m.group(1)
        filepath_field_name = cached_field_name.replace("cachedContentDescriptor", "filePath")
        filename_field_name = cached_field_name.replace("cachedContentDescriptor", "fileName")

        # Mirror Windchill pickerGo() -> resetItemTypeInstanceId.jsp (read-only) with safe fallback
        reset_iti = ""
        try:
            _, iti_text = self._request(
                f"/netmarkets/jsp/components/resetItemTypeInstanceId.jsp?{urllib.parse.urlencode({'pickerVal': resolved_doc_type})}"
            )
            cleaned_iti = (iti_text or "").strip()
            if cleaned_iti.startswith("WCTYPE|"):
                reset_iti = cleaned_iti
        except Exception:
            reset_iti = ""

        # Build attributesTable request with deduplicated non-empty CSRF_NONCE
        csrf_value = next((v for k, v in base_inputs if k == "CSRF_NONCE" and v), "")
        attr_req_pairs: List[Tuple[str, str]] = []
        updated_iti = reset_iti
        for k, v in base_inputs:
            if k == "CSRF_NONCE":
                continue
            if k == "itemTypeInstanceId":
                if not updated_iti:
                    updated_iti = re.sub(r"^WCTYPE\|[^~]+", f"WCTYPE|{resolved_doc_type}", v)
                attr_req_pairs.append((k, updated_iti))
            else:
                attr_req_pairs.append((k, v))
        if csrf_value:
            attr_req_pairs.append(("CSRF_NONCE", csrf_value))
        attr_req_pairs.append((create_type_field, resolved_doc_type))
        attr_req_pairs.append(("portlet", "component"))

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
        attr_err = _extract_windchill_error(attr_html)
        if attr_err:
            raise PdmError(f"加载 Windchill 提测单属性表单失败: {attr_err}")

        attr_inputs = _parse_html_inputs(attr_html, include_disabled=False)
        attr_selects = _parse_html_selects(attr_html)
        attr_textareas = _parse_html_textareas(attr_html)

        unesc_attr = attr_html.replace(r'\"', '"')
        doc_name_m = re.search(r'name="([^"]*___name_col_name___textbox)"', unesc_attr)
        if not doc_name_m:
            raise PdmError("未能从 Windchill 加载提测单属性表单（缺少名称字段）")
        doc_name_field = doc_name_m.group(1)

        # Validate & resolve the 3 business dropdowns against actual Windchill <option> values
        business_spec = [
            ("ceshileixing_jieduan", test_stage, "测试类型/阶段"),
            ("chanpinfenlei", product_category, "产品分类"),
            ("EC_Type", change_type, "更改类型"),
        ]
        resolved_business: Dict[str, str] = {}
        for sel_id, desired_val, label in business_spec:
            sel_info = attr_selects.get(sel_id)
            if not sel_info:
                continue
            resolved_business[sel_id] = _resolve_select_value(sel_info, desired_val, label)

        location_display = next(
            (v for k, v in attr_inputs if k.endswith("___Location___textbox") and v),
            "",
        )

        return {
            "action_url": action_url,
            "base_inputs": base_inputs,
            "all_doc_inputs": all_doc_inputs,
            "doc_selects": doc_selects,
            "create_type_field": create_type_field,
            "resolved_doc_type": resolved_doc_type,
            "cached_field_name": cached_field_name,
            "filepath_field_name": filepath_field_name,
            "filename_field_name": filename_field_name,
            "csrf_value": csrf_value,
            "updated_iti": updated_iti,
            "attr_inputs": attr_inputs,
            "attr_selects": attr_selects,
            "attr_textareas": attr_textareas,
            "doc_name_field": doc_name_field,
            "resolved_business": resolved_business,
            "location_display": location_display,
        }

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
        """Validate form first, upload Excel to cache vault, create 提测单 WTDocument, and verify persistence."""
        self._ensure_session()
        excel_path = Path(excel_path)
        if not excel_path.is_file():
            raise PdmError(f"待上传的提测单文件不存在: {excel_path}")
        if excel_path.stat().st_size <= 0:
            raise PdmError(f"待上传的提测单文件为空（0 字节）: {excel_path.name}")

        filename = excel_path.name
        resolved_doc_name = (doc_name or excel_path.stem).strip()
        if not resolved_doc_name:
            raise PdmError("PDM 文档名称不能为空")

        # 1. Read-only form load & validation BEFORE uploading any file bytes to cache vault
        form_ctx = self._prepare_document_form(
            container_oid,
            folder_oid,
            doc_type=doc_type,
            test_stage=test_stage,
            product_category=product_category,
            change_type=change_type,
        )

        # 2. Upload file to Windchill cache vault (strictly validates returned cachedContentDescriptor)
        cached_descriptor = self.upload_file_to_cache(excel_path)

        create_type_field = form_ctx["create_type_field"]
        resolved_doc_type = form_ctx["resolved_doc_type"]
        cached_field_name = form_ctx["cached_field_name"]
        filepath_field_name = form_ctx["filepath_field_name"]
        filename_field_name = form_ctx["filename_field_name"]
        doc_name_field = form_ctx["doc_name_field"]

        skip_base_keys = {
            "dialogButton",
            create_type_field,
            cached_field_name,
            filepath_field_name,
            filename_field_name,
            "___primary0contentSourceList___combobox",
            "Upload_Preference",
            "lastSelectedType",
            "null___checkoutDownload___checkoutDownload",
        }

        final_pairs: List[Tuple[str, str]] = []
        for k, v in form_ctx["base_inputs"]:
            if k in skip_base_keys or k == "CSRF_NONCE":
                continue
            if k == "itemTypeInstanceId" and form_ctx["updated_iti"]:
                final_pairs.append((k, form_ctx["updated_iti"]))
            else:
                final_pairs.append((k, v))

        if form_ctx["csrf_value"]:
            final_pairs.append(("CSRF_NONCE", form_ctx["csrf_value"]))

        # Include template dropdown default (empty -> no template selected)
        tmpl_sel = form_ctx["doc_selects"].get("templatesCombo")
        if tmpl_sel and tmpl_sel.get("name"):
            final_pairs.append((tmpl_sel["name"], ""))

        jca_skip = {
            "CSRF_NONCE", "openerCompContext", "openerElemAddress", "openerActionClass",
            "openerActionMethod", "openerExecuteLocation", "current", "selectedInOpener",
            "nmwindowname", "compContext", "elemAddress", "actionClass", "actionMethod",
            "popupCompContext", "popupElemAddress", "popupActionClass", "popupActionMethod",
            "nmwidth", "nmheight", "xposition", "yposition", "refreshedFromPopup",
            "onPageAction", "executeLocation", "popupExecuteLocation",
        }
        name_set = False
        for k, v in form_ctx["attr_inputs"]:
            if k in jca_skip:
                continue
            if k == doc_name_field:
                final_pairs.append((k, resolved_doc_name))
                name_set = True
            else:
                final_pairs.append((k, v))

        if not name_set:
            final_pairs.append((doc_name_field, resolved_doc_name))

        for k, v in form_ctx["attr_textareas"]:
            final_pairs.append((k, v))

        added_select_names: set[str] = set()
        for sel_id, chosen in form_ctx["resolved_business"].items():
            sel_info = form_ctx["attr_selects"].get(sel_id)
            if not sel_info:
                continue
            final_pairs.append((sel_info["name"], chosen))
            added_select_names.add(sel_info["name"])

        for sel_info in form_ctx["attr_selects"].values():
            sname = sel_info["name"]
            if sname not in added_select_names:
                final_pairs.append((sname, sel_info.get("selected", "")))
                added_select_names.add(sname)

        # Primary attachment fields
        final_pairs.extend([
            (create_type_field, resolved_doc_type),
            ("lastSelectedType", resolved_doc_type),
            ("___primary0contentSourceList___combobox", "FILE"),
            ("Upload_Preference", "HTML5"),
            (filename_field_name, filename),
            (filepath_field_name, filename),
            (cached_field_name, cached_descriptor),
            ("dialogButton", "okButton"),
        ])

        # Mirror PTC.wizard.enableWizardSpecificFields() cleanly without duplicating delegates
        for k, v in form_ctx["all_doc_inputs"]:
            if k in ("wizardValidationKey", "wizardActionClass", "wizardActionMethod") or "FormProcessorDelegate" in k:
                final_pairs.append((k, v))
        if not any(k == "wizardActionClass" for k, _ in final_pairs):
            final_pairs.append(("wizardActionClass", _DOC_PROCESSOR))
        if not any(k == "wizardActionMethod" for k, _ in final_pairs):
            final_pairs.append(("wizardActionMethod", "execute"))
        if not any(
            k == "FormProcessorDelegate"
            and v == "com.ptc.windchill.enterprise.attachments.forms.PrimaryAttachmentSubFormProcessor"
            for k, v in final_pairs
        ):
            final_pairs.append(
                ("FormProcessorDelegate", "com.ptc.windchill.enterprise.attachments.forms.PrimaryAttachmentSubFormProcessor")
            )
        if not any(
            k == "FormProcessorDelegate"
            and v == "com.ptc.core.components.forms.KeepCheckedOutDelegate"
            for k, v in final_pairs
        ):
            final_pairs.append(("FormProcessorDelegate", "com.ptc.core.components.forms.KeepCheckedOutDelegate"))

        final_pairs = _dedup_form_pairs(
            final_pairs,
            single_keys={
                "CSRF_NONCE", "dialogButton", "wizardActionClass", "wizardActionMethod",
                "wizardValidationKey", "Upload_Preference", "lastSelectedType",
                create_type_field, cached_field_name, filepath_field_name, filename_field_name,
            },
            dedup_kv_keys={"FormProcessorDelegate"},
        )

        _, submit_resp = self._request(
            form_ctx["action_url"],
            data=urllib.parse.urlencode(final_pairs).encode("utf-8"),
            headers={"Content-Type": "application/x-www-form-urlencoded; charset=UTF-8"},
        )
        err = _extract_windchill_error(submit_resp)
        if err:
            raise PdmError(f"PDM 创建提测单文档失败: {err}")

        doc_oids = re.findall(r"(?:OR|VR):wt\.doc\.WTDocument:\d+", submit_resp)
        doc_oid = doc_oids[0] if doc_oids else ""

        # Authoritative post-submit verification: never return fake success if docOid wasn't returned
        if not doc_oid:
            folder_items = self.list_folder_items(container_oid, folder_oid)
            matched_doc = next(
                (
                    item for item in folder_items
                    if not item.get("is_folder")
                    and str(item.get("name") or "").strip() == resolved_doc_name
                ),
                None,
            )
            if matched_doc:
                doc_oid = str(matched_doc.get("oid") or "")
            else:
                raise PdmError(
                    f"PDM 表单已提交，但响应中未返回文档 OID 且在目标文件夹中未检索到 [{resolved_doc_name}]，请先在 Windchill 页面手动核实后再决定是否重试"
                )

        return {
            "success": True,
            "docName": resolved_doc_name,
            "fileName": filename,
            "docOid": doc_oid,
        }

    def preflight_order(
        self,
        container_oid: str,
        parent_oid: str,
        excel_path: Optional[Path],
        order_no: str,
        hospital_name: str,
        *,
        folder_name: str = "",
        doc_name: Optional[str] = None,
        target_folder_oid: str = "",
        doc_type: str = DEFAULT_PDM_DOC_TYPE,
        test_stage: str = DEFAULT_PDM_TEST_STAGE,
        product_category: str = DEFAULT_PDM_PRODUCT_CATEGORY,
        change_type: str = DEFAULT_PDM_CHANGE_TYPE,
    ) -> Dict[str, Any]:
        """100% read-only preflight check before irreversible upload to Windchill PDM."""
        conn = self.test_connection(container_oid, parent_oid)
        match_info = self.find_order_folders(
            container_oid,
            parent_oid,
            order_no,
            hospital_name,
            custom_folder_name=folder_name,
        )

        warnings: List[str] = []
        matched_folder = match_info["bestMatch"]
        if target_folder_oid:
            explicit = next(
                (c for c in match_info["candidates"] if c.get("oid") == target_folder_oid),
                None,
            )
            matched_folder = explicit or {
                "oid": target_folder_oid,
                "name": folder_name or match_info["targetName"],
                "is_folder": True,
            }

        candidates = [
            {
                "oid": c["oid"],
                "name": c["name"],
                "url": build_pdm_folder_url(self.base_url, container_oid, c["oid"]),
            }
            for c in match_info["candidates"]
        ]

        if not matched_folder and len(candidates) > 1:
            warnings.append(
                f"在目标目录中发现 {len(candidates)} 个同订单号 [{order_no}] 的已有文件夹，请明确选择复用目录或确认新建名称，避免产生重复目录"
            )
        elif matched_folder and matched_folder["name"] != match_info["targetName"]:
            warnings.append(
                f"已自动匹配到同订单号现有目录「{matched_folder['name']}」，将直接复用该目录而不是新建「{match_info['targetName']}」"
            )

        existing_docs: List[Dict[str, Any]] = []
        probe_folder_oid = parent_oid
        if matched_folder and matched_folder.get("oid"):
            probe_folder_oid = str(matched_folder["oid"])
            existing_items = self.list_folder_items(container_oid, probe_folder_oid)
            existing_docs = [
                {
                    "oid": item["oid"],
                    "name": item["name"],
                    "typeText": item.get("type_text", ""),
                    "state": item.get("state", ""),
                    "number": item.get("number", ""),
                }
                for item in existing_items
                if not item.get("is_folder")
            ]

        file_name = ""
        file_size = 0
        resolved_doc_name = str(doc_name or "").strip()
        if excel_path is not None:
            p = Path(excel_path)
            if not p.is_file():
                raise PdmError(f"待上传的提测单文件不存在: {p}")
            file_name = p.name
            file_size = p.stat().st_size
            if file_size <= 0:
                raise PdmError(f"待上传的提测单文件为空（0 字节）: {file_name}")
            if p.suffix.lower() == ".xlsx":
                header = p.read_bytes()[:4]
                if not header.startswith(b"PK\x03\x04"):
                    raise PdmError(f"文件 {file_name} 不是有效的 .xlsx Excel 文件（缺少 ZIP 文件头）")
            if not resolved_doc_name:
                resolved_doc_name = p.stem

        duplicate_doc = False
        if existing_docs:
            exact_doc = any(
                d["name"].strip() == resolved_doc_name
                for d in existing_docs
                if resolved_doc_name
            )
            if exact_doc:
                duplicate_doc = True
                warnings.append(
                    f"目标订单文件夹中已存在同名文档「{resolved_doc_name}」！PDM 文件上传后无法删除，请确认是否真的需要重复上传"
                )
            else:
                warnings.append(
                    f"目标订单文件夹中已有 {len(existing_docs)} 个文档，请核对后再决定是否继续上传"
                )

        # Read-only form + attributesTable verification against live Windchill
        form_ctx = self._prepare_document_form(
            container_oid,
            probe_folder_oid,
            doc_type=doc_type,
            test_stage=test_stage,
            product_category=product_category,
            change_type=change_type,
        )

        effective_folder_name = (
            matched_folder["name"] if matched_folder else match_info["targetName"]
        )
        effective_folder_oid = str(matched_folder["oid"]) if matched_folder else ""

        return {
            "success": True,
            "readOnly": True,
            "canSubmit": not duplicate_doc and not (not matched_folder and len(candidates) > 1),
            "parentFolderTitle": conn.get("title", ""),
            "parentFolderUrl": build_pdm_folder_url(self.base_url, container_oid, parent_oid),
            "folderAction": "reuse" if matched_folder else "create",
            "folderName": effective_folder_name,
            "folderOid": effective_folder_oid,
            "folderUrl": (
                build_pdm_folder_url(self.base_url, container_oid, effective_folder_oid)
                if effective_folder_oid
                else build_pdm_folder_url(self.base_url, container_oid, parent_oid)
            ),
            "locationDisplay": form_ctx.get("location_display", ""),
            "candidateFolders": candidates,
            "existingDocs": existing_docs,
            "duplicateDocFound": duplicate_doc,
            "docName": resolved_doc_name,
            "fileName": file_name,
            "fileSizeBytes": file_size,
            "docType": form_ctx["resolved_doc_type"],
            "attributes": {
                "testStage": form_ctx["resolved_business"].get("ceshileixing_jieduan", test_stage),
                "productCategory": form_ctx["resolved_business"].get("chanpinfenlei", product_category),
                "changeType": form_ctx["resolved_business"].get("EC_Type", change_type),
            },
            "warnings": warnings,
            "message": (
                f"预检通过：将{'复用现有文件夹' if matched_folder else '新建文件夹'} [{effective_folder_name}] 并上传 [{file_name or resolved_doc_name}]"
                if not warnings
                else f"预检完成（有 {len(warnings)} 条提醒，请仔细确认）"
            ),
        }


def preflight_order_to_pdm(
    pdm_config: Dict[str, Any],
    excel_path: Optional[Path],
    order_no: str,
    hospital_name: str,
    *,
    folder_name: str = "",
    doc_name: Optional[str] = None,
    target_folder_oid: str = "",
) -> Dict[str, Any]:
    """High-level 100% read-only preflight check before submitting a test order to Windchill PDM."""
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
    if not folder_name and (not clean_order or not clean_hosp):
        raise PdmError("订单号和医院名称不能为空，无法执行 PDM 预检")

    target = parse_pdm_folder_url(folder_url, base_url=pdm_url)
    client = WindchillPDMClient(target.base_url, username, password)
    return client.preflight_order(
        target.container_oid,
        target.folder_oid,
        excel_path,
        clean_order,
        clean_hosp,
        folder_name=folder_name,
        doc_name=doc_name,
        target_folder_oid=target_folder_oid,
        doc_type=doc_type,
        test_stage=test_stage,
        product_category=product_category,
        change_type=change_type,
    )


def submit_order_to_pdm(
    pdm_config: Dict[str, Any],
    excel_path: Path,
    order_no: str,
    hospital_name: str,
    log_fn: Optional[Callable[[str, str], None]] = None,
    *,
    folder_name: str = "",
    doc_name: Optional[str] = None,
    target_folder_oid: str = "",
    allow_duplicate_doc: bool = False,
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
    if not folder_name and (not clean_order or not clean_hosp):
        raise PdmError("订单号和医院名称不能为空，无法创建 PDM 订单文件夹")

    target = parse_pdm_folder_url(folder_url, base_url=pdm_url)
    desired_folder_name = str(folder_name or "").strip() or f"{clean_order}{clean_hosp}"

    client = WindchillPDMClient(target.base_url, username, password)
    if target_folder_oid:
        order_folder_oid = str(target_folder_oid).strip()
        order_folder_name = desired_folder_name
        folder_existed = True
        _log(f"[PDM] 使用指定的已有订单文件夹: {order_folder_name} ({order_folder_oid})", "info")
    else:
        _log(f"[PDM] 正在检查目标文件夹中是否已存在订单目录: {desired_folder_name} ...", "info")
        match_info = client.find_order_folders(
            target.container_oid,
            target.folder_oid,
            clean_order,
            clean_hosp,
            custom_folder_name=folder_name,
        )
        matched = match_info["bestMatch"]
        if matched:
            order_folder_oid = str(matched["oid"])
            order_folder_name = str(matched["name"])
            folder_existed = True
            _log(f"[PDM] 订单文件夹已存在，直接复用: {order_folder_name}", "info")
        elif len(match_info["candidates"]) > 1:
            names = "、".join(c["name"] for c in match_info["candidates"][:5])
            raise PdmError(
                f"PDM 目标目录下已存在多个同订单号 [{clean_order}] 的文件夹（{names}），为避免产生无法删除的重复目录，请先在预检界面明确选择要复用的目标文件夹"
            )
        else:
            order_folder_name = desired_folder_name
            folder_existed = False
            _log(f"[PDM] 正在新建订单文件夹: {order_folder_name} ...", "info")
            order_folder_oid = client.create_folder(target.container_oid, target.folder_oid, order_folder_name)
            _log(f"[PDM] 已创建订单文件夹: {order_folder_name}", "info")

    # Prevent accidental duplicate upload into an existing folder (PDM documents cannot be deleted!)
    resolved_doc_name = (doc_name or Path(excel_path).stem).strip()
    if folder_existed and not allow_duplicate_doc:
        existing_items = client.list_folder_items(target.container_oid, order_folder_oid)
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
                f"PDM 文件夹 [{order_folder_name}] 中已存在同名文档 [{resolved_doc_name}]，已阻止重复上传（PDM 文档上传后无法删除）"
            )

    _log(f"[PDM] 正在上传提测单文件并创建文档: {Path(excel_path).name} ...", "info")
    doc_res = client.create_test_order_document(
        target.container_oid,
        order_folder_oid,
        Path(excel_path),
        doc_name=doc_name,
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
