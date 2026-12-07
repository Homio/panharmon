"""ComfyUI 引擎客户端：提交工作流、等待完成、收集产物。

前端只访问工作室后端（8189），后端通过本模块代理本机 ComfyUI。
ComfyUI 的 ``--output-directory`` 指向 ``<output_root>/video``（见 start.sh），
因此产物相对 ``output_root`` 的路径恒以 ``video/`` 开头。
"""

from __future__ import annotations

import json
import time
from typing import Any, Callable, Dict, List, Optional, Sequence

import requests

BASE_URL = "http://127.0.0.1:8188"
OUTPUT_SUBDIR = "video"  # ComfyUI 输出目录在 output_root 下的子目录
POLL_SECONDS = 2.0
DEFAULT_TIMEOUT = 20 * 60  # 单个任务从提交起最多 20 分钟


class ComfyError(Exception):
    """提交或执行失败：``status`` 为应返回的 HTTP 状态码，``message`` 面向用户。"""

    def __init__(self, message: str, status: int = 502) -> None:
        super().__init__(message)
        self.status = status
        self.message = message


def _short(detail: Any) -> str:
    return json.dumps(detail, ensure_ascii=False)[:400]


def submit(workflow: Dict[str, Any]) -> str:
    """提交 API 格式工作流，返回 prompt_id。"""
    try:
        resp = requests.post(f"{BASE_URL}/prompt", json={"prompt": workflow}, timeout=30)
    except requests.RequestException:
        raise ComfyError("连不上生成引擎——请先在终端运行 ./start.sh 启动服务", 503)
    try:
        data = resp.json()
    except ValueError:
        data = {}
    if resp.status_code != 200 or data.get("node_errors"):
        if data.get("node_errors"):
            raise ComfyError(f"工作流参数有误：{_short(data['node_errors'])}", 400)
        raise ComfyError(f"提交失败：{_short(data) or f'HTTP {resp.status_code}'}", 502)
    return str(data["prompt_id"])


def cancel(prompt_id: str) -> None:
    """从队列移除并中断正在执行的任务（引擎不可达时静默忽略）。"""
    try:
        requests.post(f"{BASE_URL}/queue", json={"delete": [prompt_id]}, timeout=10)
        requests.post(f"{BASE_URL}/interrupt", timeout=10)
    except requests.RequestException:
        pass


def is_running(prompt_id: str) -> bool:
    try:
        data = requests.get(f"{BASE_URL}/queue", timeout=10).json()
    except (requests.RequestException, ValueError):
        return False
    return any(item[1] == prompt_id for item in data.get("queue_running", []))


def execution_error(entry: Dict[str, Any]) -> Optional[str]:
    """任务已结束但出错时返回错误文本，否则 None。"""
    for msg in entry.get("status", {}).get("messages", []):
        if msg and msg[0] == "execution_error":
            detail = msg[1] if len(msg) > 1 else {}
            return str((detail or {}).get("exception_message") or detail or "生成出错")[:300]
    return None


def output_rel_path(subfolder: Optional[str], filename: str) -> str:
    """ComfyUI 产物（subfolder + filename）→ 相对 output_root 的路径。"""
    return "/".join(p for p in (OUTPUT_SUBDIR, subfolder or "", filename) if p)


def collect_outputs(entry: Dict[str, Any], kinds: Sequence[str]) -> List[Dict[str, str]]:
    """把 history 条目里的产物整理成任务结果文件列表。

    只认 ``type=output``，跳过 LoadImage / LoadVideo 等节点回显的输入文件。
    """
    files: List[Dict[str, str]] = []
    for node_out in entry.get("outputs", {}).values():
        for key in kinds:
            for item in node_out.get(key) or []:
                if not isinstance(item, dict) or not item.get("filename"):
                    continue
                if item.get("type", "output") != "output":
                    continue
                files.append({"slot": "output",
                              "path": output_rel_path(item.get("subfolder"), item["filename"]),
                              "name": item["filename"]})
    return files


def wait(prompt_id: str, kinds: Sequence[str], on_running: Optional[Callable[[], None]] = None,
         is_cancelled: Optional[Callable[[], bool]] = None,
         timeout: float = DEFAULT_TIMEOUT, poll: float = POLL_SECONDS) -> Optional[List[Dict[str, str]]]:
    """轮询直到任务结束，返回产物文件列表；任务被取消时返回 None。

    执行出错或超时抛出 :class:`ComfyError`。
    """
    waited = 0.0
    started = False
    while True:
        if is_cancelled is not None and is_cancelled():
            cancel(prompt_id)
            return None
        try:
            entry = requests.get(f"{BASE_URL}/history/{prompt_id}", timeout=15).json().get(prompt_id)
        except (requests.RequestException, ValueError):
            entry = None
        if entry is not None and entry.get("status", {}).get("completed"):
            err = execution_error(entry)
            if err:
                raise ComfyError(f"生成失败：{err}")
            return collect_outputs(entry, kinds)
        if not started and on_running is not None and is_running(prompt_id):
            started = True
            on_running()
        if waited >= timeout:
            cancel(prompt_id)
            raise ComfyError("生成超时，已停止该任务")
        time.sleep(poll)
        waited += poll
