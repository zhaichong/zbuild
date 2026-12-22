# -*- coding: utf-8 -*-
"""Regression and contract tests for Phase 1 performance refactoring."""

import asyncio
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import types
import unittest
from pathlib import Path
from unittest.mock import patch

SCRIPTS_DIR = Path(__file__).resolve().parent.parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from git.sync import latest_commit_info
from server.runner_service import TaskRunnerService
from server.secrets import SecretCodec
from server.task_store import TaskStore
from server.workspace import WorkspaceManager
from tools.archive import pack_tar_gz_fast
from uploaders.svn import upload_artifact_svnmucc
from workflow.cache import BuildCache
from workflow.step_fns import step_build
from workflow.steps import StepContext


def _git(*args, cwd=None):
    return subprocess.run(
        ["git", *args],
        cwd=cwd,
        check=True,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    ).stdout.strip()


class _CountingCodec(SecretCodec):
    def __init__(self):
        self.decrypt_calls = 0

    def encrypt(self, plaintext: str) -> str:
        return "enc:" + plaintext

    def decrypt(self, ciphertext: str) -> str:
        self.decrypt_calls += 1
        return ciphertext[len("enc:"):]


class TestPerfRefactor(unittest.TestCase):
    def test_latest_commit_info_is_importable_and_returns_metadata(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            _git("init", "-b", "main", str(repo))
            _git("config", "user.email", "dev@example.com", cwd=repo)
            _git("config", "user.name", "Dev", cwd=repo)
            (repo / "a.txt").write_text("hello", encoding="utf-8")
            _git("add", "a.txt", cwd=repo)
            _git("commit", "-m", "init commit", cwd=repo)

            info = latest_commit_info(repo)
            self.assertEqual(len(info["sha"]), 40)
            self.assertEqual(info["author"], "Dev")
            self.assertEqual(info["message"], "init commit")

    def test_task_store_caches_secrets_and_batches_list_artifacts(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            codec = _CountingCodec()
            store = TaskStore(root, codec=codec)
            try:
                task, _ = store.create_task(
                    "req-cache", "run", "alice", {"serverPassword": "super-secret-value"}
                )
                tid = task["taskId"]
                for idx in range(50):
                    ev = store.append_event(tid, "log", {"message": f"line {idx} super-secret-value"})
                    self.assertNotIn("super-secret-value", ev["payload"]["message"])

                # Secret strings cached on create_task -> zero DPAPI decrypts during log storm
                self.assertEqual(codec.decrypt_calls, 0)

                events = store.list_events(tid, after=0)
                self.assertEqual(len(events), 50)

                # Attach artifact and verify list_tasks returns it in batched payload
                art = root / "pkg.tar.gz"
                art.write_bytes(b"abc")
                store.add_artifact(tid, "pkg.tar.gz", art, "application/gzip")
                listed = store.list_tasks()
                self.assertEqual(len(listed), 1)
                self.assertEqual(len(listed[0]["artifacts"]), 1)
                self.assertEqual(listed[0]["artifacts"][0]["name"], "pkg.tar.gz")
            finally:
                store.close()

    def test_in_process_execute_command_does_not_spawn_subprocess(self):
        svc = TaskRunnerService()
        with patch("asyncio.create_subprocess_exec", side_effect=AssertionError("should not spawn")):
            res = asyncio.run(svc.execute_command("history-list", {}))
        self.assertTrue(res.get("success"))

    def test_pack_tar_gz_fast_creates_valid_standard_archive(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src = root / "src"
            (src / "web" / "js").mkdir(parents=True)
            (src / "web" / "index.html").write_text("<html>ok</html>", encoding="utf-8")
            (src / "web" / "js" / "app.js").write_bytes(b"console.log('hi');\n" * 5000)
            out = root / "out.tar.gz"

            pack_tar_gz_fast(src, out, items=["web"], level=1, workers=4)

            self.assertTrue(out.is_file())
            with tarfile.open(out, "r:gz") as tf:
                names = [m.name.replace("\\", "/") for m in tf.getmembers()]
                self.assertTrue(any(n.endswith("web/index.html") for n in names))
                self.assertTrue(any(n.endswith("web/js/app.js") for n in names))

    def test_svnmucc_atomic_upload_replaces_old_same_project_artifact(self):
        with tempfile.TemporaryDirectory() as tmp:
            artifact = Path(tmp) / "yarward-ntv-frontend_3.2.0.tar.gz"
            artifact.write_bytes(b"payload")
            list_ok = types.SimpleNamespace(
                returncode=0,
                stdout="yarward-ntv-frontend_3.1.9.tar.gz\nyarward-web-frontend_3.5.0.tar.gz\n",
                stderr="",
            )
            mucc_ok = types.SimpleNamespace(returncode=0, stdout="r42 committed by dev", stderr="")

            with patch("uploaders.svn.run_process", side_effect=[list_ok, mucc_ok]) as mock_run, patch(
                "uploaders.svn.UPGRADE_DOC_PATH", Path(tmp) / "missing.docx"
            ):
                res = upload_artifact_svnmucc(
                    artifact_path=artifact,
                    svn_url="https://svn.example/root/order/yarward-ntv-frontend_3.2.0.tar.gz",
                    svn_exe="svn",
                    svnmucc_exe="svnmucc",
                    username="u",
                    password="p",
                    project_name="yarward-ntv-frontend",
                )

            self.assertTrue(res.success)
            mucc_cmd = mock_run.call_args_list[1].args[0]
            self.assertEqual(mucc_cmd[0], "svnmucc")
            self.assertIn("rm", mucc_cmd)
            self.assertTrue(any("yarward-ntv-frontend_3.1.9.tar.gz" in a for a in mucc_cmd))
            self.assertFalse(any("yarward-web-frontend_3.5.0.tar.gz" in a for a in mucc_cmd))
            self.assertIn("put", mucc_cmd)

    def test_build_cache_lru_prune(self):
        with tempfile.TemporaryDirectory() as tmp:
            cache = BuildCache(Path(tmp))
            for i in range(5):
                f = Path(tmp) / f"a{i}.tar.gz"
                f.write_bytes(b"x" * 100)
                cache.store_artifact(f"hash-{i}", f)
                (cache.cache_dir / f"hash-{i}" / ".last_accessed").write_text(str(1000 + i), encoding="utf-8")

            removed = cache.prune(max_entries=2)
            self.assertEqual(removed, 3)
            remaining = sorted(p.name for p in cache.cache_dir.iterdir() if p.is_dir())
            self.assertEqual(remaining, ["hash-3", "hash-4"])

    def test_step_build_auto_enables_cas_in_isolated_workspace_and_materializes_into_dist(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            proj = root / "proj"
            proj.mkdir()
            cached = root / "cached_app.tar.gz"
            cached.write_bytes(b"cached-tarball")

            ctx = StepContext(
                project_name="proj",
                project_path=proj,
                branch="main",
                mode="local",
                config={"isolated_workspace": True},
                tools={"bash": "bash"},
            )
            with patch("workflow.cache.BuildCache.compute_input_fingerprint", return_value=("deadbeef" * 8, "commit=deadbeef")), patch(
                "workflow.cache.BuildCache.get_cached_artifact", return_value=cached
            ), patch("git.build.build_project", side_effect=AssertionError("should skip build on cache hit")):
                res = step_build(ctx)

            self.assertTrue(res.success)
            self.assertIsNotNone(ctx.artifact_path)
            self.assertEqual(ctx.artifact_path.parent, proj / "dist")
            self.assertEqual(ctx.artifact_path.read_bytes(), b"cached-tarball")


@unittest.skipUnless(shutil.which("git"), "git is required")
class TestWorkspaceSlotReuse(unittest.IsolatedAsyncioTestCase):
    async def test_sequential_tasks_reuse_same_slot_and_preserve_cache(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            remote = root / "remote.git"
            seed = root / "seed"
            base = root / "base"
            data = root / "data"
            _git("init", "--bare", str(remote))
            _git("init", "-b", "main", str(seed))
            _git("config", "user.email", "t@e.com", cwd=seed)
            _git("config", "user.name", "T", cwd=seed)
            (seed / "README.md").write_text("v1", encoding="utf-8")
            _git("add", "README.md", cwd=seed)
            _git("commit", "-m", "c1", cwd=seed)
            _git("remote", "add", "origin", str(remote), cwd=seed)
            _git("push", "-u", "origin", "main", cwd=seed)
            _git("clone", "--branch", "main", str(remote), str(base))

            mgr = WorkspaceManager(data, {"demo": base})
            payload = {"projects": [{"name": "demo", "branch": "main"}]}

            prep1, _ = await mgr.prepare("task-1", payload)
            path1 = Path(prep1["projects"][0]["path"])
            # Simulate persistent cache file + dirty build output inside slot
            (path1 / ".cache").mkdir(exist_ok=True)
            (path1 / ".cache" / "warm.bin").write_bytes(b"warm")
            (path1 / "stale.txt").write_text("stale", encoding="utf-8")
            await mgr.cleanup("task-1")

            prep2, _ = await mgr.prepare("task-2", payload)
            path2 = Path(prep2["projects"][0]["path"])
            try:
                self.assertEqual(path1, path2)
                self.assertTrue((path2 / ".cache" / "warm.bin").is_file())
                self.assertFalse((path2 / "stale.txt").exists())
            finally:
                await mgr.cleanup("task-2")


if __name__ == "__main__":
    unittest.main()
