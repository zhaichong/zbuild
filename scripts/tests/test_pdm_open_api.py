# -*- coding: utf-8 -*-
"""Integration tests for the Open PDM API (/api/open/pdm/*)."""

import base64
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

import aiohttp
from aiohttp import web

SCRIPTS_DIR = Path(__file__).resolve().parents[1]
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from server.app import create_app


class TestPdmOpenApi(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.app = create_app(data_dir=Path(self._tmp.name))
        self.runner = web.AppRunner(self.app)
        await self.runner.setup()
        self.site = web.TCPSite(self.runner, "127.0.0.1", 0)
        await self.site.start()
        port = self.site._server.sockets[0].getsockname()[1]
        self.base_url = f"http://127.0.0.1:{port}"
        self.client = aiohttp.ClientSession()

    async def asyncTearDown(self):
        await self.client.close()
        await self.runner.cleanup()
        self._tmp.cleanup()

    @staticmethod
    def _basic_headers(user="alice", pwd="secret"):
        token = base64.b64encode(f"{user}:{pwd}".encode("utf-8")).decode("ascii")
        return {"Authorization": f"Basic {token}"}

    async def test_docs_and_openapi_spec(self):
        async with self.client.get(f"{self.base_url}/api/open/pdm/docs") as resp:
            self.assertEqual(resp.status, 200)
            html = await resp.text()
            self.assertIn("/api/open/pdm/preflight", html)
            self.assertIn("/api/open/pdm/submit-order", html)
            self.assertNotIn("zbuild_profile", resp.cookies)

        async with self.client.get(f"{self.base_url}/api/open/pdm/openapi.json") as resp:
            self.assertEqual(resp.status, 200)
            spec = await resp.json()
            self.assertEqual(spec["openapi"], "3.0.3")
            self.assertIn("/api/open/pdm/preflight", spec["paths"])
            self.assertIn("/api/open/pdm/submit-order", spec["paths"])
            self.assertIn("/api/open/pdm/folders", spec["paths"])
            self.assertIn("/api/open/pdm/documents", spec["paths"])
            submit_props = spec["paths"]["/api/open/pdm/submit-order"]["post"]["requestBody"]["content"]["application/json"]["schema"]["properties"]
            self.assertIn("targetFolderOid", submit_props)
            self.assertIn("allowDuplicateDoc", submit_props)
            doc_props = spec["paths"]["/api/open/pdm/documents"]["post"]["requestBody"]["content"]["application/json"]["schema"]["properties"]
            self.assertIn("allowDuplicateDoc", doc_props)

    async def test_open_pdm_cors_allowed_without_weakening_internal_routes(self):
        headers = {"Origin": "http://other-internal-app.local"}
        async with self.client.options(f"{self.base_url}/api/open/pdm/submit-order", headers=headers) as resp:
            self.assertEqual(resp.status, 204)
            self.assertEqual(resp.headers.get("Access-Control-Allow-Origin"), "http://other-internal-app.local")
            self.assertIn("Authorization", resp.headers.get("Access-Control-Allow-Headers", ""))
            self.assertIn("X-API-Key", resp.headers.get("Access-Control-Allow-Headers", ""))
            self.assertNotIn("zbuild_profile", resp.cookies)

        # Internal APIs must still reject cross-origin requests
        async with self.client.get(f"{self.base_url}/api/health", headers=headers) as resp:
            self.assertEqual(resp.status, 403)

    async def test_optional_api_key_and_ssrf_blocking(self):
        self.app["pdm_api_key"] = "top-secret-key"

        async with self.client.post(
            f"{self.base_url}/api/open/pdm/test",
            json={},
            headers=self._basic_headers(),
        ) as resp:
            self.assertEqual(resp.status, 401)

        # Valid API key but blocked loopback PDM host -> 400 SSRF rejection
        headers = {**self._basic_headers(), "X-API-Key": "top-secret-key"}
        async with self.client.post(
            f"{self.base_url}/api/open/pdm/test",
            json={"pdmUrl": "http://127.0.0.1:8080/Windchill/app/"},
            headers=headers,
        ) as resp:
            self.assertEqual(resp.status, 400)
            data = await resp.json()
            self.assertFalse(data["success"])
            self.assertIn("不允许访问", data["message"])

    async def test_test_and_list_folders_with_basic_auth(self):
        mock_client = MagicMock()
        mock_client.test_connection.return_value = {"success": True, "title": "文件夹: 2026年提测单"}
        mock_client.list_folder_items.return_value = [
            {"oid": "OR:wt.folder.SubFolder:1", "name": "2026-2417宣城市中心医院", "is_folder": True, "type_text": "文件夹"},
            {"oid": "OR:wt.doc.WTDocument:2", "name": "2026-2417说明", "is_folder": False, "type_text": "提测单"},
        ]

        with patch("server.pdm_open_api.WindchillPDMClient", return_value=mock_client):
            async with self.client.post(
                f"{self.base_url}/api/open/pdm/test",
                json={},
                headers=self._basic_headers(),
            ) as resp:
                self.assertEqual(resp.status, 200)
                data = await resp.json()
                self.assertTrue(data["success"])
                self.assertEqual(data["title"], "文件夹: 2026年提测单")

            async with self.client.post(
                f"{self.base_url}/api/open/pdm/folders/list",
                json={"keyword": "宣城", "onlyFolders": True},
                headers=self._basic_headers(),
            ) as resp:
                self.assertEqual(resp.status, 200)
                data = await resp.json()
                self.assertTrue(data["success"])
                self.assertEqual(data["total"], 1)
                self.assertEqual(data["items"][0]["name"], "2026-2417宣城市中心医院")
                self.assertIn("OR%3Awt.folder.SubFolder%3A1", data["items"][0]["url"])

    async def test_create_folder_and_upload_document_base64(self):
        mock_client = MagicMock()
        mock_client.find_subfolder.return_value = None
        mock_client.list_folder_items.return_value = []
        mock_client.create_folder.return_value = "OR:wt.folder.SubFolder:777"
        mock_client.create_test_order_document.return_value = {
            "success": True,
            "docName": "custom-test-order",
            "fileName": "custom-test-order.xlsx",
            "docOid": "OR:wt.doc.WTDocument:888",
        }

        with patch("server.pdm_open_api.WindchillPDMClient", return_value=mock_client):
            async with self.client.post(
                f"{self.base_url}/api/open/pdm/folders",
                json={"orderNo": "2026-2417", "hospitalName": "宣城市中心医院"},
                headers=self._basic_headers(),
            ) as resp:
                self.assertEqual(resp.status, 200)
                data = await resp.json()
                self.assertTrue(data["success"])
                self.assertEqual(data["folderName"], "2026-2417宣城市中心医院")
                self.assertEqual(data["folderOid"], "OR:wt.folder.SubFolder:777")
                self.assertFalse(data["folderExisted"])

            async with self.client.post(
                f"{self.base_url}/api/open/pdm/documents",
                json={
                    "fileName": "custom-test-order.xlsx",
                    "fileBase64": base64.b64encode(b"PK\x03\x04xlsx").decode("ascii"),
                    "containerOid": "OR:wt.pdmlink.PDMLinkProduct:40252576",
                    "folderOid": "OR:wt.folder.SubFolder:777",
                },
                headers=self._basic_headers(),
            ) as resp:
                self.assertEqual(resp.status, 200)
                data = await resp.json()
                self.assertTrue(data["success"])
                self.assertEqual(data["docOid"], "OR:wt.doc.WTDocument:888")

            # Duplicate document blocked by default
            mock_client.list_folder_items.return_value = [
                {"oid": "OR:wt.doc.WTDocument:888", "name": "custom-test-order", "is_folder": False}
            ]
            async with self.client.post(
                f"{self.base_url}/api/open/pdm/documents",
                json={
                    "fileName": "custom-test-order.xlsx",
                    "fileBase64": base64.b64encode(b"PK\x03\x04xlsx").decode("ascii"),
                    "containerOid": "OR:wt.pdmlink.PDMLinkProduct:40252576",
                    "folderOid": "OR:wt.folder.SubFolder:777",
                },
                headers=self._basic_headers(),
            ) as resp:
                self.assertEqual(resp.status, 400)
                data = await resp.json()
                self.assertFalse(data["success"])
                self.assertIn("已存在同名文档", data["message"])

            # Allowed when allowDuplicateDoc=True
            async with self.client.post(
                f"{self.base_url}/api/open/pdm/documents",
                json={
                    "fileName": "custom-test-order.xlsx",
                    "fileBase64": base64.b64encode(b"PK\x03\x04xlsx").decode("ascii"),
                    "containerOid": "OR:wt.pdmlink.PDMLinkProduct:40252576",
                    "folderOid": "OR:wt.folder.SubFolder:777",
                    "allowDuplicateDoc": True,
                },
                headers=self._basic_headers(),
            ) as resp:
                self.assertEqual(resp.status, 200)
                data = await resp.json()
                self.assertTrue(data["success"])

    async def test_submit_order_multipart_and_auto_generated_excel(self):
        captured = []

        def fake_submit(pdm_cfg, excel_path, order_no, hospital_name):
            p = Path(excel_path)
            self.assertTrue(p.is_file())
            captured.append((p.name, p.stat().st_size, order_no, hospital_name))
            return {
                "success": True,
                "folderOid": "OR:wt.folder.SubFolder:900",
                "folderName": f"{order_no}{hospital_name}",
                "folderExisted": False,
                "folderUrl": "http://yarwardpdm.com.cn:8080/Windchill/app/#folder",
                "docName": p.stem,
                "docOid": "OR:wt.doc.WTDocument:901",
                "fileName": p.name,
                "message": "ok",
            }

        with patch("server.pdm_open_api.submit_order_to_pdm", side_effect=fake_submit):
            # Mode 1: multipart/form-data upload
            form = aiohttp.FormData()
            form.add_field("orderNo", "2026-2417")
            form.add_field("hospitalName", "宣城市中心医院")
            form.add_field(
                "file",
                b"PK\x03\x04custom-bytes",
                filename="2026-2417-宣城市中心医院医院提测单.xlsx",
                content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            )
            async with self.client.post(
                f"{self.base_url}/api/open/pdm/submit-order",
                data=form,
                headers=self._basic_headers(),
            ) as resp:
                self.assertEqual(resp.status, 200)
                data = await resp.json()
                self.assertTrue(data["success"])
                self.assertFalse(data["generatedExcel"])

            # Mode 2: pure JSON without file -> auto-generates Excel from official template
            async with self.client.post(
                f"{self.base_url}/api/open/pdm/submit-order",
                json={
                    "orderNo": "2026-2417",
                    "hospitalName": "宣城市中心医院",
                    "orderNotes": "1、看板首页模版修改",
                },
                headers=self._basic_headers(),
            ) as resp:
                self.assertEqual(resp.status, 200)
                data = await resp.json()
                self.assertTrue(data["success"])
                self.assertTrue(data["generatedExcel"])

        self.assertEqual(len(captured), 2)
        self.assertEqual(captured[0][0], "2026-2417-宣城市中心医院医院提测单.xlsx")
        self.assertEqual(captured[1][0], "2026-2417-宣城市中心医院医院提测单.xlsx")
        self.assertGreater(captured[1][1], 1000)

    async def test_open_pdm_preflight_endpoint(self):
        with patch(
            "server.pdm_open_api.preflight_order_to_pdm",
            return_value={
                "success": True,
                "readOnly": True,
                "canSubmit": True,
                "folderAction": "reuse",
                "folderName": "2026-2417宣城市中心医院",
                "existingDocs": [],
                "warnings": [],
                "message": "预检通过",
            },
        ) as mock_pre:
            async with self.client.post(
                f"{self.base_url}/api/open/pdm/preflight",
                json={"orderNo": "2026-2417", "hospitalName": "宣城市中心医院"},
                headers=self._basic_headers(),
            ) as resp:
                self.assertEqual(resp.status, 200)
                data = await resp.json()
                self.assertTrue(data["success"])
                self.assertTrue(data["readOnly"])
                self.assertEqual(data["folderAction"], "reuse")
            mock_pre.assert_called_once()


if __name__ == "__main__":
    unittest.main()
