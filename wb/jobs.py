"""统一任务注册表（内存 + 可选持久化）。

覆盖视频 / 图片 / 音乐 / 语音 / 剪辑 / 导出六类任务。配置了 ``jobs_root`` 时
把任务快照写入 ``<jobs_root>/jobs.json``；未配置则仅内存保留。

任务结构::

    {
      "id", "kind", "status", "progress", "title",
      "created_at", "finished_at", "result", "error", "log", "cancelable",
      # 内部字段（不向前端输出）: "meta"
    }
"""

from __future__ import annotations

import json
import os
import tempfile
import threading
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from . import config as wb_config

VALID_KINDS = ("video", "image", "music", "tts", "edit", "export")
VALID_STATUS = ("queued", "running", "done", "failed", "cancelled")
DONE_STATUS = ("done", "failed", "cancelled")
LOG_TAIL = 200

_lock = threading.RLock()
_jobs: Dict[str, Dict[str, Any]] = {}


def _now() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _persist_path() -> Optional[Path]:
    resolved = wb_config.resolve()
    jobs_root = resolved.get("jobs_root")
    return jobs_root / "jobs.json" if jobs_root is not None else None


def _atomic_write(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".jobs.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False, indent=2)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _persist() -> None:
    path = _persist_path()
    if path is None:
        return
    try:
        _atomic_write(path, list(_jobs.values()))
    except Exception:
        # 持久化失败不影响内存任务
        pass


def _restore() -> None:
    path = _persist_path()
    if path is None or not path.is_file():
        return
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, list):
            for item in data:
                if isinstance(item, dict) and item.get("id"):
                    _jobs[item["id"]] = item
    except Exception:
        pass


def _load_if_needed() -> None:
    if not _jobs:
        _restore()


def create(kind: str, title: str, meta: Optional[Dict[str, Any]] = None,
           job_id: Optional[str] = None) -> Dict[str, Any]:
    if kind not in VALID_KINDS:
        raise ValueError(f"unknown kind: {kind}")
    if job_id is None:
        job_id = time.strftime("%Y%m%d_%H%M%S") + "_" + uuid.uuid4().hex[:8]
    job: Dict[str, Any] = {
        "id": job_id,
        "kind": kind,
        "status": "queued",
        "progress": 0,
        "title": title,
        "created_at": _now(),
        "finished_at": None,
        "result": None,
        "error": None,
        "log": [],
        "cancelable": True,
        "meta": meta or {},
    }
    with _lock:
        _load_if_needed()
        _jobs[job_id] = job
        _persist()
    return public(job)


def get(job_id: str) -> Optional[Dict[str, Any]]:
    with _lock:
        _load_if_needed()
        job = _jobs.get(job_id)
        return public(job) if job else None


def list_items(limit: Optional[int] = None) -> List[Dict[str, Any]]:
    with _lock:
        _load_if_needed()
        items = [public(j) for j in _jobs.values()]
    items.sort(key=lambda j: j["created_at"], reverse=True)
    if limit is not None and limit > 0:
        items = items[:limit]
    return items


def update(job_id: str, **fields: Any) -> Optional[Dict[str, Any]]:
    with _lock:
        _load_if_needed()
        job = _jobs.get(job_id)
        if job is None:
            return None
        for key, value in fields.items():
            if key == "meta":
                job["meta"].update(value or {})
            else:
                job[key] = value
        if job["status"] in DONE_STATUS and job.get("finished_at") is None:
            job["finished_at"] = _now()
        _persist()
        return public(job)


def log(job_id: str, line: str) -> None:
    with _lock:
        _load_if_needed()
        job = _jobs.get(job_id)
        if job is None:
            return
        job.setdefault("log", []).append(str(line))
        if len(job["log"]) > LOG_TAIL:
            job["log"] = job["log"][-LOG_TAIL:]
        _persist()


def mark_done(job_id: str, files: Optional[List[Dict[str, str]]] = None,
              error: Optional[str] = None) -> Optional[Dict[str, Any]]:
    status = "failed" if error else "done"
    result: Optional[Dict[str, Any]] = None
    if files:
        result = {"files": files}
    if error:
        result = {"files": files or [], "error": error}
    return update(job_id, status=status, progress=100 if not error else job_progress(job_id),
                  result=result, error=error)


def job_progress(job_id: str) -> int:
    with _lock:
        job = _jobs.get(job_id)
        return int(job.get("progress", 0)) if job else 0


def cancel(job_id: str) -> Optional[Dict[str, Any]]:
    with _lock:
        _load_if_needed()
        job = _jobs.get(job_id)
        if job is None:
            return None
        if job["status"] in DONE_STATUS:
            return public(job)
        job["status"] = "cancelled"
        job["cancelable"] = False
        job["finished_at"] = _now()
        _persist()
        return public(job)


def retry(job_id: str) -> Optional[Dict[str, Any]]:
    with _lock:
        _load_if_needed()
        old = _jobs.get(job_id)
        if old is None:
            return None
        new = create(old["kind"], old["title"], dict(old.get("meta", {})))
        return new


def public(job: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "id": job["id"],
        "kind": job["kind"],
        "status": job["status"],
        "progress": job["progress"],
        "title": job["title"],
        "created_at": job["created_at"],
        "finished_at": job.get("finished_at"),
        "result": job.get("result"),
        "error": job.get("error"),
        "log": list(job.get("log", [])),
        "cancelable": job.get("cancelable", True),
    }


#: 后台执行器注入点：签名 ``(job: dict, runner: Callable[[], None]) -> None``，
#: 默认在守护线程中跑 runner；测试可替换为同步假执行器。
Runner = Callable[[Dict[str, Any], Callable[[], None]], None]


def _default_runner(job: Dict[str, Any], runner: Callable[[], None]) -> None:
    threading.Thread(target=runner, daemon=True).start()


executor: Runner = _default_runner


def submit(job_meta: Dict[str, Any], runner: Callable[[], None]) -> Dict[str, Any]:
    """登记任务并交给执行器跑。"""
    with _lock:
        _load_if_needed()
        job = _jobs[job_meta["id"]]
    executor(job, runner)
    return public(job)
