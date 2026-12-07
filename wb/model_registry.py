"""模型注册表：槽位定义、目录检测与候选扫描。

槽位固定七种（以后新增模型种类不改 UI，在 :data:`SLOTS` 里扩充即可）；
``optional=True`` 的槽位为可选能力，默认不出现在设置页，绑定后仍可被后端使用；
``always=True`` 的槽位始终出现在设置页（语言模型的两种来源，二选一启用）；
``kind="remote"`` 的槽位不绑定本地目录，而是保存在线接口配置（见 ``wb.config.llm_settings``）：

=========  ============  ======================  --------  ------
slot       capability   配置键                  可选       类型
=========  ============  ======================  --------  ------
llm_local  语言模型      ``llm_model_dir``       始终显示   local
llm        语言模型      ``llm.{base_url,…}``    始终显示   remote
video      视频生成      ``h3_model_dir``
image      图片生成      ``image_model_dir``
music      音乐生成      ``music_model_dir``
vision     视觉理解      ``vlm_model_dir``       是
tts        语音合成      ``piper_voice``         是
=========  ============  ======================  --------  ------

语言模型供提示词优化与故事成片全链路编排共用；``llm.source``（local / remote）
决定当前启用哪一种来源。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, List, Optional

from . import config as wb_config

#: 槽位定义：id / 能力槽位 / 显示名 / 配置键 / 加载方式 / 描述 / 是否可选
SLOTS: List[Dict[str, Any]] = [
    {
        "id": "llm_local",
        "capability": "llm",
        "display_name": "本地语言模型",
        "config_key": "llm_model_dir",
        "loader": "transformers",
        "description": "本地 transformers 格式语言模型目录（GPU 推理），供提示词优化与故事成片全链路编排共用",
        "optional": True,
        "always": True,
    },
    {
        "id": "llm",
        "capability": "llm",
        "display_name": "在线语言模型",
        "config_key": "",  # 不绑定目录；配置保存在 llm 段（base_url / api_key / model）
        "loader": "openai",
        "description": "OpenAI 兼容的在线语言模型接口，供提示词优化与故事成片全链路编排共用",
        "optional": True,
        "always": True,
        "kind": "remote",
    },
    {
        "id": "video",
        "capability": "video",
        "display_name": "AI 视频",
        "config_key": "h3_model_dir",
        "loader": "comfyui",
        "description": "MiniMax H3 文生 / 参考生视频模型目录（ComfyUI 加载）",
    },
    {
        "id": "image",
        "capability": "image",
        "display_name": "AI 图片",
        "config_key": "image_model_dir",
        "loader": "comfyui",
        "description": "Qwen-Image-2.1 等图片生成 / 编辑模型目录（ComfyUI 扩散模型）",
    },
    {
        "id": "music",
        "capability": "music",
        "display_name": "AI 音乐",
        "config_key": "music_model_dir",
        "loader": "diffusers",
        "description": "MiniMax-Music3 音乐生成模型目录",
    },
    {
        "id": "vision",
        "capability": "vision",
        "display_name": "视觉理解",
        "config_key": "vlm_model_dir",
        "loader": "transformers",
        "description": "VLM 视觉理解模型目录（transformers 加载）",
        "optional": True,
    },
    {
        "id": "tts",
        "capability": "tts",
        "display_name": "语音合成",
        "config_key": "piper_voice",
        "loader": "custom",
        "description": "Piper 离线语音包（.onnx + 同名 .json）",
        "optional": True,
    },
]

_SLOT_BY_ID: Dict[str, Dict[str, Any]] = {s["id"]: s for s in SLOTS}

#: wb.config.scan_models 产出的 kind → 可绑定槽位
_KIND_TO_SLOTS: Dict[str, List[str]] = {
    "h3": ["video"],
    "vlm": ["vision"],
    "image": ["image"],
    "diffusers": ["image"],
    "music": ["music"],
    "llm": ["llm_local"],
}

#: 各槽位加载方式（候选回显用）
_LOADER_BY_SLOT: Dict[str, str] = {s["id"]: s["loader"] for s in SLOTS}


def slot_ids() -> List[str]:
    return list(_SLOT_BY_ID.keys())


def get_slot(slot_id: str) -> Optional[Dict[str, Any]]:
    return _SLOT_BY_ID.get(slot_id)


def config_key_for(slot_id: str) -> Optional[str]:
    slot = _SLOT_BY_ID.get(slot_id)
    return slot["config_key"] if slot else None


def _candidate(slot: str, path: Path, evidence: str, kind: str) -> Dict[str, Any]:
    return {
        "kind": kind,
        "name": path.name,
        "path": str(path),
        "evidence": evidence,
        "loader": _LOADER_BY_SLOT.get(slot, "custom"),
        "slots": [slot],
    }


def _scan_image_models(current: Path, out: List[Dict[str, Any]]) -> None:
    """图片模型补充识别：diffusers ``model_index.json`` 含 Pipeline；或扩散权重目录。"""
    index = current / "model_index.json"
    if index.is_file():
        try:
            data = json.loads(index.read_text(encoding="utf-8"))
        except (OSError, ValueError, TypeError):
            data = {}
        if isinstance(data, dict):
            class_name = str(data.get("_class_name") or data.get("pipeline", ""))
            if "Pipeline" in class_name:
                out.append(_candidate(
                    "image", current, f"model_index.json 指向 {class_name}", "diffusers"))
                return
    for sub in ("checkpoints", "diffusion_models", "unet", "transformer"):
        sub_dir = current / sub
        if sub_dir.is_dir():
            try:
                weights = [p for p in sub_dir.iterdir() if p.suffix == ".safetensors"]
            except OSError:
                weights = []
            if weights:
                out.append(_candidate(
                    "image", current, f"{sub} 下含 {weights[0].name}", "comfyui"))
                return


def _scan_piper_voice(current: Path, out: List[Dict[str, Any]]) -> None:
    """Piper 语音包：.onnx + 同名 .json（voice.onnx.json 或 voice.json）。"""
    onnx = [p for p in current.iterdir() if p.suffix == ".onnx"] if current.is_dir() else []
    for voice in onnx:
        sidecars = [voice.parent / (voice.name + ".json"),
                    voice.parent / (voice.stem + ".json")]
        if any(s.is_file() for s in sidecars):
            out.append(_candidate(
                "tts", voice, "Piper 语音包（.onnx + 同名 .json）", "piper"))


def scan_candidates(root: str) -> List[Dict[str, Any]]:
    """扫描目录返回候选模型列表；root 缺失/不存在由调用方处理，此处返回空。"""
    results: List[Dict[str, Any]] = []
    seen: set[str] = set()

    for item in wb_config.scan_models(root):
        slots = _KIND_TO_SLOTS.get(item["kind"], [])
        if not slots:
            continue
        path = Path(item["path"])
        key = (item["kind"], str(path))
        if key in seen:
            continue
        seen.add(key)
        results.append({
            "kind": item["kind"],
            "name": path.name,
            "path": str(path),
            "evidence": item["evidence"],
            "loader": _LOADER_BY_SLOT.get(slots[0], "custom"),
            "slots": slots,
        })

    root_path = Path(root).expanduser() if root else None
    if root_path is not None and root_path.exists() and root_path.is_dir():
        for depth, current in enumerate(_walk(root_path, 0)):
            _scan_image_models(current, results)
            _scan_piper_voice(current, results)
    return results


def _walk(current: Path, depth: int) -> List[Path]:
    """深度 ≤3 的目录遍历（与 wb.config 口径一致，跳过点目录与依赖目录）。"""
    out = [current]
    if depth >= wb_config._SCAN_MAX_DEPTH:
        return out
    try:
        children = list(current.iterdir())
    except OSError:
        return out
    for child in children:
        if not child.is_dir() or child.name.startswith("."):
            continue
        if child.name in wb_config._SKIP_DIRS:
            continue
        out.extend(_walk(child, depth + 1))
    return out


def bound_summary() -> List[Dict[str, Any]]:
    """各槽位当前绑定情况：``{slot, path, name, exists}|null``。

    远程槽位（llm）``path`` 为接口地址、``name`` 为模型名、``exists`` 表示配置完整。
    """
    resolved = wb_config.resolve()
    items: List[Dict[str, Any]] = []
    for slot in SLOTS:
        if slot.get("kind") == "remote":
            settings = wb_config.llm_settings()
            configured = wb_config.llm_configured()
            items.append({
                "slot": slot["id"],
                "path": settings["base_url"] if configured else None,
                "name": settings["model"] if configured else None,
                "exists": configured,
            })
            continue
        key = slot["config_key"]
        path = resolved.get(key)
        if path is None:
            items.append({"slot": slot["id"], "path": None, "name": None, "exists": False})
        else:
            items.append({
                "slot": slot["id"],
                "path": str(path),
                "name": path.name,
                "exists": path.exists(),
            })
    return items
