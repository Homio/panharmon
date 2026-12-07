"""Panharmon（万籁）简易出片网页 —— 给非技术用户的 MiniMax H3 视频生成入口。

- 后端：FastAPI，监听 8189，把表单参数注入 ComfyUI API 工作流并提交
- 前端：单页全中文，无需接触节点图
- 依赖：python-venv（./setup.sh 创建）中的 fastapi / uvicorn / python-multipart / requests
"""

import json
import os
import random
import re
import subprocess
import time
import urllib.parse
import uuid
from pathlib import Path

import requests
from fastapi import Body, FastAPI, File, Form, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from pydantic import BaseModel
from starlette.middleware.base import BaseHTTPMiddleware

# 项目根目录：本文件在 <项目根>/webui/app.py，向上两级即项目根。
# 用相对推导而不是写死绝对路径，项目整体搬家后不用再改。
import sys

BASE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE))

from typing import Optional

from wb import config as wb_config          # 路径配置后端（wb/，不得改其公共接口）
from wb import comfyui as comfy_client, config_api, jobs as studio_jobs, routes_studio

COMFY = "http://127.0.0.1:8188"


def _paths() -> dict:
    """每次请求实时加载配置：未配置的路径为 None，不在此处创建任何目录。"""
    return wb_config.resolve(wb_config.load())


def _input_dir() -> Optional[Path]:
    """ComfyUI 参考图/视频/音频与临时文件所在目录（paths.input_root）。"""
    return _paths()["input_root"]


def _video_dir() -> Optional[Path]:
    out = _paths()["output_root"]
    return out / "video" if out is not None else None


# ---------------- ComfyUI 额外模型目录（按配置自动生成） ----------------

EXTRA_YAML = Path(os.environ.get("PANHARMON_EXTRA_YAML") or (BASE / "config" / "extra_model_paths.yaml"))


def _render_extra_yaml(cfg: dict) -> str:
    """按当前配置渲染 extra_model_paths.yaml 文本（规则见 ``wb.config.render_extra_model_paths``）。"""
    return wb_config.render_extra_model_paths(cfg)


def _ensure_extra_model_paths() -> None:
    """按当前配置同步 ``config/extra_model_paths.yaml``；内容相同则不重写。"""
    cfg = wb_config.load()
    content = _render_extra_yaml(cfg)
    if EXTRA_YAML.exists() and EXTRA_YAML.read_text(encoding="utf-8") == content:
        return
    EXTRA_YAML.parent.mkdir(parents=True, exist_ok=True)
    EXTRA_YAML.write_text(content, encoding="utf-8")


_ensure_extra_model_paths()

CLIP = "qwen3vl_32b_minimax_h3_nvfp4_awq.safetensors"
VVAE = "minimax_h3_video_vae_fp16.safetensors"
AVAE = "minimax_h3_audio_vae_fp32.safetensors"
# 每种模式: (扩散模型, 快速LoRA, 快速步数)
MODELS = {
    "t2v": ("minimax_h3_fl2va_pruned_int8_convrot.safetensors",
            "minimax_h3_fl2v_turbo_8step_v1.0_comfyui_bf16.safetensors", 8),
    "r2v": ("minimax_h3_ref2va_pruned_int8_convrot.safetensors",
            "minimax_h3_ref2v_turbo_4step_v0.1_comfyui_bf16.safetensors", 4),
}
FINAL_STEPS = 20
# 上传类型: 扩展名 / 文件名前缀 / 大小上限
KINDS = {
    "image": {"ext": {".png", ".jpg", ".jpeg", ".webp", ".bmp"},
              "prefix": "r2vimg_", "max": 30 * 1024 * 1024},
    "video": {"ext": {".mp4", ".mov", ".mkv", ".webm", ".m4v", ".avi"},
              "prefix": "r2vvid_", "max": 300 * 1024 * 1024},
    "audio": {"ext": {".mp3", ".wav", ".m4a", ".aac", ".ogg", ".flac"},
              "prefix": "r2vaud_", "max": 50 * 1024 * 1024},
}

app = FastAPI(title="Panharmon（万籁）")
app.include_router(config_api.router)  # /api/config、/api/config/browse、/api/config/scan、/api/config/validate
app.include_router(routes_studio.router)  # 多媒体工作室接口（模型/音乐/任务/资产/媒体/引擎）

# SPA 静态资源（webui/static/ 由前端构建；目录尚未生成时不挂载，首页给兜底提示）
_STATIC_DIR = BASE / "webui" / "static"
if _STATIC_DIR.is_dir():
    from fastapi.staticfiles import StaticFiles
    app.mount("/static", StaticFiles(directory=str(_STATIC_DIR)), name="static")


class _RevalidateStatic(BaseHTTPMiddleware):
    """首页与 /static/ 资源：每次都向服务器校验版本（ETag 命中只返回 304），
    避免浏览器按启发式缓存继续使用旧版 JS/CSS，导致前端更新后页面"没有变化"。"""

    async def dispatch(self, request, call_next):
        response = await call_next(request)
        path = request.url.path
        if path == "/" or path.startswith("/static/"):
            response.headers["Cache-Control"] = "no-cache"
        return response


app.add_middleware(_RevalidateStatic)


# ---------------- 工作流构建 ----------------

def build_workflow(mode: str, prompt: str, width: int, height: int,
                   seconds: float, quality: str, images: list,
                   videos: list, audios: list) -> dict:
    unet, quick_lora, quick_steps = MODELS[mode]
    quick = quality == "quick"
    steps = quick_steps if quick else FINAL_STEPS
    length = max(5, round(seconds * 24))  # 节点内部会对齐到模型帧网格

    wf = {}
    wf["1"] = {"class_type": "UNETLoader",
               "inputs": {"unet_name": unet, "weight_dtype": "default"}}
    model_src = ["1", 0]
    if quick:
        wf["2"] = {"class_type": "LoraLoaderModelOnly",
                   "inputs": {"model": ["1", 0], "lora_name": quick_lora,
                              "strength_model": 1.0}}
        model_src = ["2", 0]
    wf["3"] = {"class_type": "CLIPLoader",
               "inputs": {"clip_name": CLIP, "type": "minimax", "device": "default"}}
    wf["4"] = {"class_type": "VAELoader", "inputs": {"vae_name": VVAE}}
    wf["5"] = {"class_type": "VAELoader", "inputs": {"vae_name": AVAE}}

    if mode == "t2v":
        wf["6"] = {"class_type": "MiniMaxH3ImageToVideo",
                   "inputs": {"clip": ["3", 0], "vae": ["4", 0], "prompt": prompt,
                              "width": width, "height": height, "length": length}}
        cond, lat = ["6", 0], ["6", 1]
    else:
        r2v = {"clip": ["3", 0], "vae": ["4", 0], "audio_vae": ["5", 0],
               "prompt": prompt, "width": width, "height": height,
               "length": length, "ref_image_size": "match"}
        for i, img in enumerate(images[:9]):
            nid = f"img{i}"
            wf[nid] = {"class_type": "LoadImage", "inputs": {"image": img}}
            r2v[f"ref_images.ref_image_{i}"] = [nid, 0]
        # 视频参考：LoadVideo → GetVideoComponents → (帧, 配乐)
        # 兼容两种入参：前端传 [{name, has_audio}]，API 直调可传裸文件名
        for i, v in enumerate(videos[:3]):
            if isinstance(v, dict):
                vname, vaudio = v.get("name", ""), bool(v.get("has_audio"))
            else:
                vname, vaudio = str(v), False
            lv = f"lv{i}"
            wf[lv] = {"class_type": "LoadVideo", "inputs": {"file": vname}}
            gc = f"gc{i}"
            wf[gc] = {"class_type": "GetVideoComponents",
                      "inputs": {"video": [lv, 0]}}
            r2v[f"ref_videos.ref_video_{i}"] = [gc, 0]
            if vaudio:
                # 视频自带配乐 = 该视频的原声（<Audio> 编号排在其 <Video> 之前）
                r2v[f"ref_video_audios.ref_video_audio_{i}"] = [gc, 1]
        # 独立音频参考
        for j, a in enumerate(audios[:3]):
            la = f"la{j}"
            wf[la] = {"class_type": "LoadAudio", "inputs": {"audio": a}}
            r2v[f"ref_audios.ref_audio_{j}"] = [la, 0]
        wf["7"] = {"class_type": "MiniMaxH3ReferenceToVideo", "inputs": r2v}
        cond, lat = ["7", 0], ["7", 1]

    seed = random.randint(0, 2 ** 47)
    wf["n"] = {"class_type": "RandomNoise",
               "inputs": {"noise_seed": seed, "control_after_generate": "fixed"}}
    wf["g"] = {"class_type": "BasicGuider",
               "inputs": {"model": model_src, "conditioning": cond}}
    wf["k"] = {"class_type": "KSamplerSelect",
               "inputs": {"sampler_name": "res_multistep"}}
    wf["s"] = {"class_type": "BasicScheduler",
               "inputs": {"model": model_src, "scheduler": "simple",
                          "steps": steps, "denoise": 1.0}}
    wf["x"] = {"class_type": "SamplerCustomAdvanced",
               "inputs": {"noise": ["n", 0], "guider": ["g", 0],
                          "sampler": ["k", 0], "sigmas": ["s", 0],
                          "latent_image": lat}}
    wf["vd"] = {"class_type": "VAEDecode", "inputs": {"samples": ["x", 0], "vae": ["4", 0]}}
    wf["ad"] = {"class_type": "VAEDecodeAudio", "inputs": {"samples": ["x", 0], "vae": ["5", 0]}}
    wf["cv"] = {"class_type": "CreateVideo",
                "inputs": {"images": ["vd", 0], "fps": 24, "audio": ["ad", 0],
                           "bit_depth": "auto", "color_space": "sRGB", "codec": "none"}}
    wf["sv"] = {"class_type": "SaveVideo",
                "inputs": {"video": ["cv", 0], "filename_prefix": "video/H3",
                           "format": "auto"}}
    return wf


def _view_url(filename: str, subfolder: str = "video") -> str:
    q = urllib.parse.urlencode(
        {"filename": filename, "subfolder": subfolder, "type": "output"})
    return f"{COMFY}/view?{q}"


# ---------------- 数据模型 ----------------

class GenReq(BaseModel):
    mode: str = "t2v"          # t2v | r2v
    prompt: str
    seconds: float = 5
    quality: str = "quick"     # quick | final
    orientation: str = "wide"  # wide | tall
    images: list = []          # r2v: 参考图文件名
    videos: list = []          # r2v: [{name, has_audio}]
    audios: list = []          # r2v: 独立音频文件名


# ---------------- API ----------------

@app.get("/api/recent")
def recent():
    vdir = _video_dir()
    if vdir is None:
        return {"ok": True, "items": []}
    try:
        files = sorted(vdir.glob("*.mp4"), key=lambda p: p.stat().st_mtime,
                       reverse=True)[:12]
        items = [{"name": p.name,
                  "time": time.strftime("%m-%d %H:%M", time.localtime(p.stat().st_mtime)),
                  "url": _view_url(p.name),
                  "download": f"/api/download?filename={urllib.parse.quote(p.name)}"}
                  for p in files]
        return {"ok": True, "items": items}
    except Exception as e:  # pragma: no cover
        return {"ok": False, "message": f"读取成片列表失败：{e}"}


@app.post("/api/upload")
async def upload(kind: str = Form("image"), file: UploadFile = File(...)):
    cfg = KINDS.get(kind)
    if not cfg:
        return JSONResponse({"ok": False, "message": "上传类型不正确"}, status_code=400)
    input_dir = _input_dir()
    if input_dir is None:
        return JSONResponse(
            {"ok": False, "message": "尚未配置输入目录，请在工作台设置中选择"},
            status_code=400)
    ext = Path(file.filename or "").suffix.lower()
    if ext not in cfg["ext"]:
        exts = "/".join(sorted(cfg["ext"]))
        return JSONResponse({"ok": False, "message": f"不支持的文件格式（{exts}）"},
                            status_code=400)
    input_dir.mkdir(parents=True, exist_ok=True)
    name = f"{cfg['prefix']}{uuid.uuid4().hex[:10]}{ext}"
    dest = input_dir / name
    data = await file.read()
    if len(data) > cfg["max"]:
        mb = cfg["max"] // 1024 // 1024
        return JSONResponse({"ok": False, "message": f"文件太大（限 {mb}MB）"},
                            status_code=400)
    dest.write_bytes(data)
    # 视频要探一下有没有音轨（决定是否把它的原声一并作为参考）
    has_audio = None
    if kind == "video":
        try:
            r = subprocess.run(
                ["ffprobe", "-v", "error", "-select_streams", "a",
                 "-show_entries", "stream=codec_type", "-of", "csv=p=0", str(dest)],
                capture_output=True, timeout=30)
            has_audio = bool(r.stdout.strip())
        except Exception:
            has_audio = False
    return {"ok": True, "filename": name, "has_audio": has_audio}


@app.post("/api/generate")
def generate(req: GenReq):
    if req.mode not in MODELS:
        return JSONResponse({"ok": False, "message": "模式不正确"}, status_code=400)
    if not req.prompt.strip():
        return JSONResponse({"ok": False, "message": "请先填写你想要的画面描述"},
                            status_code=400)
    if _paths()["h3_model_dir"] is None:
        return JSONResponse(
            {"ok": False, "message": "尚未配置 H3 视频模型目录，请在工作台设置中选择"},
            status_code=400)
    if req.mode == "r2v" and not (req.images or req.videos or req.audios):
        return JSONResponse({"ok": False,
                             "message": "人物参考模式需要先上传至少一张照片、一段视频或一段音频"},
                            status_code=400)
    # GPU0 互斥（另一方向）：AI 剪辑任务占着显卡时，H3 在这里排队等待，
    # 等剪辑把 GPU 让出来再提交给 ComfyUI，避免两者显存叠加。
    waited = 0
    while _gpu_count("h3"):  # _gpu_count("h3") 返回的是 edit 侧占用数
        time.sleep(2)
        waited += 2
        if waited > 1200:
            return JSONResponse(
                {"ok": False, "message": "剪辑任务长时间占用显卡，稍后再试"},
                status_code=503)
    seconds = min(max(float(req.seconds), 5), 15)
    if req.orientation == "tall":
        width, height = 768, 1344
    else:
        width, height = 1344, 768
    wf = build_workflow(req.mode, req.prompt.strip(), width, height, seconds,
                        req.quality, req.images, req.videos, req.audios)
    try:
        r = requests.post(f"{COMFY}/prompt", json={"prompt": wf}, timeout=30)
    except requests.RequestException:
        return JSONResponse({"ok": False,
                             "message": "连不上视频引擎——请先在终端运行 ./h3_start.sh 启动服务"},
                            status_code=503)
    if r.status_code != 200:
        try:
            detail = r.json()
            return JSONResponse({"ok": False,
                                "message": f"提交失败：{json.dumps(detail, ensure_ascii=False)[:400]}"},
                                status_code=502)
        except Exception:
            return JSONResponse({"ok": False, "message": f"提交失败：HTTP {r.status_code}"},
                                status_code=502)
    data = r.json()
    if data.get("node_errors"):
        return JSONResponse({"ok": False,
                             "message": f"工作流参数有误：{json.dumps(data['node_errors'], ensure_ascii=False)[:400]}"},
                            status_code=400)
    _gpu_add("h3", data["prompt_id"])  # GPU0 互斥：提交成功即登记
    studio_jobs.create("video", req.prompt.strip(),
                       meta={"prompt_id": data["prompt_id"]},
                       job_id=data["prompt_id"])
    # 前端只轮询 /api/jobs，不再调用 /api/status；由后台线程代为收尾
    threading.Thread(target=_watch_comfy_job, args=(data["prompt_id"],), daemon=True).start()
    return {"ok": True, "job_id": data["prompt_id"],
            "estimate": "约 1~3 分钟" if req.quality == "quick" else "约 4~10 分钟"}


def _watch_comfy_job(job_id: str) -> None:
    for _ in range(H3_MAX_SECONDS // 3):
        time.sleep(3)
        try:
            if (studio_jobs.get(job_id) or {}).get("status") == "cancelled":
                comfy_client.cancel(job_id)
                _gpu_del("h3", job_id)
                return
            if comfy_client.is_running(job_id):
                studio_jobs.update(job_id, status="running")
            if status(job_id).get("done"):
                return
        except Exception:  # 收尾失败不影响引擎本身；下次 /api/status 调用仍可补齐
            return


@app.get("/api/status/{job_id}")
def status(job_id: str):
    try:
        r = requests.get(f"{COMFY}/history/{job_id}", timeout=15)
    except requests.RequestException:
        return {"done": False, "message": "engine_lost"}
    data = r.json()
    if job_id not in data:
        return {"done": False}
    entry = data[job_id]
    st = entry.get("status", {})
    if not st.get("completed"):
        return {"done": False}
    for m in st.get("messages", []):
        if m[0] == "execution_error":
            err = m[1].get("exception_message") or m[1] or "生成出错"
            _gpu_del("h3", job_id)  # GPU0 互斥：结束即释放
            studio_jobs.mark_done(job_id, error=f"生成失败：{str(err)[:300]}")
            return {"done": True, "ok": False, "message": f"生成失败：{str(err)[:300]}"}
    # 找成片文件（只认 type=output，跳过 LoadVideo 等节点回显的 type=input 参考文件）
    for node_out in entry.get("outputs", {}).values():
        for key in ("gifs", "videos", "images"):
            items = node_out.get(key) or []
            for it in items:
                if isinstance(it, dict) and it.get("filename") \
                        and it.get("type", "output") == "output":
                    fn = it.get("filename")
                    _gpu_del("h3", job_id)  # GPU0 互斥：结束即释放
                    studio_jobs.mark_done(job_id, files=[{
                        "slot": "output", "name": fn,
                        "path": comfy_client.output_rel_path(it.get("subfolder"), fn)}])
                    return {"done": True, "ok": True, "filename": fn,
                            "url": _view_url(fn, it.get("subfolder", "video")),
                            "download": f"/api/download?filename={urllib.parse.quote(fn)}"}
    _gpu_del("h3", job_id)  # GPU0 互斥：结束即释放
    studio_jobs.mark_done(job_id, error="生成结束但没有找到成片文件")
    return {"done": True, "ok": False, "message": "生成结束但没有找到成片文件"}


@app.get("/api/download")
def download(filename: str):
    vdir = _video_dir()
    if vdir is None:
        return JSONResponse({"ok": False, "message": "尚未配置产物目录"}, status_code=404)
    safe = Path(filename).name
    path = vdir / safe
    if not path.is_file():
        return JSONResponse({"ok": False, "message": "文件不存在"}, status_code=404)
    return FileResponse(path, filename=safe, media_type="video/mp4")


# ---------------- AI 剪辑（阶段 4） ----------------
import threading

EDIT_CLI = BASE / "editor" / "edit_cli.py"
PY3 = str(BASE / "python-venv" / "bin" / "python3")
CLOUD_CFG = Path(__file__).with_name("cloud_director.json")  # 云端导演配置（权限 600）
VIDEXT = {".mp4", ".mov", ".mkv", ".webm", ".m4v", ".avi"}
EDIT_STYLES = {"wong_kar_wai", "nature_doc", "shaw"}
H3_MAX_SECONDS = 1200  # H3 任务从提交起最多 20 分钟，超时自动让出显卡


def _footage_root() -> Optional[Path]:
    return _paths()["footage_root"]


def _jobs_root() -> Optional[Path]:
    return _paths()["jobs_root"]


def _jobs_dir(job_id: str) -> Optional[Path]:
    root = _jobs_root()
    return root / "web_jobs" / Path(job_id).name if root else None


def _timelines_dir() -> Optional[Path]:
    root = _jobs_root()
    return root / "timelines" if root else None

# GPU0 互斥状态：h3 = 已提交 ComfyUI 且未完成的文生视频任务；edit = 剪辑任务。
# 镜像到 gpu_state.json 便于观察排队行为；H3 条目带时间戳，超时自动清出。
_gpu = {"h3": [], "edit": []}
_gpu_mu = threading.Lock()


def _gpu_dump():
    with _gpu_mu:
        snap = {"h3": list(_gpu["h3"]), "edit": list(_gpu["edit"]),
                "ts": time.strftime("%H:%M:%S")}
    root = _jobs_root()
    if root is None:
        return
    try:
        (root / "web_jobs" / "gpu_state.json").write_text(
            json.dumps(snap, ensure_ascii=False), encoding="utf-8")
    except Exception:
        pass


def _gpu_prune_h3():
    now = time.time()
    with _gpu_mu:
        _gpu["h3"] = [j for j in _gpu["h3"] if now - j[1] < H3_MAX_SECONDS]


def _gpu_count(kind):
    other = "h3" if kind == "edit" else "edit"
    if other == "h3":
        _gpu_prune_h3()
    with _gpu_mu:
        return len(_gpu[other])


def _gpu_add(kind, jid):
    with _gpu_mu:
        item = (jid, time.time())
        if kind == "h3":
            _gpu["h3"] = [x for x in _gpu["h3"] if x[0] != jid] + [item]
        else:
            if jid not in _gpu["edit"]:
                _gpu["edit"].append(jid)
    _gpu_dump()


def _gpu_del(kind, jid):
    with _gpu_mu:
        if kind == "h3":
            _gpu["h3"] = [x for x in _gpu["h3"] if x[0] != jid]
        elif jid in _gpu["edit"]:
            _gpu["edit"].remove(jid)
    _gpu_dump()


def _edit_progress_write(jd, phase, pct, message, done=False, **kw):
    d = {"ok": True, "phase": phase, "pct": round(pct), "message": message,
         "done": done, "t": time.strftime("%H:%M:%S")}
    d.update(kw)
    try:
        (jd / "progress.json").write_text(
            json.dumps(d, ensure_ascii=False), encoding="utf-8")
    except Exception:
        pass


def _edit_job(job_id, folder, prompt, target, style, paths):
    """剪辑任务主线：排队拿显卡 → 索引（如无缓存）→ AI 写剪辑单 → 渲染。
    独立线程执行，进度写 progress.json 供前端轮询。paths 为启动时解析的配置。"""
    jobs_root = paths["jobs_root"]
    footage_root = paths["footage_root"]
    jd = jobs_root / "web_jobs" / job_id
    jd.mkdir(parents=True, exist_ok=True)
    (jd / "job.json").write_text(json.dumps(
        {"folder": folder, "prompt": prompt, "target": target, "style": style,
         "created": time.strftime("%m-%d %H:%M")}, ensure_ascii=False))
    try:
        # ---- 阶段 0：排队等文生视频让出 GPU0 ----
        waited = 0
        while _gpu_count("edit"):
            waited += 2
            _edit_progress_write(
                jd, "queue", 2,
                f"文生视频正在使用显卡，剪辑任务排队等待中…（已等 {waited} 秒）")
            time.sleep(2)
            if waited > 1200:
                raise RuntimeError("排队超时：文生视频任务长时间占用显卡")
        _gpu_add("edit", job_id)
        # ---- 阶段 1：索引素材（切点检测 + VLM 逐段理解）----
        tl = paths["jobs_root"] / "timelines" / f"{folder}.json"
        if not tl.is_file():
            _edit_progress_write(jd, "index", 5, "索引素材：正在检测画面切点…")
            proc = subprocess.Popen(
                [PY3, str(EDIT_CLI), "index", str(footage_root / folder),
                 "--out", str(tl)],
                cwd=str(BASE), stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT, text=True, errors="replace")
            seg_done, est = 0, 0
            for line in proc.stdout:
                line = line.strip()
                m = re.search(r"(\d+) 个原始切点", line)
                if m:
                    est += int(m.group(1))
                if line.startswith("[vlm] s"):
                    seg_done += 1
                    msg = f"索引素材：AI 已理解 {seg_done} 段"
                    if est:
                        msg += f"（预计约 {est + 2} 段）"
                    _edit_progress_write(jd, "index", 5 + min(45, seg_done * 3), msg)
                if "[index] 完成" in line:
                    _edit_progress_write(jd, "index", 50, f"索引完成：{line[9:]}")
            if proc.wait() != 0:
                raise RuntimeError("素材索引失败，请查看服务日志")
        else:
            _edit_progress_write(jd, "index", 50, "素材已索引过，直接复用缓存")
        # ---- 阶段 2：AI 写剪辑单（VLM 纯文本）----
        _edit_progress_write(jd, "plan", 55, "AI 剪辑师正在构思剪辑单…")
        auto_cmd = [PY3, str(EDIT_CLI), "auto", "--folder", str(footage_root / folder),
             "--prompt", prompt, "--target", str(target), "--style", style,
             "--timeline", str(tl), "--out-dir", str(jd)]
        if _cloud_enabled():
            auto_cmd += ["--director", "cloud", "--cloud-config", str(CLOUD_CFG)]
        auto_cmd += ["--cover-config", str(COVER_CFG)]
        auto_cmd += ["--intro-config", str(INTRO_CFG)]
        auto_cmd += ["--fx-config", str(FX_CFG)]
        auto_cmd += ["--platforms-config", str(PLAT_CFG)]
        proc = subprocess.Popen(auto_cmd,
            cwd=str(BASE), stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT, text=True, errors="replace")
        for line in proc.stdout:
            line = line.strip()
            if "模型加载" in line:
                _edit_progress_write(jd, "plan", 57, "AI 剪辑师上线，正在读素材摘要…")
            m = re.search(r"LLM 第(\d+)轮生成", line)
            if m:
                _edit_progress_write(jd, "plan", 58 + int(m.group(1)) * 3,
                                     f"AI 剪辑师正在写剪辑单（第 {m.group(1)} 轮）")
            if "校验打回" in line:
                _edit_progress_write(jd, "plan", 62, "剪辑单需要修正，AI 正在返工…")
            if line.startswith("[tts]"):
                _edit_progress_write(jd, "render", 75, "渲染成片：旁白配音中…")
            if "编码完成" in line:
                _edit_progress_write(jd, "render", 90, "渲染成片：编码完成")
            if "成片实测" in line:
                _edit_progress_write(jd, "render", 95, line)
        if proc.wait() != 0:
            raise RuntimeError("AI 剪辑失败，请查看服务日志")
        # ---- 收尾：找产物 ----
        mp4s = sorted(jd.glob("*.mp4"), key=lambda p: p.stat().st_mtime)
        edls = sorted(jd.glob("*.edl.json"))
        if not mp4s:
            raise RuntimeError("剪辑流程结束但没有产出成片")
        res = {"job": job_id, "video": mp4s[-1].name,
               "download": f"/api/edit/media/{job_id}/{urllib.parse.quote(mp4s[-1].name)}",
               "edl": bool(edls), "report": bool(list(jd.glob("*.report.json")))}
        _edit_progress_write(jd, "done", 100, "剪辑完成！可以播放、下载，或改剪辑单后重渲。",
                             done=True, result=res)
        studio_jobs.mark_done(job_id, files=[{
            "slot": "output", "path": mp4s[-1].name, "name": mp4s[-1].name}])
    except Exception as e:
        _edit_progress_write(jd, "error", 0, f"剪辑失败：{str(e)[:260]}", done=True)
        studio_jobs.mark_done(job_id, error=f"剪辑失败：{str(e)[:260]}")
    finally:
        _gpu_del("edit", job_id)


class EditStart(BaseModel):
    folder: str
    prompt: str
    target: float = 60
    style: str = ""


# ---------------- 云端导演（OpenAI 兼容接口） ----------------

def _mask_key(k):
    """key 掩码：只露首尾 4 位。短 key 全遮。"""
    if not k:
        return ""
    if len(k) <= 8:
        return "****"
    return f"{k[:4]}…{k[-4:]}"


def _cloud_read():
    try:
        return json.loads(CLOUD_CFG.read_text(encoding="utf-8"))
    except Exception:
        return {"base_url": "", "api_key": "", "model": "", "enabled": False}


def _cloud_write(cfg):
    CLOUD_CFG.write_text(json.dumps(cfg, ensure_ascii=False, indent=1),
                         encoding="utf-8")
    CLOUD_CFG.chmod(0o600)  # key 落盘文件权限 600


def _cloud_enabled():
    return bool(_cloud_read().get("enabled"))


class CloudSave(BaseModel):
    base_url: str = ""
    api_key: str = ""      # 留空或含 * = 保持原 key 不变（掩码回显防误存）
    model: str = ""
    enabled: bool | None = None  # None = 保持当前开关不变（「保存设置」按钮）


class CloudProbe(BaseModel):
    base_url: str = ""
    api_key: str = ""
    model: str = ""       # 测试连通性时可空：用保存的 key/模型


def _cloud_http(base_url, api_key, path, payload=None, timeout=20):
    """通用 OpenAI 兼容请求。返回 (ok, data_or_中文错误, reason)。
    reason ∈ None | conn | auth | notfound | format —— 给前端分类报错用。key 不入日志。"""
    import urllib.request, urllib.error
    url = base_url.rstrip("/") + path
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(url, data=data, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return True, json.loads(r.read().decode("utf-8")), None
    except urllib.error.HTTPError as e:
        body = ""
        try:
            body = e.read().decode("utf-8", "replace")
        except Exception:
            pass
        if e.code == 401:
            return False, "API Key 无效或未授权（401）", "auth"
        if e.code == 404:
            return False, "模型或接口不存在（404）——检查地址是否带 /v1、模型 ID 是否正确", "notfound"
        if e.code == 429:
            return False, "请求太频繁或额度不足（429）", "other"
        return False, f"云端返回 HTTP {e.code}", "other"
    except urllib.error.URLError as e:
        return False, f"连接不上：网络不通或地址填错（{getattr(e, 'reason', '')}）", "conn"
    except json.JSONDecodeError:
        return False, "云端返回的不是 JSON，地址可能不是 OpenAI 兼容接口", "format"


@app.get("/api/edit/cloud-config")
def cloud_config_get():
    c = _cloud_read()
    return {"ok": True, "enabled": bool(c.get("enabled")),
            "base_url": c.get("base_url", ""),
            "api_key_masked": _mask_key(c.get("api_key", "")),
            "model": c.get("model", "")}


@app.post("/api/edit/cloud-config")
def cloud_config_save(req: CloudSave):
    c = _cloud_read()
    base = req.base_url.strip()
    if req.enabled and not base:
        return JSONResponse({"ok": False, "message": "启用云端导演需要先填 API 地址"},
                            status_code=400)
    c["base_url"] = base
    c["model"] = req.model.strip()
    c["enabled"] = (bool(req.enabled) if req.enabled is not None else bool(c.get("enabled")))  # null = 保持当前开关
    # key：空或含 *（掩码原样回传）→ 保留旧值；否则更新
    k = req.api_key.strip()
    if k and "*" not in k:
        c["api_key"] = k
    elif not k and not c.get("api_key") and req.enabled:
        pass  # 允许无 key 的本地兼容端点（如内网中转）
    _cloud_write(c)
    return {"ok": True, "api_key_masked": _mask_key(c.get("api_key", ""))}


@app.post("/api/edit/cloud-models")
def cloud_models(req: CloudProbe):
    c = _cloud_read()
    base = (req.base_url or c.get("base_url", "")).strip()
    key = req.api_key.strip() if (req.api_key and "*" not in req.api_key) \
        else c.get("api_key", "")
    if not base:
        return JSONResponse({"ok": False, "message": "请先填写 API 地址"},
                            status_code=400)
    ok, data, reason = _cloud_http(base, key, "/models")
    if not ok:
        return JSONResponse({"ok": False, "message": data, "reason": reason,
                             "url": base}, status_code=400)
    try:
        ids = [m["id"] for m in data.get("data", []) if m.get("id")]
    except Exception:
        return JSONResponse({"ok": False, "message": "返回的模型列表格式不标准",
                             "reason": "format", "url": base}, status_code=400)
    ids.sort()
    return {"ok": True, "models": ids}


@app.post("/api/edit/cloud-test")
def cloud_test(req: CloudProbe):
    c = _cloud_read()
    base = (req.base_url or c.get("base_url", "")).strip()
    key = req.api_key.strip() if (req.api_key and "*" not in req.api_key) \
        else c.get("api_key", "")
    model = (req.model or c.get("model", "")).strip()
    if not base:
        return JSONResponse({"ok": False, "message": "请先填写 API 地址"},
                            status_code=400)
    if not model:
        return JSONResponse({"ok": False, "message": "请先选择或填写模型 ID"},
                            status_code=400)
    payload = {"model": model, "messages": [{"role": "user", "content": "hi"}],
               "max_tokens": 1}
    ok, data, reason = _cloud_http(base, key, "/chat/completions", payload, timeout=30)
    if not ok:
        return JSONResponse({"ok": False, "message": data, "reason": reason,
                             "url": base, "model": model}, status_code=400)
    if "choices" not in data:
        return JSONResponse({"ok": False, "message": "响应结构不标准（缺少 choices）",
                             "reason": "format", "url": base, "model": model},
                            status_code=400)
    # 连通成功后顺手数一下可用模型，给成功反馈加信息量；失败不影响连通结论
    n_models = -1
    ok_m, dm, _ = _cloud_http(base, key, "/models")
    if ok_m and isinstance(dm, dict):
        try:
            n_models = len([m for m in dm.get("data", []) if m.get("id")])
        except Exception:
            pass
    return {"ok": True, "message": f"连接成功（模型 {model} 响应正常）",
            "model": model, "n_models": n_models}


@app.get("/api/edit/folders")
def edit_folders():
    footage = _footage_root()
    if footage is None:
        return {"ok": False, "error": "尚未配置素材目录，请在工作台设置中选择", "items": []}
    timelines = _timelines_dir()
    items = []
    try:
        for d in sorted(footage.iterdir()):
            if d.is_dir():
                vids = [p for p in d.iterdir()
                        if p.is_file() and p.suffix.lower() in VIDEXT]
                if vids:
                    items.append({"name": d.name, "videos": len(vids),
                                  "indexed": bool(timelines and (timelines / f"{d.name}.json").is_file())})
    except Exception as e:
        return {"ok": False, "message": f"读取素材夹失败：{e}", "items": []}
    return {"ok": True, "items": items,
            "hint": "" if items else
            "还没有素材：在工作台设置中选择素材目录，把拍好的视频放到该目录的子文件夹里，然后点「刷新」"}


@app.post("/api/edit/start")
def edit_start(req: EditStart):
    paths = _paths()
    if paths["footage_root"] is None:
        return JSONResponse(
            {"ok": False, "message": "尚未配置素材目录，请在工作台设置中选择"},
            status_code=400)
    if paths["output_root"] is None:
        return JSONResponse(
            {"ok": False, "message": "尚未配置产物目录，请在工作台设置中选择"},
            status_code=400)
    folder = Path(req.folder).name
    if not (paths["footage_root"] / folder).is_dir():
        return JSONResponse({"ok": False, "message": "素材夹不存在"}, status_code=400)
    if not req.prompt.strip():
        return JSONResponse(
            {"ok": False, "message": "请先用大白话写一下想要什么样的片子"}, status_code=400)
    with _gpu_mu:
        if _gpu["edit"]:
            return JSONResponse(
                {"ok": False, "message": "已有一个剪辑任务在进行中，请等它完成再发起新的"},
                status_code=429)
    target = min(max(float(req.target), 10), 180)
    style = req.style if req.style in EDIT_STYLES else ""
    job_id = time.strftime("%Y%m%d_%H%M%S") + uuid.uuid4().hex[:4]
    studio_jobs.create("edit", req.prompt.strip(), job_id=job_id)
    threading.Thread(target=_edit_job,
                    args=(job_id, folder, req.prompt.strip(), target, style, paths),
                    daemon=True).start()
    return {"ok": True, "job_id": job_id}


@app.get("/api/edit/progress/{job_id}")
def edit_progress(job_id: str):
    jd = _jobs_dir(job_id)
    f = jd / "progress.json" if jd else None
    if f is None or not f.is_file():
        return {"ok": False, "message": "任务不存在或尚未开始"}
    try:
        return json.loads(f.read_text(encoding="utf-8"))
    except Exception:
        return {"ok": False, "message": "进度文件损坏"}


@app.get("/api/edit/media/{job_id}/{name}")
def edit_media(job_id: str, name: str):
    jd = _jobs_dir(job_id)
    p = jd / Path(name).name if jd else None
    if p is None or not p.is_file():
        return JSONResponse({"ok": False, "message": "文件不存在"}, status_code=404)
    return FileResponse(p, filename=p.name, media_type="video/mp4")


@app.get("/api/edit/edl/{job_id}")
def edit_edl_get(job_id: str):
    jd = _jobs_dir(job_id)
    if jd is None:
        return {"ok": False, "message": "尚未配置产物目录"}
    for p in sorted(jd.glob("*.edl.json")):
        try:
            edl = json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            return {"ok": False, "message": "剪辑单文件损坏"}
        return {"ok": True, "file": p.name, "edl": edl}
    return {"ok": False, "message": "还没生成剪辑单"}


@app.post("/api/edit/edl/{job_id}")
def edit_edl_save(job_id: str, edl: dict = Body(...)):
    jd = _jobs_dir(job_id)
    if jd is None or not jd.is_dir():
        return JSONResponse({"ok": False, "message": "任务不存在"}, status_code=404)
    tl = edl.get("timeline") if isinstance(edl, dict) else None
    if not isinstance(tl, list) or len(tl) < 2:
        return JSONResponse(
            {"ok": False, "message": "剪辑单格式不对：timeline 至少要有 2 个片段"},
            status_code=400)
    (jd / "manual.edl.json").write_text(
        json.dumps(edl, ensure_ascii=False, indent=1), encoding="utf-8")
    return {"ok": True, "file": "manual.edl.json"}


# ---- 阶段 7b：封面设置（挑帧+压字 / AI 直出）----
COVER_CFG = Path(__file__).with_name("cover_cfg.json")
_COVER_DEFAULT = {"enabled": True, "mode": "pick", "title": "",
                  "subtitle": "",
                  "platforms": ["douyin", "xhs", "bilibili", "sph"]}
_COVER_MODES = {"pick", "ai"}
_COVER_PFS = {"douyin", "xhs", "bilibili", "sph"}


def _cover_cfg():
    try:
        c = json.loads(COVER_CFG.read_text(encoding="utf-8"))
    except Exception:
        return dict(_COVER_DEFAULT)
    if not isinstance(c, dict):
        return dict(_COVER_DEFAULT)
    out = dict(_COVER_DEFAULT)
    out.update({k: c.get(k, v) for k, v in _COVER_DEFAULT.items()})
    return out


class CoverCfgReq(BaseModel):
    enabled: bool = True
    mode: str = "pick"
    title: str = ""
    subtitle: str = ""
    platforms: list = None


@app.get("/api/edit/cover-config")
def cover_cfg_get():
    return {"ok": True, "cfg": _cover_cfg()}


@app.post("/api/edit/cover-config")
def cover_cfg_save(req: CoverCfgReq):
    if req.mode not in _COVER_MODES:
        return JSONResponse(
            {"ok": False, "message": "封面档位只能是 pick（挑帧+压字）或 ai（AI 直出）"},
            status_code=400)
    bad_pfs = [p for p in (req.platforms or []) if p not in _COVER_PFS]
    if bad_pfs:
        return JSONResponse(
            {"ok": False,
             "message": f"未知平台 {bad_pfs}，可选：douyin/xhs/bilibili/sph"
                        "（与 EDL 层校验口径一致，不再静默过滤）"},
            status_code=400)
    pfs = [p for p in (req.platforms or []) if p in _COVER_PFS]
    if not pfs:
        return JSONResponse(
            {"ok": False, "message": "至少要选一个平台（或取消自动生成封面）"},
            status_code=400)
    cfg = {"enabled": bool(req.enabled), "mode": req.mode,
           "title": req.title.strip()[:60],
           "subtitle": req.subtitle.strip()[:60],
           "platforms": pfs}
    COVER_CFG.write_text(json.dumps(cfg, ensure_ascii=False, indent=1),
                         encoding="utf-8")
    return {"ok": True, "msg": "已保存"}


# ---- 阶段 7c：片头片尾设置 ----
INTRO_CFG = Path(__file__).with_name("intro_cfg.json")
_INTRO_DEFAULT = {"intro": {"enabled": False, "title": "", "duration": 4.0},
                  "outro": {"enabled": False, "text": "", "duration": 3.0}}


def _intro_cfg():
    try:
        c = json.loads(INTRO_CFG.read_text(encoding="utf-8"))
    except Exception:
        return json.loads(json.dumps(_INTRO_DEFAULT))
    if not isinstance(c, dict):
        return json.loads(json.dumps(_INTRO_DEFAULT))
    out = json.loads(json.dumps(_INTRO_DEFAULT))
    for seg in ("intro", "outro"):
        s = c.get(seg)
        if isinstance(s, dict):
            out[seg].update({k: s.get(k, v) for k, v in out[seg].items()})
    return out


class IntroOutroCfgReq(BaseModel):
    intro_enabled: bool = False
    intro_title: str = ""
    intro_duration: float = 4.0
    outro_enabled: bool = False
    outro_text: str = ""
    outro_duration: float = 3.0


@app.get("/api/edit/intro-config")
def intro_cfg_get():
    return {"ok": True, "cfg": _intro_cfg()}


@app.post("/api/edit/intro-config")
def intro_cfg_save(req: IntroOutroCfgReq):
    if not (3.0 <= req.intro_duration <= 5.0):
        return JSONResponse(
            {"ok": False, "message": "片头时长须在 3-5 秒"},
            status_code=400)
    if not (2.0 <= req.outro_duration <= 5.0):
        return JSONResponse(
            {"ok": False, "message": "片尾时长须在 2-5 秒"},
            status_code=400)
    cfg = {"intro": {"enabled": bool(req.intro_enabled),
                     "title": req.intro_title.strip()[:20],
                     "duration": float(req.intro_duration)},
           "outro": {"enabled": bool(req.outro_enabled),
                     "text": req.outro_text.strip()[:40],
                     "duration": float(req.outro_duration)}}
    INTRO_CFG.write_text(json.dumps(cfg, ensure_ascii=False, indent=1),
                         encoding="utf-8")
    return {"ok": True, "msg": "已保存"}


# ---- 阶段 7d：贴纸/音效设置（高级，JSON 文本域） ----
FX_CFG = Path(__file__).with_name("fx_cfg.json")


def _fx_cfg():
    try:
        c = json.loads(FX_CFG.read_text(encoding="utf-8"))
    except Exception:
        return {"stickers": [], "sfx": []}
    if not isinstance(c, dict):
        return {"stickers": [], "sfx": []}
    return {"stickers": c.get("stickers") or [],
            "sfx": c.get("sfx") or []}


class FxCfgReq(BaseModel):
    stickers: str = ""
    sfx: str = ""


@app.get("/api/edit/fx-config")
def fx_cfg_get():
    return {"ok": True, "cfg": _fx_cfg()}


@app.post("/api/edit/fx-config")
def fx_cfg_save(req: FxCfgReq):
    out = {}
    for key, txt in (("stickers", req.stickers), ("sfx", req.sfx)):
        t = (txt or "").strip()
        if not t:
            out[key] = []
            continue
        try:
            v = json.loads(t)
        except Exception:
            sample = ('[{"image":"stickers/smile.png",'
                      '"grid":3,"offset_x":-12,"offset_y":14,"start":3,'
                      '"end":9,"scale":0.26,"opacity":0.9}]'
                      if key == "stickers" else
                      '[{"name":"whoosh_soft","start":2.9,"volume":0.55,'
                      '"pitch":0}]')
            return JSONResponse(
                {"ok": False,
                 "message": f"{key} 不是合法 JSON，请检查格式。"
                            f"可复制样例改用：{sample}"},
                status_code=400)
        if not isinstance(v, list):
            return JSONResponse(
                {"ok": False, "message": f"{key} 须是 JSON 数组"},
                status_code=400)
        if key == "stickers":
            for it in v:
                if (not isinstance(it, dict)
                        or not (it.get("image") or it.get("prompt"))):
                    return JSONResponse(
                        {"ok": False,
                         "message": "贴纸每项须含 image 字段"
                                    "（贴纸图路径）"},
                        status_code=400)
        else:
            for it in v:
                if not isinstance(it, dict) or not it.get("name"):
                    return JSONResponse(
                        {"ok": False,
                         "message": "音效每项须含 name 字段"
                                    "（sfx_library 内音效名）"},
                        status_code=400)
        out[key] = v
    FX_CFG.write_text(json.dumps(out, ensure_ascii=False, indent=1),
                      encoding="utf-8")
    return {"ok": True, "msg": "已保存"}


# ---- 阶段 7e：平台多版本导出设置 ----
PLAT_CFG = Path(__file__).with_name("platforms_cfg.json")
_PLAT_DEFAULT = {"enabled": False, "platforms": []}
_PLAT_PFS = ("douyin", "xhs", "bilibili", "sph")


def _plat_cfg():
    try:
        c = json.loads(PLAT_CFG.read_text(encoding="utf-8"))
    except Exception:
        return dict(_PLAT_DEFAULT)
    if not isinstance(c, dict):
        return dict(_PLAT_DEFAULT)
    out = dict(_PLAT_DEFAULT)
    out["enabled"] = bool(c.get("enabled", False))
    out["platforms"] = [p for p in (c.get("platforms") or [])
                        if p in _PLAT_PFS]
    return out


class PlatCfgReq(BaseModel):
    enabled: bool = False
    platforms: list = None


@app.get("/api/edit/platforms-config")
def plat_cfg_get():
    return {"ok": True, "cfg": _plat_cfg()}


@app.post("/api/edit/platforms-config")
def plat_cfg_save(req: PlatCfgReq):
    bad = [p for p in (req.platforms or []) if p not in _PLAT_PFS]
    if bad:
        return JSONResponse(
            {"ok": False,
             "message": f"未知平台 {bad}，可选：douyin/xhs/bilibili/sph"},
            status_code=400)
    pfs = [p for p in (req.platforms or []) if p in _PLAT_PFS]
    if req.enabled and not pfs:
        return JSONResponse(
            {"ok": False, "message": "启用平台导出时至少选一个平台"},
            status_code=400)
    cfg = {"enabled": bool(req.enabled), "platforms": pfs}
    PLAT_CFG.write_text(json.dumps(cfg, ensure_ascii=False, indent=1),
                        encoding="utf-8")
    return {"ok": True, "msg": "已保存"}


# ---- 阶段 7e：贴纸默认配方（预生成图；与 packaging_fx.STICKER_RECIPES
#      同步维护——数值一致，image 指向系统预生成的贴纸 PNG）----
_FX_DEFAULTS = {
    "wong_kar_wai": {
        "key": "wong",
        "sticker": {"grid": 3, "offset_x": -12, "offset_y": 14,
                    "scale": 0.26, "opacity": 0.9, "start": 3.0,
                    "end": 9.0},
        "sfx": [{"name": "whoosh_soft", "start": 2.9, "volume": 0.55,
                 "pitch": 0.0},
                {"name": "ding", "start": 3.05, "volume": 0.5,
                 "pitch": 0.0}]},
    "nature_doc": {
        "key": "nature",
        "sticker": {"grid": 7, "offset_x": 14, "offset_y": -10,
                    "scale": 0.30, "opacity": 0.85, "start": 8.0,
                    "end": 15.0},
        "sfx": [{"name": "birds", "start": 7.9, "volume": 0.5,
                 "pitch": 0.0},
                {"name": "water_drop", "start": 8.6, "volume": 0.55,
                 "pitch": 2.0}]},
    "shaw": {
        "key": "shaw",
        "sticker": {"grid": 9, "offset_x": -10, "offset_y": -12,
                    "scale": 0.20, "opacity": 0.90, "start": 5.0,
                    "end": 11.0},
        "sfx": [{"name": "boom_soft", "start": 4.95, "volume": 0.6,
                 "pitch": -2.0},
                {"name": "chime", "start": 5.1, "volume": 0.45,
                 "pitch": 3.0}]},
}


@app.get("/api/edit/fx-defaults")
def fx_defaults(style: str = ""):
    d = _FX_DEFAULTS.get(style)
    if not d:
        return JSONResponse(
            {"ok": False,
             "message": "style 须是 wong_kar_wai/nature_doc/shaw 之一"},
            status_code=400)
    st = dict(d["sticker"])
    st["image"] = f"edit_out/stage7e/{d['key']}_30s/sticker.png"
    return {"ok": True, "style": style,
            "cfg": {"stickers": [st], "sfx": d["sfx"]}}


# ---- 阶段 7e：封面缩略图（结果区预览用）----
@app.get("/api/edit/covers/{job_id}")
def edit_covers_list(job_id: str):
    jd = _jobs_dir(job_id)
    out = []
    if jd is not None and (jd / "covers").is_dir():
        for p in sorted((jd / "covers").glob("*/*.png")):
            out.append({"name": p.name,
                        "rel": str(p.relative_to(jd)),
                        "platform": p.stem.replace("cover_", "")})
    return {"ok": True, "items": out}


@app.get("/api/edit/cover-img/{job_id}")
def edit_cover_img(job_id: str, rel: str = ""):
    jd = _jobs_dir(job_id)
    if jd is None:
        return JSONResponse({"ok": False, "message": "任务不存在"}, status_code=404)
    p = jd / rel
    try:
        p.resolve().relative_to(jd.resolve())   # 防目录穿越
    except Exception:
        return JSONResponse({"ok": False, "message": "非法路径"},
                            status_code=400)
    if not p.is_file():
        return JSONResponse({"ok": False, "message": "封面不存在"},
                            status_code=404)
    return FileResponse(p, filename=p.name, media_type="image/png")


@app.post("/api/edit/rerender/{job_id}")
def edit_rerender(job_id: str):
    jd = _jobs_dir(job_id)
    if jd is None:
        return JSONResponse({"ok": False, "message": "尚未配置产物目录"}, status_code=400)
    src = jd / "manual.edl.json"
    if not src.is_file():
        return JSONResponse(
            {"ok": False, "message": "请先点「保存修改」，再重新渲染"}, status_code=400)
    # 阶段 7b：封面设置并入重渲 EDL（已有 packaging.cover 时不覆盖）
    try:
        _edl = json.loads(src.read_text(encoding="utf-8"))
        _cov = _cover_cfg()
        _pk = _edl.setdefault("packaging", {})
        _dirty = False
        if _cov.get("enabled") and not _pk.get("cover"):
            _pk["cover"] = _cov
            _dirty = True
        # 阶段 7c：片头片尾设置并入重渲 EDL（已有节点时不覆盖）
        _io = _intro_cfg()
        if (_io.get("intro") or {}).get("enabled") and not _pk.get("intro"):
            _pk["intro"] = _io["intro"]
            _dirty = True
        if (_io.get("outro") or {}).get("enabled") and not _pk.get("outro"):
            _pk["outro"] = _io["outro"]
            _dirty = True
        if _dirty:
            src.write_text(json.dumps(_edl, ensure_ascii=False, indent=1),
                           encoding="utf-8")
    except Exception:
        pass

    def run():
        try:
            n = len(list(jd.glob("手动改版*.mp4"))) + 1
            out = jd / f"手动改版{n}.mp4"
            _edit_progress_write(jd, "render", 70, "正在按你的修改重新渲染成片…")
            proc = subprocess.Popen(
                [PY3, str(EDIT_CLI), "render", str(src), "--out", str(out)],
                cwd=str(BASE), stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT, text=True, errors="replace")
            for line in proc.stdout:
                line = line.strip()
                if line.startswith("[tts]"):
                    _edit_progress_write(jd, "render", 78, "重渲：旁白配音中…")
                if "编码完成" in line:
                    _edit_progress_write(jd, "render", 92, "重渲：编码完成")
            rc = proc.wait()
            if rc != 0:
                _edit_progress_write(
                    jd, "error", 0,
                    "重新渲染失败：剪辑单可能有非法修改（时间超出素材范围等），请检查后重试",
                    done=True)
                return
            res = {"job": jd.name, "video": out.name,
                   "download": f"/api/edit/media/{jd.name}/{urllib.parse.quote(out.name)}",
                   "edl": True}
            _edit_progress_write(jd, "redone", 100,
                                 f"重渲完成！新成片：{out.name}", done=True, result=res)
        except Exception as e:
            _edit_progress_write(jd, "error", 0, f"重渲失败：{str(e)[:260]}", done=True)

    threading.Thread(target=run, daemon=True).start()
    return {"ok": True, "job_id": jd.name}


@app.get("/api/edit/recent")
def edit_recent():
    items = []
    jobs_root = _jobs_root()
    if jobs_root is None:
        return {"ok": True, "items": []}
    try:
        mp4s = sorted(jobs_root.glob("web_jobs/*/*.mp4"), key=lambda p: p.stat().st_mtime,
                      reverse=True)[:12]
        for p in mp4s:
            items.append({
                "job": p.parent.name, "name": p.name,
                "time": time.strftime("%m-%d %H:%M", time.localtime(p.stat().st_mtime)),
                "url": f"/api/edit/media/{p.parent.name}/{urllib.parse.quote(p.name)}"})
        return {"ok": True, "items": items}
    except Exception as e:
        return {"ok": False, "message": f"读取剪辑作品列表失败：{e}", "items": []}


# ---------------- 前端页面 ----------------

PAGE = """<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Panharmon（万籁）· 简易出片</title>
<style>
  :root { --brand:#6c5ce7; --brand2:#a29bfe; --ok:#00b894; --bg:#f4f5fb; }
  * { box-sizing:border-box; margin:0; padding:0; }
  body { font-family:"PingFang SC","Microsoft YaHei",system-ui,sans-serif;
         background:linear-gradient(160deg,#eef0ff 0%,#f8f9ff 60%,#fff 100%); min-height:100vh; color:#2d3436; }
  .wrap { max-width:760px; margin:0 auto; padding:28px 18px 60px; }
  h1 { font-size:26px; text-align:center; }
  h1 small { display:block; font-size:14px; font-weight:normal; color:#7f8c9b; margin-top:6px; }
  .card { background:#fff; border-radius:18px; box-shadow:0 8px 28px rgba(108,92,231,.10);
          padding:22px; margin-top:18px; }
  .tabs { display:flex; gap:10px; margin-bottom:18px; }
  .tab { flex:1; text-align:center; padding:12px 8px; border-radius:12px; cursor:pointer;
         border:2px solid #e9eaf6; font-size:15px; font-weight:600; color:#636e83; background:#fafaff; transition:.2s; }
  .tab.on { border-color:var(--brand); background:var(--brand); color:#fff; box-shadow:0 6px 16px rgba(108,92,231,.35); }
  .tab small { display:block; font-size:12px; font-weight:normal; opacity:.75; margin-top:3px; }
  label.t { display:block; font-weight:600; font-size:14px; margin:16px 0 8px; color:#444; }
  textarea { width:100%; min-height:130px; border:2px solid #e9eaf6; border-radius:12px; padding:12px;
             font-size:15px; font-family:inherit; resize:vertical; outline:none; }
  textarea:focus { border-color:var(--brand2); }
  .row { display:flex; gap:14px; flex-wrap:wrap; }
  .seg { display:flex; border:2px solid #e9eaf6; border-radius:12px; overflow:hidden; }
  .seg button { flex:1; border:none; background:#fafaff; padding:10px 14px; font-size:14px;
                cursor:pointer; color:#636e83; font-family:inherit; white-space:nowrap; }
  .seg button.on { background:var(--brand); color:#fff; font-weight:600; }
  .hint { font-size:12.5px; color:#8a93a6; margin-top:6px; line-height:1.6; }
  .upload { border:2px dashed #c9cdf3; border-radius:12px; padding:16px; text-align:center;
            color:#7f8c9b; cursor:pointer; font-size:14px; }
  .upload:hover { border-color:var(--brand2); }
  .thumbs { display:flex; gap:8px; flex-wrap:wrap; margin-top:10px; }
  .thumbs .th { position:relative; width:78px; border-radius:10px; overflow:hidden;
                box-shadow:0 2px 8px rgba(0,0,0,.12); background:#fff; }
  .thumbs .th img { width:78px; height:72px; object-fit:cover; display:block; }
  .thumbs .th .rm { position:absolute; top:2px; right:4px; background:rgba(0,0,0,.55);
                    color:#fff; border-radius:6px; font-size:11px; cursor:pointer; padding:0 5px; }
  .thumbs .th .num { position:absolute; left:4px; bottom:26px; background:rgba(108,92,231,.92);
                    color:#fff; border-radius:6px; font-size:10.5px; padding:0 5px;
                    font-family:monospace; white-space:nowrap; }
  .thumbs .th .alias { width:100%; box-sizing:border-box; border:none; border-top:1px solid #f0f1f8;
                       font-size:11px; padding:3px 4px; text-align:center; font-family:inherit;
                       outline:none; background:#fff; }
  .thumbs .th .alias::placeholder { color:#c3c8d4; }
  .thumbs .th .alias.dup { background:#fff0f0; color:#d63031; }
  .urow { display:flex; gap:12px; flex-wrap:wrap; }
  .ug { flex:1; min-width:190px; background:#fafaff; border-radius:12px; padding:10px; }
  .ug b { font-size:14px; display:block; margin-bottom:6px; }
  .ug b em { font-style:normal; font-weight:normal; color:#8a93a6; font-size:12px; float:right; }
  .chips { display:flex; flex-wrap:wrap; gap:6px; margin-top:8px; }
  .chip { background:#eef0ff; color:var(--brand); border-radius:8px; font-size:12.5px;
          padding:4px 8px; max-width:100%; overflow:hidden; text-overflow:ellipsis; white-space:nowrap; }
  .chip b { cursor:pointer; color:#d63031; margin-left:4px; font-weight:normal; float:none; display:inline; }
  .chip .num { background:var(--brand); color:#fff; border-radius:6px; padding:0 5px;
               margin-right:3px; font-size:11px; font-family:monospace; }
  .chip .bgm { color:#0984e3; font-size:11px; margin-left:2px; }
  .go { width:100%; margin-top:22px; border:none; border-radius:14px; padding:16px;
        background:linear-gradient(90deg,var(--brand),var(--brand2)); color:#fff; font-size:18px;
        font-weight:700; cursor:pointer; box-shadow:0 10px 24px rgba(108,92,231,.35); }
  .go:disabled { opacity:.5; cursor:not-allowed; }
  .status { margin-top:16px; font-size:14.5px; color:#555; display:none; }
  .spinner { display:inline-block; width:16px; height:16px; border:2.5px solid #d5d8f5;
             border-top-color:var(--brand); border-radius:50%; vertical-align:-3px;
             animation:spin .8s linear infinite; }
  @keyframes spin { to { transform:rotate(360deg); } }
  .err { color:#d63031; }
  .player video { width:100%; border-radius:12px; margin-top:8px; background:#000; }
  .dl { display:inline-block; margin-top:10px; padding:9px 22px; border-radius:10px;
        background:var(--ok); color:#fff; font-size:14px; font-weight:600; text-decoration:none; }
  .list .it { display:flex; justify-content:space-between; align-items:center; padding:11px 6px;
              border-bottom:1px solid #f0f1f8; font-size:14px; cursor:pointer; }
  .list .it:hover { background:#fafaff; }
  .list .it .n { overflow:hidden; text-overflow:ellipsis; white-space:nowrap; margin-right:10px; }
  .list .it .t { color:#9aa1b0; font-size:12.5px; white-space:nowrap; }
  .pill { display:inline-block; background:#eef0ff; color:var(--brand); border-radius:8px;
          padding:1px 8px; font-size:12px; margin-left:6px; }
  select.f { padding:10px; border:2px solid #e9eaf6; border-radius:12px; font-size:15px;
             font-family:inherit; background:#fff; outline:none; flex:1; min-width:0; }
  .mini { border:none; border-radius:12px; padding:10px 16px; background:var(--brand);
          color:#fff; font-size:14px; cursor:pointer; font-family:inherit; white-space:nowrap; }
  .mini:hover { opacity:.9; }
  .mini { white-space:nowrap; }
  table.edl { width:100%; border-collapse:collapse; font-size:13px; }
  table.edl th { background:#fafaff; color:#636e83; font-weight:600; padding:6px 4px; text-align:left; white-space:nowrap; }
  table.edl td { border-bottom:1px solid #f0f1f8; padding:4px; white-space:nowrap; }
  table.edl input, table.edl select { width:100%; min-width:52px; border:1.5px solid #e9eaf6;
      border-radius:6px; padding:4px 5px; font-size:12.5px; font-family:inherit; background:#fff; }
  .bar { width:100%; height:10px; border-radius:6px; background:#e9eaf6; margin-top:10px; overflow:hidden; }
  .bar i { display:block; height:100%; background:linear-gradient(90deg,var(--brand),var(--brand2));
           border-radius:6px; transition:width .5s; }
</style>
</head>
<body>
<div class="wrap">
  <h1>🎬 Panharmon 万籁<small>填一段描述 → 点“开始生成” → 等出片。全程免费、不限量、不出家门。</small></h1>

  <div class="card">
    <div class="tabs">
      <div class="tab on" id="tab-t2v" onclick="setMode('t2v')">✏️ 文字生视频<small>描述画面，直接出片</small></div>
      <div class="tab" id="tab-r2v" onclick="setMode('r2v')">👤 人物参考生视频<small>放照片，长同一个人</small></div>
      <div class="tab" id="tab-edit" onclick="setMode('edit')">✂️ AI 剪辑<small>放拍好的素材，AI 剪成片</small></div>
    </div>

    <div id="h3Box">
    <div id="r2vBox" style="display:none">
      <label class="t">① 参照物（可以只传一类，也可以图 + 视频 + 音频混着用）</label>
      <div class="urow">
        <div class="ug">
          <b>📷 参考照片 <em id="imgN">0/9</em></b>
          <div class="upload" onclick="pick('image')">点击上传照片<br><small style="font-size:12px">定人物长相、画风</small></div>
          <div class="thumbs" id="thumbs"></div>
        </div>
        <div class="ug">
          <b>🎬 参考视频 <em id="vidN">0/3</em></b>
          <div class="upload" onclick="pick('video')">点击上传视频<br><small style="font-size:12px">建议 2~15 秒；定动作、运镜，自带配乐也会被参考</small></div>
          <div class="chips" id="vids"></div>
        </div>
        <div class="ug">
          <b>🎵 参考音频 <em id="audN">0/3</em></b>
          <div class="upload" onclick="pick('audio')">点击上传音频<br><small style="font-size:12px">定配乐、嗓音风格</small></div>
          <div class="chips" id="auds"></div>
        </div>
      </div>
      <input id="fp" type="file" multiple style="display:none" onchange="doUpload(this)">
      <div class="hint">
        在下面的描述里<b>点名引用</b>：<b>&lt;Picture 1&gt;</b> = 第 1 张照片、
        <b>&lt;Video 1&gt;</b> = 第 1 段视频、<b>&lt;Audio 1&gt;</b> = 第 1 段音频。<br>
        ⚠️ 视频自带的配乐也算一段音频，并且<b>排在视频前面编号</b>。
        例：1 张照片 + 1 段带配乐的视频 + 1 段音乐，那么照片是 <b>&lt;Picture 1&gt;</b>，
        视频的配乐是 <b>&lt;Audio 1&gt;</b>，视频是 <b>&lt;Video 1&gt;</b>，音乐是 <b>&lt;Audio 2&gt;</b>。<br>
        写法示例：「用 <b>&lt;Picture 1&gt;</b> 的人物形象，照着 <b>&lt;Video 1&gt;</b> 的动作跳舞，
        配乐按 <b>&lt;Audio 1&gt;</b> 来。」<br>
        🏷️ 给照片填了<b>别名</b>后，描述里可以直接写别名，提交时会自动替换成对应的
        <b>&lt;Picture N&gt;</b>（例：照片 1 别名「小明」，写「小明在跳舞」=「&lt;Picture 1&gt;在跳舞」）。
      </div>
    </div>

    <label class="t" id="ptLabel">② 想要什么样的视频？（描述越具体，效果越好）</label>
    <textarea id="prompt" placeholder="例：清晨的厨房，阳光透过窗帘洒在木桌上，一只橘猫伸懒腰前爪碰到马克杯，镜头缓慢推近猫的脸。声音：轻柔钢琴配乐，远处鸟叫，猫打了个小哈欠。画面自然写实，无文字无水印。"></textarea>
    <div class="hint" id="ptHint">💡 建议写三件事：画面内容（什么人/物、什么风格）、镜头怎么动、要什么声音（配乐/音效）。中英文都行。</div>

    <div class="row">
      <div style="flex:1;min-width:200px">
        <label class="t">③ 时长：<span id="secV">5 秒</span></label>
        <input type="range" id="sec" min="5" max="15" step="1" value="5" style="width:100%" oninput="secV.textContent=this.value+' 秒'">
      </div>
      <div style="flex:1;min-width:200px">
        <label class="t">④ 画幅</label>
        <div class="seg">
          <button class="on" id="or-wide" onclick="setOri('wide')">🖥 横屏（电视）</button>
          <button id="or-tall" onclick="setOri('tall')">📱 竖屏（手机）</button>
        </div>
      </div>
    </div>

    <label class="t">⑤ 出片速度</label>
    <div class="seg">
      <button class="on" id="q-quick" onclick="setQ('quick')">⚡ 快速预览（约 1~3 分钟）</button>
      <button id="q-final" onclick="setQ('final')">💎 正式成片（约 4~10 分钟，画质最好）</button>
    </div>
    <div class="hint">建议先用“快速预览”试效果，满意后再用“正式成片”跑一版。</div>

    <button class="go" id="go" onclick="generate()">开始生成</button>
    <div class="status" id="status"></div>
    <div class="player" id="player"></div>
    </div>

    <div id="editBox" style="display:none">
      <div id="edBanner" style="display:none;margin:0 0 14px;padding:12px 14px;border-radius:10px;background:#fff8e6;border:1px solid #f0d488;color:#7a5c00;font-size:15px"></div>
      <label class="t">① 选素材夹（在配置的素材目录里放好的视频合集）</label>
      <div class="row">
        <select id="edFolder" class="f"></select>
        <button class="mini" onclick="loadFolders()">🔄 刷新</button>
      </div>
      <div class="hint" id="edFolderHint">正在加载素材夹…</div>

      <label class="t">② 想要什么样的片子？（大白话就行，AI 剪辑师照这个来剪）</label>
      <textarea id="edPrompt" placeholder="例：王家卫风格，时间倒序叙事，从深夜倒回黄昏，带点淡淡的旁白，60 秒。&#10;&#10;又例：动物世界解说风格，先给远景再慢慢拉近，节奏轻快，45 秒。"></textarea>
      <div class="hint">💡 可以写：叙事方式（倒序/插叙）、想要的氛围、旁白感觉、有没有要特别照顾的画面。</div>

      <div class="row">
        <div style="flex:1;min-width:200px">
          <label class="t">③ 目标时长：<span id="edSecV">60 秒</span></label>
          <input type="range" id="edSec" min="10" max="180" step="5" value="60" style="width:100%" oninput="edSecV.textContent=this.value+' 秒'">
        </div>
        <div style="flex:1;min-width:220px">
          <label class="t">④ 剪辑风格</label>
          <div class="seg">
            <button class="on" id="es-wong_kar_wai" onclick="setEStyle('wong_kar_wai')">🌆 王家卫风格</button>
            <button id="es-nature_doc" onclick="setEStyle('nature_doc')">🦌 动物世界解说</button>
            <button id="es-shaw" onclick="setEStyle('shaw')">⚔️ 邵氏快节奏</button>
          </div>
        </div>
      </div>
      <div class="hint">不选也行，AI 会照你写的描述自由发挥。</div>

      <details id="cloudBox" style="margin-top:16px;border:1px solid #e5e5e5;border-radius:10px;padding:10px 14px">
        <summary style="cursor:pointer;font-weight:600;font-size:15px">☁️ 云端导演（可选）——用 DeepSeek / Kimi / Qwen 等云端模型写剪辑单　<span id="cloudState" style="font-weight:400;font-size:12px;color:#999">本地默认 8B 导演</span></summary>
        <div style="margin-top:12px">
          <label class="t">API 地址（OpenAI 兼容 base URL，通常以 /v1 结尾）</label>
          <input id="cdUrl" class="f" style="width:100%;box-sizing:border-box" placeholder="例：https://api.deepseek.com/v1">
          <label class="t" style="margin-top:10px">API Key</label>
          <input id="cdKey" type="password" class="f" style="width:100%;box-sizing:border-box" placeholder="未设置（保存后这里只显示掩码）">
          <div class="hint">只输入新 Key 才覆盖；想保留旧 Key 留空即可。</div>
          <label class="t" style="margin-top:10px">模型 ID</label>
          <div class="row">
            <input id="cdModel" class="f" style="flex:1" placeholder="例：deepseek-chat">
            <button class="mini" onclick="cdModels()">📋 读取模型列表</button>
          </div>
          <select id="cdModelSel" class="f" style="display:none;margin-top:8px;width:100%" onchange="document.getElementById('cdModel').value=this.value"></select>
          <div class="row" style="margin-top:12px">
            <button class="mini" style="flex:1" onclick="cdTest()">🔌 测试连通性</button>
            <button class="mini" style="flex:1" onclick="cdSave(null)">💾 保存设置</button>
            <button class="mini" id="cdToggle" style="flex:1" onclick="cdToggle()">🚀 启用云端导演</button>
          </div>
          <div class="status" id="cdStatus" style="display:none"></div>
          <div class="hint">启用后「AI 写剪辑单」走云端模型，看片和渲染仍在本地；停用则回到本地 8B 导演（默认）。Key 只存服务器本地文件（权限 600），页面永远只显示掩码。</div>
        </div>
      </details>

      <details id="coverBox" style="margin-top:12px;border:1px solid #e5e5e5;border-radius:10px;padding:10px 14px">
        <summary style="cursor:pointer;font-weight:600;font-size:15px">🎁 包装（可选）——封面 · 片头片尾　<span id="coverState" style="font-weight:400;font-size:12px;color:#999">挑帧+压字（默认）</span></summary>
        <div style="margin-top:12px">
          <label style="display:flex;gap:8px;align-items:center;font-size:14px"><input type="checkbox" id="cvEnabled" checked> 渲染时自动生成封面</label>
          <label class="t" style="margin-top:10px">封面档位</label>
          <div class="seg">
            <button class="on" id="cv-pick" onclick="setCvMode('pick')">🎞️ 挑帧+压字（默认·零成本）</button>
            <button id="cv-ai" onclick="setCvMode('ai')">✨ AI 直出整图（高配）</button>
          </div>
          <div class="row" style="margin-top:10px">
            <div style="flex:1;min-width:180px">
              <label class="t">主标题</label>
              <input id="cvTitle" class="f" style="width:100%;box-sizing:border-box" placeholder="留空自动用成片标题">
            </div>
            <div style="flex:1;min-width:180px">
              <label class="t">副标题</label>
              <input id="cvSubtitle" class="f" style="width:100%;box-sizing:border-box" placeholder="可选，例：王家卫风格短片">
            </div>
          </div>
          <label class="t" style="margin-top:10px">平台尺寸</label>
          <div class="row">
            <label style="display:flex;gap:5px;align-items:center;font-size:14px"><input type="checkbox" id="cv-douyin" checked> 抖音 1080×1920</label>
            <label style="display:flex;gap:5px;align-items:center;font-size:14px"><input type="checkbox" id="cv-xhs" checked> 小红书 1242×1656</label>
            <label style="display:flex;gap:5px;align-items:center;font-size:14px"><input type="checkbox" id="cv-bilibili" checked> B站 1146×717</label>
            <label style="display:flex;gap:5px;align-items:center;font-size:14px"><input type="checkbox" id="cv-sph" checked> 视频号 1080×1260</label>
          </div>
          <div class="row" style="margin-top:12px">
            <button class="mini" style="flex:1" onclick="cvSave()">💾 保存封面设置</button>
          </div>
          <div style="border-top:1px dashed #ddd;margin:14px 0"></div>
          <label style="display:flex;gap:8px;align-items:center;font-size:14px"><input type="checkbox" id="ioIntroEnabled"> 生成片头（AI 动画标题卡 3-5 秒，随成片风格）</label>
          <div class="row" style="margin-top:10px">
            <div style="flex:1;min-width:180px">
              <label class="t">片头标题</label>
              <input id="ioIntroTitle" class="f" style="width:100%;box-sizing:border-box" maxlength="20" placeholder="留空自动用成片标题">
            </div>
            <div style="flex:1;min-width:120px">
              <label class="t">片头时长（秒）</label>
              <input id="ioIntroDur" class="f" type="number" min="3" max="5" step="0.5" value="4" style="width:100%;box-sizing:border-box">
            </div>
          </div>
          <label style="display:flex;gap:8px;align-items:center;font-size:14px;margin-top:12px"><input type="checkbox" id="ioOutroEnabled"> 生成片尾（slogan+出品信息 2-5 秒）</label>
          <div class="row" style="margin-top:10px">
            <div style="flex:1;min-width:180px">
              <label class="t">片尾文案</label>
              <input id="ioOutroText" class="f" style="width:100%;box-sizing:border-box" maxlength="40" placeholder="留空用风格默认片尾设计">
            </div>
            <div style="flex:1;min-width:120px">
              <label class="t">片尾时长（秒）</label>
              <input id="ioOutroDur" class="f" type="number" min="2" max="5" step="0.5" value="3" style="width:100%;box-sizing:border-box">
            </div>
          </div>
          <div class="row" style="margin-top:12px">
            <button class="mini" style="flex:1" onclick="ioSave()">💾 保存片头片尾设置</button>
          </div>
          <div style="border-top:1px dashed #ddd;margin:14px 0"></div>
          <label style="display:flex;gap:8px;align-items:center;font-size:14px"><input type="checkbox" id="pfEnabled"> 导出平台多版本（按平台画幅适配正片 + 归档平台封面）</label>
          <label class="t" style="margin-top:10px">导出平台（多选，可一键出所选平台全套）</label>
          <div class="row">
            <label style="display:flex;gap:5px;align-items:center;font-size:14px"><input type="checkbox" id="pf-douyin"> 抖音 1080×1920</label>
            <label style="display:flex;gap:5px;align-items:center;font-size:14px"><input type="checkbox" id="pf-xhs"> 小红书 1080×1440</label>
            <label style="display:flex;gap:5px;align-items:center;font-size:14px"><input type="checkbox" id="pf-bilibili"> B站 1920×1080</label>
            <label style="display:flex;gap:5px;align-items:center;font-size:14px"><input type="checkbox" id="pf-sph"> 视频号 1080×1920</label>
          </div>
          <div class="hint" style="margin-top:8px">竖版（抖音/视频号 9:16）与小红书（3:4）用「模糊底+原画幅居中」适配，B站 16:9 直缩；码率按平台规格（抖音/小红书 8-12Mbps、B站/视频号 6-8Mbps）。导出件在任务目录 platforms/<成片名>/。仅勾选平台不勾「导出平台多版本」时不出片；封面仍按上方「封面」区设置出图，导出时随选中平台一并归档。</div>
          <div class="row" style="margin-top:8px">
            <button class="mini" style="flex:1" onclick="pfSave()">💾 保存平台导出设置</button>
          </div>
          <details style="margin-top:12px;border:1px solid #e5e5e5;border-radius:10px;padding:10px 14px">
            <summary style="cursor:pointer;font-size:14px">🎨 贴纸 / 🔊 音效（高级 · JSON）</summary>
            <div class="hint" style="margin-top:8px">贴纸数组，每项 {image 贴纸图路径, grid 九宫格1-9, offset_x/y, start, end, scale 相对片高, opacity}，留空不启用。贴纸图由系统预生成自动填入——在「④ 剪辑风格」选好风格后，点下方「按当前风格填入默认配方」即可。</div>
            <textarea id="fxStickers" class="f" rows="6" style="width:100%;box-sizing:border-box" placeholder="留空不启用贴纸"></textarea>
            <div class="hint" style="margin-top:8px">音效数组，每项 {name 音效库名, start, volume, pitch 半音±6}，留空不启用。示例：[{"name":"whoosh_soft","start":3,"volume":0.6,"pitch":0}]</div>
            <textarea id="fxSfx" class="f" rows="6" style="width:100%;box-sizing:border-box" placeholder="留空不启用音效"></textarea>
            <div class="row" style="margin-top:8px">
              <button class="mini" style="flex:1" onclick="fxFillDefaults()">✨ 按当前风格填入默认配方</button>
              <button class="mini" style="flex:1" onclick="fxSave()">💾 保存贴纸/音效</button>
            </div>
          </details>
          <div class="hint">片头：Qwen-Image 生成标题卡底图 + H3 图生视频动画（每条约 1.5 分钟，占显卡）。片尾：风格化静态卡+淡入淡出（零成本，三风格各有专属设计）。开关关闭时不生成，已有剪辑单重渲也会按这里的设置补片头片尾。</div>
          <div class="hint">挑帧档：从成片里挑最清晰的一帧，按平台尺寸压标题（不额外占显卡）。AI 档：走本机 ComfyUI 用 Qwen-Image-2.1 直出整图（慢一些，显存不够自动回挑帧）。封面图在任务目录 covers/<成片名>/ 里。</div>
        </div>
      </details>

      <button class="go" id="edGo" onclick="editGo()">✂️ 开始剪辑</button>
      <div class="status" id="edStatus" style="display:none"></div>
      <div class="bar" id="edBar" style="display:none"><i style="width:0%"></i></div>
      <div class="player" id="edPlayer"></div>

      <div id="edlBox" style="display:none">
        <label class="t" style="margin-top:22px">📋 剪辑单（AI 的选片方案，可直接改，改完保存再重渲）</label>
        <div style="overflow-x:auto"><table class="edl" id="edlTable"></table></div>
        <div class="row" style="margin-top:14px">
          <button class="mini" style="flex:1;padding:13px;font-size:15px" onclick="edlSave()">💾 保存修改</button>
          <button class="mini" style="flex:1;padding:13px;font-size:15px;background:var(--ok)" onclick="edlRerender()">🎬 按修改重新渲染</button>
        </div>
        <div class="hint">说明：入点/出点是素材里的秒数；速度 0.5 = 慢放一倍；转场是每段开头的过渡效果。重渲大约需要 1~2 分钟。</div>
      </div>

      <label class="t" style="margin-top:22px">📁 剪辑作品（点击播放）</label>
      <div id="edRecent"></div>
    </div>
  </div>

  <div class="card list">
    <label class="t" style="margin-top:0">📁 最近的作品（点击播放）</label>
    <div id="recent"></div>
  </div>
</div>

<script>
let mode='t2v', ori='wide', q='quick', imgs=[], vids=[], auds=[], timer=null, t0=0;
function fixUrl(u){ return u.replace('127.0.0.1:8188', location.hostname+':8188'); }

function setMode(m){ mode=m;
  document.getElementById('tab-t2v').classList.toggle('on',m==='t2v');
  document.getElementById('tab-r2v').classList.toggle('on',m==='r2v');
  document.getElementById('tab-edit').classList.toggle('on',m==='edit');
  document.getElementById('h3Box').style.display = m==='edit' ? 'none' : '';
  document.getElementById('r2vBox').style.display = m==='r2v' ? '' : 'none';
  document.getElementById('editBox').style.display = m==='edit' ? '' : 'none';
  if(m==='edit'){ loadFolders(); loadEdRecent(); cdLoad(); cvLoad(); ioLoad(); fxLoad();pfLoad(); }
  const p=document.getElementById('ptLabel');
  p.textContent = m==='r2v' ? '② 视频内容（记得用 <Picture 1> / <Video 1> / <Audio 1> 点名参照物）' : '② 想要什么样的视频？（描述越具体，效果越好）';
}
function setOri(o){ ori=o;
  document.getElementById('or-wide').classList.toggle('on',o==='wide');
  document.getElementById('or-tall').classList.toggle('on',o==='tall'); }
function setQ(v){ q=v;
  document.getElementById('q-quick').classList.toggle('on',v==='quick');
  document.getElementById('q-final').classList.toggle('on',v==='final'); }

let pickKind='image';
function pick(kind){ pickKind=kind;
  const fp=document.getElementById('fp');
  fp.accept = kind==='image' ? 'image/*' : (kind==='video' ? 'video/*' : 'audio/*');
  fp.click();
}
async function doUpload(inp){
  for(const f of inp.files){
    const arr = pickKind==='image' ? imgs : (pickKind==='video' ? vids : auds);
    const maxN = pickKind==='image' ? 9 : 3;
    if(arr.length>=maxN){ alert('最多 '+maxN+' 个'); break; }
    const fd=new FormData(); fd.append('kind',pickKind); fd.append('file',f);
    setStatus('<span class="spinner"></span> 正在上传 '+f.name+' …');
    try{
      const r=await fetch('/api/upload',{method:'POST',body:fd}); const j=await r.json();
      if(j.ok){
        if(pickKind==='image'){ imgs.push({name:j.filename,url:URL.createObjectURL(f),alias:''}); drawThumbs(); }
        else if(pickKind==='video'){ vids.push({name:j.filename,has_audio:j.has_audio,orig:f.name}); drawChips(); }
        else { auds.push({name:j.filename,orig:f.name}); drawChips(); }
      } else alert(j.message||'上传失败');
    }catch(e){ alert('上传失败：'+e); }
    document.getElementById('status').style.display='none';
  }
  inp.value='';
}
function esc(s){ return String(s).replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/"/g,'&quot;'); }
function drawThumbs(){
  const box=document.getElementById('thumbs'); box.innerHTML='';
  document.getElementById('imgN').textContent=imgs.length+'/9';
  imgs.forEach((it,i)=>{
    const d=document.createElement('div'); d.className='th';
    d.innerHTML=`<img src="${it.url}"><span class="num">&lt;Picture ${i+1}&gt;</span><span class="rm" onclick="rmImg(${i})">✕</span><input class="alias" data-i="${i}" value="${esc(it.alias||'')}" placeholder="别名，选填" maxlength="12">`;
    box.appendChild(d);
  });
  box.querySelectorAll('input.alias').forEach(inp=>{
    inp.oninput=()=>{ imgs[+inp.dataset.i].alias=inp.value.trim(); markDupAlias(); };
  });
  markDupAlias();
}
function markDupAlias(){
  const cnt={};
  imgs.forEach(it=>{ const a=(it.alias||'').trim(); if(a) cnt[a]=(cnt[a]||0)+1; });
  document.querySelectorAll('.th input.alias').forEach(inp=>{
    const a=(imgs[+inp.dataset.i].alias||'').trim();
    inp.classList.toggle('dup', !!(a && cnt[a]>1));
  });
}
function rmImg(i){ imgs.splice(i,1); drawThumbs(); }
function drawChips(){
  document.getElementById('vidN').textContent=vids.length+'/3';
  document.getElementById('audN').textContent=auds.length+'/3';
  // 音频编号与后端装配一致：视频自带配乐先占号（按视频顺序），再轮到手动音频
  let bgm=0; const bgmNo=[];
  vids.forEach(v=>{ bgmNo.push(v.has_audio ? ++bgm : 0); });
  const vb=document.getElementById('vids'); vb.innerHTML='';
  vids.forEach((v,i)=>{
    const d=document.createElement('div'); d.className='chip';
    d.title=v.orig+(v.has_audio?`（自带配乐占 <Audio ${bgmNo[i]}>）`:'（无配乐）');
    d.innerHTML=`<span class="num">&lt;Video ${i+1}&gt;</span>🎬 ${esc(v.orig)}${v.has_audio?`<span class="bgm">🎵 配乐=&lt;Audio ${bgmNo[i]}&gt;</span>`:''}<b onclick="rmVid(${i})"> ✕</b>`;
    vb.appendChild(d);
  });
  const ab=document.getElementById('auds'); ab.innerHTML='';
  auds.forEach((a,j)=>{
    const d=document.createElement('div'); d.className='chip';
    d.title=a.orig;
    d.innerHTML=`<span class="num">&lt;Audio ${bgm+j+1}&gt;</span>🎵 ${esc(a.orig)}<b onclick="rmAud(${j})"> ✕</b>`;
    ab.appendChild(d);
  });
}
function rmVid(i){ vids.splice(i,1); drawChips(); }
function rmAud(i){ auds.splice(i,1); drawChips(); }

function setStatus(html,err){ const s=document.getElementById('status');
  s.style.display='block'; s.className='status'+(err?' err':''); s.innerHTML=html; }

function applyAliases(text){
  const pairs=imgs.map((it,i)=>({a:(it.alias||'').trim(),n:i+1})).filter(p=>p.a);
  pairs.sort((x,y)=>y.a.length-x.a.length);   // 长别名先替换，避免「小明」被「小明明」子串误伤
  pairs.forEach(p=>{ text=text.split(p.a).join('<Picture '+p.n+'>'); });
  return text;
}
async function generate(){
  let prompt=document.getElementById('prompt').value.trim();
  if(!prompt){ setStatus('请先填写画面描述',true); return; }
  if(mode==='r2v'){
    if(!imgs.length&&!vids.length&&!auds.length){ setStatus('人物参考模式需要先上传至少一张照片、一段视频或一段音频',true); return; }
    const cnt={}; imgs.forEach(it=>{const a=(it.alias||'').trim(); if(a)cnt[a]=(cnt[a]||0)+1;});
    const dups=Object.keys(cnt).filter(k=>cnt[k]>1);
    if(dups.length){ setStatus('照片别名重复：'+dups.join('、')+'——重复的别名没法确定指向哪张照片，请先改名',true); return; }
    prompt=applyAliases(prompt);
  }
  const btn=document.getElementById('go'); btn.disabled=true;
  const est = q==='quick' ? '约 1~3 分钟' : '约 4~10 分钟（慢工出细活，别关页面）';
  setStatus('<span class="spinner"></span> 正在排队生成…'+est); t0=Date.now();
  try{
    const r=await fetch('/api/generate',{method:'POST',headers:{'Content-Type':'application/json'},
      body:JSON.stringify({mode,prompt,seconds:+document.getElementById('sec').value,quality:q,orientation:ori,images:imgs.map(x=>x.name),videos:vids.map(v=>({name:v.name,has_audio:v.has_audio})),audios:auds.map(a=>a.name)})});
    const j=await r.json();
    if(!j.ok){ setStatus(j.message||'提交失败',true); btn.disabled=false; return; }
    poll(j.job_id);
  }catch(e){ setStatus('网络出错：'+e,true); btn.disabled=false; }
}
function poll(id){
  timer=setInterval(async()=>{
    try{
      const r=await fetch('/api/status/'+id); const j=await r.json();
      if(!j.done){ const el=Math.floor((Date.now()-t0)/1000);
        setStatus(`<span class="spinner"></span> 正在生成中…已等待 ${Math.floor(el/60)} 分 ${el%60} 秒（耐心等一下）`); return; }
      clearInterval(timer); document.getElementById('go').disabled=false;
      if(j.ok){
        setStatus('✅ 出片完成！可直接播放或下载保存。');
        document.getElementById('player').innerHTML=
          `<video controls autoplay src="${fixUrl(j.url)}"></video><br><a class="dl" href="${j.download}" download>⬇️ 下载这条视频</a>`;
        loadRecent();
      } else setStatus(j.message||'生成失败',true);
    }catch(e){}
  },3000);
}
async function loadRecent(){
  try{
    const r=await fetch('/api/recent'); const j=await r.json();
    const box=document.getElementById('recent');
    if(!j.ok||!j.items.length){ box.innerHTML='<div class="hint">还没有作品，生成的视频会出现在这里。</div>'; return; }
    box.innerHTML='';
    j.items.forEach(it=>{
      const d=document.createElement('div'); d.className='it';
      d.innerHTML=`<span class="n">${it.name}</span><span class="t">${it.time} · 点击播放</span>`;
      d.onclick=()=>{ document.getElementById('player').innerHTML=
        `<video controls autoplay src="${fixUrl(it.url)}"></video><br><a class="dl" href="${it.download}" download>⬇️ 下载这条视频</a>`;
        document.getElementById('player').scrollIntoView({behavior:'smooth'}); };
      box.appendChild(d);
    });
  }catch(e){}
}
loadRecent();

/* ================= ✂️ AI 剪辑 ================= */
let eStyle='wong_kar_wai', eJob=null, eTimer=null, eEdl=null, eRerendering=false;
const XF_LIST=['fade','fadeblack','fadewhite','fadegrays','distance','wipeleft','wiperight','wipeup','wipedown','wipetl','wipetr','wipebl','wipebr','slideleft','slideright','slideup','slidedown','smoothleft','smoothright','smoothup','smoothdown','circlecrop','rectcrop','radial','circleopen','circleclose','vertopen','vertclose','horzopen','horzclose','dissolve','pixelize','diagtl','diagtr','diagbl','diagbr','hlslice','hrslice','vuslice','vdslice','hblur','squeezeh','squeezev','zoomin','fadefast','fadeslow'];
const PHASE_TXT={queue:'排队等显卡',index:'索引素材',plan:'AI 写剪辑单',render:'渲染成片',done:'完成',redone:'重渲完成',error:'失败'};

function setEStyle(v){ eStyle=v;
  ['wong_kar_wai','nature_doc','shaw'].forEach(k=>
    document.getElementById('es-'+k).classList.toggle('on',k===v)); }

function setEdStatus(html,err,bar){ const s=document.getElementById('edStatus');
  s.style.display='block'; s.className='status'+(err?' err':''); s.innerHTML=html;
  document.getElementById('edBar').style.display=bar===false?'none':'block'; }

/* ---------- ☁️ 云端导演 ---------- */
function cdMsg(ok,txt){ const s=document.getElementById('cdStatus');
  s.style.display='block'; s.className='status'+(ok?'':' err');
  s.textContent=(ok?'✅ ':'❌ ')+txt; }
function cdReq(action,body){ return fetch('/api/edit/'+action,{
    method:'POST',headers:{'Content-Type':'application/json'},
    body:JSON.stringify(body||{})}).then(r=>r.json()); }
function cdBody(){ return { base_url:document.getElementById('cdUrl').value.trim(),
  api_key:document.getElementById('cdKey').value.trim(),
  model:document.getElementById('cdModel').value.trim() }; }
async function cdLoad(){
  try{ const r=await fetch('/api/edit/cloud-config'); const j=await r.json();
    document.getElementById('cdUrl').value=j.base_url||'';
    document.getElementById('cdModel').value=j.model||'';
    document.getElementById('cdKey').value='';
    document.getElementById('cdKey').placeholder=j.api_key_masked||'未设置（保存后这里只显示掩码）';
    cdPaintToggle(!!j.enabled);
  }catch(e){ cdPaintToggle(false); }
}
function cdPaintToggle(on){ const b=document.getElementById('cdToggle');
  b.textContent=on?'⏹ 停用云端导演':'🚀 启用云端导演';
  b.style.background=on?'#fde8e8':'';
  b.style.borderColor=on?'#e05252':'';
  b.style.color=on?'#c0392b':'';
  const st=document.getElementById('cloudState');
  const m=document.getElementById('cdModel').value.trim();
  st.textContent=on?('已启用 '+(m||'（未填模型 ID）')):'本地默认 8B 导演';
  st.style.color=on?'#1a7f37':'#999'; }
/* 后端 reason → 用户能看懂的报错文案（UI 顾问定稿） */
function cdErrText(j){
  const url=j.url||document.getElementById('cdUrl').value.trim();
  const model=j.model||document.getElementById('cdModel').value.trim();
  if(j.reason==='conn') return '连不上 '+url+'（请检查地址能否访问）';
  if(j.reason==='auth') return 'API Key 无效或未填写（请检查 Key）';
  if(j.reason==='notfound') return '模型 '+model+' 不存在（请检查模型名）';
  if(j.reason==='format') return '云端返回非预期格式，请重试或检查服务状态';
  return j.message||'连接失败'; }
async function cdSave(enabled){
  const d=cdBody();
  if(enabled===true && (!d.base_url||!d.model)){ cdMsg(0,'请先填 API 地址和模型 ID（可以先保存，再启用）'); return; }
  try{ const j=await cdReq('cloud-config',{...d,enabled:enabled});
    if(j.ok){ cdMsg(1,j.msg||'已保存'); document.getElementById('cdKey').value='';
      document.getElementById('cdKey').placeholder=j.api_key_masked||'未设置';
      if(enabled!==null&&enabled!==undefined) cdPaintToggle(enabled); }
    else cdMsg(0,j.message||'保存失败');
  }catch(e){ cdMsg(0,'保存失败：网络异常'); }
}
async function cdToggle(){ let on;
  try{ const r=await fetch('/api/edit/cloud-config'); on=(await r.json()).enabled; }catch(e){}
  cdSave(!on); }
async function cdModels(){
  const d=cdBody(); if(!d.base_url){ cdMsg(0,'请先填 API 地址'); return; }
  cdMsg(1,'正在读取模型列表…');
  try{ const j=await cdReq('cloud-models',d);
    if(!j.ok){ cdMsg(0,cdErrText(j)); return; }
    const ids=j.models||[]; if(!ids.length){ cdMsg(0,'该端点没有返回任何模型'); return; }
    const sel=document.getElementById('cdModelSel');
    sel.innerHTML='';
    ids.forEach(id=>{ const o=document.createElement('option'); o.value=o.textContent=id; sel.appendChild(o); });
    sel.style.display='block';
    const cur=document.getElementById('cdModel').value.trim();
    if(ids.includes(cur)) sel.value=cur;
    else document.getElementById('cdModel').value=ids[0];
    cdMsg(1,'读取到 '+ids.length+' 个模型，请在下拉框中选择');
  }catch(e){ cdMsg(0,'读取失败：网络异常'); }
}
async function cdTest(){
  const d=cdBody(); if(!d.base_url||!d.model){ cdMsg(0,'请先填 API 地址和模型 ID'); return; }
  cdMsg(1,'正在测试连通性…');
  try{ const j=await cdReq('cloud-test',d);
    if(j.ok){
      let txt='连上了（当前：'+(j.model||d.model)+'）';
      if(j.n_models>=0) txt='连上了，识别到 '+j.n_models+' 个模型（当前：'+(j.model||d.model)+'）';
      cdMsg(1,txt);
    }
    else cdMsg(0,cdErrText(j));
  }catch(e){ cdMsg(0,'测试失败：网络异常'); }
}

let cvMode='pick';
function setCvMode(m){cvMode=m;
  document.getElementById('cv-pick').classList.toggle('on',m==='pick');
  document.getElementById('cv-ai').classList.toggle('on',m==='ai');}
function cvPaint(on){const st=document.getElementById('coverState');
  st.textContent=on?(cvMode==='ai'?'AI 直出整图':'挑帧+压字（默认）'):'已关闭';
  st.style.color=on?'#1a7f37':'#999';}
async function cvLoad(){
  try{ const r=await fetch('/api/edit/cover-config'); const j=await r.json(); const c=j.cfg||{};
    setCvMode(c.mode||'pick');
    document.getElementById('cvEnabled').checked=c.enabled!==false;
    document.getElementById('cvTitle').value=c.title||'';
    document.getElementById('cvSubtitle').value=c.subtitle||'';
    ['douyin','xhs','bilibili','sph'].forEach(pf=>{const el=document.getElementById('cv-'+pf); if(el) el.checked=(c.platforms||[]).includes(pf);});
    cvPaint(c.enabled!==false);
  }catch(e){}
}
async function cvSave(){
  const platforms=['douyin','xhs','bilibili','sph'].filter(pf=>document.getElementById('cv-'+pf).checked);
  if(!platforms.length){alert('封面至少要选一个平台（或取消勾选「自动生成封面」）');return;}
  const body={enabled:document.getElementById('cvEnabled').checked,mode:cvMode,
    title:document.getElementById('cvTitle').value.trim(),
    subtitle:document.getElementById('cvSubtitle').value.trim(),platforms};
  try{ const r=await fetch('/api/edit/cover-config',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});
    const j=await r.json(); if(j.ok){cvPaint(body.enabled);alert('封面设置已保存');}else alert(j.message||'保存失败');
  }catch(e){alert('保存失败：网络异常');}
}

async function fxLoad(){
  try{ const r=await fetch('/api/edit/fx-config'); const j=await r.json(); const c=j.cfg||{};
    document.getElementById('fxStickers').value=(c.stickers&&c.stickers.length)?JSON.stringify(c.stickers,null,1):'';
    document.getElementById('fxSfx').value=(c.sfx&&c.sfx.length)?JSON.stringify(c.sfx,null,1):'';
  }catch(e){}
}
async function fxSave(){
  try{ const body={stickers:document.getElementById('fxStickers').value,sfx:document.getElementById('fxSfx').value};
    const r=await fetch('/api/edit/fx-config',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});
    const j=await r.json(); if(j.ok){alert('贴纸/音效设置已保存');}else alert(j.message||'保存失败');
  }catch(e){alert('保存失败：网络异常');}
}
async function fxFillDefaults(){
  try{ const r=await fetch('/api/edit/fx-defaults?style='+encodeURIComponent(eStyle)); const j=await r.json();
    if(!j.ok){alert(j.message||'读取默认配方失败');return;}
    document.getElementById('fxStickers').value=JSON.stringify(j.cfg.stickers,null,1);
    document.getElementById('fxSfx').value=JSON.stringify(j.cfg.sfx,null,1);
    alert('已填入 '+j.style+' 默认配方，点「保存贴纸/音效」生效');
  }catch(e){alert('读取默认配方失败：网络异常');}
}
async function pfLoad(){
  try{ const r=await fetch('/api/edit/platforms-config'); const j=await r.json(); const c=j.cfg||{};
    document.getElementById('pfEnabled').checked=c.enabled===true;
    ['douyin','xhs','bilibili','sph'].forEach(pf=>{const el=document.getElementById('pf-'+pf); if(el) el.checked=(c.platforms||[]).includes(pf);});
  }catch(e){}
}
async function pfSave(){
  const platforms=['douyin','xhs','bilibili','sph'].filter(pf=>document.getElementById('pf-'+pf).checked);
  const enabled=document.getElementById('pfEnabled').checked;
  if(enabled&&!platforms.length){alert('启用平台导出时至少选一个平台');return;}
  try{ const r=await fetch('/api/edit/platforms-config',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({enabled,platforms})});
    const j=await r.json(); if(j.ok){alert('平台导出设置已保存');}else alert(j.message||'保存失败');
  }catch(e){alert('保存失败：网络异常');}
}
async function loadCovers(job){
  try{ const r=await fetch('/api/edit/covers/'+job); const j=await r.json();
    const host=document.getElementById('edPlayer');
    const old=document.getElementById('cvThumbs'); if(old) old.remove();
    if(!j.ok||!j.items.length) return;
    const d=document.createElement('div'); d.id='cvThumbs';
    d.style.cssText='display:flex;gap:8px;flex-wrap:wrap;margin-top:10px';
    j.items.forEach(it=>{
      const im=document.createElement('img');
      im.src='/api/edit/cover-img/'+job+'?rel='+encodeURIComponent(it.rel);
      im.title=it.name; im.style.cssText='max-width:150px;max-height:110px;border-radius:8px;border:1px solid #e5e5e5';
      d.appendChild(im);
    });
    host.appendChild(d);
  }catch(e){}
}
async function ioLoad(){
  try{ const r=await fetch('/api/edit/intro-config'); const j=await r.json(); const c=j.cfg||{};
    document.getElementById('ioIntroEnabled').checked=(c.intro||{}).enabled===true;
    document.getElementById('ioIntroTitle').value=(c.intro||{}).title||'';
    document.getElementById('ioIntroDur').value=(c.intro||{}).duration||4;
    document.getElementById('ioOutroEnabled').checked=(c.outro||{}).enabled===true;
    document.getElementById('ioOutroText').value=(c.outro||{}).text||'';
    document.getElementById('ioOutroDur').value=(c.outro||{}).duration||3;
  }catch(e){}
}
async function ioSave(){
  const idur=parseFloat(document.getElementById('ioIntroDur').value);
  const odur=parseFloat(document.getElementById('ioOutroDur').value);
  if(isNaN(idur)||idur<3||idur>5){alert('片头时长须在 3-5 秒');return;}
  if(isNaN(odur)||odur<2||odur>5){alert('片尾时长须在 2-5 秒');return;}
  const body={intro_enabled:document.getElementById('ioIntroEnabled').checked,
    intro_title:document.getElementById('ioIntroTitle').value.trim(),
    intro_duration:idur,
    outro_enabled:document.getElementById('ioOutroEnabled').checked,
    outro_text:document.getElementById('ioOutroText').value.trim(),
    outro_duration:odur};
  try{ const r=await fetch('/api/edit/intro-config',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});
    const j=await r.json(); if(j.ok){alert('片头片尾设置已保存');}else alert(j.message||'保存失败');
  }catch(e){alert('保存失败：网络异常');}
}

async function loadFolders(){
  try{
    const r=await fetch('/api/edit/folders'); const j=await r.json();
    const sel=document.getElementById('edFolder'), hint=document.getElementById('edFolderHint');
    sel.innerHTML='';
    if(!j.ok||!j.items.length){ hint.textContent=j.hint||j.message||'还没有素材'; return; }
    j.items.forEach(it=>{
      const o=document.createElement('option'); o.value=it.name;
      o.textContent=`📁 ${it.name}（${it.videos} 个视频${it.indexed?' · 已索引':''}）`;
      sel.appendChild(o);
    });
    hint.textContent='提示：第一次剪辑某个素材夹时，AI 会先“看懂”每一段素材（约几分钟），之后就会直接复用。';
  }catch(e){ document.getElementById('edFolderHint').textContent='素材夹加载失败：'+e; }
}

async function editGo(){
  const folder=document.getElementById('edFolder').value;
  if(!folder){ setEdStatus('请先选择素材夹（没有的话先把视频放进配置的素材目录）',true,false); return; }
  const prompt=document.getElementById('edPrompt').value.trim();
  if(!prompt){ setEdStatus('请先用大白话写一下想要什么样的片子',true,false); return; }
  const btn=document.getElementById('edGo'); btn.disabled=true;
  setEdStatus('<span class="spinner"></span> 正在提交剪辑任务…');
  try{
    const r=await fetch('/api/edit/start',{method:'POST',headers:{'Content-Type':'application/json'},
      body:JSON.stringify({folder,prompt,target:+document.getElementById('edSec').value,style:eStyle})});
    const j=await r.json();
    if(!j.ok){ setEdStatus(j.message||'提交失败',true,false); btn.disabled=false; return; }
    eJob=j.job_id;
    setEdStatus('<span class="spinner"></span> ⏳ 提交完成，正在准备开始…（第一次剪辑这个素材夹时，AI 要先「看懂」每段素材，约几分钟；已经索引过就很快）');
    pollEdit();
  }catch(e){ setEdStatus('网络出错：'+e,true,false); btn.disabled=false; }
}
function pollEdit(){
  clearInterval(eTimer);
  eTimer=setInterval(async()=>{
    try{
      const r=await fetch('/api/edit/progress/'+eJob); const j=await r.json();
      if(!j.ok&&!j.done){ return; }
      const ph=PHASE_TXT[j.phase]||j.phase;
      document.querySelector('#edBar i').style.width=(j.pct||0)+'%';
      setEdStatus(`<span class="spinner"></span> ${ph} · ${j.message||''}`);
      if(!j.done) return;
      clearInterval(eTimer); document.getElementById('edGo').disabled=false;
      const bn=document.getElementById('edBanner');
      if(j.phase==='error'){ setEdStatus('❌ '+j.message,true,false); bn.style.display='none'; return; }
      setEdStatus('✅ '+(j.message||'剪辑完成'));
      if(eRerendering){ eRerendering=false; bn.style.display='none'; }
      if(j.result){
        document.getElementById('edPlayer').innerHTML=
          `<video controls autoplay src="${j.result.download}"></video><br><a class="dl" href="${j.result.download}" download>⬇️ 下载这条成片</a>`;
        loadEdl(); loadEdRecent(); loadCovers(eJob);
      }
    }catch(e){}
  },2000);
}
async function loadEdl(){
  try{
    const r=await fetch('/api/edit/edl/'+eJob); const j=await r.json();
    if(!j.ok) return;
    eEdl=j.edl;
    const box=document.getElementById('edlBox'), tb=document.getElementById('edlTable');
    box.style.display='';
    tb.innerHTML='<tr><th>#</th><th>素材</th><th>入点(秒)</th><th>出点(秒)</th><th>速度</th><th>开头转场</th></tr>';
    j.edl.timeline.forEach((c,i)=>{
      const src=(c.src||'').split('/').pop();
      const tr=document.createElement('tr');
      tr.innerHTML=`<td>${i+1}</td><td title="${c.src}">${src}</td>`+
        `<td><input id="ei-${i}" type="number" step="0.1" value="${c.in}"></td>`+
        `<td><input id="eo-${i}" type="number" step="0.1" value="${c.out}"></td>`+
        `<td><input id="es-${i}" type="number" step="0.05" min="0.25" max="3" value="${c.speed}"></td>`+
        `<td><select id="et-${i}">${XF_LIST.map(x=>`<option value="${x}"${((c.transition_in||{}).type===x)?' selected':''}>${x}</option>`).join('')}</select></td>`;
      tb.appendChild(tr);
    });
    box.scrollIntoView({behavior:'smooth',block:'nearest'});
  }catch(e){}
}
async function edlSave(){
  if(!eEdl) return;
  eEdl.timeline.forEach((c,i)=>{
    c.in=+document.getElementById('ei-'+i).value;
    c.out=+document.getElementById('eo-'+i).value;
    c.speed=+document.getElementById('es-'+i).value;
    const t=document.getElementById('et-'+i).value;
    if(t) c.transition_in=Object.assign({},c.transition_in,{type:t,duration:(c.transition_in||{}).duration||0.5});
  });
  try{
    const r=await fetch('/api/edit/edl/'+eJob,{method:'POST',headers:{'Content-Type':'application/json'},
      body:JSON.stringify(eEdl)});
    const j=await r.json();
    setEdStatus(j.ok?'💾 剪辑单修改已保存，点「按修改重新渲染」出新片。':'❌ '+(j.message||'保存失败'),!j.ok,false);
  }catch(e){ setEdStatus('网络出错：'+e,true,false); }
}
async function edlRerender(){
  try{
    const r=await fetch('/api/edit/rerender/'+eJob,{method:'POST'});
    const j=await r.json();
    if(!j.ok){ setEdStatus('❌ '+(j.message||'重渲失败'),true,false); return; }
    const bn=document.getElementById('edBanner');
    bn.innerHTML='🔄 正在按你的修改重新渲染（约 1~2 分钟），渲染完成这里会消失，成片会出现在下方播放器…';
    bn.style.display='block';
    eRerendering=true; pollEdit();
  }catch(e){ setEdStatus('网络出错：'+e,true,false); }
}
async function loadEdRecent(){
  try{
    const r=await fetch('/api/edit/recent'); const j=await r.json();
    const box=document.getElementById('edRecent');
    if(!j.ok||!j.items.length){ box.innerHTML='<div class="hint">还没有剪辑作品，剪好的片子会出现在这里。</div>'; return; }
    box.innerHTML='';
    j.items.forEach(it=>{
      const d=document.createElement('div'); d.className='it';
      d.innerHTML=`<span class="n">${it.name}</span><span class="t">${it.time} · 点击播放</span>`;
      d.onclick=()=>{
        document.getElementById('edPlayer').innerHTML=
          `<video controls autoplay src="${it.url}"></video><br><a class="dl" href="${it.url}" download>⬇️ 下载这条成片</a>`;
        document.getElementById('edPlayer').scrollIntoView({behavior:'smooth'}); };
      box.appendChild(d);
    });
  }catch(e){}
}
</script>
</body>
</html>"""


@app.get("/", response_class=HTMLResponse)
def index():
    spa = _STATIC_DIR / "index.html"
    if spa.is_file():
        return HTMLResponse(spa.read_text(encoding="utf-8"))
    return HTMLResponse("前端资源未就绪", status_code=200)


@app.get("/classic", response_class=HTMLResponse)
def classic():
    return HTMLResponse(PAGE)
