# -*- coding: utf-8 -*-
"""Pipeline orchestrator.

Replaces the monolithic HeadlessWorkflow with a step-based pipeline
that supports retry, per-project execution, and execution recording.
"""

import logging
import time
import uuid
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from core.models import (
    StepStatus,
    StepRecord,
    LogEntry,
    BuildArtifact,
    ProjectRunRecord,
    ExecutionRecord,
)
from core.history import HistoryStore
from core.config import load_config
from runner.protocol import emit, emit_log, emit_step_start, emit_step_end, emit_result
from workflow.steps import StepContext, StepDefinition, StepResult, get_steps

logger = logging.getLogger(__name__)


class Pipeline:
    """Orchestrates the build-and-upload pipeline for one or more projects.

    Parameters
    ----------
    payload:
        The full run configuration from the Electron frontend.
        Must contain at least ``mode`` and ``projects``.
    """

    def __init__(self, payload: Dict[str, Any]) -> None:
        self.payload = payload
        self.config = load_config()
        # Deep merge payload into config (don't overwrite nested dicts)
        for k, v in payload.items():
            if v is None:
                continue
            if isinstance(v, dict) and isinstance(self.config.get(k), dict):
                self.config[k].update(v)
            else:
                self.config[k] = v

        # Override allow_stash with payload's stash field if present
        if "stash" in payload:
            self.config["allow_stash"] = payload["stash"]

        self.mode = self.config.get("mode", "svn")
        self.history_store = HistoryStore()

    # ------------------------------------------------------------------
    # Validation
    # ------------------------------------------------------------------

    def _validate_payload(self) -> None:
        """Validate the payload before execution."""
        if self.mode not in ("svn", "server", "local"):
            raise ValueError(f"Invalid mode: {self.mode}")

        projects = self.config.get("projects", [])
        if not projects:
            raise ValueError("No projects configured for this run")

        if not any(proj.get('enabled', True) for proj in projects):
            raise ValueError('No enabled projects configured for this run')

        for proj in projects:
            if not proj.get("name"):
                raise ValueError("Each project must have a 'name'")
            if not proj.get("path"):
                raise ValueError(f"Project '{proj.get('name')}' must have a 'path'")

        # Validate credentials based on mode
        if self.mode == "svn":
            svn_creds = self.config.get("svn_credentials", {})
            if not svn_creds.get("username") or not svn_creds.get("password"):
                raise ValueError("SVN mode requires username and password in svn_credentials")
            if not self.config.get("svn_root"):
                raise ValueError("SVN mode requires svn_root URL")
            if not self.config.get("hospital_name"):
                raise ValueError("SVN mode requires hospital_name")
            if not self.config.get("order_no"):
                raise ValueError("SVN mode requires order_no")
        elif self.mode == "server":
            server = self.config.get("server", {})
            if not server.get("host"):
                raise ValueError("Server mode requires server host address")
            if not server.get("username") or not server.get("password"):
                raise ValueError("Server mode requires server username and password")
            configured_paths = self.config.get("server_upload_paths", {})
            missing_paths = [
                proj["name"]
                for proj in projects
                if proj.get("enabled", True)
                and not proj.get("server_upload_path")
                and not configured_paths.get(proj["name"])
            ]
            if missing_paths:
                raise ValueError(
                    "Server mode requires an upload path for: " + ", ".join(missing_paths)
                )

    # ------------------------------------------------------------------
    # Single step execution with retry
    # ------------------------------------------------------------------

    def _run_step(
        self,
        step_def: StepDefinition,
        ctx: StepContext,
        step_index: int,
    ) -> StepRecord:
        """Execute a single step with retry and exponential backoff.

        Returns a ``StepRecord`` with the execution details.
        """
        record = StepRecord(
            name=step_def.name,
            status=StepStatus.PENDING,
            max_retries=step_def.max_retries,
        )

        # Check skip condition
        if step_def.skip_if and step_def.skip_if(ctx):
            record.status = StepStatus.SKIPPED
            record.message = "Skipped by condition"
            emit_step_end(step_def.name, True, "Skipped", step_index, project=ctx.project_name)
            return record

        max_attempts = 1 + step_def.max_retries
        delay = step_def.retry_delay

        for attempt in range(1, max_attempts + 1):
            record.attempts = attempt
            record.started_at = time.time()

            if attempt > 1:
                record.status = StepStatus.RETRYING
                emit_log(f"重试 {step_def.name} (第 {attempt} 次)", level="warning", project=ctx.project_name)
            else:
                record.status = StepStatus.RUNNING

            emit_step_start(step_def.name, step_index, project=ctx.project_name)

            try:
                result = step_def.fn(ctx)
            except Exception as exc:
                record.status = StepStatus.FAILED
                record.message = f"异常: {exc}"
                record.finished_at = time.time()
                record.duration_seconds = record.finished_at - (record.started_at or 0)
                record.logs.append(LogEntry(
                    timestamp=time.time(),
                    level="error",
                    message=str(exc),
                ))
                emit_step_end(step_def.name, False, str(exc), step_index, project=ctx.project_name)
                emit_log(f"{step_def.name} 异常: {exc}", level="error", project=ctx.project_name)

                if attempt < max_attempts:
                    emit_log(f"等待 {delay:.1f}s 后重试...", level="info", project=ctx.project_name)
                    time.sleep(delay)
                    delay *= 2  # exponential backoff
                    continue
                return record

            record.finished_at = time.time()
            record.duration_seconds = record.finished_at - (record.started_at or 0)

            if result.success:
                record.status = StepStatus.SUCCESS
                record.message = result.message
                # Apply context updates
                if result.context_updates:
                    for key, val in result.context_updates.items():
                        if key == "artifact_path" and val:
                            ctx.artifact_path = Path(val)
                        elif key == "target_url":
                            ctx.target_url = val
                        else:
                            ctx.extra[key] = val

                emit_step_end(step_def.name, True, result.message, step_index, project=ctx.project_name)
                return record
            else:
                record.message = result.message
                record.logs.append(LogEntry(
                    timestamp=time.time(),
                    level="error",
                    message=result.message,
                ))
                emit_step_end(step_def.name, False, result.message, step_index, project=ctx.project_name)
                emit_log(f"{step_def.name} 失败: {result.message}", level="error", project=ctx.project_name)

                if attempt < max_attempts:
                    emit_log(f"等待 {delay:.1f}s 后重试...", level="info", project=ctx.project_name)
                    time.sleep(delay)
                    delay *= 2
                    continue

                record.status = StepStatus.FAILED
                return record

        # Should not reach here, but just in case
        record.status = StepStatus.FAILED
        return record

    # ------------------------------------------------------------------
    # Single project execution
    # ------------------------------------------------------------------

    def _run_one_internal(
        self,
        project_config: Dict[str, Any],
        *,
        defer_final_step: bool = False,
    ) -> Tuple[ProjectRunRecord, Optional[StepContext], Optional[StepDefinition], int]:
        """Execute steps for a single project, optionally deferring the final upload step."""
        name = project_config["name"]
        project_path = Path(project_config["path"])
        branch = project_config.get("branch", "")

        steps = get_steps(self.mode)
        step_names = [s.name for s in steps]

        emit_log(f"开始处理项目: {name} (分支: {branch})", project=name)
        emit("projectStart", {"project": name, "steps": step_names})

        proj_record = ProjectRunRecord(
            project_name=name,
            branch=branch,
            started_at=time.time(),
        )

        from git.build_cmd import resolve_branch_build_command

        build_command = (
            project_config.get("build_command")
            or project_config.get("buildCommand")
            or resolve_branch_build_command(self.config, name, branch)
        )

        ctx = StepContext(
            project_name=name,
            project_path=project_path,
            branch=branch,
            mode=self.mode,
            config=self.config,
            extra={"build_command": build_command},
        )

        if defer_final_step and steps:
            steps_to_run = steps[:-1]
            deferred_step: Optional[StepDefinition] = steps[-1]
            deferred_step_index = len(steps) - 1
        else:
            steps_to_run = steps
            deferred_step = None
            deferred_step_index = -1

        all_ok = True
        restore_error = ""

        try:
            for idx, step_def in enumerate(steps_to_run):
                step_record = self._run_step(step_def, ctx, idx)
                proj_record.steps.append(step_record)

                if step_record.status == StepStatus.FAILED:
                    all_ok = False
                    proj_record.error_message = step_record.message
                    emit_log(f"项目 {name} 在步骤 '{step_def.name}' 失败: {step_record.message}", level="error", project=name)
                    break

                if step_record.status == StepStatus.SKIPPED:
                    continue
        finally:
            # Only restore original branch if explicitly configured (disabled by default)
            if self.config.get("restore_branch", False):
                original_branch = ctx.extra.get("original_branch")
                if original_branch:
                    emit_log(f"正在恢复项目 {name} 到原分支 {original_branch}...", project=name)
                    try:
                        from git.branches import read_current_branch, safe_git
                        from tools.exec import run_process
                        restored = True
                        if read_current_branch(ctx.project_path) != original_branch:
                            checkout = run_process(
                                safe_git(ctx.project_path) + ["checkout", original_branch]
                            )
                            restored = checkout.returncode == 0
                            if not restored:
                                restore_error = f"恢复原分支失败: {checkout.stderr or checkout.stdout}"
                                emit_log(f"项目 {name} {restore_error}", level="warning", project=name)
                        if restored and ctx.extra.get("stashed"):
                            # Clean up any working-tree changes left by a failed build
                            # (e.g. deploy.sh copies vue.config.js and may not restore it on error).
                            # We must discard these before stash pop, otherwise git will refuse
                            # to pop because the file would be overwritten.
                            run_process(safe_git(ctx.project_path) + ["checkout", "--", "."])
                            pop_res = run_process(safe_git(ctx.project_path) + ["stash", "pop"])
                            if pop_res.returncode == 0:
                                emit_log(f"成功还原项目 {name} 的本地修改。", project=name)
                            else:
                                restore_error = f"恢复本地修改失败: {pop_res.stderr or pop_res.stdout}"
                                emit_log(f"项目 {name} {restore_error}", level="warning", project=name)
                    except Exception as exc:
                        restore_error = f"恢复工作区异常: {exc}"
                        emit_log(f"项目 {name} {restore_error}", level="warning", project=name)

        if restore_error:
            all_ok = False
            proj_record.error_message = (
                f"{proj_record.error_message}; {restore_error}"
                if proj_record.error_message
                else restore_error
            )

        if ctx.artifact_path:
            artifact = BuildArtifact(
                path=str(ctx.artifact_path),
                created_at=ctx.artifact_path.stat().st_mtime if ctx.artifact_path.exists() else 0,
            )
            artifact.compute_hash()
            proj_record.artifact = artifact

        # If final upload step is deferred and build succeeded, pause before emitting projectResult
        if defer_final_step and deferred_step is not None and all_ok:
            return proj_record, ctx, deferred_step, deferred_step_index

        proj_record.finished_at = time.time()
        proj_record.success = all_ok
        proj_record.target_url = ctx.target_url

        status_str = "成功" if all_ok else "失败"
        emit_log(f"项目 {name} 处理{status_str}", project=name)
        emit("projectResult", {
            "project": name,
            "success": all_ok,
            "message": proj_record.error_message or status_str,
        })
        return proj_record, None, None, -1

    def run_one(self, project_config: Dict[str, Any]) -> ProjectRunRecord:
        """Execute the full step chain for a single project.

        Returns a ``ProjectRunRecord`` with all step results.
        """
        proj_record, _, _, _ = self._run_one_internal(project_config, defer_final_step=False)
        return proj_record

    # ------------------------------------------------------------------
    # Parallel project execution
    # ------------------------------------------------------------------

    def _max_workers(self, project_count: int) -> int:
        """Compute how many projects may run concurrently.

        Uses ``max_concurrent`` from the config (default 4), clamped to
        [1, 8] and bounded by the number of enabled projects.
        """
        try:
            workers = max(1, min(8, int(self.config.get("max_concurrent", 4) or 4)))
        except (TypeError, ValueError):
            workers = 4
        return max(1, min(workers, project_count))

    def _should_batch_svn(self, enabled_projects: List[Dict[str, Any]]) -> bool:
        """Return True when multi-project SVN runs can batch all uploads via svnmucc."""
        if self.mode != "svn":
            return False
        if len(enabled_projects) < 2:
            return False
        if self.config.get("skip_svn_commit", False):
            return False
        batch_flag = self.config.get("batch_svn_commit", True)
        if batch_flag is False or (
            isinstance(batch_flag, str) and batch_flag.strip().lower() in ("0", "false", "no", "off")
        ):
            return False

        steps = get_steps(self.mode)
        from workflow.step_fns import step_upload_svn
        if not steps or steps[-1].fn is not step_upload_svn:
            return False

        from uploaders.svn import find_svnmucc
        svn_exe = (
            self.config.get("svn_exe")
            or (self.config.get("tools") or {}).get("svn")
            or self.config.get("svn_path")
            or self.config.get("svnPath")
            or ""
        )
        if not svn_exe:
            try:
                from workflow.step_fns import _detect_tools_cached
                detected = _detect_tools_cached(self.config)
                svn_exe = (detected.get("svn") or {}).get("path") or ""
                if svn_exe:
                    self.config["svn_exe"] = svn_exe
            except Exception:
                svn_exe = ""
        return bool(find_svnmucc(svn_exe or "svn"))

    def _finalize_single_deferred_upload(
        self,
        proj_record: ProjectRunRecord,
        ctx: StepContext,
        upload_step: StepDefinition,
        step_idx: int,
    ) -> None:
        """Run the deferred single-project upload step (with retry) and emit projectResult."""
        step_record = self._run_step(upload_step, ctx, step_idx)
        proj_record.steps.append(step_record)
        ok = step_record.status != StepStatus.FAILED
        if not ok:
            proj_record.error_message = step_record.message
            emit_log(
                f"项目 {ctx.project_name} 在步骤 '{upload_step.name}' 失败: {step_record.message}",
                level="error",
                project=ctx.project_name,
            )
        proj_record.success = ok
        proj_record.target_url = ctx.target_url
        proj_record.finished_at = time.time()
        status_str = "成功" if ok else "失败"
        emit_log(f"项目 {ctx.project_name} 处理{status_str}", project=ctx.project_name)
        emit("projectResult", {
            "project": ctx.project_name,
            "success": ok,
            "message": proj_record.error_message or status_str,
        })

    def _run_projects_batch_svn(
        self,
        enabled_projects: List[Dict[str, Any]],
    ) -> List[ProjectRunRecord]:
        """Build all projects in parallel, then commit all built artifacts in one svnmucc batch."""
        workers = self._max_workers(len(enabled_projects))
        results_by_index: Dict[
            int, Tuple[ProjectRunRecord, Optional[StepContext], Optional[StepDefinition], int]
        ] = {}

        if workers <= 1:
            for index, proj_config in enumerate(enabled_projects):
                results_by_index[index] = self._run_one_internal(
                    proj_config, defer_final_step=True
                )
        else:
            emit_log(
                f"并行构建已开启: {len(enabled_projects)} 个项目，并发数 {workers}（完成后批量原子提交 SVN）..."
            )
            with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="zbuild-project") as executor:
                futures = {
                    executor.submit(self._run_one_internal, proj_config, defer_final_step=True): index
                    for index, proj_config in enumerate(enabled_projects)
                }
                for future in as_completed(futures):
                    index = futures[future]
                    try:
                        results_by_index[index] = future.result()
                    except Exception as exc:
                        proj_config = enabled_projects[index]
                        name = proj_config.get("name", "?")
                        logger.exception("Unexpected error while running project %s", name)
                        emit_log(f"项目 {name} 执行异常: {exc}", level="error", project=name)
                        failed_rec = ProjectRunRecord(
                            project_name=name,
                            branch=proj_config.get("branch", ""),
                            success=False,
                            started_at=time.time(),
                            finished_at=time.time(),
                            error_message=f"并行执行异常: {exc}",
                        )
                        emit("projectResult", {
                            "project": name,
                            "success": False,
                            "message": failed_rec.error_message,
                        })
                        results_by_index[index] = (failed_rec, None, None, -1)

        ready_entries: List[Tuple[ProjectRunRecord, StepContext, StepDefinition, int]] = []
        for index in range(len(enabled_projects)):
            proj_record, ctx, upload_step, step_idx = results_by_index[index]
            if ctx is None or upload_step is None:
                continue
            if ctx.artifact_path is None:
                self._finalize_single_deferred_upload(proj_record, ctx, upload_step, step_idx)
                continue
            ready_entries.append((proj_record, ctx, upload_step, step_idx))

        if ready_entries:
            batch_start = time.time()
            for _, ctx, upload_step, step_idx in ready_entries:
                emit_step_start(upload_step.name, step_idx, project=ctx.project_name)

            batch_items = [
                {
                    "project_name": ctx.project_name,
                    "artifact": ctx.artifact_path,
                    "branch": ctx.branch,
                }
                for _, ctx, _, _ in ready_entries
            ]
            emit_log(
                f"⚡ 启动 SVN 批量原子提交：共 {len(batch_items)} 个构建成功产物将合并为一次提交..."
            )

            try:
                from uploaders.svn import upload_artifacts_batch_svnmucc
                from workflow.step_fns import UPLOAD_LOCK

                with UPLOAD_LOCK:
                    batch_results = upload_artifacts_batch_svnmucc(
                        batch_items,
                        self.config,
                        log=lambda msg: emit_log(msg),
                    )
            except Exception as exc:
                logger.warning("Batch SVN upload raised unexpected exception: %s", exc)
                batch_results = {}

            batch_finished = time.time()

            for proj_record, ctx, upload_step, step_idx in ready_entries:
                res = batch_results.get(ctx.project_name) if isinstance(batch_results, dict) else None
                if res is not None and res.success:
                    step_record = StepRecord(
                        name=upload_step.name,
                        status=StepStatus.SUCCESS,
                        attempts=1,
                        max_retries=upload_step.max_retries,
                        started_at=batch_start,
                        finished_at=batch_finished,
                        duration_seconds=res.duration_seconds or (batch_finished - batch_start),
                        message=res.message or f"已上传到 SVN: {res.target_url}",
                    )
                    proj_record.steps.append(step_record)
                    ctx.target_url = res.target_url
                    proj_record.target_url = res.target_url
                    proj_record.success = True
                    proj_record.finished_at = time.time()
                    emit_step_end(
                        upload_step.name, True, step_record.message, step_idx, project=ctx.project_name
                    )
                    emit_log(f"项目 {ctx.project_name} 处理成功", project=ctx.project_name)
                    emit("projectResult", {
                        "project": ctx.project_name,
                        "success": True,
                        "message": "成功",
                    })
                else:
                    fail_reason = res.message if res is not None else "批量提交异常"
                    emit_log(
                        f"SVN 批量提交未成功 ({fail_reason})，自动回退到单项目上传: {ctx.project_name}",
                        level="warning",
                        project=ctx.project_name,
                    )
                    self._finalize_single_deferred_upload(proj_record, ctx, upload_step, step_idx)

        return [results_by_index[index][0] for index in range(len(enabled_projects))]

    def _run_projects(self, enabled_projects: List[Dict[str, Any]]) -> List[ProjectRunRecord]:
        """Run all enabled projects, optionally in parallel.

        Projects run concurrently up to ``max_concurrent`` workers (default 4).
        When running 2+ projects in SVN mode with ``svnmucc`` available and
        ``batch_svn_commit`` enabled, all built artifacts are committed in one
        atomic ``svnmucc`` transaction after parallel builds complete.
        Otherwise the upload phase is serialized by ``UPLOAD_LOCK`` inside the
        step functions. Records are returned in submission order; an unexpected
        exception in one project is recorded as a failed record instead of
        aborting the run.
        """
        if self._should_batch_svn(enabled_projects):
            return self._run_projects_batch_svn(enabled_projects)

        workers = self._max_workers(len(enabled_projects))
        if workers <= 1:
            return [self.run_one(proj_config) for proj_config in enabled_projects]

        emit_log(f"并行构建已开启: {len(enabled_projects)} 个项目，并发数 {workers} ...")
        records_by_index: Dict[int, ProjectRunRecord] = {}
        with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="zbuild-project") as executor:
            futures = {
                executor.submit(self.run_one, proj_config): index
                for index, proj_config in enumerate(enabled_projects)
            }
            for future in as_completed(futures):
                index = futures[future]
                try:
                    records_by_index[index] = future.result()
                except Exception as exc:  # defensive: run_one normally converts step errors to failed records
                    proj_config = enabled_projects[index]
                    name = proj_config.get("name", "?")
                    logger.exception("Unexpected error while running project %s", name)
                    emit_log(f"项目 {name} 执行异常: {exc}", level="error", project=name)
                    records_by_index[index] = ProjectRunRecord(
                        project_name=name,
                        branch=proj_config.get("branch", ""),
                        success=False,
                        started_at=time.time(),
                        finished_at=time.time(),
                        error_message=f"并行执行异常: {exc}",
                    )
        return [records_by_index[index] for index in range(len(enabled_projects))]

    # ------------------------------------------------------------------
    # Full pipeline execution
    # ------------------------------------------------------------------

    def run(self) -> ExecutionRecord:
        """Execute the pipeline for all configured projects.

        Returns the complete ``ExecutionRecord``.
        """
        self._validate_payload()

        run_id = uuid.uuid4().hex[:12]
        record = ExecutionRecord(
            run_id=run_id,
            mode=self.mode,
            started_at=time.time(),
            config_snapshot=self.config.copy(),
        )

        emit_log(f"=== 开始执行 (模式: {self.mode}, 运行ID: {run_id}) ===")

        # Save initial record
        self.history_store.create(record)

        # Auto-create order directory if configured and enabled
        order_dir_base = self.config.get("order_dir_path")
        form_cfg = self.config.get("form", {}) if isinstance(self.config.get("form"), dict) else {}
        if "createOrderDir" in self.config:
            create_enabled = bool(self.config.get("createOrderDir"))
        elif "create_order_dir" in self.config:
            create_enabled = bool(self.config.get("create_order_dir"))
        else:
            create_enabled = bool(form_cfg.get("createOrderDir") or form_cfg.get("create_order_dir"))
        order_no = (
            self.config.get("orderNo")
            or self.config.get("order_no")
            or form_cfg.get("orderNo")
            or form_cfg.get("order_no")
            or ""
        )
        hospital_name = (
            self.config.get("hospitalName")
            or self.config.get("hospital_name")
            or form_cfg.get("hospitalName")
            or form_cfg.get("hospital_name")
            or ""
        )
        created_excel_path: Optional[Path] = None

        if order_dir_base and create_enabled:
            order_notes = (
                self.config.get("orderNotes")
                or self.config.get("order_notes")
                or form_cfg.get("orderNotes")
                or form_cfg.get("order_notes")
                or ""
            )
            if order_no and hospital_name:
                try:
                    from tools.order_dir import create_order_directory
                    enabled_projs = [p for p in self.config.get("projects", []) if p.get("enabled", True)]
                    res = create_order_directory(
                        order_dir_base,
                        str(order_no),
                        str(hospital_name),
                        enabled_projs,
                        order_notes=str(order_notes),
                    )
                    if res.get("success"):
                        emit_log(f"{res.get('message')}", level="info")
                        if res.get("excel"):
                            created_excel_path = Path(str(res["excel"]))
                    else:
                        emit_log(f"创建提测目录失败: {res.get('message')}", level="warning")
                except Exception as e:
                    emit_log(f"创建提测目录异常: {e}", level="warning")

        projects = self.config.get("projects", [])
        enabled_projects = [p for p in projects if p.get("enabled", True)]

        all_ok = True
        if enabled_projects:
            record.projects = self._run_projects(enabled_projects)
            all_ok = all(pr.success for pr in record.projects)

        # Auto-submit created test order Excel to PDM ONLY when explicitly enabled via uploadToPdm toggle and build succeeded
        if "uploadToPdm" in self.config:
            upload_to_pdm_enabled = bool(self.config.get("uploadToPdm"))
        elif "upload_to_pdm" in self.config:
            upload_to_pdm_enabled = bool(self.config.get("upload_to_pdm"))
        else:
            upload_to_pdm_enabled = bool(form_cfg.get("uploadToPdm") or form_cfg.get("upload_to_pdm"))

        if create_enabled and upload_to_pdm_enabled and all_ok:
            if not created_excel_path or not created_excel_path.is_file():
                emit_log(
                    "[PDM] 已勾选「上传到 PDM」，但提测单 Excel 未成功生成或不存在，已中止 PDM 上传",
                    level="error",
                )
                all_ok = False
            else:
                pdm_cfg = self.config.get("pdm") if isinstance(self.config.get("pdm"), dict) else {}
                if pdm_cfg.get("username") and pdm_cfg.get("password"):
                    try:
                        from uploaders.pdm import submit_order_to_pdm
                        pdm_res = submit_order_to_pdm(
                            pdm_cfg,
                            created_excel_path,
                            str(order_no),
                            str(hospital_name),
                            log_fn=emit_log,
                        )
                        if pdm_res.get("folderUrl"):
                            emit_log(f"[PDM] 文件夹链接: {pdm_res['folderUrl']}", level="info")
                    except Exception as e:
                        emit_log(f"[PDM] 提交提测单到 PDM 失败: {e}", level="error")
                        all_ok = False
                else:
                    emit_log(
                        "[PDM] 已勾选「上传到 PDM」，但未配置 PDM 账号密码，已跳过上传（可在「系统设置 → 发布与上传」中配置）",
                        level="warning",
                    )

        record.finished_at = time.time()
        record.success = all_ok

        # Update history with final state
        self.history_store.update(record)

        status_str = "成功" if all_ok else "失败"
        duration = record.duration_seconds
        emit_log(f"=== 执行{status_str} (耗时: {duration:.1f}s) ===")

        success_count = sum(1 for p in record.projects if p.success)
        failure_count = len(record.projects) - success_count
        emit("done", {
            "total": len(record.projects),
            "successCount": success_count,
            "failureCount": failure_count,
        })

        emit_result(all_ok, {
            "run_id": run_id,
            "duration": duration,
            "projects": [p.to_dict() for p in record.projects],
        })

        return record
