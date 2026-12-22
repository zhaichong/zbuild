# -*- coding: utf-8 -*-
"""Build history store.

Manages per-run JSON records in HISTORY_DIR with a lightweight index.json for
fast listing without embedding full step logs or full config snapshots.
"""

import json
import os
import time
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional

from core.constants import HISTORY_DIR
from core.models import ExecutionRecord
from core.secrets import without_secrets

_SUMMARY_CONFIG_KEYS = ("hospital_name", "order_no", "mode", "svn_order_url", "server_name")


def _atomic_write_json(path: Path, data: Any, *, indent: Optional[int] = 2) -> None:
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{uuid.uuid4().hex[:6]}.tmp")
    try:
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=indent), encoding="utf-8")
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass


def _summarize_project(project_dict: Dict[str, Any]) -> Dict[str, Any]:
    """Strip bulky per-step log arrays from a project dict for index.json."""
    steps = []
    for step in project_dict.get("steps") or []:
        if isinstance(step, dict):
            steps.append({
                "name": step.get("name", ""),
                "status": step.get("status", ""),
                "duration_seconds": step.get("duration_seconds", 0.0),
                "message": step.get("message", ""),
            })
    return {
        "project_name": project_dict.get("project_name", ""),
        "branch": project_dict.get("branch", ""),
        "success": project_dict.get("success", False),
        "target_url": project_dict.get("target_url", ""),
        "artifact": project_dict.get("artifact"),
        "started_at": project_dict.get("started_at"),
        "finished_at": project_dict.get("finished_at"),
        "error_message": project_dict.get("error_message", ""),
        "steps": steps,
    }


def _summarize_config(sanitized_config: Any) -> Dict[str, Any]:
    if not isinstance(sanitized_config, dict):
        return {}
    return {k: sanitized_config[k] for k in _SUMMARY_CONFIG_KEYS if k in sanitized_config}


class HistoryStore:
    """CRUD operations for execution history records.

    Each run is stored in full as ``{HISTORY_DIR}/{run_id}.json`` and an
    ``index.json`` file maintains a compact summary list for fast access.
    """

    def __init__(self, history_dir: Optional[Path] = None) -> None:
        self.history_dir = history_dir or HISTORY_DIR
        self.history_dir.mkdir(parents=True, exist_ok=True)
        self._index_path = self.history_dir / "index.json"

    # ------------------------------------------------------------------
    # Index management
    # ------------------------------------------------------------------

    def _load_index(self) -> List[Dict[str, Any]]:
        if not self._index_path.exists():
            return []
        try:
            return json.loads(self._index_path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            return []

    def _save_index(self, index: List[Dict[str, Any]]) -> None:
        _atomic_write_json(self._index_path, index, indent=None)

    def _build_index_entry(self, record: ExecutionRecord, sanitized_config: Any) -> Dict[str, Any]:
        entry: Dict[str, Any] = {
            "run_id": record.run_id,
            "mode": record.mode,
            "started_at": record.started_at,
            "finished_at": record.finished_at,
            "success": record.success,
            "project_count": len(record.projects),
            "projects": [_summarize_project(p.to_dict()) for p in record.projects],
            "config_snapshot": _summarize_config(sanitized_config),
        }
        if record.started_at and record.finished_at:
            entry["duration_seconds"] = record.finished_at - record.started_at
        return entry

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def create(self, record: ExecutionRecord) -> str:
        """Save a new execution record and update the index.

        Returns the run_id.
        """
        if not record.run_id:
            record.run_id = uuid.uuid4().hex[:12]
        if not record.started_at:
            record.started_at = time.time()

        record_data = record.to_dict()
        sanitized_cfg = without_secrets(record.config_snapshot)
        record_data["config_snapshot"] = sanitized_cfg
        path = self.history_dir / f"{record.run_id}.json"
        _atomic_write_json(path, record_data, indent=2)

        index = self._load_index()
        index.insert(0, self._build_index_entry(record, sanitized_cfg))
        self._save_index(index)
        return record.run_id

    def update(self, record: ExecutionRecord) -> None:
        """Overwrite an existing execution record and refresh the index."""
        record_data = record.to_dict()
        sanitized_cfg = without_secrets(record.config_snapshot)
        record_data["config_snapshot"] = sanitized_cfg
        path = self.history_dir / f"{record.run_id}.json"
        _atomic_write_json(path, record_data, indent=2)

        summary = self._build_index_entry(record, sanitized_cfg)
        index = self._load_index()
        updated = False
        for idx, entry in enumerate(index):
            if entry.get("run_id") == record.run_id:
                index[idx] = summary
                updated = True
                break
        if not updated:
            index.insert(0, summary)
        self._save_index(index)

    def get(self, run_id: str) -> Optional[ExecutionRecord]:
        """Load a single execution record by run_id."""
        path = self.history_dir / f"{run_id}.json"
        if not path.exists():
            return None
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            return ExecutionRecord.from_dict(data)
        except (json.JSONDecodeError, KeyError, OSError):
            return None

    def list(self, limit: int = 50, offset: int = 0) -> List[Dict[str, Any]]:
        """Return a summary list of execution records, newest first."""
        index = self._load_index()
        return index[offset:offset + limit]

    def delete(self, run_id: str) -> bool:
        """Delete an execution record and remove it from the index."""
        path = self.history_dir / f"{run_id}.json"
        existed = path.exists()
        if existed:
            path.unlink(missing_ok=True)

        index = self._load_index()
        index = [e for e in index if e.get("run_id") != run_id]
        self._save_index(index)
        return existed
