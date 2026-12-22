# -*- coding: utf-8 -*-
"""Unit tests for Windchill PDM uploader, config secret storage, and pipeline integration."""

import json
import sys
import tempfile
import unittest
import urllib.parse
from pathlib import Path
from unittest.mock import MagicMock, patch

SCRIPTS_DIR = Path(__file__).resolve().parents[1]
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from server.profile_store import ProfileStore
from server.secrets import SECRET_MARKER, SecretCodec
from uploaders.pdm import (
    DEFAULT_PDM_CHANGE_TYPE,
    DEFAULT_PDM_DOC_TYPE,
    DEFAULT_PDM_FOLDER_URL,
    DEFAULT_PDM_PRODUCT_CATEGORY,
    DEFAULT_PDM_TEST_STAGE,
    DEFAULT_PDM_URL,
    PdmError,
    WindchillPDMClient,
    _extract_upload_cache_descriptor,
    extract_windchill_base_url,
    parse_pdm_folder_url,
    preflight_order_to_pdm,
    submit_order_to_pdm,
)


class _DummyCodec(SecretCodec):
    def encrypt(self, plaintext: str) -> str:
        return "enc:" + plaintext

    def decrypt(self, ciphertext: str) -> str:
        assert ciphertext.startswith("enc:")
        return ciphertext[4:]


class _FakeHttpResponse:
    def __init__(self, body: str, status: int = 200):
        self._body = body.encode("utf-8")
        self.status = status

    def read(self) -> bytes:
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class TestPdmUrlParsing(unittest.TestCase):
    def test_extract_windchill_base_url(self):
        self.assertEqual(
            extract_windchill_base_url(DEFAULT_PDM_URL),
            "http://yarwardpdm.com.cn:8080/Windchill",
        )
        self.assertEqual(
            extract_windchill_base_url(DEFAULT_PDM_FOLDER_URL),
            "http://yarwardpdm.com.cn:8080/Windchill",
        )

    def test_parse_pdm_folder_url_from_spa_hash(self):
        target = parse_pdm_folder_url(DEFAULT_PDM_FOLDER_URL, base_url=DEFAULT_PDM_URL)
        self.assertEqual(target.base_url, "http://yarwardpdm.com.cn:8080/Windchill")
        self.assertEqual(target.container_oid, "OR:wt.pdmlink.PDMLinkProduct:40252576")
        self.assertEqual(target.folder_oid, "OR:wt.folder.SubFolder:177680081")

    def test_parse_pdm_folder_url_rejects_missing_oid(self):
        with self.assertRaises(PdmError):
            parse_pdm_folder_url("http://yarwardpdm.com.cn:8080/Windchill/app/#ptc1/homepage")

    def test_client_bypasses_system_proxy_by_default(self):
        import urllib.request
        with patch.dict(
            "os.environ",
            {"HTTP_PROXY": "http://127.0.0.1:7890", "HTTPS_PROXY": "http://127.0.0.1:7890"},
            clear=False,
        ):
            with patch.dict("os.environ", {"ZBUILD_PDM_USE_PROXY": ""}, clear=False):
                client = WindchillPDMClient(DEFAULT_PDM_URL, "alice", "secret")
                proxy_handlers = [
                    h for h in client._opener.handlers
                    if isinstance(h, urllib.request.ProxyHandler)
                ]
                # Passing ProxyHandler({}) suppresses urllib's default system/env ProxyHandler
                # and registers zero proxy handlers on the OpenerDirector.
                self.assertEqual(proxy_handlers, [])
                http_handlers = client._opener.handle_open.get("http", [])
                self.assertFalse(any(isinstance(h, urllib.request.ProxyHandler) for h in http_handlers))

            with patch.dict("os.environ", {"ZBUILD_PDM_USE_PROXY": "1"}, clear=False):
                proxied_client = WindchillPDMClient(DEFAULT_PDM_URL, "alice", "secret")
                proxy_handlers = [
                    h for h in proxied_client._opener.handlers
                    if isinstance(h, urllib.request.ProxyHandler)
                ]
                self.assertEqual(len(proxy_handlers), 1)
                self.assertEqual(proxy_handlers[0].proxies.get("http"), "http://127.0.0.1:7890")

    def test_remote_disconnected_retries_get_once_and_diagnoses_fake_ip_without_retrying_post(self):
        import http.client

        # 1) GET retries once and succeeds on second attempt
        fake_opener = MagicMock()
        fake_opener.open.side_effect = [
            http.client.RemoteDisconnected("Remote end closed connection without response"),
            _FakeHttpResponse("<html>ok</html>"),
        ]
        client = WindchillPDMClient(DEFAULT_PDM_URL, "alice", "secret", opener=fake_opener)
        status, body = client._request("/app/")
        self.assertEqual(status, 200)
        self.assertIn("ok", body)
        self.assertEqual(fake_opener.open.call_count, 2)

        # 2) Persistent RemoteDisconnected with Clash TUN fake-ip reports clear diagnostic
        fake_opener2 = MagicMock()
        fake_opener2.open.side_effect = http.client.RemoteDisconnected("Remote end closed connection without response")
        client2 = WindchillPDMClient(DEFAULT_PDM_URL, "alice", "secret", opener=fake_opener2)
        with patch("uploaders.pdm.socket.gethostbyname", return_value="198.18.0.42"):
            with self.assertRaises(PdmError) as ctx:
                client2._request("/app/")
        self.assertIn("198.18.0.42", str(ctx.exception))
        self.assertIn("fake-ip", str(ctx.exception))
        self.assertEqual(fake_opener2.open.call_count, 2)

        # 3) Non-idempotent POST must NEVER be retried on RemoteDisconnected
        fake_opener3 = MagicMock()
        fake_opener3.open.side_effect = http.client.RemoteDisconnected("Remote end closed connection without response")
        client3 = WindchillPDMClient(DEFAULT_PDM_URL, "alice", "secret", opener=fake_opener3)
        with patch("uploaders.pdm.socket.gethostbyname", return_value="192.168.30.118"):
            with self.assertRaises(PdmError) as ctx:
                client3._request("/ptc1/action?u8=1", data=b"a=1")
        self.assertIn("192.168.30.118", str(ctx.exception))
        self.assertEqual(fake_opener3.open.call_count, 1)


class TestWindchillPdmClientFlow(unittest.TestCase):
    def test_submit_order_creates_folder_uploads_cache_and_creates_ticedan_doc(self):
        requests_seen = []

        def fake_open(req, timeout=30):
            url = req.full_url
            body = req.data.decode("utf-8", errors="replace") if req.data else ""
            requests_seen.append((url, body, dict(req.header_items())))

            if url.endswith("/app/"):
                return _FakeHttpResponse("<html>ok</html>")

            if "/ptc1/comp/folderbrowser_table" in url:
                return _FakeHttpResponse(
                    'PTC.ExtJSONTableConfig.chunk ={"id":"1","fromIndex":0,"totalCount":0,"transmissionState":"OPEN","resultState":"SUCCESSFUL"};'
                )

            if "/ptc1/ds?" in url:
                return _FakeHttpResponse(json.dumps([{
                    "id": "1",
                    "fromIndex": 0,
                    "totalCount": 1,
                    "transmissionState": "COMPLETED",
                    "resultState": "SUCCESSFUL",
                    "data": [{
                        "oid": "OR:wt.folder.SubFolder:111111",
                        "name": {"label": "2026-0001其他医院"},
                        "type_icon": {"gui": {"text": "文件夹"}},
                    }],
                }]))

            if "/ptc1/folder/create?" in url:
                return _FakeHttpResponse(
                    '<form name="mainform" method="POST" action="http://yarwardpdm.com.cn:8080/Windchill/ptc1/action?wt.reqGrp=rg1&u8=1">'
                    '<input type="hidden" name="CSRF_NONCE" value="nonce-folder">'
                    '<input type="hidden" name="dialogButton" value="none">'
                    '<input type="hidden" name="operation" value="CREATE">'
                    '<input type="hidden" name="itemTypeInstanceId" value="WCTYPE|wt.folder.SubFolder~~NEW|1">'
                    '<input type="hidden" name="FormProcessorDelegate" value="com.ptc.core.components.forms.NamePropertyProcessor">'
                    '<input type="hidden" name="wizardValidationKey" value="create" disabled>'
                    '<input type="hidden" name="FormProcessorDelegate" value="com.ptc.core.security.delegates.UpdatePermissionsFormDelegate" disabled>'
                    '<input type="text" name="folder$create$OR:wt.folder.SubFolder:177680081$___name_col_name___textbox" value="">'
                    "</form>"
                )

            if "/ptc1/action?" in url and "CreateFolderFormProcessor" in url:
                return _FakeHttpResponse(
                    '<script>var created = "OR:wt.folder.SubFolder:999888";</script>'
                )

            if "/servlet/GetCacheDescriptorServlet?" in url:
                return _FakeHttpResponse(
                    "{'uploadUrl':'http://yarwardpdm.com.cn:8080/Windchill/servlet/WindchillGW/upload','masterUrl':'http://yarwardpdm.com.cn:8080/Windchill/servlet/WindchillGW','cacheDescriptors':['123:456:20']}"
                )

            if "/servlet/WindchillGW/upload" in url:
                return _FakeHttpResponse(
                    '<html><form>'
                    '<input type="hidden" name="uploadFeedback" value="">'
                    '<input type="hidden" name="masterUrl" value="http://yarwardpdm.com.cn:8080/Windchill/servlet/WindchillGW">'
                    '<input type="hidden" name="primaryFilepathInput" value="123:456:20:cached">'
                    "</form></html>"
                )

            if "/netmarkets/jsp/components/resetItemTypeInstanceId.jsp" in url:
                return _FakeHttpResponse("WCTYPE|wt.doc.WTDocument|cn.com.ticedan~~NEW|9999")

            if "/ptc1/document/create?" in url:
                return _FakeHttpResponse(
                    '<form name="mainform" method="POST" action="http://yarwardpdm.com.cn:8080/Windchill/ptc1/action?wt.reqGrp=rg2&u8=1">'
                    '<input type="hidden" name="CSRF_NONCE" value="nonce-doc">'
                    '<input type="hidden" name="dialogButton" value="none">'
                    '<input type="hidden" name="operation" value="CREATE">'
                    '<input type="hidden" name="itemTypeInstanceId" value="WCTYPE|wt.doc.WTDocument~~NEW|2">'
                    '<input type="hidden" name="FormProcessorDelegate" value="com.ptc.windchill.enterprise.attachments.forms.PrimaryAttachmentSubFormProcessor">'
                    '<input type="hidden" name="FormProcessorDelegate" value="com.ptc.core.components.forms.KeepCheckedOutDelegate">'
                    '<input type="hidden" name="wizardValidationKey" value="create" disabled>'
                    '<select id="createType" name="doc$create$___createType___combobox"><option value="wt.doc.WTDocument|cn.com.ticedan">提测单</option></select>'
                    '<input type="file" name="___PRIMARY_FILE_wt.content.ApplicationData:999_cachedContentDescriptor___textbox">'
                    '<input type="hidden" name="CSRF_NONCE" id="CSRF_NONCE" value="">'
                    "</form>"
                )

            if "/ptc1/tcomp/attributesTable?" in url:
                return _FakeHttpResponse(
                    '<input type="text" name="tcomp$attributesTable$OR:wt.folder.SubFolder:999888$___name_col_name___textbox" value="">'
                    '<input type="radio" name="tcomp$attributesTable$___Location_col_overrideFolder___radio" value="List" checked>'
                    '<input type="hidden" name="selectedFolderFromFolderContext" value="wt.folder.SubFolder:999888">'
                    '<select id="ceshileixing_jieduan" name="attr$ceshileixing"><option value="特殊订单" selected>特殊订单</option></select>'
                    '<select id="chanpinfenlei" name="attr$chanpinfenlei"><option value="智慧病房" selected>智慧病房</option></select>'
                    '<select id="EC_Type" name="attr$EC_Type"><option value="计算机软件更改" selected>计算机软件更改</option></select>'
                )

            if "/ptc1/action?" in url and "CreateDocFormProcessor" in url:
                return _FakeHttpResponse(
                    '<script>var doc = "OR:wt.doc.WTDocument:777666";</script>'
                )

            raise AssertionError(f"Unexpected URL: {url}")

        fake_opener = MagicMock()
        fake_opener.open.side_effect = fake_open

        with tempfile.TemporaryDirectory() as td:
            excel = Path(td) / "2026-2417-宣城市中心医院医院提测单.xlsx"
            excel.write_bytes(b"PK\x03\x04fake-xlsx-content")

            with patch("uploaders.pdm.urllib.request.build_opener", return_value=fake_opener):
                res = submit_order_to_pdm(
                    {
                        "url": DEFAULT_PDM_URL,
                        "folder_url": DEFAULT_PDM_FOLDER_URL,
                        "username": "alice",
                        "password": "secret",
                    },
                    excel,
                    "2026-2417",
                    "宣城市中心医院",
                )

        self.assertTrue(res["success"])
        self.assertEqual(res["folderName"], "2026-2417宣城市中心医院")
        self.assertEqual(res["folderOid"], "OR:wt.folder.SubFolder:999888")
        self.assertFalse(res["folderExisted"])
        self.assertEqual(res["docOid"], "OR:wt.doc.WTDocument:777666")
        self.assertIn("OR%3Awt.folder.SubFolder%3A999888", res["folderUrl"])

        # Verify folder creation POST payload (no duplicate delegates, wizardValidationKey included)
        folder_posts = [b for u, b, _ in requests_seen if "CreateFolderFormProcessor" in u and "/ptc1/action?" in u]
        self.assertEqual(len(folder_posts), 1)
        folder_pairs = urllib.parse.parse_qsl(folder_posts[0])
        folder_form = dict(folder_pairs)
        self.assertEqual(folder_form["dialogButton"], "okButton")
        self.assertEqual(folder_form["wizardValidationKey"], "create")
        folder_delegates = [v for k, v in folder_pairs if k == "FormProcessorDelegate"]
        self.assertEqual(folder_delegates.count("com.ptc.core.components.forms.NamePropertyProcessor"), 1)
        self.assertIn("com.ptc.core.security.delegates.UpdatePermissionsFormDelegate", folder_delegates)
        self.assertEqual(
            folder_form["folder$create$OR:wt.folder.SubFolder:177680081$___name_col_name___textbox"],
            "2026-2417宣城市中心医院",
        )

        # Verify document creation POST payload (no duplicate delegates or empty CSRF, form validated before cache upload)
        urls_seen = [u for u, _, _ in requests_seen]
        self.assertLess(
            next(i for i, u in enumerate(urls_seen) if "/ptc1/tcomp/attributesTable?" in u),
            next(i for i, u in enumerate(urls_seen) if "/servlet/GetCacheDescriptorServlet?" in u),
        )
        doc_posts = [b for u, b, _ in requests_seen if "CreateDocFormProcessor" in u and "/ptc1/action?" in u]
        self.assertEqual(len(doc_posts), 1)
        doc_pairs = urllib.parse.parse_qsl(doc_posts[0])
        doc_form = dict(doc_pairs)
        self.assertEqual(doc_form["wizardValidationKey"], "create")
        self.assertEqual(doc_form["itemTypeInstanceId"], "WCTYPE|wt.doc.WTDocument|cn.com.ticedan~~NEW|9999")
        doc_delegates = [v for k, v in doc_pairs if k == "FormProcessorDelegate"]
        self.assertEqual(
            doc_delegates.count("com.ptc.windchill.enterprise.attachments.forms.PrimaryAttachmentSubFormProcessor"),
            1,
        )
        self.assertEqual(
            doc_delegates.count("com.ptc.core.components.forms.KeepCheckedOutDelegate"),
            1,
        )
        self.assertEqual([v for k, v in doc_pairs if k == "CSRF_NONCE"], ["nonce-doc"])
        self.assertEqual(doc_form["doc$create$___createType___combobox"], DEFAULT_PDM_DOC_TYPE)
        self.assertEqual(doc_form["attr$ceshileixing"], DEFAULT_PDM_TEST_STAGE)
        self.assertEqual(doc_form["attr$chanpinfenlei"], DEFAULT_PDM_PRODUCT_CATEGORY)
        self.assertEqual(doc_form["attr$EC_Type"], DEFAULT_PDM_CHANGE_TYPE)
        self.assertEqual(doc_form["Upload_Preference"], "HTML5")
        self.assertEqual(
            doc_form["___PRIMARY_FILE_wt.content.ApplicationData:999_cachedContentDescriptor___textbox"],
            "123:456:20:cached",
        )
        self.assertEqual(
            doc_form["___PRIMARY_FILE_wt.content.ApplicationData:999_fileName___textbox"],
            "2026-2417-宣城市中心医院医院提测单.xlsx",
        )
        self.assertEqual(
            doc_form["tcomp$attributesTable$OR:wt.folder.SubFolder:999888$___name_col_name___textbox"],
            "2026-2417-宣城市中心医院医院提测单",
        )

    def test_submit_order_reuses_existing_folder(self):
        def fake_open(req, timeout=30):
            url = req.full_url
            if url.endswith("/app/"):
                return _FakeHttpResponse("<html>ok</html>")
            if "/ptc1/comp/folderbrowser_table" in url:
                if "555444" in url:
                    return _FakeHttpResponse(
                        'PTC.ExtJSONTableConfig.chunk ={"id":"6","fromIndex":0,"totalCount":0,"transmissionState":"COMPLETED","resultState":"SUCCESSFUL","data":[]};'
                    )
                return _FakeHttpResponse(
                    'PTC.ExtJSONTableConfig.chunk ={"id":"2","fromIndex":0,"totalCount":0,"transmissionState":"OPEN","resultState":"SUCCESSFUL"};'
                )
            if "/ptc1/ds?" in url:
                return _FakeHttpResponse(json.dumps([{
                    "id": "2",
                    "transmissionState": "COMPLETED",
                    "data": [{
                        "oid": "OR:wt.folder.SubFolder:555444",
                        "name": {"label": "2026-2417 -宣城市中心医院"},
                        "type_icon": {"gui": {"text": "文件夹"}},
                    }],
                }]))
            if "/netmarkets/jsp/components/resetItemTypeInstanceId.jsp" in url:
                return _FakeHttpResponse("WCTYPE|wt.doc.WTDocument|cn.com.ticedan~~NEW|555")
            if "/ptc1/folder/create?" in url:
                raise AssertionError("Should not create folder when it already exists")
            if "/servlet/GetCacheDescriptorServlet?" in url:
                return _FakeHttpResponse(
                    "{'uploadUrl':'http://yarwardpdm.com.cn:8080/Windchill/servlet/WindchillGW/upload','masterUrl':'http://yarwardpdm.com.cn:8080/Windchill/servlet/WindchillGW','cacheDescriptors':['1:2:3']}"
                )
            if "/servlet/WindchillGW/upload" in url:
                return _FakeHttpResponse(
                    '<form><input name="uploadFeedback" value=""><input name="a" value="b"><input name="c" value="1:2:3"></form>'
                )
            if "/ptc1/document/create?" in url:
                return _FakeHttpResponse(
                    '<form name="mainform" method="POST" action="http://yarwardpdm.com.cn:8080/Windchill/ptc1/action?u8=1">'
                    '<input type="hidden" name="CSRF_NONCE" value="nonce-doc">'
                    '<input type="hidden" name="itemTypeInstanceId" value="WCTYPE|wt.doc.WTDocument~~NEW|2">'
                    '<select id="createType" name="ct"><option value="wt.doc.WTDocument|cn.com.ticedan">提测单</option></select>'
                    '<input type="file" name="___PRIMARY_FILE_wt.content.ApplicationData:1_cachedContentDescriptor___textbox">'
                    "</form>"
                )
            if "/ptc1/tcomp/attributesTable?" in url:
                return _FakeHttpResponse(
                    '<input type="text" name="tcomp$___name_col_name___textbox" value="">'
                    '<select id="ceshileixing_jieduan" name="s1"><option value="特殊订单" selected>特殊订单</option></select>'
                    '<select id="chanpinfenlei" name="s2"><option value="智慧病房" selected>智慧病房</option></select>'
                    '<select id="EC_Type" name="s3"><option value="计算机软件更改" selected>计算机软件更改</option></select>'
                )
            if "/ptc1/action?" in url:
                return _FakeHttpResponse('<script>var ok = "OR:wt.doc.WTDocument:888";</script>')
            raise AssertionError(f"Unexpected URL: {url}")

        fake_opener = MagicMock()
        fake_opener.open.side_effect = fake_open

        with tempfile.TemporaryDirectory() as td:
            excel = Path(td) / "2026-2417-宣城市中心医院医院提测单.xlsx"
            excel.write_bytes(b"fake")
            with patch("uploaders.pdm.urllib.request.build_opener", return_value=fake_opener):
                res = submit_order_to_pdm(
                    {"username": "alice", "password": "secret"},
                    excel,
                    "2026-2417",
                    "宣城市中心医院",
                )
        self.assertTrue(res["success"])
        self.assertTrue(res["folderExisted"])
        self.assertEqual(res["folderOid"], "OR:wt.folder.SubFolder:555444")
        self.assertEqual(res["folderName"], "2026-2417 -宣城市中心医院")

    def test_inline_completed_chunk_and_readonly_preflight_and_duplicate_block(self):
        requests_seen = []

        def fake_open(req, timeout=30):
            url = req.full_url
            requests_seen.append(url)
            if url.endswith("/app/"):
                return _FakeHttpResponse("<html>ok</html>")
            if "/ptc1/tcomp/infoPage?" in url:
                return _FakeHttpResponse("PTC.navigation.setPageTitle('文件夹: 2026年提测单');")
            if "/ptc1/comp/folderbrowser_table" in url:
                if "195104043" in url:
                    # Exact real Windchill inline COMPLETED chunk structure with nested braces
                    inline_chunk = json.dumps({
                        "id": "6",
                        "fromIndex": 0,
                        "totalCount": 1,
                        "transmissionState": "COMPLETED",
                        "resultState": "SUCCESSFUL",
                        "data": [{
                            "oid": "VR:wt.doc.WTDocument:195104057",
                            "name": {"tooltip": "2026-2390-湖北省第三人民医院医院提测单"},
                            "type_icon": {"gui": {"text": "提测单"}},
                            "state": {"gui": {"comparable": "已发布"}},
                            "number": {"gui": {"comparable": "50114014375"}},
                        }],
                    })
                    return _FakeHttpResponse(f"PTC.ExtJSONTableConfig.chunk ={inline_chunk};")
                return _FakeHttpResponse(
                    'PTC.ExtJSONTableConfig.chunk ={"id":"4","fromIndex":0,"totalCount":0,"transmissionState":"OPEN","resultState":"SUCCESSFUL"};'
                )
            if "/ptc1/ds?" in url:
                return _FakeHttpResponse(json.dumps([{
                    "id": "4",
                    "transmissionState": "COMPLETED",
                    "data": [{
                        "oid": "OR:wt.folder.SubFolder:195104043",
                        "name": {"tooltip": "2026-2390-湖北省第三人民医院"},
                        "type_icon": {"gui": {"text": "文件夹"}},
                    }],
                }]))
            if "/netmarkets/jsp/components/resetItemTypeInstanceId.jsp" in url:
                return _FakeHttpResponse("WCTYPE|wt.doc.WTDocument|cn.com.ticedan~~NEW|321")
            if "/ptc1/document/create?" in url:
                return _FakeHttpResponse(
                    '<form name="mainform" method="POST" action="http://yarwardpdm.com.cn:8080/Windchill/ptc1/action?u8=1">'
                    '<input type="hidden" name="CSRF_NONCE" value="nonce-doc">'
                    '<input type="hidden" name="itemTypeInstanceId" value="WCTYPE|wt.doc.WTDocument~~NEW|2">'
                    '<select id="createType" name="ct"><option value="wt.doc.WTDocument|cn.com.ticedan">提测单</option></select>'
                    '<input type="file" name="___PRIMARY_FILE_wt.content.ApplicationData:1_cachedContentDescriptor___textbox">'
                    "</form>"
                )
            if "/ptc1/tcomp/attributesTable?" in url:
                return _FakeHttpResponse(
                    '<input type="text" name="tcomp$___name_col_name___textbox" value="">'
                    '<select id="ceshileixing_jieduan" name="s1"><option value="特殊订单">特殊订单</option></select>'
                    '<select id="chanpinfenlei" name="s2"><option value="智慧病房">智慧病房</option></select>'
                    '<select id="EC_Type" name="s3"><option value="计算机软件更改">计算机软件更改</option></select>'
                )
            raise AssertionError(f"Unexpected write/unknown URL during read-only preflight: {url}")

        fake_opener = MagicMock()
        fake_opener.open.side_effect = fake_open

        with tempfile.TemporaryDirectory() as td:
            excel = Path(td) / "2026-2390-湖北省第三人民医院医院提测单.xlsx"
            excel.write_bytes(b"PK\x03\x04fake-xlsx-content")
            with patch("uploaders.pdm.urllib.request.build_opener", return_value=fake_opener):
                pre = preflight_order_to_pdm(
                    {"username": "alice", "password": "secret"},
                    excel,
                    "2026-2390",
                    "湖北省第三人民医院",
                )
                self.assertTrue(pre["success"])
                self.assertTrue(pre["readOnly"])
                self.assertEqual(pre["folderAction"], "reuse")
                self.assertEqual(pre["folderOid"], "OR:wt.folder.SubFolder:195104043")
                self.assertEqual(len(pre["existingDocs"]), 1)
                self.assertTrue(pre["duplicateDocFound"])
                self.assertFalse(pre["canSubmit"])
                # Strictly zero write calls made
                self.assertFalse(any("/ptc1/action" in u or "GetCacheDescriptorServlet" in u or "WindchillGW" in u for u in requests_seen))

                # Duplicate upload into existing folder must be blocked unless allow_duplicate_doc=True
                with self.assertRaises(PdmError) as ctx:
                    submit_order_to_pdm(
                        {"username": "alice", "password": "secret"},
                        excel,
                        "2026-2390",
                        "湖北省第三人民医院",
                    )
                self.assertIn("已存在同名文档", str(ctx.exception))

    def test_upload_cache_descriptor_extraction_is_strict_and_ignores_urls(self):
        # Must extract formResult[2] (cached descriptor), never formResult[1] URL containing ':'
        html_ok = (
            '<html><form>'
            '<input type="hidden" name="uploadFeedback" value="">'
            '<input type="hidden" name="masterUrl" value="http://yarwardpdm.com.cn:8080/Windchill/servlet/WindchillGW">'
            '<input type="hidden" name="primaryFilepathInput" value="9486424:9568308:12345:cached">'
            '</form></html>'
        )
        self.assertEqual(_extract_upload_cache_descriptor(html_ok), "9486424:9568308:12345:cached")

        # Must NEVER silently succeed when formResult[2] is missing (even if uploadFeedback exists)
        html_missing = '<html><form><input type="hidden" name="uploadFeedback" value=""></form></html>'
        with self.assertRaises(PdmError):
            _extract_upload_cache_descriptor(html_missing)


class TestPdmProfileSecretPersistence(unittest.TestCase):
    def test_pdm_password_is_encrypted_masked_and_preserved_across_saves(self):
        with tempfile.TemporaryDirectory() as td:
            store = ProfileStore(Path(td), codec=_DummyCodec())
            try:
                initial = store.get_public("p1")
                saved = store.save(
                    "p1",
                    {
                        "pdm": {
                            "enabled": True,
                            "url": DEFAULT_PDM_URL,
                            "folder_url": DEFAULT_PDM_FOLDER_URL,
                            "username": "alice",
                            "password": "my-pdm-secret",
                        }
                    },
                    initial["revision"],
                )
                self.assertTrue(saved["secretStatus"]["pdmPassword"])
                self.assertEqual(saved["config"]["pdm"]["password"], SECRET_MARKER)
                self.assertEqual(
                    store.get_execution_config("p1")["pdm"]["password"],
                    "my-pdm-secret",
                )

                # Saving again with [configured] preserves encrypted password
                saved2 = store.save(
                    "p1",
                    {
                        "pdm": {
                            "enabled": True,
                            "url": DEFAULT_PDM_URL,
                            "folder_url": "http://yarwardpdm.com.cn:8080/Windchill/app/#ptc1/tcomp/infoPage?ContainerOid=OR%3Awt.pdmlink.PDMLinkProduct%3A40252576&oid=OR%3Awt.folder.SubFolder%3A999&u8=1",
                            "username": "alice",
                            "password": SECRET_MARKER,
                        }
                    },
                    saved["revision"],
                )
                self.assertTrue(saved2["secretStatus"]["pdmPassword"])
                self.assertEqual(
                    store.get_execution_config("p1")["pdm"]["password"],
                    "my-pdm-secret",
                )
            finally:
                store.close()


class TestPipelinePdmToggle(unittest.TestCase):
    def _make_pipeline(self, order_dir: Path, *, create_order_dir: bool, upload_to_pdm: bool, build_success: bool):
        from core.models import ProjectRunRecord
        from workflow.pipeline import Pipeline

        cfg = {
            "mode": "local",
            "order_dir_path": str(order_dir),
            "createOrderDir": create_order_dir,
            "uploadToPdm": upload_to_pdm,
            "orderNo": "2026-2417",
            "hospitalName": "宣城市中心医院",
            "projects": [{"name": "demo", "path": str(order_dir), "branch": "main", "enabled": True}],
            "pdm": {
                "url": DEFAULT_PDM_URL,
                "folder_url": DEFAULT_PDM_FOLDER_URL,
                "username": "alice",
                "password": "secret",
            },
        }
        pipeline = Pipeline(cfg)
        pipeline.history_store = MagicMock()
        pipeline._run_projects = MagicMock(
            return_value=[ProjectRunRecord(project_name="demo", branch="main", success=build_success)]
        )
        return pipeline

    def test_pipeline_skips_pdm_when_upload_toggle_is_off(self):
        with tempfile.TemporaryDirectory() as td:
            pipeline = self._make_pipeline(Path(td), create_order_dir=True, upload_to_pdm=False, build_success=True)
            with patch("uploaders.pdm.submit_order_to_pdm") as mock_submit:
                record = pipeline.run()
            self.assertTrue(record.success)
            mock_submit.assert_not_called()

    def test_pipeline_uploads_pdm_when_toggle_on_and_build_succeeds(self):
        with tempfile.TemporaryDirectory() as td:
            pipeline = self._make_pipeline(Path(td), create_order_dir=True, upload_to_pdm=True, build_success=True)
            with patch("uploaders.pdm.submit_order_to_pdm", return_value={"success": True, "folderUrl": "http://pdm/folder"}) as mock_submit:
                record = pipeline.run()
            self.assertTrue(record.success)
            mock_submit.assert_called_once()

    def test_pipeline_skips_pdm_when_build_fails(self):
        with tempfile.TemporaryDirectory() as td:
            pipeline = self._make_pipeline(Path(td), create_order_dir=True, upload_to_pdm=True, build_success=False)
            with patch("uploaders.pdm.submit_order_to_pdm") as mock_submit:
                record = pipeline.run()
            self.assertFalse(record.success)
            mock_submit.assert_not_called()

    def test_pipeline_fails_run_when_pdm_upload_raises(self):
        with tempfile.TemporaryDirectory() as td:
            pipeline = self._make_pipeline(Path(td), create_order_dir=True, upload_to_pdm=True, build_success=True)
            with patch("uploaders.pdm.submit_order_to_pdm", side_effect=PdmError("boom")):
                record = pipeline.run()
            self.assertFalse(record.success)


if __name__ == "__main__":
    unittest.main()
