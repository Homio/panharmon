"""路径配置后端 HTTP API（FastAPI 路由）。

webui 层挂载方式::

    from fastapi import FastAPI
    from wb.config_api import router

    app = FastAPI()
    app.include_router(router)

路由自身不设 prefix，端点路径即 ``/api/config...``。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Body, HTTPException

from . import config as wb

router = APIRouter()

_ALLOWED_TOP_LEVEL = {"paths", "comfyui", "gpu", "llm", "image"}
_ALLOWED_PATH_KEYS = set(wb.PATH_KEYS)
_ALLOWED_COMFYUI_KEYS = {"host", "port"}
_ALLOWED_GPU_KEYS = {"cuda_visible_devices"}
_ALLOWED_LLM_KEYS = set(wb.LLM_KEYS) | {wb.LLM_SOURCE_KEY}
_ALLOWED_IMAGE_KEYS = set(wb.IMAGE_KEYS)
#: 单个字符串配置值的长度上限（防止异常超大请求）
_MAX_VALUE_CHARS = 4096

#: browse 的 kind → resolve() 中用于生成建议的键
_KIND_SUGGESTION_KEYS: Dict[str, List[str]] = {
    "model": ["h3_model_dir", "vlm_model_dir", "image_model_dir", "music_model_dir"],
    "footage": ["footage_root"],
    "output": ["output_root", "cache_root", "jobs_root", "input_root"],
    "voice": ["piper_voice"],
}


def _validate_body(body: Any) -> Dict[str, Any]:
    """校验请求体结构并返回整理后的请求体；不合规抛 422。

    ``llm.api_key`` 若为脱敏值（``***`` 开头）表示「保持原密钥」，整理时直接丢弃该键。
    """
    if not isinstance(body, dict):
        raise HTTPException(status_code=422, detail="请求体必须是 JSON 对象")
    body = dict(body)

    for top_key in body:
        if top_key not in _ALLOWED_TOP_LEVEL:
            raise HTTPException(status_code=422, detail=f"未知顶层键：{top_key}")

    paths = body.get("paths")
    if paths is not None:
        if not isinstance(paths, dict):
            raise HTTPException(status_code=422, detail="paths 必须是对象")
        for key, value in paths.items():
            if key not in _ALLOWED_PATH_KEYS:
                raise HTTPException(status_code=422, detail=f"未知路径键：{key}")
            if not isinstance(value, str):
                raise HTTPException(status_code=422, detail=f"路径 {key} 必须是字符串")
            if value.strip() and not Path(value).expanduser().is_absolute():
                raise HTTPException(
                    status_code=422,
                    detail=f"路径 {key} 必须为绝对路径或空串（空串表示清空为未配置）",
                )

    comfyui = body.get("comfyui")
    if comfyui is not None:
        if not isinstance(comfyui, dict):
            raise HTTPException(status_code=422, detail="comfyui 必须是对象")
        for key in comfyui:
            if key not in _ALLOWED_COMFYUI_KEYS:
                raise HTTPException(status_code=422, detail=f"未知 comfyui 键：{key}")

    gpu = body.get("gpu")
    if gpu is not None:
        if not isinstance(gpu, dict):
            raise HTTPException(status_code=422, detail="gpu 必须是对象")
        for key in gpu:
            if key not in _ALLOWED_GPU_KEYS:
                raise HTTPException(status_code=422, detail=f"未知 gpu 键：{key}")

    llm = body.get("llm")
    if llm is not None:
        if not isinstance(llm, dict):
            raise HTTPException(status_code=422, detail="llm 必须是对象")
        for key, value in llm.items():
            if key not in _ALLOWED_LLM_KEYS:
                raise HTTPException(status_code=422, detail=f"未知 llm 键：{key}")
            if not isinstance(value, str):
                raise HTTPException(status_code=422, detail=f"llm.{key} 必须是字符串")
            if len(value) > _MAX_VALUE_CHARS:
                raise HTTPException(status_code=422, detail=f"llm.{key} 过长")
        source = llm.get(wb.LLM_SOURCE_KEY)
        if source is not None and source not in wb.LLM_SOURCES:
            raise HTTPException(status_code=422, detail=f"llm.source 只能是 {' / '.join(wb.LLM_SOURCES)}")

    image = body.get("image")
    if image is not None:
        if not isinstance(image, dict):
            raise HTTPException(status_code=422, detail="image 必须是对象")
        for key, value in image.items():
            if key not in _ALLOWED_IMAGE_KEYS:
                raise HTTPException(status_code=422, detail=f"未知 image 键：{key}")
            if value is not None and not isinstance(value, str):
                raise HTTPException(status_code=422, detail=f"image.{key} 必须是字符串或 null")
            if isinstance(value, str) and len(value) > _MAX_VALUE_CHARS:
                raise HTTPException(status_code=422, detail=f"image.{key} 过长")

    llm = body.get("llm")
    if isinstance(llm, dict) and str(llm.get("api_key") or "").startswith(wb.SECRET_MASK):
        body["llm"] = {k: v for k, v in llm.items() if k != "api_key"}
    return body


def _apply_body(current: Dict[str, Any], body: Dict[str, Any]) -> Dict[str, Any]:
    """把请求体部分字段合并进当前配置（深拷贝后修改）。"""
    merged: Dict[str, Any] = wb._merge_defaults(current)
    for section in ("paths", "comfyui", "gpu", "llm", "image"):
        incoming = body.get(section)
        if isinstance(incoming, dict):
            merged.setdefault(section, {})
            for key, value in incoming.items():
                merged[section][key] = value
    return merged


def _config_payload(cfg: Dict[str, Any]) -> Dict[str, Any]:
    """组装 GET / PUT 共用的响应结构。未配置项 resolved 为 null；api_key 脱敏。"""
    resolved = wb.resolve(cfg)
    return {
        "config": wb.public_config(cfg),
        "resolved": {
            key: (str(value) if value is not None else None)
            for key, value in resolved.items()
        },
        "validation": wb.validate(cfg),
        "defaults": wb.DEFAULTS,
    }


@router.get("/api/config")
def get_config() -> Dict[str, Any]:
    """返回当前配置、解析后的绝对路径、校验结果与默认值。"""
    cfg = wb.load()
    return _config_payload(cfg)


@router.put("/api/config")
def put_config(payload: Dict[str, Any] = Body(...)) -> Dict[str, Any]:
    """保存配置；请求体可为部分或完整 config。非法路径/未知键返回 422。"""
    body = _validate_body(payload)
    current = wb.load()
    merged = _apply_body(current, body)
    wb.save(merged)
    return _config_payload(wb.load())


@router.get("/api/config/browse")
def browse(path: str = "", kind: str = "model", hidden: int = 0) -> Dict[str, Any]:
    """目录浏览。

    - ``kind=model|footage|output``：只列目录；``kind=voice``：额外列出 ``.onnx`` 文件。
    - ``path`` 为空时列出 ``home``。
    - ``hidden=1``：一并列出以 ``.`` 开头的条目；默认不显示（行为不变）。
    - 不可读/不存在：``entries`` 为空并带 ``error``，HTTP 200。
    """
    if kind not in _KIND_SUGGESTION_KEYS:
        kind = "model"

    listing = wb.list_dir(path, kind, hidden=bool(hidden))
    resolved = wb.resolve()
    listing["suggestions"] = [
        str(resolved[key])
        for key in _KIND_SUGGESTION_KEYS[kind]
        if resolved.get(key) is not None
    ]
    return listing


@router.get("/api/config/scan")
def scan(root: str = "") -> Dict[str, Any]:
    """在指定根目录下递归识别模型候选；root 缺失/不存在返回空候选并带 error。"""
    if not root:
        return {"candidates": [], "error": "root 缺失"}
    root_path = Path(root).expanduser()
    if not root_path.exists() or not root_path.is_dir():
        return {"candidates": [], "error": "root 不存在或不是目录"}
    return {"candidates": wb.scan_models(str(root_path))}


@router.post("/api/config/mkdir")
def mkdir(body: Dict[str, Any] = Body(...)) -> Dict[str, Any]:
    """在已存在的父目录下新建子目录；``parent`` 必须是绝对路径，``name`` 不含分隔符。"""
    parent = str(body.get("parent") or "").strip()
    name = str(body.get("name") or "").strip()
    if not parent or not name:
        raise HTTPException(status_code=400, detail="parent 与 name 不能为空")
    if not Path(parent).expanduser().is_absolute():
        raise HTTPException(status_code=400, detail="parent 必须为绝对路径")
    if name in (".", "..") or "/" in name or "\\" in name:
        raise HTTPException(status_code=400, detail="name 不能包含路径分隔符")
    parent_path = Path(parent).expanduser()
    if not parent_path.is_dir():
        raise HTTPException(status_code=400, detail="父目录不存在或不是目录")
    target = parent_path / name
    target.mkdir(parents=False, exist_ok=True)
    return {"ok": True, "path": str(target)}


@router.post("/api/config/validate")
def post_validate(payload: Optional[Dict[str, Any]] = Body(default=None)) -> Dict[str, Any]:
    """对空或部分 config 做校验，不落盘。"""
    body: Dict[str, Any] = _validate_body(payload if isinstance(payload, dict) else {})
    merged = _apply_body(wb.load(), body)
    return {"validation": wb.validate(merged)}
