# -*- coding: utf-8 -*-
"""Unit tests for 4-way concurrency, build accel env passthrough, and batch svnmucc."""

import os
import subprocess
import sys
import tempfile
import time
import types
import unittest
from pathlib import Path
from unittest.mock import patch

SCRIPTS_DIR = Path(__file__).resolve().parent.parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from core.config import default_config, normalize_config
from core.history import HistoryStore
from core.models import StepStatus
from git.build import build_project
from server import runner_service as runner_service_mod
from server.app import create_app, frontend_config_to_py, py_config_to_frontend
from server.secrets import SecretCodec
from server.task_manager import TaskManager
from server.task_store import TaskStore
from server.workspace import WorkspaceManager
from uploaders.base import UploadResult
from uploaders import svn as svn_mod
from uploaders.svn import (
    UPGRADE_DOC_NAME,
    _svn_temp_dir,
    resolve_project_svn_target,
    upload_artifact,
    upload_artifact_svnmucc,
    upload_artifacts_batch_svnmucc,
)
from workflow.pipeline import Pipeline
from workflow.step_fns import step_build, step_upload_svn
from workflow.steps import StepContext, StepDefinition, StepResult


class _DummyCodec(SecretCodec):
    def encrypt(self, plaintext: str) -> str:
        return plaintext

    def decrypt(self, ciphertext: str) -> str:
        return ciphertext


class TestConcurrencyAndConfigDefaults(unittest.TestCase):
    def test_default_config_and_normalize_defaults(self):
        cfg = default_config()
        self.assertEqual(cfg["max_concurrent"], 4)
        self.assertTrue(cfg["skip_typecheck"])
        self.assertTrue(cfg["build_accel"])
        self.assertTrue(cfg["batch_svn_commit"])

        norm_empty = normalize_config({})
        self.assertEqual(norm_empty["max_concurrent"], 4)
        self.assertTrue(norm_empty["skip_typecheck"])
        self.assertTrue(norm_empty["build_accel"])
        self.assertTrue(norm_empty["batch_svn_commit"])

        # Explicit values & clamping preserved
        norm_explicit = normalize_config({
            "max_concurrent": 2,
            "skip_typecheck": False,
            "build_accel": "0",
            "batch_svn_commit": "false",
        })
        self.assertEqual(norm_explicit["max_concurrent"], 2)
        self.assertFalse(norm_explicit["skip_typecheck"])
        self.assertFalse(norm_explicit["build_accel"])
        self.assertFalse(norm_explicit["batch_svn_commit"])

        self.assertEqual(normalize_config({"max_concurrent": 99})["max_concurrent"], 8)
        self.assertEqual(normalize_config({"max_concurrent": "bad"})["max_concurrent"], 4)

    def test_server_concurrency_defaults_and_env_override(self):
        self.assertEqual(runner_service_mod.MAX_CONCURRENT_RUNS, 4)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = TaskStore(root, codec=_DummyCodec())
            try:
                mgr_default = TaskManager(store, object(), WorkspaceManager(root, {}))
                self.assertEqual(mgr_default.max_concurrency, 4)

                mgr_explicit = TaskManager(
                    store, object(), WorkspaceManager(root, {}), max_concurrency=2
                )
                self.assertEqual(mgr_explicit.max_concurrency, 2)
            finally:
                store.close()

            with patch.dict(os.environ, {}, clear=False):
                os.environ.pop("ZBUILD_MAX_CONCURRENCY", None)
                app_default = create_app(data_dir=root / "app1")
                self.assertEqual(app_default["task_manager"].max_concurrency, 4)
                app_default["task_store"].close()
                app_default["profile_store"].close()

            with patch.dict(os.environ, {"ZBUILD_MAX_CONCURRENCY": "6"}, clear=False):
                app_override = create_app(data_dir=root / "app2")
                self.assertEqual(app_override["task_manager"].max_concurrency, 6)
                app_override["task_store"].close()
                app_override["profile_store"].close()

    def test_frontend_config_converters_passthrough_and_fallback(self):
        fe_default = py_config_to_frontend({})
        self.assertEqual(fe_default["maxConcurrent"], 4)
        self.assertTrue(fe_default["skipTypecheck"])
        self.assertTrue(fe_default["buildAccel"])
        self.assertTrue(fe_default["batchSvnCommit"])

        py_default = frontend_config_to_py({})
        self.assertEqual(py_default["max_concurrent"], 4)
        self.assertTrue(py_default["skip_typecheck"])
        self.assertTrue(py_default["build_accel"])
        self.assertTrue(py_default["batch_svn_commit"])

        fe_custom = py_config_to_frontend({
            "max_concurrent": 6,
            "skip_typecheck": False,
            "build_accel": False,
            "batch_svn_commit": False,
        })
        self.assertEqual(fe_custom["maxConcurrent"], 6)
        self.assertFalse(fe_custom["skipTypecheck"])
        self.assertFalse(fe_custom["buildAccel"])
        self.assertFalse(fe_custom["batchSvnCommit"])

        py_roundtrip = frontend_config_to_py(fe_custom)
        self.assertEqual(py_roundtrip["max_concurrent"], 6)
        self.assertFalse(py_roundtrip["skip_typecheck"])
        self.assertFalse(py_roundtrip["build_accel"])
        self.assertFalse(py_roundtrip["batch_svn_commit"])

    def test_pipeline_max_workers_defaults_to_4(self):
        pipeline = Pipeline.__new__(Pipeline)
        pipeline.config = {}
        self.assertEqual(pipeline._max_workers(6), 4)
        self.assertEqual(pipeline._max_workers(3), 3)
        pipeline.config = {"max_concurrent": 2}
        self.assertEqual(pipeline._max_workers(6), 2)


class TestBuildAccelEnvPassthrough(unittest.TestCase):
    def test_build_project_sets_accel_env_vars_when_specified(self):
        with tempfile.TemporaryDirectory() as tmp:
            project = Path(tmp)
            (project / "deploy.sh").write_text("exit 0\n", encoding="utf-8")
            artifact = project / "dist" / "app.tar.gz"
            artifact.parent.mkdir()
            artifact.write_bytes(b"pkg")
            ok = subprocess.CompletedProcess(["bash", "deploy.sh"], 0, "ok", "")

            with patch("git.deps._node_env", side_effect=lambda **_kw: {"PATH": "p"}), patch(
                "git.build.run_process_stream", return_value=ok
            ) as mock_run, patch("git.build.latest_changed_artifact", return_value=artifact):
                build_project(project, skip_typecheck=True, build_accel=False)

            env = mock_run.call_args.kwargs["env"]
            self.assertEqual(env["ZBUILD_SKIP_TYPECHECK"], "1")
            self.assertEqual(env["ZBUILD_BUILD_ACCEL"], "0")

            with patch("git.deps._node_env", side_effect=lambda **_kw: {"PATH": "p"}), patch(
                "git.build.run_process_stream", return_value=ok
            ) as mock_run2, patch("git.build.latest_changed_artifact", return_value=artifact):
                build_project(project, skip_typecheck=False, build_accel=True)

            env2 = mock_run2.call_args.kwargs["env"]
            self.assertEqual(env2["ZBUILD_SKIP_TYPECHECK"], "0")
            self.assertEqual(env2["ZBUILD_BUILD_ACCEL"], "1")

    def test_step_build_forwards_skip_typecheck_and_build_accel(self):
        ctx = StepContext(
            project_name="demo",
            project_path=Path("/dummy/demo"),
            branch="main",
            mode="local",
            config={"skip_typecheck": False, "build_accel": True},
            tools={"bash": "bash"},
        )
        ok = subprocess.CompletedProcess(["bash", "deploy.sh"], 0, "ok", "")
        artifact = Path("/dummy/demo/dist/demo.tar.gz")
        with patch("git.build.build_project", return_value=(ok, artifact)) as mock_build:
            res = step_build(ctx)

        self.assertTrue(res.success)
        self.assertIs(mock_build.call_args.kwargs["skip_typecheck"], False)
        self.assertIs(mock_build.call_args.kwargs["build_accel"], True)


class TestSvnTempDirAndBatchUpload(unittest.TestCase):
    def test_svn_temp_dir_uses_data_dir(self):
        with tempfile.TemporaryDirectory() as tmp:
            fake_data_dir = Path(tmp) / "data"
            with patch.object(svn_mod, "DATA_DIR", fake_data_dir):
                tmp_dir = _svn_temp_dir()
                self.assertEqual(Path(tmp_dir), fake_data_dir / "tmp" / "svn-tmp")
                self.assertTrue(Path(tmp_dir).is_dir())

                # Verify upload_artifact_svnmucc passes dir=_svn_temp_dir() to mkdtemp
                art = Path(tmp) / "app_1.0.tar.gz"
                art.write_bytes(b"data")
                mkdtemp_dirs = []
                real_mkdtemp = tempfile.mkdtemp

                def spy_mkdtemp(*args, **kwargs):
                    mkdtemp_dirs.append(kwargs.get("dir"))
                    return real_mkdtemp(*args, **kwargs)

                list_ok = types.SimpleNamespace(returncode=0, stdout="", stderr="")
                mucc_ok = types.SimpleNamespace(returncode=0, stdout="r10 committed", stderr="")
                with patch("uploaders.svn.tempfile.mkdtemp", side_effect=spy_mkdtemp), patch(
                    "uploaders.svn.run_process", side_effect=[list_ok, mucc_ok]
                ), patch("uploaders.svn.UPGRADE_DOC_PATH", Path(tmp) / "missing.docx"):
                    res = upload_artifact_svnmucc(
                        art,
                        "https://svn.example/root/app_1.0.tar.gz",
                        svn_exe="svn",
                        svnmucc_exe="svnmucc",
                    )

                self.assertTrue(res.success)
                self.assertEqual(mkdtemp_dirs, [tmp_dir])

                # Verify classic upload_artifact also places both cfg_dir and work_dir in _svn_temp_dir()
                mkdtemp_dirs.clear()
                fail_co = types.SimpleNamespace(returncode=1, stdout="", stderr="err")
                with patch("uploaders.svn.tempfile.mkdtemp", side_effect=spy_mkdtemp), patch(
                    "uploaders.svn.run_process", return_value=fail_co
                ):
                    upload_artifact(
                        art,
                        "https://svn.example/root/app_1.0.tar.gz",
                        use_svnmucc=False,
                    )
                self.assertEqual(mkdtemp_dirs, [tmp_dir, tmp_dir])

    def test_resolve_project_svn_target(self):
        art = Path("/tmp/yarward-ntv-frontend_3.2.tar.gz")
        cfg = {
            "svn_root": "https://svn.example/svn/orders",
            "svn_upload_directory": "前端",
            "hospital_name": "测试医院",
            "order_no": "ORD-100",
            "projects": [{"name": "yarward-ntv-frontend", "branch": "release-3.2"}],
        }
        target = resolve_project_svn_target(art, cfg, "yarward-ntv-frontend")
        self.assertEqual(target["svn_root"], "https://svn.example/svn/orders")
        self.assertEqual(target["path_segments"], ["测试医院", "ORD-100", "前端"])
        self.assertEqual(target["proj_branch"], "release-3.2")
        self.assertIn("yarward-ntv-frontend_3.2.tar.gz", target["svn_url"])
        self.assertIn("release-3.2", target["commit_msg"])

    def test_batch_svnmucc_merges_shared_directory_into_single_commit(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            a1 = root / "yarward-ntv-frontend_3.2.0.tar.gz"
            a2 = root / "yarward-web-frontend_3.5.0.tar.gz"
            a3 = root / "zhbf-bedhead-frontend_2.1.0.tar.gz"
            a1.write_bytes(b"111")
            a2.write_bytes(b"2222")
            a3.write_bytes(b"33333")
            upgrade_doc = root / UPGRADE_DOC_NAME
            upgrade_doc.write_bytes(b"doc")

            cfg = {
                "svn_root": "https://svn.example/svn/orders",
                "svn_upload_directory": "前端",
                "hospital_name": "齐鲁医院",
                "order_no": "ORD-888",
                "svn_credentials": {"username": "u", "password": "p"},
                "svn_exe": "svn",
                "projects": [
                    {"name": "yarward-ntv-frontend", "branch": "b1"},
                    {"name": "yarward-web-frontend", "branch": "b2"},
                    {"name": "zhbf-bedhead-frontend", "branch": "b3"},
                ],
            }
            items = [
                {"project_name": "yarward-ntv-frontend", "artifact": a1, "branch": "b1"},
                {"project_name": "yarward-web-frontend", "artifact": a2, "branch": "b2"},
                {"project_name": "zhbf-bedhead-frontend", "artifact": a3, "branch": "b3"},
            ]

            remote_listing = "\n".join([
                "yarward-ntv-frontend_3.1.9.tar.gz",
                "yarward-web-frontend_3.4.0.tar.gz",
                "yarward-his-frontend_1.0.0.tar.gz",  # unrelated project -> must NOT be removed
            ]) + "\n"
            list_ok = types.SimpleNamespace(returncode=0, stdout=remote_listing, stderr="")
            mucc_ok = types.SimpleNamespace(returncode=0, stdout="r99 committed by u", stderr="")

            with patch.object(svn_mod, "DATA_DIR", root / "data"), patch(
                "uploaders.svn.find_svnmucc", return_value="svnmucc"
            ), patch("uploaders.svn.ensure_svn_path") as mock_ensure, patch(
                "uploaders.svn.run_process", side_effect=[list_ok, mucc_ok]
            ) as mock_run, patch("uploaders.svn.UPGRADE_DOC_PATH", upgrade_doc):
                results = upload_artifacts_batch_svnmucc(items, cfg)

            # Exactly 1 ensure_svn_path, 1 svn list, 1 svnmucc commit
            self.assertEqual(mock_ensure.call_count, 1)
            self.assertEqual(mock_run.call_count, 2)
            self.assertEqual(mock_run.call_args_list[0].args[0][1], "list")

            mucc_call = mock_run.call_args_list[1]
            mucc_cmd = mucc_call.args[0]
            self.assertEqual(mucc_cmd[0], "svnmucc")
            self.assertEqual(mucc_call.kwargs["timeout"], 180)  # max(120, 60 * 3)

            # Old same-project artifacts removed once each, unrelated artifact untouched
            rm_urls = [mucc_cmd[i + 1] for i, tok in enumerate(mucc_cmd) if tok == "rm"]
            self.assertEqual(len(rm_urls), 2)
            self.assertTrue(any("yarward-ntv-frontend_3.1.9.tar.gz" in u for u in rm_urls))
            self.assertTrue(any("yarward-web-frontend_3.4.0.tar.gz" in u for u in rm_urls))
            self.assertFalse(any("yarward-his-frontend_1.0.0.tar.gz" in u for u in rm_urls))

            # 3 artifacts + 1 upgrade doc put in a single command
            put_locals = [mucc_cmd[i + 1] for i, tok in enumerate(mucc_cmd) if tok == "put"]
            self.assertEqual(len(put_locals), 4)
            self.assertIn(str(a1), put_locals)
            self.assertIn(str(a2), put_locals)
            self.assertIn(str(a3), put_locals)
            self.assertIn(str(upgrade_doc), put_locals)

            # Results returned per project
            self.assertEqual(set(results.keys()), {
                "yarward-ntv-frontend",
                "yarward-web-frontend",
                "zhbf-bedhead-frontend",
            })
            for name, expected_size in [
                ("yarward-ntv-frontend", 3),
                ("yarward-web-frontend", 4),
                ("zhbf-bedhead-frontend", 5),
            ]:
                r = results[name]
                self.assertTrue(r.success)
                self.assertEqual(r.bytes_uploaded, expected_size)
                self.assertIn("批量原子提交到 SVN (共 3 个产物)", r.message)
                self.assertIn("r99 committed", r.message)

    def test_batch_svnmucc_groups_separate_directories_and_handles_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            a1 = root / "proj-a_1.0.tar.gz"
            a2 = root / "proj-b_1.0.tar.gz"
            a1.write_bytes(b"aa")
            a2.write_bytes(b"bb")
            cfg = {
                "svn_root": "https://svn.example/repo1",
                "project_svn_roots": {"proj-b": "https://svn.example/repo2"},
                "svn_upload_directory": "前端",
                "hospital_name": "H1",
                "order_no": "O1",
                "svn_credentials": {"username": "u", "password": "p"},
            }
            items = [
                {"project_name": "proj-a", "artifact": a1, "branch": "main"},
                {"project_name": "proj-b", "artifact": a2, "branch": "main"},
            ]

            # Missing svnmucc -> clean failure map
            with patch("uploaders.svn.find_svnmucc", return_value=None):
                res_missing = upload_artifacts_batch_svnmucc(items, cfg)
            self.assertFalse(res_missing["proj-a"].success)
            self.assertFalse(res_missing["proj-b"].success)

            # Two distinct target directories -> 2 ensure_svn_path + 2 (list + svnmucc)
            list_ok = types.SimpleNamespace(returncode=0, stdout="", stderr="")
            mucc_ok = types.SimpleNamespace(returncode=0, stdout="r1 committed", stderr="")
            with patch.object(svn_mod, "DATA_DIR", root / "data"), patch(
                "uploaders.svn.find_svnmucc", return_value="svnmucc"
            ), patch("uploaders.svn.ensure_svn_path") as mock_ensure, patch(
                "uploaders.svn.run_process", side_effect=[list_ok, mucc_ok, list_ok, mucc_ok]
            ) as mock_run, patch("uploaders.svn.UPGRADE_DOC_PATH", root / "missing.docx"):
                res_split = upload_artifacts_batch_svnmucc(items, cfg)

            self.assertEqual(mock_ensure.call_count, 2)
            self.assertEqual(mock_run.call_count, 4)
            self.assertTrue(res_split["proj-a"].success)
            self.assertTrue(res_split["proj-b"].success)
            self.assertTrue(res_split["proj-a"].target_url.startswith("https://svn.example/repo1/"))
            self.assertTrue(res_split["proj-b"].target_url.startswith("https://svn.example/repo2/"))


class TestPipelineBatchSvn(unittest.TestCase):
    def _make_svn_pipeline(self, root: Path, names, **extra_cfg):
        projects = []
        for name in names:
            pdir = root / name
            pdir.mkdir(exist_ok=True)
            projects.append({"name": name, "path": str(pdir), "branch": "main", "enabled": True})
        pipeline = Pipeline.__new__(Pipeline)
        pipeline.payload = {}
        pipeline.mode = "svn"
        pipeline.config = {
            "mode": "svn",
            "svn_root": "https://svn.example/svn/orders",
            "svn_upload_directory": "前端",
            "svn_credentials": {"username": "u", "password": "p"},
            "hospital_name": "测试医院",
            "order_no": "ORD-1",
            "svn_exe": "/fake/svn",
            "projects": projects,
            **extra_cfg,
        }
        pipeline.history_store = HistoryStore(root / "history")
        return pipeline

    def test_multi_project_svn_uses_single_batch_commit_and_emits_events(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pipeline = self._make_svn_pipeline(root, ["proj-a", "proj-b", "proj-c"])

            def fake_build(ctx):
                art = ctx.project_path / "dist" / f"{ctx.project_name}_1.0.tar.gz"
                art.parent.mkdir(exist_ok=True)
                art.write_bytes(ctx.project_name.encode())
                return StepResult(True, "built", context_updates={"artifact_path": str(art)})

            steps = [
                StepDefinition("执行项目打包", fake_build),
                StepDefinition("上传产物到 SVN", step_upload_svn, max_retries=1, retry_delay=0.01),
            ]
            batch_calls = []

            def fake_batch(items, config, log=None):
                batch_calls.append(items)
                return {
                    item["project_name"]: UploadResult(
                        success=True,
                        target_url=f"https://svn.example/orders/{item['artifact'].name}",
                        message=f"⚡ 已通过 svnmucc 批量原子提交到 SVN (共 {len(items)} 个产物)",
                        bytes_uploaded=item["artifact"].stat().st_size,
                    )
                    for item in items
                }

            emitted = []

            def record_emit(event_type, data=None):
                emitted.append((event_type, data))

            with patch("workflow.pipeline.get_steps", return_value=steps), patch(
                "uploaders.svn.find_svnmucc", return_value="/fake/svnmucc"
            ), patch(
                "uploaders.svn.upload_artifacts_batch_svnmucc", side_effect=fake_batch
            ), patch(
                "uploaders.svn.SvnUploader.upload",
                side_effect=AssertionError("single uploader must not be called when batch succeeds"),
            ), patch("workflow.pipeline.emit", side_effect=record_emit), patch(
                "workflow.pipeline.emit_step_start",
                side_effect=lambda name, idx, project=None: emitted.append(("stepStart", {"step": name, "idx": idx, "project": project})),
            ), patch(
                "workflow.pipeline.emit_step_end",
                side_effect=lambda name, ok, msg, idx, project=None: emitted.append(("stepEnd", {"step": name, "ok": ok, "project": project})),
            ):
                rec = pipeline.run()

            self.assertTrue(rec.success)
            self.assertEqual(len(batch_calls), 1)
            self.assertEqual([i["project_name"] for i in batch_calls[0]], ["proj-a", "proj-b", "proj-c"])
            self.assertEqual([p.project_name for p in rec.projects], ["proj-a", "proj-b", "proj-c"])
            for p in rec.projects:
                self.assertTrue(p.success)
                self.assertTrue(p.target_url.startswith("https://svn.example/orders/"))
                self.assertEqual([s.name for s in p.steps], ["执行项目打包", "上传产物到 SVN"])
                self.assertEqual(p.steps[-1].status, StepStatus.SUCCESS)

            upload_starts = [d["project"] for t, d in emitted if t == "stepStart" and d["step"] == "上传产物到 SVN"]
            upload_ends = [d["project"] for t, d in emitted if t == "stepEnd" and d["step"] == "上传产物到 SVN" and d["ok"]]
            proj_results = [d["project"] for t, d in emitted if t == "projectResult" and d["success"]]
            self.assertEqual(upload_starts, ["proj-a", "proj-b", "proj-c"])
            self.assertEqual(upload_ends, ["proj-a", "proj-b", "proj-c"])
            self.assertEqual(proj_results, ["proj-a", "proj-b", "proj-c"])

    def test_failed_project_excluded_from_batch_upload(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pipeline = self._make_svn_pipeline(root, ["ok-1", "broken", "ok-2"])

            def fake_build(ctx):
                if ctx.project_name == "broken":
                    return StepResult(False, "compile error")
                art = ctx.project_path / "dist" / f"{ctx.project_name}_1.0.tar.gz"
                art.parent.mkdir(exist_ok=True)
                art.write_bytes(b"ok")
                return StepResult(True, "built", context_updates={"artifact_path": str(art)})

            steps = [
                StepDefinition("执行项目打包", fake_build),
                StepDefinition("上传产物到 SVN", step_upload_svn),
            ]
            batch_items_seen = []

            def fake_batch(items, config, log=None):
                batch_items_seen.extend(i["project_name"] for i in items)
                return {
                    i["project_name"]: UploadResult(True, f"https://svn.example/{i['project_name']}", "ok")
                    for i in items
                }

            with patch("workflow.pipeline.get_steps", return_value=steps), patch(
                "uploaders.svn.find_svnmucc", return_value="/fake/svnmucc"
            ), patch("uploaders.svn.upload_artifacts_batch_svnmucc", side_effect=fake_batch):
                rec = pipeline.run()

            self.assertFalse(rec.success)
            self.assertEqual(batch_items_seen, ["ok-1", "ok-2"])
            self.assertEqual([p.success for p in rec.projects], [True, False, True])
            self.assertEqual(rec.projects[1].target_url, "")

    def test_batch_failure_falls_back_to_per_project_upload(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pipeline = self._make_svn_pipeline(root, ["proj-a", "proj-b"])

            def fake_build(ctx):
                art = ctx.project_path / "dist" / f"{ctx.project_name}_1.0.tar.gz"
                art.parent.mkdir(exist_ok=True)
                art.write_bytes(b"ok")
                return StepResult(True, "built", context_updates={"artifact_path": str(art)})

            steps = [
                StepDefinition("执行项目打包", fake_build),
                StepDefinition("上传产物到 SVN", step_upload_svn, max_retries=1, retry_delay=0.01),
            ]
            fallback_uploads = []

            def fake_single_upload(self_uploader, artifact, config, log=None, project_name=""):
                fallback_uploads.append(project_name)
                return UploadResult(True, f"https://svn.example/fallback/{project_name}", "fallback ok")

            failed_batch = {
                "proj-a": UploadResult(False, "", "svnmucc timeout"),
                "proj-b": UploadResult(False, "", "svnmucc timeout"),
            }

            with patch("workflow.pipeline.get_steps", return_value=steps), patch(
                "uploaders.svn.find_svnmucc", return_value="/fake/svnmucc"
            ), patch(
                "uploaders.svn.upload_artifacts_batch_svnmucc", return_value=failed_batch
            ), patch("uploaders.svn.SvnUploader.upload", fake_single_upload):
                rec = pipeline.run()

            self.assertTrue(rec.success)
            self.assertEqual(fallback_uploads, ["proj-a", "proj-b"])
            self.assertEqual(
                [p.target_url for p in rec.projects],
                ["https://svn.example/fallback/proj-a", "https://svn.example/fallback/proj-b"],
            )

    def test_single_project_or_disabled_flag_keeps_single_upload_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)

            def fake_build(ctx):
                art = ctx.project_path / "dist" / f"{ctx.project_name}_1.0.tar.gz"
                art.parent.mkdir(exist_ok=True)
                art.write_bytes(b"ok")
                return StepResult(True, "built", context_updates={"artifact_path": str(art)})

            steps = [
                StepDefinition("执行项目打包", fake_build),
                StepDefinition("上传产物到 SVN", step_upload_svn),
            ]

            # 1) Single project SVN run
            single_pipeline = self._make_svn_pipeline(root, ["only-one"])
            single_calls = []
            with patch("workflow.pipeline.get_steps", return_value=steps), patch(
                "uploaders.svn.find_svnmucc", return_value="/fake/svnmucc"
            ), patch(
                "uploaders.svn.upload_artifacts_batch_svnmucc",
                side_effect=AssertionError("batch must not be used for single project"),
            ), patch(
                "uploaders.svn.SvnUploader.upload",
                side_effect=lambda art, cfg, log=None, project_name="": (
                    single_calls.append(project_name)
                    or UploadResult(True, f"https://svn.example/{project_name}", "ok")
                ),
            ):
                rec1 = single_pipeline.run()
            self.assertTrue(rec1.success)
            self.assertEqual(single_calls, ["only-one"])

            # 2) Multi-project with batch_svn_commit=False
            disabled_pipeline = self._make_svn_pipeline(
                root, ["p1", "p2"], batch_svn_commit=False
            )
            single_calls.clear()
            with patch("workflow.pipeline.get_steps", return_value=steps), patch(
                "uploaders.svn.find_svnmucc", return_value="/fake/svnmucc"
            ), patch(
                "uploaders.svn.upload_artifacts_batch_svnmucc",
                side_effect=AssertionError("batch must not be used when batch_svn_commit=False"),
            ), patch(
                "uploaders.svn.SvnUploader.upload",
                side_effect=lambda art, cfg, log=None, project_name="": (
                    single_calls.append(project_name)
                    or UploadResult(True, f"https://svn.example/{project_name}", "ok")
                ),
            ):
                rec2 = disabled_pipeline.run()
            self.assertTrue(rec2.success)
            self.assertEqual(sorted(single_calls), ["p1", "p2"])

    def test_four_projects_run_concurrently_by_default(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            names = ["p1", "p2", "p3", "p4"]
            projects = []
            for name in names:
                pdir = root / name
                pdir.mkdir()
                projects.append({"name": name, "path": str(pdir), "enabled": True})

            active = {"current": 0, "max": 0}
            import threading
            lock = threading.Lock()
            barrier = threading.Barrier(4, timeout=3.0)

            def build(ctx):
                with lock:
                    active["current"] += 1
                    active["max"] = max(active["max"], active["current"])
                barrier.wait()
                time.sleep(0.05)
                with lock:
                    active["current"] -= 1
                art = ctx.project_path / "dist" / f"{ctx.project_name}.tar.gz"
                art.parent.mkdir()
                art.write_bytes(b"ok")
                return StepResult(True, "built", context_updates={"artifact_path": str(art)})

            pipeline = Pipeline.__new__(Pipeline)
            pipeline.payload = {}
            pipeline.mode = "local"
            pipeline.config = {"mode": "local", "projects": projects}
            pipeline.history_store = HistoryStore(root / "history")
            steps = [StepDefinition("build", build)]

            with patch("workflow.pipeline.get_steps", return_value=steps):
                rec = pipeline.run()

            self.assertTrue(rec.success)
            self.assertEqual(active["max"], 4)


if __name__ == "__main__":
    unittest.main()
