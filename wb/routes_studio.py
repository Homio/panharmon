"""多媒体工作室后端路由（轨道 6A）。

覆盖模型注册表、音乐 / 图片 / 语音生成、统一任务、资产回收站、媒体代理、
缩略图、引擎状态与目录新建。前端只访问 8189，所有媒体预览/下载经此代理。

挂载方式::

    from wb.routes_studio import router as studio_router
    app.include_router(studio_router)
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import random
import shutil
import subprocess
import time
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

import requests
from fastapi import APIRouter, Body, HTTPException, Query
from fastapi.responses import FileResponse, Response

from . import comfyui, config as wb_config, jobs, llm, model_registry, qwen_image

router = APIRouter()

ROOT = wb_config.ROOT
PY3 = str(ROOT / "python-venv" / "bin" / "python3")
COMFY = "http://127.0.0.1:8188"

#: 图片提示词长度上限：文本编码器不做截断，这里只防止异常超长请求
MAX_PROMPT_CHARS = 100_000

#: 媒体槽位 → 配置根目录键
MEDIA_SLOTS: Dict[str, str] = {
    "footage": "footage_root",
    "output": "output_root",
    "input": "input_root",
}
_SLOT_LABELS = {"footage": "素材目录", "output": "产物目录", "input": "输入目录"}

VIDEO_EXT = {".mp4", ".mov", ".mkv", ".webm", ".m4v", ".avi"}
IMAGE_EXT = {".png", ".jpg", ".jpeg", ".webp", ".bmp", ".gif"}
AUDIO_EXT = {".mp3", ".wav", ".m4a", ".aac", ".ogg", ".flac"}


def _media_kind(ext: str) -> str:
    ext = (ext or "").lower()
    if ext in VIDEO_EXT:
        return "video"
    if ext in IMAGE_EXT:
        return "image"
    if ext in AUDIO_EXT:
        return "audio"
    return "other"


# ---------------------------------------------------------------------------
# 通用辅助
# ---------------------------------------------------------------------------


def _resolved() -> Dict[str, Optional[Path]]:
    return wb_config.resolve(wb_config.load())


def _root_for_slot(slot: str) -> Path:
    if slot not in MEDIA_SLOTS:
        raise HTTPException(status_code=400, detail="未知素材槽位")
    root = _resolved().get(MEDIA_SLOTS[slot])
    if root is None:
        raise HTTPException(status_code=400,
                            detail=f"尚未配置{_SLOT_LABELS[slot]}，请在工作台设置中选择")
    return root


def _safe_join(root: Path, rel: str) -> Path:
    """相对路径拼接到根目录；穿越 / 绝对路径一律拒绝。"""
    rel = (rel or "").strip()
    if not rel or rel.startswith("/") or rel.startswith("\\"):
        raise HTTPException(status_code=400, detail="非法路径")
    parts = Path(rel).parts
    if ".." in parts or "." in parts:
        raise HTTPException(status_code=400, detail="路径越界")
    target = (root / rel).resolve()
    root_resolved = root.resolve()
    if target != root_resolved and root_resolved not in target.parents:
        raise HTTPException(status_code=400, detail="路径越界")
    return target


def _spawn(cmd: List[str], job_id: str, cwd: Optional[Path] = None) -> int:
    """子进程执行并把输出追加进任务日志；测试可替换此函数。"""
    env = os.environ.copy()
    env["CUDA_VISIBLE_DEVICES"] = "0"
    env.setdefault("HF_HUB_OFFLINE", "1")
    env.setdefault("TRANSFORMERS_OFFLINE", "1")
    proc = subprocess.Popen(
        cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        text=True, cwd=str(cwd) if cwd else None, env=env,
    )
    for line in proc.stdout or []:
        jobs.log(job_id, line.rstrip("\n"))
    return proc.wait()


# ---------------------------------------------------------------------------
# 1. 模型注册表
# ---------------------------------------------------------------------------


def _llm_bound() -> Optional[Dict[str, Any]]:
    """语言模型槽位的绑定信息（密钥脱敏）；未配置返回 None。"""
    if not wb_config.llm_configured():
        return None
    settings = wb_config.llm_settings(mask=True)
    return {
        "base_url": settings["base_url"],
        "model": settings["model"],
        "api_key": settings["api_key"],
        "has_key": bool(settings["api_key"]),
    }


def _slot_bound(slot: Dict[str, Any], resolved: Dict[str, Optional[Path]]) -> Optional[Dict[str, Any]]:
    """槽位绑定信息：本地目录槽位 → {path, name, exists}；远程槽位 → 接口信息；未绑定 → None。

    本地语言模型（``llm_local``）额外附带 ``ready``（含 config.json）与 ``loaded``（已载入显存）。
    """
    if slot.get("kind") == "remote":
        return _llm_bound()
    path = resolved.get(slot["config_key"])
    if path is None:
        return None
    info: Dict[str, Any] = {"path": str(path), "name": path.name, "exists": path.exists()}
    if slot["id"] == "llm_local":
        info["ready"] = (path / "config.json").is_file()
        info["loaded"] = llm.local_loaded(str(path))
    elif slot["id"] == "image":
        # 扩散模型候选（设置页下拉）与本次实际使用的文件（设置页选定的文件不存在时自动回落）
        try:
            info["diffusion_model"] = qwen_image.resolve_unet(path, wb_config.image_diffusion_model())
        except ValueError:
            info["diffusion_model"] = None
        info["diffusion_models"] = qwen_image.list_unets(path)
    return info


@router.get("/api/models/slots")
def model_slots(all: int = 0) -> Dict[str, Any]:
    """固定槽位及其当前绑定情况。

    默认只返回必备槽位；可选的本地模型槽位（视觉理解 / 语音合成）仅在 ``all=1``
    或已绑定时返回，避免尚未下载的能力占满设置页。语言模型的两种来源
    （本地目录 / 在线接口）始终返回，并由 ``llm_source`` 指明当前启用的那一个
    （对应槽位 ``active=true``）。
    ``kind="remote"`` 的槽位附带 ``providers`` 服务商预设，``bound`` 为接口信息（密钥脱敏）。
    """
    resolved = _resolved()
    source = wb_config.llm_source()
    slots_out: List[Dict[str, Any]] = []
    for slot in model_registry.SLOTS:
        bound = _slot_bound(slot, resolved)
        if slot.get("optional") and not slot.get("always") and not all and bound is None:
            continue
        entry: Dict[str, Any] = {
            "id": slot["id"],
            "name": slot["display_name"],
            "capability": slot["capability"],
            "kind": slot.get("kind", "local"),
            "bound": bound,
            "loaders": [slot["loader"]],
            "description": slot["description"],
        }
        if slot["capability"] == "llm":
            entry["active"] = source == ("local" if slot["id"] == "llm_local" else "remote")
        if slot.get("kind") == "remote":
            entry["providers"] = llm.PROVIDERS
            entry["capabilities"] = list(llm.CAPABILITIES)
        slots_out.append(entry)
    return {"ok": True, "slots": slots_out, "llm_source": source}


@router.post("/api/models/scan")
def model_scan(body: Dict[str, Any] = Body(...)) -> Dict[str, Any]:
    """扫描根目录下的模型 / 语音包候选。"""
    root = str(body.get("root") or "").strip()
    if not root:
        return {"ok": False, "candidates": [], "error": "root 缺失"}
    root_path = Path(root).expanduser()
    if not root_path.exists() or not root_path.is_dir():
        return {"ok": False, "candidates": [], "error": "root 不存在或不是目录"}
    return {"ok": True, "candidates": model_registry.scan_candidates(str(root_path))}


def _bind_llm(body: Dict[str, Any]) -> Dict[str, Any]:
    """保存 / 清除语言模型配置。

    ``path`` 为空串且未提供任何字段 → 清除；否则 ``base_url`` 与 ``model`` 必填，
    ``api_key`` 为空或脱敏值时保持原密钥。响应中的配置已脱敏。
    """
    base_url = str(body.get("base_url") or "").strip()
    model = str(body.get("model") or "").strip()
    api_key = str(body.get("api_key") or "").strip()
    stored = wb_config.llm_settings()

    if not (base_url or model or api_key):
        settings = {key: "" for key in wb_config.LLM_KEYS}
    else:
        if not base_url.startswith(("http://", "https://")):
            raise HTTPException(status_code=400, detail="接口地址必须以 http:// 或 https:// 开头")
        if not model:
            raise HTTPException(status_code=400, detail="请填写模型名")
        settings = llm.merge_form_settings(stored, {"base_url": base_url, "model": model, "api_key": api_key})

    cfg = wb_config.load()
    cfg["llm"] = {**cfg["llm"], **settings}  # 保留 source，由下方按就绪状态决定
    cfg["llm"][wb_config.LLM_SOURCE_KEY] = _source_after_change(cfg, "remote", bool(settings["base_url"]))
    wb_config.save(cfg)
    new_cfg = wb_config.load()
    resolved = wb_config.resolve(new_cfg)
    return {
        "ok": True,
        "slot": "llm",
        "bound": _llm_bound(),
        "config": wb_config.public_config(new_cfg),
        "resolved": {k: (str(v) if v is not None else None) for k, v in resolved.items()},
        "validation": wb_config.validate(new_cfg),
    }


def _source_ready(cfg: Dict[str, Any], source: str) -> bool:
    if source == "local":
        return wb_config.llm_local_ready(cfg)
    return wb_config.llm_configured(cfg)


def _source_after_change(cfg: Dict[str, Any], changed: str, ready: bool) -> str:
    """绑定 / 解绑后应启用的语言模型来源（``cfg`` 需已反映变更后的状态）。

    刚配置好的来源：另一来源未就绪、或当前启用的来源不可用时启用它，否则保持用户的选择；
    来源被移除：若正启用则切到另一来源（若其就绪）。
    """
    current = wb_config.llm_source(cfg)
    other = "remote" if changed == "local" else "local"
    if ready:
        if not _source_ready(cfg, other) or not _source_ready(cfg, current):
            return changed
        return current
    if current == changed and _source_ready(cfg, other):
        return other
    return current


@router.post("/api/models/bind")
def model_bind(body: Dict[str, Any] = Body(...)) -> Dict[str, Any]:
    """把目录 / 语音包绑定到指定槽位；空串表示解绑（部分更新，不动其它键）。

    ``slot="llm"``（远程槽位）改为保存 ``base_url`` / ``model`` / ``api_key``。
    """
    slot = body.get("slot")
    entry = model_registry.get_slot(slot)
    if entry is None:
        raise HTTPException(status_code=400, detail="未知模型槽位")
    if entry.get("kind") == "remote":
        return _bind_llm(body)

    raw_path = str(body.get("path") or "").strip()
    if raw_path:
        candidate = Path(raw_path).expanduser()
        if not candidate.is_absolute():
            raise HTTPException(status_code=400, detail="路径必须为绝对路径或空串")
        if slot == "llm_local" and not (candidate / "config.json").is_file():
            raise HTTPException(status_code=400, detail="该目录不是 transformers 格式的语言模型（缺少 config.json）")
        value: Optional[str] = str(candidate)
    else:
        value = ""  # 空串 = 解绑；wb_config.save 归一为 None
    cfg = wb_config.load()
    cfg.setdefault("paths", {})[entry["config_key"]] = value
    if slot == "llm_local":
        cfg["llm"][wb_config.LLM_SOURCE_KEY] = _source_after_change(cfg, "local", bool(value))
    wb_config.save(cfg)

    new_cfg = wb_config.load()
    resolved = wb_config.resolve(new_cfg)
    out: Dict[str, Any] = {
        "ok": True,
        "slot": slot,
        "path": value or None,
        "config": new_cfg,
        "resolved": {k: (str(v) if v is not None else None) for k, v in resolved.items()},
        "validation": wb_config.validate(new_cfg),
    }
    if slot == "llm_local":
        out["config"] = wb_config.public_config(new_cfg)
        out["bound"] = _slot_bound(entry, resolved)
    return out


@router.get("/api/models")
def model_list() -> Dict[str, Any]:
    """各槽位当前绑定的模型目录。"""
    return {"ok": True, "models": model_registry.bound_summary()}


# ---------------------------------------------------------------------------
# 1b. 语言模型（提示词优化 / 全链路编排）
# ---------------------------------------------------------------------------


@router.post("/api/llm/source")
def llm_set_source(body: Dict[str, Any] = Body(...)) -> Dict[str, Any]:
    """切换启用的语言模型来源：``{source: "local" | "remote"}``；所选来源未就绪 → 400。"""
    source = str(body.get("source") or "").strip()
    if source not in wb_config.LLM_SOURCES:
        raise HTTPException(status_code=400, detail=f"未知的语言模型来源：{source or '(空)'}")
    cfg = wb_config.load()
    if not _source_ready(cfg, source):
        detail = ("尚未绑定本地语言模型，请先选择模型目录" if source == "local"
                  else "尚未配置在线语言模型，请先填写接口地址与模型名")
        raise HTTPException(status_code=400, detail=detail)
    cfg["llm"][wb_config.LLM_SOURCE_KEY] = source
    wb_config.save(cfg)
    return {"ok": True, "source": source, "config": wb_config.public_config(wb_config.load())}


@router.post("/api/llm/test")
def llm_test(body: Optional[Dict[str, Any]] = Body(default=None)) -> Dict[str, Any]:
    """连通性测试。

    ``engine="local"``：加载已绑定的本地模型并发送一条极短消息（首次加载较慢）；
    否则测试在线接口：表单值优先（空值 / 脱敏密钥回落到已存配置）。
    """
    body = body or {}
    if str(body.get("engine") or "") == "local":
        path = wb_config.llm_local_dir()
        if path is None:
            raise HTTPException(status_code=400, detail="尚未绑定本地语言模型")
        settings = {"engine": "local", "path": str(path), "model": path.name, "base_url": "", "api_key": ""}
    else:
        settings = llm.merge_form_settings(wb_config.llm_settings(), body)
        settings["engine"] = "remote"
        if not (settings["base_url"] and settings["model"]):
            raise HTTPException(status_code=400, detail="请先填写接口地址与模型名")
    try:
        result = llm.ping(settings)
    except llm.LLMError as exc:
        raise HTTPException(status_code=exc.status, detail=exc.message)
    return {"ok": True, **result}


@router.post("/api/llm/models")
def llm_models(body: Optional[Dict[str, Any]] = Body(default=None)) -> Dict[str, Any]:
    """拉取接口的可用模型列表（``GET /models``）：表单值优先，空值 / 脱敏密钥回落到已存配置。"""
    settings = llm.merge_form_settings(wb_config.llm_settings(), body or {})
    if not settings["base_url"]:
        raise HTTPException(status_code=400, detail="请先填写接口地址")
    try:
        models = llm.list_models(settings)
    except llm.LLMError as exc:
        raise HTTPException(status_code=exc.status, detail=exc.message)
    return {"ok": True, "models": models}


@router.post("/api/llm/optimize")
def llm_optimize(body: Dict[str, Any] = Body(...)) -> Dict[str, Any]:
    """用当前启用的语言模型（本地 / 在线）优化提示词。

    请求体 ``{prompt, capability, feedback?, previous?}``：``capability`` ∈ image|video|music；
    ``previous``（上一版优化结果）与 ``feedback``（用户修改意见）同时出现时按意见重优化。
    返回 ``{ok, prompt, model, latency_ms}``。
    """
    prompt = str(body.get("prompt") or "").strip()
    if not prompt:
        raise HTTPException(status_code=400, detail="请先填写场景描述")
    if len(prompt) > MAX_PROMPT_CHARS:
        raise HTTPException(status_code=400,
                            detail=f"场景描述过长（{len(prompt)} 字），上限 {MAX_PROMPT_CHARS} 字")
    capability = str(body.get("capability") or "image")
    if capability not in llm.CAPABILITIES:
        raise HTTPException(status_code=400, detail=f"不支持的能力类型：{capability}")
    feedback = str(body.get("feedback") or "").strip()[:2000]
    previous = str(body.get("previous") or "").strip()[:MAX_PROMPT_CHARS]

    try:
        settings = llm.active_settings()
        result = llm.optimize(settings, prompt, capability, feedback, previous)
    except llm.LLMError as exc:
        raise HTTPException(status_code=exc.status, detail=exc.message)
    return {"ok": True, **result}


# ---------------------------------------------------------------------------
# 2. 音乐生成
# ---------------------------------------------------------------------------


@router.post("/api/music/generate", status_code=202)
def music_generate(body: Dict[str, Any] = Body(...)) -> Dict[str, Any]:
    resolved = _resolved()
    if resolved["music_model_dir"] is None:
        raise HTTPException(status_code=400, detail="尚未配置音乐模型，请在工作台设置中选择")
    if resolved["output_root"] is None:
        raise HTTPException(status_code=400, detail="尚未配置产物目录，请在工作台设置中选择")
    prompt = str(body.get("prompt") or "").strip()
    if not prompt:
        raise HTTPException(status_code=400, detail="请填写音乐风格描述")
    lyrics = str(body.get("lyrics") or "").strip()
    duration = body.get("duration") or 30
    seed = body.get("seed")

    job = jobs.create("music", prompt)
    out_dir = resolved["output_root"] / "music"
    out_dir.mkdir(parents=True, exist_ok=True)
    out_file = out_dir / f"{job['id']}.wav"
    lyrics_file = out_dir / f"{job['id']}.lyrics.txt"
    lyrics_file.write_text(lyrics or prompt, encoding="utf-8")

    cmd = [
        PY3, str(ROOT / "music" / "music3_gen.py"),
        "--lyrics", str(lyrics_file),
        "--prompt", prompt,
        "--out", str(out_file),
        "--duration", str(duration),
        "--model-dir", str(resolved["music_model_dir"]),
    ]
    if seed is not None:
        cmd += ["--seed", str(seed)]

    def runner() -> None:
        jobs.update(job["id"], status="running")
        code = _spawn(cmd, job["id"], cwd=ROOT)
        if code == 0 and out_file.is_file():
            rel = out_file.relative_to(resolved["output_root"])
            jobs.mark_done(job["id"], files=[{
                "slot": "output", "path": str(rel), "name": out_file.name}])
        else:
            jobs.mark_done(job["id"], error=f"音乐生成失败（退出码 {code}）")

    jobs.submit(job, runner)
    return {"ok": True, "job": job}


@router.get("/api/music/status/{job_id}")
def music_status(job_id: str) -> Dict[str, Any]:
    job = jobs.get(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="任务不存在")
    return {"ok": True, "job": job}


# ---------------------------------------------------------------------------
# 3. 统一任务注册表
# ---------------------------------------------------------------------------


@router.get("/api/jobs")
def list_jobs(limit: int = Query(0, ge=0)) -> Dict[str, Any]:
    return {"ok": True, "items": jobs.list_items(limit if limit > 0 else None)}


@router.post("/api/jobs/{job_id}/cancel")
def cancel_job(job_id: str) -> Dict[str, Any]:
    job = jobs.cancel(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="任务不存在")
    return {"ok": True, "job": job}


@router.post("/api/jobs/{job_id}/retry")
def retry_job(job_id: str) -> Dict[str, Any]:
    job = jobs.retry(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="任务不存在")
    return {"ok": True, "job": job}


# ---------------------------------------------------------------------------
# 4. 资产回收站
# ---------------------------------------------------------------------------


TRASH_DIR = ".trash"


def _trash_root(out_root: Path) -> Path:
    """回收站固定放在产物目录下的 ``.trash/<批次>/<slot>/<原相对路径>``。"""
    return out_root / TRASH_DIR


def _batch_time(name: str) -> str:
    """批次目录名形如 ``20261204_195939_c2c569`` → ``2026-12-04 19:59:39``；解析不了原样返回。"""
    try:
        return time.strftime("%Y-%m-%d %H:%M:%S", time.strptime(name[:15], "%Y%m%d_%H%M%S"))
    except ValueError:
        return name


def _scan_batch(bdir: Path) -> Dict[str, Any]:
    """逐文件扫描一个批次目录（磁盘即真相，不依赖任何登记表）。"""
    files: List[Dict[str, Any]] = []
    for f in sorted(p for p in bdir.rglob("*") if p.is_file()):
        parts = f.relative_to(bdir).parts
        if len(parts) < 2 or any(part.startswith(".") for part in parts):
            continue
        slot = parts[0]
        if slot not in MEDIA_SLOTS:
            continue
        try:
            st = f.stat()
        except OSError:
            continue
        files.append({
            "slot": slot,
            "path": "/".join(parts[1:]),
            "name": f.name,
            "kind": _media_kind(f.suffix),
            "size": st.st_size,
            "mtime": int(st.st_mtime),
        })
    return {
        "batch": bdir.name,
        "time": _batch_time(bdir.name),
        "files": files,
        "count": len(files),
        "bytes": sum(int(f["size"] or 0) for f in files),
    }


def scan_trash(out_root: Path) -> List[Dict[str, Any]]:
    """列出回收站全部批次（新 → 旧）；恢复 / 彻底删除后遗留的空批次目录顺手清掉。"""
    root = _trash_root(out_root)
    if not root.is_dir():
        return []
    batches: List[Dict[str, Any]] = []
    for bdir in sorted(p for p in root.iterdir() if p.is_dir() and not p.name.startswith(".")):
        entry = _scan_batch(bdir)
        if entry["count"]:
            batches.append(entry)
        else:
            shutil.rmtree(bdir, ignore_errors=True)
    batches.sort(key=lambda b: b["batch"], reverse=True)
    return batches


def _trash_file(batch: str, slot: str, rel: str) -> Path:
    """回收站内文件的真实路径（批次 / 槽位 / 原相对路径），越界一律拒绝。"""
    batch = str(batch or "").strip()
    if not batch or batch.startswith(".") or "/" in batch or "\\" in batch:
        raise HTTPException(status_code=400, detail="非法批次")
    if slot not in MEDIA_SLOTS:
        raise HTTPException(status_code=400, detail="未知素材槽位")
    resolved = _resolved()
    out_root = resolved["output_root"]
    if out_root is None:
        raise HTTPException(status_code=400, detail="尚未配置产物目录，请在工作台设置中选择")
    bdir = _trash_root(out_root) / batch
    if not bdir.is_dir():
        raise HTTPException(status_code=404, detail="回收站批次不存在")
    return _safe_join(bdir / slot, rel)


def _unique_dst(dst: Path) -> Path:
    """目标已存在时不覆盖，改为 ``名字 (1).ext``、``名字 (2).ext`` …"""
    if not dst.exists():
        return dst
    i = 1
    while True:
        cand = dst.with_name(f"{dst.stem} ({i}){dst.suffix}")
        if not cand.exists():
            return cand
        i += 1


def _restore_one(batch: str, slot: str, rel: str) -> Dict[str, Any]:
    """把一个回收文件移回原位置；原位置已有同名文件时改名保留两者。"""
    result: Dict[str, Any] = {"batch": batch, "slot": slot, "path": rel}
    src = _trash_file(batch, slot, rel)
    if not src.is_file():
        result["status"] = "missing"
        return result
    root = _root_for_slot(slot)
    dst = _safe_join(root, rel)
    dst.parent.mkdir(parents=True, exist_ok=True)
    final = _unique_dst(dst)
    shutil.move(str(src), str(final))
    result["status"] = "restored"
    result["restored_to"] = rel if final == dst else str(final.relative_to(root))
    return result


@router.delete("/api/assets")
def delete_assets(body: Dict[str, Any] = Body(...)) -> Dict[str, Any]:
    resolved = _resolved()
    out_root = resolved["output_root"]
    if out_root is None:
        raise HTTPException(status_code=400, detail="尚未配置产物目录，请在工作台设置中选择")
    items = body.get("items")
    if not isinstance(items, list) or not items:
        raise HTTPException(status_code=400, detail="请选择要删除的文件")

    # 先全部校验再动手：避免移到一半报错，留下未登记的半批文件
    plan: List[Tuple[str, str, Path]] = []
    seen = set()
    for item in items:
        if not isinstance(item, dict):
            raise HTTPException(status_code=400, detail="非法的删除项")
        slot = str(item.get("slot") or "")
        rel = str(item.get("path") or "")
        if (slot, rel) in seen:
            continue
        seen.add((slot, rel))
        if any(part.startswith(".") for part in Path(rel).parts):
            raise HTTPException(status_code=400, detail="非法路径")
        src = _safe_join(_root_for_slot(slot), rel)
        if not src.is_file():
            raise HTTPException(status_code=404, detail=f"文件不存在：{rel}")
        plan.append((slot, rel, src))

    batch = time.strftime("%Y%m%d_%H%M%S") + "_" + uuid.uuid4().hex[:6]
    moved: List[Dict[str, str]] = []
    for slot, rel, src in plan:
        dest = _trash_root(out_root) / batch / slot / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(src), str(dest))
        moved.append({"slot": slot, "path": rel})
    return {"ok": True, "moved": moved, "batch": batch}


@router.get("/api/assets/trash")
def list_trash() -> Dict[str, Any]:
    """回收站清单：批次 → 文件明细，附回收站实际位置、总数与占用空间。"""
    resolved = _resolved()
    out_root = resolved["output_root"]
    if out_root is None:
        return {"ok": True, "root": None, "items": [], "count": 0, "bytes": 0}
    batches = scan_trash(out_root)
    return {
        "ok": True,
        "root": str(_trash_root(out_root)),
        "items": batches,
        "count": sum(b["count"] for b in batches),
        "bytes": sum(b["bytes"] for b in batches),
    }


@router.post("/api/assets/restore")
def restore_assets(body: Dict[str, Any] = Body(...)) -> Dict[str, Any]:
    """恢复到原位置：``batch`` 恢复整批；``items: [{batch, slot, path}]`` 恢复指定文件。

    原位置已有同名文件时不覆盖，改名保留两者；单个文件缺失不影响其余文件恢复。
    """
    resolved = _resolved()
    out_root = resolved["output_root"]
    if out_root is None:
        raise HTTPException(status_code=400, detail="尚未配置产物目录，请在工作台设置中选择")
    batch = str(body.get("batch") or "").strip()
    picks = body.get("items")
    targets: List[Tuple[str, str, str]] = []
    if isinstance(picks, list) and picks:
        for p in picks:
            if isinstance(p, dict):
                targets.append((str(p.get("batch") or ""), str(p.get("slot") or ""), str(p.get("path") or "")))
    elif batch:
        bdir = _trash_root(out_root) / batch
        if not bdir.is_dir():
            raise HTTPException(status_code=404, detail="回收站批次不存在")
        targets = [(batch, f["slot"], f["path"]) for f in _scan_batch(bdir)["files"]]
    else:
        raise HTTPException(status_code=400, detail="请指定要恢复的批次或文件")

    restored: List[Dict[str, Any]] = []
    missing: List[Dict[str, Any]] = []
    failed: List[Dict[str, Any]] = []
    for b, slot, rel in targets:
        try:
            r = _restore_one(b, slot, rel)
        except HTTPException as exc:
            r = {"batch": b, "slot": slot, "path": rel, "status": "failed", "error": exc.detail}
        {"restored": restored, "missing": missing}.get(r["status"], failed).append(r)
    scan_trash(out_root)  # 清掉恢复后留下的空批次目录

    if not restored:
        if failed:
            raise HTTPException(status_code=400, detail=failed[0]["error"])
        raise HTTPException(status_code=404, detail="回收文件不存在")
    return {"ok": True, "restored": restored, "missing": missing, "failed": failed}


@router.delete("/api/assets/trash")
def purge_trash(body: Optional[Dict[str, Any]] = Body(default=None)) -> Dict[str, Any]:
    """彻底删除（不可恢复）：``items`` 删指定文件 / ``batch`` 删整批 / 都不传 = 清空回收站。"""
    resolved = _resolved()
    out_root = resolved["output_root"]
    if out_root is None:
        raise HTTPException(status_code=400, detail="尚未配置产物目录，请在工作台设置中选择")
    body = body or {}
    picks = body.get("items")
    batch = str(body.get("batch") or "").strip()
    root = _trash_root(out_root)

    if isinstance(picks, list) and picks:
        removed = 0
        removed_bytes = 0
        for p in picks:
            if not isinstance(p, dict):
                continue
            try:
                target = _trash_file(str(p.get("batch") or ""), str(p.get("slot") or ""), str(p.get("path") or ""))
            except HTTPException:
                continue
            if target.is_file():
                removed_bytes += target.stat().st_size
                target.unlink()
                removed += 1
        scan_trash(out_root)
        if not removed:
            raise HTTPException(status_code=404, detail="回收文件不存在")
    elif batch:
        bdir = root / batch
        if not bdir.is_dir():
            raise HTTPException(status_code=404, detail="回收站批次不存在")
        entry = _scan_batch(bdir)
        removed, removed_bytes = entry["count"], entry["bytes"]
        shutil.rmtree(bdir, ignore_errors=True)
    else:
        batches = scan_trash(out_root)
        removed = sum(b["count"] for b in batches)
        removed_bytes = sum(b["bytes"] for b in batches)
        shutil.rmtree(root, ignore_errors=True)
    return {"ok": True, "removed": removed, "bytes": removed_bytes}


@router.get("/api/assets/trash/media/{batch}/{slot}/{path:path}")
def trash_media(batch: str, slot: str, path: str) -> FileResponse:
    """预览回收站内的文件。"""
    target = _trash_file(batch, slot, path)
    if not target.is_file():
        raise HTTPException(status_code=404, detail="文件不存在")
    return FileResponse(str(target))


@router.get("/api/assets/trash/thumb/{batch}/{slot}/{path:path}")
def trash_thumb(batch: str, slot: str, path: str) -> Response:
    """回收站内文件的缩略图（与素材库缩略图共用缓存）。"""
    target = _trash_file(batch, slot, path)
    if not target.is_file():
        raise HTTPException(status_code=404, detail="文件不存在")
    return _thumb_response(target)


@router.get("/api/assets/list")
def assets_list(slot: str, path: str = "", recursive: int = 0) -> Dict[str, Any]:
    """逐文件列出某槽位目录（素材库 / 剪辑素材箱用）。

    - ``slot`` ∈ footage|output|input；槽位未配置 → 400。
    - ``path`` 为相对该根的路径，可空（根目录）；穿越 / 绝对路径 → 400。
    - ``recursive``=1 时递归列出子目录内全部条目。
    - 隐藏条目（``.`` 开头，如 ``.trash`` / ``.cache`` / ``.jobs``）跳过。
    """
    root = _root_for_slot(slot)
    target = _safe_join(root, path) if str(path or "").strip() else root
    if not target.is_dir():
        raise HTTPException(status_code=404, detail="目录不存在")

    items: List[Dict[str, Any]] = []

    def scan(dir_path: Path) -> None:
        entries = sorted(
            dir_path.iterdir(),
            key=lambda p: (not p.is_dir(), p.name.lower()),
        )
        for entry in entries:
            if entry.name.startswith("."):
                continue
            rel = str(entry.relative_to(root))
            if entry.is_dir():
                items.append({
                    "name": entry.name,
                    "path": rel,
                    "is_dir": True,
                    "size": None,
                    "mtime": None,
                    "kind": "dir",
                })
                if recursive:
                    scan(entry)
            else:
                try:
                    st = entry.stat()
                    size: Optional[int] = st.st_size
                    mtime: Optional[int] = int(st.st_mtime)
                except OSError:
                    size, mtime = None, None
                items.append({
                    "name": entry.name,
                    "path": rel,
                    "is_dir": False,
                    "size": size,
                    "mtime": mtime,
                    "kind": _media_kind(entry.suffix),
                })

    scan(target)
    return {"ok": True, "items": items}


# ---------------------------------------------------------------------------
# 精编导出（按时间线 EDL）
# ---------------------------------------------------------------------------


def _resolve_src_ref(ref: str) -> str:
    """把 `slot:相对路径` 或绝对路径解析成磁盘上存在的文件绝对路径。"""
    ref = str(ref or "").strip()
    if not ref:
        raise HTTPException(status_code=400, detail="片段源路径为空")
    if ":" in ref and not ref.startswith("/"):
        slot, rel = ref.split(":", 1)
        root = _root_for_slot(slot)
        target = _safe_join(root, rel)
        if not target.is_file():
            raise HTTPException(status_code=404, detail=f"片段不存在：{rel}")
        return str(target)
    target = Path(ref)
    if not target.is_absolute() or not target.is_file():
        raise HTTPException(status_code=404, detail=f"片段不存在：{ref}")
    return str(target)


@router.post("/api/edit/render", status_code=202)
def edit_render(body: Dict[str, Any] = Body(...)) -> Dict[str, Any]:
    """按前端时间线序列化的 EDL 精编导出，纳入统一任务队列。

    请求体 ``{edl: <edit_cli 可读 EDL json>, out_name?}``；
    EDL 内 ``timeline[].src`` / ``music[].src`` 使用 ``"slot:相对路径"`` 引用，
    后端解析为磁盘绝对路径后落临时 EDL 文件，再调 ``edit_cli.py render``。
    """
    resolved = _resolved()
    out_root = resolved["output_root"]
    if out_root is None:
        raise HTTPException(status_code=400, detail="尚未配置产物目录，请在工作台设置中选择")

    edl = body.get("edl")
    if not isinstance(edl, dict) or not isinstance(edl.get("timeline"), list) \
            or not edl["timeline"]:
        raise HTTPException(status_code=400, detail="时间线为空，无法导出")

    # 解析片段引用 → 绝对路径；校验文件存在。
    for clip in edl["timeline"]:
        if isinstance(clip, dict) and clip.get("src"):
            clip["src"] = _resolve_src_ref(clip["src"])
    for track in edl.get("music") or []:
        if isinstance(track, dict) and track.get("src"):
            track["src"] = _resolve_src_ref(track["src"])

    job = jobs.create("edit", "精编导出")
    cache_dir = out_root / ".cache" / "edit"
    cache_dir.mkdir(parents=True, exist_ok=True)
    edl_file = cache_dir / f"{job['id']}.edl.json"
    edl_file.write_text(json.dumps(edl, ensure_ascii=False, indent=1),
                        encoding="utf-8")

    raw_name = str(body.get("out_name") or "").strip() or f"{job['id']}.mp4"
    out_name = Path(raw_name).name or f"{job['id']}.mp4"
    if not out_name.lower().endswith(".mp4"):
        out_name = f"{out_name}.mp4"
    out_dir = out_root / "edit"
    out_dir.mkdir(parents=True, exist_ok=True)
    out_file = out_dir / out_name

    cmd = [
        PY3, str(ROOT / "editor" / "edit_cli.py"),
        "render", str(edl_file),
        "--out", str(out_file),
    ]

    def runner() -> None:
        jobs.update(job["id"], status="running")
        code = _spawn(cmd, job["id"], cwd=ROOT)
        if code == 0 and out_file.is_file():
            rel = out_file.relative_to(out_root)
            jobs.mark_done(job["id"], files=[{
                "slot": "output", "path": str(rel), "name": out_file.name}])
        else:
            jobs.mark_done(job["id"], error=f"精编导出失败（退出码 {code}）")

    jobs.submit(job, runner)
    return {"ok": True, "job": job}


# ---------------------------------------------------------------------------
# 5. 图片生成（Qwen-Image-2.1 · ComfyUI）
# ---------------------------------------------------------------------------


def _run_comfy_job(prompt_id: str, kinds: Sequence[str]) -> None:
    """后台等待 ComfyUI 任务结束并回写任务状态；任务被取消时直接退出。"""
    try:
        files = comfyui.wait(
            prompt_id, kinds,
            on_running=lambda: jobs.update(prompt_id, status="running"),
            is_cancelled=lambda: (jobs.get(prompt_id) or {}).get("status") == "cancelled")
    except comfyui.ComfyError as exc:
        jobs.mark_done(prompt_id, error=exc.message)
        return
    if files is None:  # 用户已取消，任务状态由取消接口维护
        return
    if not files:
        jobs.mark_done(prompt_id, error="生成结束但没有找到产物文件")
        return
    jobs.mark_done(prompt_id, files=files)


@router.post("/api/image/generate", status_code=202)
def image_generate(body: Dict[str, Any] = Body(...)) -> Dict[str, Any]:
    resolved = _resolved()
    if resolved["image_model_dir"] is None:
        raise HTTPException(status_code=400, detail="尚未配置图片模型，请在工作台设置中选择")
    if resolved["output_root"] is None:
        raise HTTPException(status_code=400, detail="尚未配置产物目录，请在工作台设置中选择")
    prompt = str(body.get("prompt") or "").strip()
    if not prompt:
        raise HTTPException(status_code=400, detail="请填写画面描述")
    if len(prompt) > MAX_PROMPT_CHARS:
        raise HTTPException(status_code=400,
                            detail=f"画面描述过长（{len(prompt)} 字），上限 {MAX_PROMPT_CHARS} 字")
    ratio = str(body.get("ratio") or "16:9")
    try:
        width, height = qwen_image.resolve_pixels(body.get("width"), body.get("height"), ratio)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    try:
        unet = qwen_image.resolve_unet(Path(resolved["image_model_dir"]), wb_config.image_diffusion_model())
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    missing = qwen_image.missing_files(Path(resolved["image_model_dir"]))
    if missing:
        raise HTTPException(status_code=400, detail="图片模型文件缺失：" + "、".join(missing))
    seed = body.get("seed")
    seed = int(seed) if seed is not None else random.randint(0, 2 ** 32 - 1)
    try:
        steps = min(max(int(body.get("steps") or qwen_image.STEPS), 4), 50)
    except (TypeError, ValueError):
        steps = qwen_image.STEPS
    negative_prompt = str(body.get("negative_prompt") or "").strip()
    if len(negative_prompt) > MAX_PROMPT_CHARS:
        raise HTTPException(status_code=400,
                            detail=f"负向提示词过长（{len(negative_prompt)} 字），上限 {MAX_PROMPT_CHARS} 字")
    try:
        cfg = float(body.get("cfg") if body.get("cfg") not in (None, "") else qwen_image.CFG)
    except (TypeError, ValueError):
        cfg = qwen_image.CFG
    cfg = min(max(cfg, qwen_image.CFG_MIN), qwen_image.CFG_MAX)

    workflow = qwen_image.build_workflow(prompt, width, height, seed=seed, steps=steps,
                                         negative_prompt=negative_prompt, cfg=cfg, unet=unet)
    try:
        prompt_id = comfyui.submit(workflow)
    except comfyui.ComfyError as exc:
        raise HTTPException(status_code=exc.status, detail=exc.message)

    meta: Dict[str, Any] = {"prompt": prompt, "negative_prompt": negative_prompt, "ratio": ratio,
                            "width": width, "height": height, "seed": seed, "steps": steps,
                            "cfg": cfg, "unet": unet}
    job = jobs.create("image", prompt, job_id=prompt_id, meta=meta)
    job = jobs.submit(job, lambda: _run_comfy_job(prompt_id, ("images",)))
    return {"ok": True, "job": job, "estimate": "约 10~30 秒"}


@router.get("/api/image/models")
def image_models() -> Dict[str, Any]:
    """图片扩散模型候选（``image_model_dir/diffusion_models/*.safetensors``）与当前使用的文件。"""
    resolved = _resolved()
    if resolved["image_model_dir"] is None:
        raise HTTPException(status_code=400, detail="尚未配置图片模型，请在工作台设置中选择")
    models = qwen_image.list_unets(Path(resolved["image_model_dir"]))
    try:
        current = qwen_image.resolve_unet(Path(resolved["image_model_dir"]), wb_config.image_diffusion_model())
    except ValueError:
        current = None
    return {"ok": True, "current": current, "models": models}


@router.post("/api/image/model")
def image_model_set(body: Dict[str, Any] = Body(...)) -> Dict[str, Any]:
    """切换图片生成使用的扩散模型：``{name}`` 为 ``diffusion_models`` 下的文件名，空值 = 自动选择。"""
    resolved = _resolved()
    if resolved["image_model_dir"] is None:
        raise HTTPException(status_code=400, detail="尚未配置图片模型，请在工作台设置中选择")
    name = str(body.get("name") or "").strip()
    if name and not (Path(resolved["image_model_dir"]) / qwen_image.UNET_DIR / name).is_file():
        raise HTTPException(status_code=400, detail=f"扩散模型不存在：{name}")
    cfg = wb_config.load()
    cfg.setdefault("image", {})["diffusion_model"] = name or None
    new_cfg = wb_config.save(cfg)
    return {"ok": True, "current": qwen_image.resolve_unet(Path(resolved["image_model_dir"]), name or None),
            "config": wb_config.public_config(new_cfg)}


# ---------------------------------------------------------------------------
# 6. 语音合成
# ---------------------------------------------------------------------------


def _tts_edge(text: str, voice: Optional[str], speed: Optional[float],
               out_file: Path) -> None:
    import edge_tts

    rate = "+0%"
    if speed:
        try:
            rate = f"{int(round(float(speed) * 100)) - 100:+d}%"
        except (ValueError, TypeError):
            rate = "+0%"

    async def _run() -> None:
        comm = edge_tts.Communicate(text, voice or "zh-CN-XiaoxiaoNeural", rate=rate)
        await comm.save(str(out_file))

    asyncio.run(_run())


def _tts_piper(text: str, voice_path: Path, out_file: Path) -> None:
    from piper import PiperVoice
    import wave

    voice = PiperVoice.load(str(voice_path))
    with wave.open(str(out_file), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(voice.config.sample_rate)
        for chunk in voice.synthesize(text):
            w.writeframes(chunk.audio_int16_bytes)


@router.post("/api/tts/generate", status_code=202)
def tts_generate(body: Dict[str, Any] = Body(...)) -> Dict[str, Any]:
    resolved = _resolved()
    if resolved["output_root"] is None:
        raise HTTPException(status_code=400, detail="尚未配置产物目录，请在工作台设置中选择")
    text = str(body.get("text") or "").strip()
    if not text:
        raise HTTPException(status_code=400, detail="请填写要合成的文本")
    engine = body.get("engine") or "edge"
    if engine not in ("edge", "piper"):
        raise HTTPException(status_code=400, detail="引擎仅支持 edge / piper")
    if engine == "piper" and resolved["piper_voice"] is None:
        raise HTTPException(status_code=400, detail="尚未配置离线语音包，请在工作台设置中选择")

    voice = body.get("voice")
    speed = body.get("speed")
    job = jobs.create("tts", text)
    out_dir = resolved["output_root"] / "tts"
    out_dir.mkdir(parents=True, exist_ok=True)
    ext = "wav" if engine == "piper" else "mp3"
    out_file = out_dir / f"{job['id']}.{ext}"

    def runner() -> None:
        jobs.update(job["id"], status="running")
        try:
            if engine == "edge":
                _tts_edge(text, voice, speed, out_file)
            else:
                _tts_piper(text, resolved["piper_voice"], out_file)
            rel = out_file.relative_to(resolved["output_root"])
            jobs.mark_done(job["id"], files=[{
                "slot": "output", "path": str(rel), "name": out_file.name}])
        except Exception as exc:  # noqa: BLE001 - 任务内失败落任务错误
            jobs.mark_done(job["id"], error=f"语音合成失败：{exc}")

    jobs.submit(job, runner)
    return {"ok": True, "job": job}


# ---------------------------------------------------------------------------
# 7. 媒体代理 / 缩略图
# ---------------------------------------------------------------------------


def _video_frame(video: Path) -> bytes:
    for seek in ("1", "0"):
        proc = subprocess.run(
            ["ffmpeg", "-y", "-ss", seek, "-i", str(video),
             "-frames:v", "1", "-q:v", "3",
             "-f", "image2pipe", "-vcodec", "mjpeg", "-"],
            capture_output=True, timeout=30,
        )
        if proc.returncode == 0 and proc.stdout:
            return proc.stdout
    raise HTTPException(status_code=500, detail="缩略图生成失败")


def _image_thumb(image: Path) -> bytes:
    import io
    from PIL import Image

    im = Image.open(image)
    im.thumbnail((480, 480))
    im = im.convert("RGB")
    buf = io.BytesIO()
    im.save(buf, "JPEG", quality=85)
    return buf.getvalue()


def _thumb_response(target: Path) -> Response:
    """图片 / 视频缩略图（JPEG），按「路径 + 修改时间」缓存在 ``<产物目录>/.cache/thumbs``。"""
    resolved = _resolved()
    out_root = resolved["output_root"]
    cache_dir = out_root / ".cache" / "thumbs" if out_root is not None else None
    digest = hashlib.sha1(f"{target}|{target.stat().st_mtime}".encode()).hexdigest()[:16]

    if cache_dir is not None:
        cached = cache_dir / f"{digest}.jpg"
        if cached.is_file():
            return FileResponse(str(cached), media_type="image/jpeg")

    ext = target.suffix.lower()
    if ext in VIDEO_EXT:
        jpeg = _video_frame(target)
    elif ext in IMAGE_EXT:
        jpeg = _image_thumb(target)
    else:
        raise HTTPException(status_code=400, detail="不支持的缩略图类型")

    if cache_dir is not None:
        cache_dir.mkdir(parents=True, exist_ok=True)
        cached.write_bytes(jpeg)
        return FileResponse(str(cached), media_type="image/jpeg")
    return Response(content=jpeg, media_type="image/jpeg")


@router.get("/api/media/thumb/{slot}/{path:path}")
def media_thumb(slot: str, path: str) -> Response:
    root = _root_for_slot(slot)
    target = _safe_join(root, path)
    if not target.is_file():
        raise HTTPException(status_code=404, detail="文件不存在")
    return _thumb_response(target)


@router.get("/api/media/{slot}/{path:path}")
def media_proxy(slot: str, path: str) -> FileResponse:
    root = _root_for_slot(slot)
    target = _safe_join(root, path)
    if not target.is_file():
        raise HTTPException(status_code=404, detail="文件不存在")
    return FileResponse(str(target))


# ---------------------------------------------------------------------------
# 8. 引擎状态
# ---------------------------------------------------------------------------


@router.get("/api/engine/status")
def engine_status() -> Dict[str, Any]:
    comfyui: Dict[str, Any] = {"reachable": False, "version": None}
    try:
        resp = requests.get(f"{COMFY}/system_stats", timeout=3)
        if resp.ok:
            comfyui["reachable"] = True
            data = resp.json()
            comfyui["version"] = str(
                data.get("system", {}).get("comfyui_version")
                or data.get("version")
                or None) or None
    except requests.RequestException:
        pass

    gpu: Dict[str, Any] = {"name": None, "used_mib": None, "total_mib": None}
    try:
        proc = subprocess.run(
            ["nvidia-smi", "--query-gpu=name,memory.used,memory.total",
             "--format=csv,noheader,nounits"],
            capture_output=True, text=True, timeout=5,
        )
        line = proc.stdout.strip().splitlines()[0].strip()
        name, used, total = [part.strip() for part in line.split(",")]
        gpu = {"name": name, "used_mib": int(used), "total_mib": int(total)}
    except (ValueError, IndexError, OSError, subprocess.SubprocessError):
        pass

    return {"ok": True, "comfyui": comfyui, "gpu": gpu}
