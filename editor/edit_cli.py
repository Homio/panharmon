#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""AI 自动剪辑 · 阶段1：素材索引管线（edit_cli.py）

用法:
  edit_cli.py index <folder> [--mode scdet|fast] [--threshold 15] [--fast-interval 60]
                [--max-seg-len 300] [--min-seg-len 2] [--frames 8] [--no-vlm]
                [--limit-segs N] [--out out.json] [--cache-dir DIR]
  edit_cli.py cuts <file> [--probe-threshold 8] [--gt gt.json] [--key A]
                [--tiers 10,15,20] [--save cuts.json]

index 流程：扫描文件夹（按 mtime,name 排序）→ ffprobe 元数据 →
  scdet 场景粗切（或快速模式等间隔）→ 段内等间隔抽帧（降采样 448px）→
  Qwen3-VL-8B 段级理解（摘要/标签/精彩点/画质）→ 合并 timeline.json。
缓存：按 sha256(路径|大小|mtime|模式参数|prompt版本) 逐文件缓存，二次运行秒级。
"""
import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import datetime
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent   # editor/（脚本所在目录）
ROOT = BASE_DIR.parent                        # 项目根（editor/ 的上一级）

# 接入路径配置后端：脚本直接运行时把项目根放进 sys.path 后再 import wb。
sys.path.insert(0, str(ROOT))
from wb import config as wb_config

_RESOLVED = wb_config.resolve()

VIDEO_EXTS = {".mp4", ".mov", ".mkv", ".webm", ".m4v", ".avi", ".mts", ".m2ts", ".mpg", ".mpeg"}
MODEL_PATH = _RESOLVED["vlm_model_dir"]              # VLM 理解模型目录；未配置为 None
DEFAULT_CACHE = _RESOLVED["cache_root"]              # 剪辑缓存根目录（派生自产物目录）；未配置为 None
PIPER_VOICE = _RESOLVED["piper_voice"]               # Piper 语音包文件；未配置为 None
PROMPT_VERSION = "v1"  # VLM 提示词版本，进指纹

SEG_PROMPT = (
    "你在分析一段运动相机录像中的一个小片段（片段长 {dur:.0f} 秒）。"
    "下面按时间顺序等间隔抽取了 {n} 帧。只输出一个 JSON 对象，不要 markdown 代码块，字段：\n"
    '- "summary": 一句话描述片段内容（中文）\n'
    '- "tags": 3-6 个短标签（中文，如 ["运动","户外","第一人称"]）\n'
    '- "highlights": 最多 3 项，每项 {{"t": 距片段开头的秒数, "score": 0-10 视觉精彩度,'
    ' "why": 简短原因}}；没有值得注意的画面就给空数组\n'
    '- "av_quality": {{"stable": true/false 画面是否稳定, "exposure": "ok"|"dark"|"bright",'
    ' "note": 一句话}}\n'
    "只输出 JSON。"
)


def sh(cmd, timeout=120):
    return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)


# ---------------- 元数据 / 指纹 ----------------

def _fps(vstream):
    s = vstream.get("avg_frame_rate") or "0/1"
    try:
        n, d = s.split("/")
        return round(float(n) / float(d), 3) if float(d) else 0.0
    except Exception:
        return 0.0


def ffprobe_meta(path: Path):
    r = sh(["ffprobe", "-v", "error", "-print_format", "json",
            "-show_format", "-show_streams", str(path)])
    if r.returncode != 0:
        raise RuntimeError(f"ffprobe 失败: {path} {r.stderr[:200]}")
    d = json.loads(r.stdout)
    v = next((s for s in d.get("streams", []) if s.get("codec_type") == "video"), None)
    a = next((s for s in d.get("streams", []) if s.get("codec_type") == "audio"), None)
    fmt = d.get("format", {})
    st = path.stat()
    return {
        "duration": float(fmt.get("duration", 0) or 0),
        "width": int(v["width"]) if v else 0,
        "height": int(v["height"]) if v else 0,
        "fps": _fps(v or {}),
        "has_audio": a is not None,
        "mtime": st.st_mtime,
        "size": st.st_size,
    }


def fingerprint(path: Path, mode, threshold, frames):
    st = path.stat()
    raw = "|".join(str(x) for x in (
        path.resolve(), st.st_size, st.st_mtime_ns,
        mode, threshold, frames, PROMPT_VERSION))
    return hashlib.sha256(raw.encode()).hexdigest()[:24]

# ---------------- 切分 ----------------

SCD_PAT = re.compile(r"lavfi\.scd\.score:\s*([\d.]+),\s*lavfi\.scd\.time:\s*([\d.]+)")


def scdet_cuts(path: Path, probe_threshold=8.0, tag=""):
    """跑一次低阈值 scdet，返回 [(score, time)]。一次遍历，三档阈值后置过滤。"""
    cmd = ["ffmpeg", "-hide_banner", "-nostats", "-i", str(path),
           "-vf", f"scdet=threshold={probe_threshold}", "-an", "-f", "null", "-"]
    proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL,
                            stderr=subprocess.PIPE, text=True, bufsize=1)
    cuts = []
    for line in proc.stderr:
        m = SCD_PAT.search(line)
        if m:
            cuts.append((float(m.group(1)), float(m.group(2))))
    proc.wait()
    print(f"[scdet{tag}] {path.name}: {len(cuts)} 个原始切点 (probe>={probe_threshold})", flush=True)
    return cuts


def build_segments(duration, cuts, min_len=2.0, max_len=300.0):
    """cuts: [(score, time)] → 段列表 [(a,b)]；强制最小段长 / 最大段长（超长均分）。"""
    times = sorted(t for _, t in cuts if min_len <= t <= duration - min_len)
    # 去掉离上一个保留点太近的切点
    kept, last = [], 0.0
    for t in times:
        if t - last >= min_len:
            kept.append(t)
            last = t
    bounds = [0.0] + kept + [duration]
    segs = []
    for a, b in zip(bounds[:-1], bounds[1:]):
        if b - a <= 0.05:
            continue
        n = 1
        while (b - a) / n > max_len:
            n += 1
        for k in range(n):
            segs.append((a + (b - a) * k / n, a + (b - a) * (k + 1) / n))
    return segs


def fast_segments(duration, interval=60.0):
    segs, t = [], 0.0
    while t < duration:
        segs.append((t, min(t + interval, duration)))
        t += interval
    return segs

# ---------------- 抽帧 ----------------

def extract_frames(path: Path, seg_in, seg_out, n, tmpdir: Path, tag):
    dur = seg_out - seg_in
    files = []
    for i in range(n):
        t = seg_in + dur * (i + 0.5) / n
        f = tmpdir / f"{tag}_{i}.jpg"
        r = sh(["ffmpeg", "-y", "-v", "error", "-ss", f"{t:.3f}", "-i", str(path),
                "-frames:v", "1", "-vf", "scale=448:-2", "-q:v", "4", str(f)], timeout=60)
        if r.returncode == 0 and f.exists() and f.stat().st_size > 0:
            files.append(str(f))
    return files

# ---------------- VLM ----------------

class VLM:
    def __init__(self):
        import torch
        from transformers import AutoProcessor, AutoModelForImageTextToText
        self.torch = torch
        t0 = time.time()
        self.proc = AutoProcessor.from_pretrained(MODEL_PATH)
        self.model = AutoModelForImageTextToText.from_pretrained(
            MODEL_PATH, dtype=torch.bfloat16, device_map="cuda:0",
            attn_implementation="sdpa")
        self.model.eval()
        print(f"[vlm] 模型加载 {time.time()-t0:.1f}s", flush=True)

    def _gen(self, frame_files, prompt):
        msgs = [{"role": "user", "content":
                 [{"type": "image", "image": f} for f in frame_files] +
                 [{"type": "text", "text": prompt}]}]
        text = self.proc.apply_chat_template(msgs, tokenize=False,
                                             add_generation_prompt=True)
        inputs = self.proc(text=[text], images=list(frame_files),
                           return_tensors="pt").to("cuda:0")
        with self.torch.no_grad():
            gen = self.model.generate(**inputs, max_new_tokens=280, do_sample=False)
        return self.proc.decode(gen[0][inputs.input_ids.shape[1]:],
                                skip_special_tokens=True)

    def understand(self, frame_files, dur):
        prompt = SEG_PROMPT.format(dur=dur, n=len(frame_files))
        out = self._gen(frame_files, prompt)
        for attempt in range(2):  # 解析失败重试一次（换更硬的指令）
            obj = _parse_json(out)
            if obj is not None and isinstance(obj, dict) and "summary" in obj:
                return obj
            out = self._gen(frame_files,
                            prompt + "\n上次输出无法解析，请严格只输出合法 JSON 对象。")
        return {"summary": out[:200], "tags": [], "highlights": [],
                "av_quality": {"stable": None, "exposure": "unknown", "note": "解析失败"},
                "_raw": True}

    def chat(self, prompt, max_new_tokens=2600):
        """纯文本对话（无图），供 EDL 生成器复用同一本地模型。"""
        msgs = [{"role": "user", "content": [{"type": "text", "text": prompt}]}]
        text = self.proc.apply_chat_template(msgs, tokenize=False,
                                             add_generation_prompt=True)
        inputs = self.proc(text=[text], return_tensors="pt").to("cuda:0")
        with self.torch.no_grad():
            gen = self.model.generate(**inputs, max_new_tokens=max_new_tokens,
                                      do_sample=False)
        return self.proc.decode(gen[0][inputs.input_ids.shape[1]:],
                                skip_special_tokens=True)


class CloudLLM:
    """云端导演：OpenAI 兼容接口（DeepSeek / Kimi / Qwen 等都提供）。
    与 VLM.chat 同签名，供 cmd_auto 的 EDL 生成循环复用——
    pydantic 校验、越界钳制、坏 JSON 重试修复对云端输出一视同仁。"""

    def __init__(self, cfg):
        # cfg: {base_url, api_key, model}；key 只进请求头，不进任何日志
        self.base = cfg["base_url"].rstrip("/")
        self.key = cfg.get("api_key", "")
        self.model = cfg["model"]
        self.timeout = int(cfg.get("timeout", 120))

    def _err_cn(self, code, body):
        """HTTP 错误 → 中文友好原因（不含堆栈、不含 key）。"""
        if code == 401:
            return "API Key 无效或未授权（401）"
        if code == 404:
            return "模型不存在或接口路径不对（404）"
        if code == 429:
            return "请求太频繁或额度不足（429）"
        if code >= 500:
            return f"云端服务异常（HTTP {code}）"
        return f"HTTP {code}: {body[:120]}" if body else f"HTTP {code}"

    def chat(self, prompt, max_new_tokens=2600):
        import urllib.request, urllib.error
        payload = json.dumps({
            "model": self.model,
            "messages": [{"role": "user", "content": prompt}],
            "max_tokens": min(max_new_tokens, 8000),
            "temperature": 0.3,
        }).encode("utf-8")
        req = urllib.request.Request(
            self.base + "/chat/completions", data=payload,
            headers={"Content-Type": "application/json",
                     "Authorization": f"Bearer {self.key}"})
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as r:
                resp = json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            body = ""
            try:
                body = e.read().decode("utf-8", "replace")
            except Exception:
                pass
            raise EditError(f"云端导演请求失败：{self._err_cn(e.code, body)}")
        except urllib.error.URLError as e:
            reason = getattr(e, "reason", None)
            raise EditError(
                f"云端导演连接不上（网络不通或地址填错）：{reason}")
        except json.JSONDecodeError:
            raise EditError("云端导演返回的不是 JSON（接口不兼容）")
        try:
            return resp["choices"][0]["message"]["content"]
        except (KeyError, IndexError, TypeError):
            raise EditError("云端导演响应结构不标准（缺少 choices）")


def _load_cloud_cfg(path):
    p = Path(path)
    if not p.is_file():
        raise EditError(f"云端导演配置不存在：{p}（先在网页里保存设置）")
    cfg = json.loads(p.read_text(encoding="utf-8"))
    for k in ("base_url", "model"):
        if not cfg.get(k):
            raise EditError(f"云端导演配置缺 {k}，请在网页里补全")
    return cfg


def _parse_json(text):
    t = text.strip()
    t = re.sub(r"^```(json)?|```$", "", t, flags=re.M).strip()
    if not t.startswith("{"):
        i, j = t.find("{"), t.rfind("}")
        if i < 0 or j <= i:
            return None
        t = t[i:j + 1]
    try:
        return json.loads(t)
    except Exception:
        try:  # 宽容处理尾逗号
            return json.loads(re.sub(r",\s*([}\]])", r"\1", t))
        except Exception:
            return None

# ---------------- index 主流程 ----------------

def cmd_index(args):
    t_start = time.time()
    if not args.no_vlm and MODEL_PATH is None:
        sys.exit("尚未配置视觉模型目录，请在工作台设置中选择（或加 --no-vlm 跳过 AI 理解）")
    folder = Path(args.folder).resolve()
    files = sorted((p for p in folder.iterdir()
                    if p.is_file() and p.suffix.lower() in VIDEO_EXTS),
                   key=lambda p: (p.stat().st_mtime, p.name))
    if not files:
        sys.exit(f"文件夹里没有视频: {folder}")
    print(f"[index] {len(files)} 个视频: {[p.name for p in files]}", flush=True)

    if args.cache_dir:
        cache_dir = Path(args.cache_dir)
    elif DEFAULT_CACHE is not None:
        cache_dir = DEFAULT_CACHE
    else:
        sys.exit("尚未配置产物目录，请在工作台设置中选择")
    cache_dir.mkdir(parents=True, exist_ok=True)
    vlm = None
    timings = {"probe": 0.0, "cuts": 0.0, "frames": 0.0, "vlm": 0.0, "cache_hit": 0}
    all_segs, file_meta = [], []
    sid = 0
    tmpdir = Path(tempfile.mkdtemp(prefix="edit_frames_"))

    try:
        for f in files:
            fp = fingerprint(f, args.mode, args.threshold, args.frames)
            cache_file = cache_dir / f"{fp}.json"
            if cache_file.exists():
                t0 = time.time()
                data = json.loads(cache_file.read_text())
                timings["cache_hit"] += time.time() - t0
                print(f"[cache 命中] {f.name} ({len(data['segments'])} 段)", flush=True)
            else:
                data = _index_one(f, args, timings)
                # 惰性加载 VLM，回填段理解
                if not args.no_vlm and any(s.get("summary") is None for s in data["segments"]):
                    if vlm is None:
                        vlm = VLM()
                    for s in data["segments"]:
                        if s.get("summary") is not None:
                            continue
                        if args.limit_segs and sid >= args.limit_segs:
                            s["summary"] = "(limit-segs 截断，未跑 VLM)"
                            continue
                        t0 = time.time()
                        frs = extract_frames(f, s["in"], s["out"], args.frames, tmpdir, s["seg_id"])
                        timings["frames"] += time.time() - t0
                        if not frs:
                            s.update({"summary": "(抽帧失败)", "tags": [], "highlights": [],
                                      "av_quality": {}})
                            continue
                        t0 = time.time()
                        res = vlm.understand(frs, s["out"] - s["in"])
                        timings["vlm"] += time.time() - t0
                        s["summary"] = res.get("summary", "")
                        s["tags"] = res.get("tags", [])
                        s["highlights"] = _clamp_highlights(res.get("highlights", []),
                                                             s["out"] - s["in"])
                        s["av_quality"] = res.get("av_quality", {})
                        print(f"  [vlm] {s['seg_id']} {s['out']-s['in']:.0f}s "
                              f"{s['summary'][:40]}", flush=True)
                cache_file.write_text(json.dumps(data, ensure_ascii=False, indent=1))
            # 展开段（缓存命中时也统一展开编号）
            for s in data["segments"]:
                s2 = dict(s)
                s2["seg_id"] = f"s{sid:03d}"
                sid += 1
                all_segs.append(s2)
            file_meta.append({"path": str(f), **{k: data["meta"][k] for k in
                                                 ("duration", "width", "height", "fps", "has_audio")}})
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)

    timeline = {
        "timeline_version": "1.0",
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "mode": args.mode, "threshold": args.threshold,
        "fast_interval": args.fast_interval,
        "files": file_meta,
        "segments": all_segs,
    }
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(timeline, ensure_ascii=False, indent=1))
    wall = time.time() - t_start
    print(f"\n[index] 完成: {len(all_segs)} 段 → {out}")
    print(f"[index] 耗时分布: probe={timings['probe']:.1f}s cuts={timings['cuts']:.1f}s "
          f"frames={timings['frames']:.1f}s vlm={timings['vlm']:.1f}s "
          f"cache_read={timings['cache_hit']:.1f}s | 总 {wall:.1f}s", flush=True)


def _index_one(f: Path, args, timings):
    """单文件：probe + 切分（VLM 结果由上层回填）。"""
    t0 = time.time()
    meta = ffprobe_meta(f)
    timings["probe"] += time.time() - t0
    t0 = time.time()
    if args.mode == "scdet":
        cuts = scdet_cuts(f, probe_threshold=min(8.0, args.threshold))
        cuts = [(s, t) for s, t in cuts if s >= args.threshold]
        segs = build_segments(meta["duration"], cuts,
                              min_len=args.min_seg_len, max_len=args.max_seg_len)
    else:
        segs = fast_segments(meta["duration"], args.fast_interval)
    timings["cuts"] += time.time() - t0
    segments = []
    for i, (a, b) in enumerate(segs):
        segments.append({"seg_id": f"{f.stem}_{i:03d}", "src": str(f),
                         "in": round(a, 3), "out": round(b, 3),
                         "summary": None})
    print(f"[index] {f.name}: {meta['duration']:.0f}s → {len(segments)} 段 "
          f"(mode={args.mode})", flush=True)
    return {"file": str(f), "meta": meta, "segments": segments}


def _clamp_highlights(hl, dur):
    out = []
    for h in (hl or [])[:3]:
        if not isinstance(h, dict):
            continue
        t = h.get("t", 0)
        try:
            t = max(0.0, min(float(t), dur))
        except Exception:
            t = 0.0
        try:
            score = max(0, min(10, int(h.get("score", 0))))
        except Exception:
            score = 0
        out.append({"t": round(t, 1), "score": score,
                    "why": str(h.get("why", ""))[:60]})
    return out

# ---------------- cuts 阈值对照 ----------------

def cmd_cuts(args):
    f = Path(args.file)
    gt, key = None, args.key
    if args.gt:
        gt = json.loads(Path(args.gt).read_text())
        gt_times = gt.get(key) if key else next(iter(gt.values()))
    else:
        gt_times = None
    raw = scdet_cuts(f, probe_threshold=args.probe_threshold)
    if args.save:
        Path(args.save).parent.mkdir(parents=True, exist_ok=True)
        Path(args.save).write_text(json.dumps(
            {"file": str(f), "cuts": [{"score": s, "time": t} for s, t in raw]},
            ensure_ascii=False, indent=1))
        print(f"[cuts] 原始切点已存 {args.save}")
    tiers = [float(x) for x in args.tiers.split(",")]
    print(f"\n{'阈值':>6} {'检出':>6} {'命中GT':>8} {'漏检':>6} {'多余':>6} {'召回率':>8}")
    for tier in tiers:
        det = [t for s, t in raw if s >= tier]
        if gt_times:
            hit, extra = 0, 0
            used = [False] * len(gt_times)
            for t in det:
                for i, g in enumerate(gt_times):
                    if not used[i] and abs(t - g) <= 0.5:
                        used[i] = True
                        hit += 1
                        break
                else:
                    extra += 1
            miss = len(gt_times) - hit
            print(f"{tier:>6.0f} {len(det):>6} {hit:>8} {miss:>6} {extra:>6} "
                  f"{hit/len(gt_times):>7.1%}")
        else:
            print(f"{tier:>6.0f} {len(det):>6}  (无 ground truth)")
    n = min(20, len(raw))
    print(f"\n[前{n}个切点] " + ", ".join(f"{t:.1f}s({s:.0f})" for s, t in raw[:n]))


# ---------------- EDL Schema / 渲染器（阶段 2） ----------------
# pydantic / edge_tts 惰性导入：index/cuts 不依赖它们，仅 render 需要（跑在 python-venv）。

XF_FALLBACK = [  # ffmpeg 6.1.1 xfade 全量（动态探测失败时的兜底）
    "fade", "fadeblack", "fadewhite", "fadegrays", "distance", "wipeleft",
    "wiperight", "wipeup", "wipedown", "wipetl", "wipetr", "wipebl", "wipebr",
    "slideleft", "slideright", "slideup", "slidedown", "smoothleft",
    "smoothright", "smoothup", "smoothdown", "circlecrop", "rectcrop",
    "radial", "circleopen", "circleclose", "vertopen", "vertclose",
    "horzopen", "horzclose", "dissolve", "pixelize", "diagtl", "diagtr",
    "diagbl", "diagbr", "hlslice", "hrslice", "vuslice", "vdslice", "hblur",
    "squeezeh", "squeezev", "zoomin", "fadefast", "fadeslow",
]

GRADE_PRESETS = {
    # 每风格一段滤镜串（美术层可替换为 lut3d + eq 组合）
    "wong_warm": "eq=saturation=1.35:contrast=1.05:gamma=0.95,"
                 "colorbalance=rs=-0.05:bs=0.06:rh=0.06:bh=-0.05",  # 青阴影+暖高光
    "nature_doc": "eq=saturation=1.20:contrast=1.25:gamma=1.02",
    "shaw": "eq=saturation=1.15:contrast=1.35:gamma=0.97,vignette=PI/5",
}

STYLE_RECIPES = {
    "wong_kar_wai": {
        "label": "王家卫", "segment_len": [4, 8], "speed": [0.6, 0.8],
        "transitions": {"types": ["dissolve", "fade"], "duration": [0.8, 1.2]},
        "grade_preset": "wong_warm",
        "grade_eq_range": {"saturation": [0.8, 1.8], "contrast": [0.9, 1.3],
                            "gamma": [0.85, 1.1]},
        "audio": {"src_gain": [0.2, 0.4], "bgm_gain": 0.8,
                   "lufs": {"bgm": -18, "orig": -14, "narration": -12}},
        "bgm_mood": "慢爵士/氛围", "narration_voice": "zh-CN-XiaoxiaoNeural",
        "narration_style": "第一人称碎句独白",
        "tail": {"black": 1.5, "audio_fade": 2.5},
    },
    "nature_doc": {
        "label": "动物世界", "segment_len": [5, 10], "speed": [1.0, 1.0],
        "transitions": {"types": ["dissolve"], "duration": [0.5, 0.5]},
        "grade_preset": "nature_doc",
        "grade_eq_range": {"saturation": [0.9, 1.6], "contrast": [1.0, 1.4],
                            "gamma": [0.9, 1.15]},
        "audio": {"src_gain": [0.3, 0.6], "bgm_gain": 0.7,
                   "lufs": {"bgm": -18, "orig": -14, "narration": -12}},
        "bgm_mood": "恢弘管弦", "narration_voice": "zh-CN-YunxiNeural",
        "narration_style": "第三人称解说体",
        "tail": {"black": 1.0, "audio_fade": 2.0},
    },
    "shaw": {
        "label": "邵氏", "segment_len": [1.5, 2.5], "speed": [1.0, 1.2],
        "transitions": {"types": ["fadeblack", "wipeleft"], "duration": [0.2, 0.4]},
        "grade_preset": "shaw",
        "grade_eq_range": {"saturation": [0.9, 1.4], "contrast": [1.1, 1.5],
                            "gamma": [0.9, 1.05]},
        "audio": {"src_gain": [0.2, 0.5], "bgm_gain": 0.9,
                   "lufs": {"bgm": -18, "orig": -14, "narration": -12}},
        "bgm_mood": "锣鼓/武打配乐", "narration_voice": None,
        "narration_style": "少/无",
        "tail": {"black": 1.0, "audio_fade": 1.0},
    },
}

AUDIO_FONTS = ["/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
               "/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc"]

# 阶段 7a：花字配方库（三风格 ASS 生成，见 caption_recipes.py）
from caption_recipes import CAPTION_RECIPES, build_ass, NOTO_DIR
# 阶段 7b：封面管线（挑帧+压字 / AI 直出，见 cover_gen.py）
from platform_export import EXPORT_PLATFORMS as PLAT_EXPORTS
from cover_gen import PLATFORMS as COVER_PLATFORMS, pick_cover_frame, \
    extract_frame, render_covers


def xfade_types():
    """动态取 ffmpeg 支持的 xfade 转场名，失败用静态兜底。"""
    try:
        r = subprocess.run(["ffmpeg", "-hide_banner", "-h", "filter=xfade"],
                          capture_output=True, text=True, timeout=15)
        m = re.search(r"transition\s+\S+\s+\((.*?)\)", r.stderr, re.S)
        if m:
            vals = [v.strip() for v in m.group(1).split("|") if v.strip()]
            if len(vals) > 5:
                return set(vals)
    except Exception:
        pass
    return set(XF_FALLBACK)


def _caption_events(edl, total):
    """花字事件源：packaging.captions 优先，否则派生自旁白段落。
    t 超过成片总长的丢弃；t+dur 越界钳到片尾（渲染期精确越界处理）。
    返回 [(t, text, dur)]，空列表表示无可烧录内容。"""
    if edl.packaging and edl.packaging.captions:
        out = []
        for c in edl.packaging.captions:
            if c.t >= total:
                continue
            out.append((c.t, c.text, min(c.dur, total - c.t)))
        return out
    if edl.narration and edl.narration.segments:
        out = []
        for seg in edl.narration.segments:
            if seg.t >= total:
                continue
            dur = min(max(1.6 + 0.22 * len(seg.text), 2.0), 6.0)
            out.append((seg.t, seg.text, min(dur, total - seg.t)))
        return out
    return []


class EditError(Exception):
    """渲染器主动打回：错误信息必须指到具体字段。"""


def _load_edl(path):
    try:
        from pydantic import (BaseModel, Field, ValidationError,
                              ConfigDict, model_validator)
    except ImportError:
        raise EditError("render 需要 pydantic（请在 python-venv 中运行）")

    xfs = xfade_types()

    class TransitionIn(BaseModel):
        type: str
        duration: float = Field(0.5, gt=0, le=3.0)

        @model_validator(mode="after")
        def _check_type(self):
            if self.type not in xfs:
                raise ValueError(
                    f"不支持的转场名 {self.type!r}，可选值见 ffmpeg xfade（如 "
                    f"fade/dissolve/wipeleft 等 {len(xfs)} 种）")
            return self

    class EqParams(BaseModel):
        saturation: float = Field(1.0, ge=0.5, le=2.0)
        contrast: float = Field(1.0, ge=0.5, le=2.0)
        gamma: float = Field(1.0, ge=0.5, le=2.0)

    class Grade(BaseModel):
        preset: str
        eq: EqParams | None = None

        @model_validator(mode="after")
        def _check_preset(self):
            if self.preset not in GRADE_PRESETS:
                raise ValueError(
                    f"未知调色 preset {self.preset!r}，可选: "
                    f"{'/'.join(GRADE_PRESETS)}")
            return self

    class ClipAudio(BaseModel):
        src_gain: float = Field(1.0, ge=0.0, le=2.0)

    class Clip(BaseModel):
        model_config = ConfigDict(populate_by_name=True)
        clip_id: str
        src: str
        in_: float = Field(..., alias="in", ge=0.0)
        out: float = Field(..., gt=0.0)
        speed: float = Field(1.0, ge=0.25, le=2.0)
        transition_in: TransitionIn | None = None
        grade: Grade | None = None
        audio: ClipAudio = ClipAudio()

        @model_validator(mode="after")
        def _check_span(self):
            if self.out <= self.in_:
                raise ValueError(
                    f"out({self.out}) 必须大于 in({self.in_})")
            return self

    class MusicTrack(BaseModel):
        src: str
        gain: float = Field(0.8, ge=0.0, le=2.0)
        fade_in: float = Field(1.0, ge=0.0, le=10.0)
        fade_out: float = Field(2.0, ge=0.0, le=10.0)
        start_at: float = Field(0.0, ge=0.0)

    class NarrSeg(BaseModel):
        text: str = Field(..., min_length=1, max_length=200)
        t: float = Field(..., ge=0.0)
        gain: float = Field(1.0, ge=0.0, le=3.0)

    class Narration(BaseModel):
        voice: str = "edge_tts"
        segments: list[NarrSeg]

        @model_validator(mode="after")
        def _check_voice(self):
            if self.voice != "edge_tts":
                raise ValueError(
                    f"narration.voice={self.voice!r} 不受支持。语皇后端经核实"
                    f"只有 ASR+LLM 无 TTS；当前可用后端: edge_tts")
            return self

    class CapLine(BaseModel):
        text: str = Field(..., min_length=1, max_length=80)
        t: float = Field(..., ge=0.0)
        dur: float = Field(2.5, ge=0.5, le=15.0)

    class CoverCfg(BaseModel):
        """阶段 7b：封面配置。mode=pick 挑帧压字（默认）/ ai 直出。"""
        mode: str = "pick"
        title: str = ""              # 缺省用 meta.title
        subtitle: str = ""
        platforms: list[str] = ["douyin", "xhs", "bilibili", "sph"]
        enabled: bool = True

        @model_validator(mode="after")
        def _check_cover(self):
            if self.mode not in ("pick", "ai"):
                raise ValueError(
                    f"cover.mode={self.mode!r} 不合法，"
                    f"可选: pick/ai")
            for pf in self.platforms:
                if pf not in COVER_PLATFORMS:
                    raise ValueError(
                        f"cover.platforms 含未知平台 {pf!r}，"
                        f"可选: {'/'.join(COVER_PLATFORMS)}")
            if not self.platforms:
                raise ValueError("cover.platforms 不能为空")
            return self

    class IntroCfg(BaseModel):
        """阶段 7c：片头配置。Qwen 底图 + H3 I2V 动画。"""
        enabled: bool = False
        style: str = ""              # 缺省用 meta.style
        title: str = ""              # 缺省用 meta.title
        duration: float = Field(4.0, ge=3.0, le=5.0)

    class OutroCfg(BaseModel):
        """阶段 7c：片尾配置。静态卡 + 淡入淡出（从简）。"""
        enabled: bool = False
        style: str = ""              # 缺省用 meta.style
        text: str = ""               # slogan，缺省用风格默认
        credit: str = "AI 剪辑工坊 · 出品"
        duration: float = Field(3.0, ge=2.0, le=5.0)

    class StickerSpec(BaseModel):
        """阶段 7d：贴纸（Qwen RGBA 生成或现成 PNG，overlay 烧正片）。"""
        image: str = ""               # 现成贴纸 PNG（相对项目根或绝对）
        prompt: str = ""              # AI 生成 prompt（与 image 二选一）
        grid: int = Field(5, ge=1, le=9)   # 九宫格 1-9
        offset_x: int = 0             # 像素偏移（可负）
        offset_y: int = 0
        start: float = Field(0.0, ge=0.0)
        end: float = Field(0.0, ge=0.0)
        scale: float = Field(0.3, ge=0.05, le=3.0)   # 贴纸高/片高
        opacity: float = Field(0.9, ge=0.05, le=1.0)

    class SfxSpec(BaseModel):
        """阶段 7d：音效（离线库 sfx_library/，rubberband ±6 半音）。"""
        name: str = ""
        start: float = Field(0.0, ge=0.0)
        volume: float = Field(0.6, ge=0.0, le=2.0)
        pitch: float = Field(0.0, ge=-6.0, le=6.0)  # 半音

    class Packaging(BaseModel):
        """阶段 7a：成片包装节点（可选，缺省=旧行为零迁移）。
        阶段 7d：stickers/sfx 已实施（贴纸烧录+音效混入）。
        阶段 7e：platforms 平台多版本导出（可选，缺省不启用）。"""
        caption_style: str | None = None
        captions: list[CapLine] = []
        cover: CoverCfg | None = None
        intro: IntroCfg | None = None
        outro: OutroCfg | None = None
        stickers: list[StickerSpec] = []
        sfx: list[SfxSpec] = []
        platforms: list[str] = []   # 阶段 7e：平台多版本导出（缺省不启用）

        @model_validator(mode="after")
        def _check_packaging(self):
            if self.caption_style and self.caption_style not in \
                    CAPTION_RECIPES:
                raise ValueError(
                    f"packaging.caption_style={self.caption_style!r} "
                    f"不在 CAPTION_RECIPES 中，可选: "
                    f"{'/'.join(CAPTION_RECIPES)} 或省略")
            if self.platforms:
                seen_pl = set()
                for pf in self.platforms:
                    if pf not in PLAT_EXPORTS:
                        raise ValueError(
                            f"packaging.platforms 含未知平台 {pf!r}，"
                            f"可选: {'/'.join(PLAT_EXPORTS)} 或省略")
                    if pf in seen_pl:
                        raise ValueError(
                            f"packaging.platforms 平台重复: {pf!r}")
                    seen_pl.add(pf)
            for name, cfg in (("intro", self.intro),
                              ("outro", self.outro)):
                if not cfg:
                    continue
                st = cfg.style or ""
                if st and st not in STYLE_RECIPES:
                    raise ValueError(
                        f"packaging.{name}.style={st!r} 不在 "
                        f"STYLE_RECIPES 中，可选: "
                        f"{'/'.join(STYLE_RECIPES)} 或留空随 meta.style")
                if name == "intro" and not (3.0 <= cfg.duration <= 5.0):
                    raise ValueError(
                        f"packaging.intro.duration={cfg.duration} "
                        f"须在 3-5s（H3 帧网格 17k+5）")
                if name == "outro" and not (2.0 <= cfg.duration <= 5.0):
                    raise ValueError(
                        f"packaging.outro.duration={cfg.duration} 须在 2-5s")
                if name == "intro" and len(cfg.title) > 20:
                    raise ValueError("packaging.intro.title 过长（≤20 字）")
                if name == "outro" and len(cfg.text) > 40:
                    raise ValueError("packaging.outro.text 过长（≤40 字）")
            for i, st in enumerate(self.stickers):
                if not st.image and not st.prompt:
                    raise ValueError(
                        f"packaging.stickers[{i}] 需 image 或 prompt "
                        f"二选一")
                if st.end <= st.start:
                    raise ValueError(
                        f"packaging.stickers[{i}] 时间窗非法: "
                        f"end({st.end}) 须大于 start({st.start})")
                if st.image:
                    ip = Path(st.image)
                    if not ip.is_absolute():
                        ip = ROOT / st.image
                    if ip.suffix.lower() != ".png" or not ip.is_file():
                        raise ValueError(
                            f"packaging.stickers[{i}].image 不存在或非 "
                            f"PNG: {st.image!r}")
            sfx_dir = BASE_DIR / "sfx_library"
            for i, sx in enumerate(self.sfx):
                if ("/" in sx.name or "\\" in sx.name
                        or ".." in sx.name or not sx.name):
                    raise ValueError(
                        f"packaging.sfx[{i}].name 含非法路径: "
                        f"{sx.name!r}")
                if not list(sfx_dir.rglob(f"{sx.name}.wav")):
                    raise ValueError(
                        f"packaging.sfx[{i}].name={sx.name!r} 不在音效库 "
                        f"sfx_library/ 中")
            return self

    class Tail(BaseModel):
        black: float = Field(0.0, ge=0.0, le=5.0)
        title: str | None = None
        audio_fade: float = Field(2.0, ge=0.0, le=10.0)

    class Meta(BaseModel):
        title: str = "AI CUT"
        target_duration: float = 60.0
        style: str = "custom"
        source_folder: str = ""
        prompt: str = ""

        @model_validator(mode="after")
        def _check_style(self):
            if self.style != "custom" and self.style not in STYLE_RECIPES:
                raise ValueError(
                    f"meta.style={self.style!r} 不在 STYLE_RECIPES 中，"
                    f"可选: {'/'.join(STYLE_RECIPES)}/custom")
            return self

    class EDL(BaseModel):
        edl_version: str = "1.0"
        meta: Meta
        timeline: list[Clip] = Field(..., min_length=1)
        music: list[MusicTrack] = []
        narration: Narration | None = None
        tail: Tail | None = None
        packaging: Packaging | None = None

        @model_validator(mode="after")
        def _check_packaging_span(self):
            """captions 粗粒度越界骨架：以 target_duration+tail.black 为
            上限（渲染期按实际 total 再钳制一次）。"""
            if self.packaging and self.packaging.captions:
                limit = (self.meta.target_duration +
                         (self.tail.black if self.tail else 0.0))
                for i, c in enumerate(self.packaging.captions):
                    if c.t + c.dur > limit + 0.05:
                        raise ValueError(
                            f"packaging.captions[{i}] 越界: "
                            f"t+dur={c.t + c.dur:.2f}s 超出成片上限 "
                            f"{limit:.2f}s")
            if self.packaging and (self.packaging.stickers or
                                   self.packaging.sfx):
                limit = (self.meta.target_duration +
                         (self.tail.black if self.tail else 0.0))
                for i, st in enumerate(self.packaging.stickers):
                    if st.end > limit + 0.05:
                        raise ValueError(
                            f"packaging.stickers[{i}] 越界: "
                            f"end={st.end:.2f}s 超出成片上限 "
                            f"{limit:.2f}s")
                for i, sx in enumerate(self.packaging.sfx):
                    if sx.start > limit + 0.05:
                        raise ValueError(
                            f"packaging.sfx[{i}] 越界: "
                            f"start={sx.start:.2f}s 超出成片上限 "
                            f"{limit:.2f}s")
            pk = self.packaging
            if pk and ((pk.intro and pk.intro.enabled)
                       or (pk.outro and pk.outro.enabled)):
                extra = ((pk.intro.duration
                          if (pk.intro and pk.intro.enabled) else 0.0)
                         + (pk.outro.duration
                            if (pk.outro and pk.outro.enabled) else 0.0))
                total = (self.meta.target_duration
                         + (self.tail.black if self.tail else 0.0) + extra)
                if total > 900.0:
                    raise ValueError(
                        f"片头片尾+正片总长 {total:.0f}s 超过最紧平台"
                        f"时长上限（抖音 15 分钟）")
            return self

    try:
        raw = json.loads(Path(path).read_text())
    except FileNotFoundError:
        raise EditError(f"EDL 文件不存在: {path}")
    except json.JSONDecodeError as e:
        raise EditError(f"EDL 不是合法 JSON: {e}")
    try:
        return EDL.model_validate(raw)
    except ValidationError as e:
        lines = ["[EDL 校验打回] 非法字段:"]
        for err in e.errors():
            loc = ""
            for part in err["loc"]:
                loc += f"[{part}]" if isinstance(part, int) else (
                    f".{part}" if loc else str(part))
            lines.append(f"  {loc}: {err['msg']} (输入={err['input']!r})")
        raise EditError("\n".join(lines))


def _probe_audio(path):
    """返回 (时长秒, 有无音频流, 宽, 高, fps)。

    复用 ffprobe_meta（其返回 dict 不含 streams 键，别再取 .get("streams")）。
    """
    m = ffprobe_meta(Path(path))
    w = m["width"] or None
    h = m["height"] or None
    fps = m["fps"] or None
    return m["duration"], m["has_audio"], w, h, fps


def _integrated_lufs(path):
    """ebur128 测整条音频的 integrated loudness，无音频返回 None。"""
    r = subprocess.run(
        ["ffmpeg", "-hide_banner", "-nostats", "-i", str(path),
         "-filter_complex", "ebur128", "-f", "null", "-"],
        capture_output=True, text=True, timeout=180)
    m = re.findall(r"I:\s*(-?[\d.]+)\s*LUFS", r.stderr)
    return float(m[-1]) if m else None


def _window_rms_db(path, start, dur):
    """测音频窗口内 RMS 电平 (dB)。"""
    r = subprocess.run(
        ["ffmpeg", "-hide_banner", "-nostats", "-ss", f"{start}", "-t", f"{dur}",
         "-i", str(path), "-af", "astats=metadata=0", "-f", "null", "-"],
        capture_output=True, text=True, timeout=120)
    m = re.findall(r"RMS level dB:\s*(-?[\d.]+)", r.stderr)
    return float(m[-1]) if m else None


def _tts_edge(text, voice, out_mp3):
    import asyncio

    async def _run():
        import edge_tts
        c = edge_tts.Communicate(text, voice)
        n = 0
        with open(out_mp3, "wb") as f:
            async for ch in c.stream():
                if ch["type"] == "audio":
                    f.write(ch["data"]); n += 1
        if n == 0:
            raise EditError(f"edge-tts 未返回音频: {text[:20]}…")

    # edge-tts 走微软在线服务，偶发 NoAudioReceived（网络抖动），重试 3 次
    import time as _t
    for k in range(3):
        try:
            asyncio.run(_run())
            return
        except Exception as e:  # noqa: BLE001 - 网络抖动统一重试
            if k == 2:
                raise
            print(f"  [tts] edge-tts 失败（{type(e).__name__}），重试 {k + 1}/3")
            _t.sleep(2)


def _tts_piper(text, out_path):
    """离线兜底：本地 piper 语音合成（中文 huayan）。
    降级时音色与 edge-tts 不同属正常——保住「旁白一定出声」这条底线。"""
    if PIPER_VOICE is None or not PIPER_VOICE.is_file():
        raise EditError(
            f"edge-tts 不可用，且离线语音包未安装（{PIPER_VOICE or '未配置'}），"
            f"无法合成旁白: {text[:20]}…")
    from piper import PiperVoice
    v = PiperVoice.load(str(PIPER_VOICE))
    import wave
    with wave.open(out_path, "wb") as w:
        w.setnchannels(1); w.setsampwidth(2)
        w.setframerate(v.config.sample_rate)
        for chunk in v.synthesize(text):
            w.writeframes(chunk.audio_int16_bytes)


def _tts(text, voice, out_path):
    """旁白合成统一入口：先在线 edge-tts，彻底失败自动降级离线 piper。"""
    try:
        _tts_edge(text, voice, out_path)
    except Exception as e:  # noqa: BLE001 - 兜底不挑失败类型
        print(f"  [tts] edge-tts 彻底失败（{type(e).__name__}: {e}），"
              f"自动降级离线 piper…")
        _tts_piper(text, out_path)


def _grade_filters(clip):
    """grade → 滤镜串：preset 为主，eq 显式覆盖（LLM 微调层）。"""
    if not clip.grade:
        return ""
    base = GRADE_PRESETS[clip.grade.preset]
    if clip.grade.eq is not None:
        eq = clip.grade.eq
        eq_s = (f"eq=saturation={eq.saturation}:"
                f"contrast={eq.contrast}:gamma={eq.gamma}")
        base = ",".join(p for p in base.split(",") if not p.startswith("eq="))
        base = eq_s + ("," + base if base else "")
    return "," + base


def _atempo_chain(speed):
    """atempo 只吃 0.5-2.0，范围外拆两条链。"""
    if abs(speed - 1.0) < 1e-6:
        return ""
    parts, s = [], speed
    while s < 0.5 - 1e-9:
        parts.append("atempo=0.5"); s *= 2
    while s > 2.0 + 1e-9:
        parts.append("atempo=2.0"); s /= 2
    parts.append(f"atempo={s:.5f}")
    return "," + ",".join(parts)


def cmd_styles(_args):
    print(json.dumps(STYLE_RECIPES, ensure_ascii=False, indent=1))


def cmd_render(args):
    t0 = time.monotonic()
    edl = _load_edl(args.edl)
    print(f"[render] EDL 校验通过: {edl.meta.title} "
          f"(style={edl.meta.style}, {len(edl.timeline)} 段)")

    # ---- 源文件核验（in/out 必须落在源时长内）----
    src_info = {}
    for c in edl.timeline:
        if c.src not in src_info:
            p = Path(c.src)
            if not p.exists():
                raise EditError(f"timeline 段 {c.clip_id}: 源文件不存在 {c.src}")
            dur, has_a, w, h, fps = _probe_audio(p)
            if not w:
                raise EditError(f"timeline 段 {c.clip_id}: 源文件无视频流 {c.src}")
            src_info[c.src] = (dur, has_a, w, h, fps)
        dur = src_info[c.src][0]
        if c.out > dur + 0.05:
            raise EditError(
                f"timeline 段 {c.clip_id}: in/out 越过源边界 —— "
                f"out={c.out}s 超过源文件时长 {dur:.2f}s")
        if c.in_ >= dur - 0.05:
            raise EditError(
                f"timeline 段 {c.clip_id}: in({c.in_})s 已到源文件末尾 "
                f"(时长 {dur:.2f}s)")
    for m in edl.music:
        if not Path(m.src).exists():
            raise EditError(f"music: BGM 文件不存在 {m.src}")

    # ---- 方案计算 ----
    disp = [(c.out - c.in_) / c.speed for c in edl.timeline]
    W, H = src_info[edl.timeline[0].src][2:4]
    from collections import namedtuple
    Tail = namedtuple("Tail", "black title audio_fade")
    tail = Tail(black=edl.tail.black if edl.tail else 0.0,
                title=edl.tail.title if edl.tail else None,
                audio_fade=edl.tail.audio_fade if edl.tail else 2.0)
    total_v = sum(disp) - sum(
        c.transition_in.duration for c in edl.timeline[1:]
        if c.transition_in is not None)
    total = total_v + tail.black
    hard_only = all(
        c.transition_in is None and c.grade is None and abs(c.speed - 1) < 1e-6
        for c in edl.timeline)
    needs_audio_mix = bool(edl.music) or (edl.narration is not None) or \
        (tail.black > 0 and tail.audio_fade > 0)
    has_cap = bool(
        edl.packaging and edl.packaging.caption_style and
        (edl.packaging.captions or edl.narration))
    tier = "fast" if (hard_only and not needs_audio_mix and
                      not has_cap) else "full"
    if hard_only and needs_audio_mix:
        tier = "fast+audio"
    print(f"[render] 档位={tier} 成片时长≈{total:.1f}s "
          f"({W}x{H}), {len(edl.timeline)} 段, BGM {len(edl.music)} 轨"
          + (f", 旁白 {len(edl.narration.segments)} 段" if edl.narration else ""))

    tmp = Path(tempfile.mkdtemp(prefix="edit_render_"))
    try:
        out = _render_dispatch(edl, src_info, disp, total, tail, tier,
                               tmp, args)
    finally:
        if not args.keep_tmp:
            shutil.rmtree(tmp, ignore_errors=True)

    # ---- 封面（阶段 7b）：挑帧+压字档随渲染生成 ----
    cover_paths = {}
    if (edl.packaging and edl.packaging.cover
            and edl.packaging.cover.enabled):
        cover_paths = _make_covers(edl, Path(out))

    # ---- 贴纸/音效（阶段 7d）：正片后处理道，在包装拼接前烧录 ----
    fx_out = _apply_packaging_fx_if_any(edl, Path(out))
    if fx_out:
        out = fx_out

    # ---- 片头片尾（阶段 7c）：生成 + concat 拼接 ----
    full_out = _make_packaged_if_any(edl, Path(out))
    # ---- 平台多版本导出（阶段 7e）：以最终交付件为源出各平台版本 ----
    _apply_platform_export_if_any(edl, Path(full_out or out), cover_paths)

    lufs = _integrated_lufs(out)
    dt = time.monotonic() - t0
    print(f"[render] 完成 → {out} ({out.stat().st_size/1e6:.1f} MB)")
    print(f"[render] 成片综合响度 I = {lufs if lufs is None else round(lufs,1)} LUFS"
          if lufs is not None else "[render] 成片无音轨")
    print(f"[render] 总耗时 {dt:.1f}s")
    return out


def _apply_platform_export_if_any(edl, out_mp4, cover_paths=None):
    """阶段 7e：平台多版本导出（packaging.platforms，缺省不启用）。
    以最终成片为源，按平台规格适配画幅/码率出 <stem>_<平台>.mp4，
    顺带把对应平台封面归档进 platforms 目录；任一平台失败降级跳过，
    不影响主交付件。"""
    pk = edl.packaging
    if not pk or not pk.platforms:
        return None
    from platform_export import export_platform
    pdir = out_mp4.parent / "platforms" / out_mp4.stem
    pdir.mkdir(parents=True, exist_ok=True)
    rep_all = {}
    for pf in pk.platforms:
        try:
            dst = pdir / f"{out_mp4.stem}_{pf}.mp4"
            rep_all[pf] = export_platform(out_mp4, pf, dst)
            cvr = (cover_paths or {}).get(pf)
            if cvr and Path(cvr).is_file():
                shutil.copy2(cvr,
                             pdir / f"{out_mp4.stem}_{pf}_cover.png")
                rep_all[pf]["cover"] = str(cvr)
            print(f"  [plat] {pf} → {dst.name} "
                  f"({rep_all[pf]['w']}x{rep_all[pf]['h']} "
                  f"@{rep_all[pf]['bitrate_kbps']}kbps)")
        except Exception as e:
            rep_all[pf] = {"error": str(e)}
            print(f"  [plat] {pf} 导出失败，降级跳过: {e}")
    (pdir / "platforms_report.json").write_text(
        json.dumps(rep_all, ensure_ascii=False, indent=1),
        encoding="utf-8")
    return pdir


def _render_dispatch(edl, src_info, disp, total, tail, tier, tmp, args):
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    if tier == "fast":
        return _render_fast(edl, tmp, out)
    return _render_full(edl, src_info, disp, total, tail, tmp, out, args)


def _render_fast(edl, tmp, out):
    """全硬切快档：逐段 -c copy 抽取 + concat demuxer，零重编码。"""
    t0 = time.monotonic()
    parts = []
    for i, c in enumerate(edl.timeline):
        p = tmp / f"part_{i:03d}.ts"
        r = subprocess.run(
            ["ffmpeg", "-y", "-v", "error", "-ss", f"{c.in_}", "-i", c.src,
             "-t", f"{c.out - c.in_}", "-c", "copy",
             "-avoid_negative_ts", "make_zero", "-f", "mpegts", str(p)],
            capture_output=True, text=True, timeout=600)
        if r.returncode != 0:
            raise EditError(f"段 {c.clip_id} 抽取失败: {r.stderr[-300:]}")
        parts.append(p)
    lst = tmp / "concat.txt"
    lst.write_text("".join(f"file '{p}'\n" for p in parts))
    r = subprocess.run(
        ["ffmpeg", "-y", "-v", "error", "-f", "concat", "-safe", "0",
         "-i", str(lst), "-c", "copy", str(out)],
        capture_output=True, text=True, timeout=600)
    if r.returncode != 0:
        raise EditError(f"concat 失败: {r.stderr[-300:]}")
    print(f"[render][fast] -c copy 快档完成，耗时 {time.monotonic()-t0:.1f}s "
          f"（切点对齐关键帧，存在≤GOP 误差）")
    return out


def _make_covers(edl, out_mp4):
    """封面出图：ai 档走 ComfyUI（Qwen-Image-2.1，复用 8188 常驻实例），
    失败自动回挑帧兜底；pick 档 = EDL timeline 智能挑帧 → 四平台压字。"""
    cfg = edl.packaging.cover
    cover_dir = out_mp4.parent / "covers" / out_mp4.stem
    cover_dir.mkdir(parents=True, exist_ok=True)
    title = cfg.title or edl.meta.title
    if cfg.mode == "ai":
        try:
            from gen_cover_ai import gen_ai_cover, cover_prompt, NEG
            res = {}
            for pf in cfg.platforms:
                w, h = COVER_PLATFORMS[pf]["size"]
                out = cover_dir / f"cover_{pf}.png"
                gen_ai_cover(cover_prompt(title, cfg.subtitle or "", pf,
                                          edl.meta.style), NEG, w, h, out)
                res[pf] = out
                print(f"  [cover] AI {pf} → {out.name} ({w}x{h})")
            return res
        except Exception as e:
            print(f"  [cover] AI 直出失败，回挑帧兜底: {e}")
    tl = [{"src": c.src, "in": c.in_, "out": c.out}
          for c in edl.timeline]
    src, t, score = pick_cover_frame(tl)
    if src is None:
        print("  [cover] 挑帧失败（timeline 可用段为空），跳过封面")
        return {}
    print(f"  [cover] 挑帧 {Path(src).name} @ {t:.2f}s (score={score:.3f})")
    frame_png = cover_dir / "cover_frame.png"
    extract_frame(src, t, frame_png)
    res = render_covers(frame_png, title, cover_dir,
                        platforms=cfg.platforms,
                        subtitle=cfg.subtitle or None,
                        style=edl.meta.style)
    for pf, path in res.items():
        print(f"  [cover] {pf} → {path.name} "
              f"({COVER_PLATFORMS[pf]['size'][0]}x"
              f"{COVER_PLATFORMS[pf]['size'][1]})")
    return res


def _apply_packaging_fx_if_any(edl, out_mp4):
    """阶段 7d：贴纸烧录 + 音效混入（正片渲染后的独立 ffmpeg 后处理道，
    不改 _render_full 的 filter graph——旁白 sidechain duck 逻辑不动，
    旧 EDL 零迁移硬约束天然成立）。stickers/sfx 缺省不启用；任一失败
    降级跳过并告警，不影响正片。"""
    pk = edl.packaging
    if not pk or (not pk.stickers and not pk.sfx):
        return None
    from packaging_fx import gen_sticker, apply_fx
    pdir = out_mp4.parent / "packaging" / out_mp4.stem
    pdir.mkdir(parents=True, exist_ok=True)
    stickers, reps = [], []
    for i, st in enumerate(pk.stickers):
        try:
            if st.image:
                img = Path(st.image)
                if not img.is_absolute():
                    img = ROOT / st.image
            else:
                img, rep = gen_sticker(
                    st.prompt, pdir / f"sticker_{i}.png")
                reps.append(rep)
            stickers.append({"image": str(img), "grid": st.grid,
                             "offset_x": st.offset_x,
                             "offset_y": st.offset_y, "start": st.start,
                             "end": st.end, "scale": st.scale,
                             "opacity": st.opacity})
        except Exception as e:
            print(f"  [fx] 贴纸 {i} 失败，降级跳过: {e}")
    try:
        if stickers or pk.sfx:
            fx_out = out_mp4.with_name(out_mp4.stem + "_fx.mp4")
            rep = apply_fx(out_mp4, fx_out, stickers,
                           [s.model_dump() for s in pk.sfx])
            print(f"  [fx] 贴纸 {rep['stickers']} + 音效 {rep['sfx']} "
                  f"已烧录 → {fx_out.name}")
            (pdir / "fx_report.json").write_text(json.dumps(
                {"apply": rep, "sticker_gen": reps},
                ensure_ascii=False, indent=1), encoding="utf-8")
            return fx_out
    except Exception as e:
        print(f"  [fx] 烧录失败，降级跳过贴纸/音效: {e}")
    return None


def _make_packaged_if_any(edl, out_mp4):
    """阶段 7c：intro/outro 启用时生成片头片尾并拼接 *_full.mp4。
    任一段生成失败仅降级跳过该段（打印告警），不影响正片。"""
    pk = edl.packaging
    if not pk:
        return None
    intro_on = pk.intro and pk.intro.enabled
    outro_on = pk.outro and pk.outro.enabled
    if not (intro_on or outro_on):
        return None
    from intro_outro_gen import STYLES, gen_intro, gen_outro, \
        concat_packaged, verify_packaged, XFADE_D
    r = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "v:0",
         "-show_entries", "stream=width,height", "-of", "csv=p=0",
         str(out_mp4)], capture_output=True, text=True, timeout=60)
    w, h = (int(x) for x in r.stdout.strip().split(","))
    pdir = out_mp4.parent / "packaging" / out_mp4.stem
    rep_all = {"intro": None, "outro": None, "verify": None}
    intro_mp4, intro_d = None, 0.0
    if intro_on:
        try:
            style = pk.intro.style or edl.meta.style
            if style not in STYLES:
                raise EditError(f"intro.style={style!r} 不合法")
            title = pk.intro.title or edl.meta.title
            intro_mp4, rep_all["intro"] = gen_intro(
                style, title, pk.intro.duration, pdir, w, h)
            intro_d = rep_all["intro"]["out_d"]
        except Exception as e:
            print(f"  [pack] 片头生成失败，降级跳过片头: {e}")
            intro_mp4 = None
    outro_mp4, outro_d = None, 0.0
    if outro_on:
        try:
            style = pk.outro.style or edl.meta.style
            if style not in STYLES:
                raise EditError(f"outro.style={style!r} 不合法")
            text = pk.outro.text or STYLES[style]["slogan"]
            outro_mp4, rep_all["outro"] = gen_outro(
                style, text, pk.outro.credit, pk.outro.duration,
                pdir, w, h)
            outro_d = rep_all["outro"]["out_d"]
        except Exception as e:
            print(f"  [pack] 片尾生成失败，降级跳过片尾: {e}")
            outro_mp4 = None
    if not intro_mp4 and not outro_mp4:
        return None
    full = out_mp4.with_name(out_mp4.stem + "_full.mp4")
    concat_packaged(intro_mp4, out_mp4, outro_mp4, full)
    r2 = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "v:0",
         "-show_entries", "stream=duration", "-of", "csv=p=0",
         str(out_mp4)], capture_output=True, text=True, timeout=60)
    # r2 D3②：xfade 交叉淡化使成片总长缩短 XFADE_D，intro 段扣同长
    rep_all["verify"] = verify_packaged(
        full, [max(0.0, intro_d - XFADE_D),
               float(r2.stdout.strip()), outro_d],
        pdir / "verify")
    rep_path = pdir / "packaging_report.json"
    rep_path.write_text(json.dumps(rep_all, ensure_ascii=False, indent=1),
                        encoding="utf-8")
    stale = out_mp4.parent / "packaging_report.json"
    if stale.exists():
        stale.unlink()          # verify 落在成片目录的副本，归拢进 pdir
    v = rep_all["verify"]
    v = rep_all["verify"]
    ok_items = [k for k, key in (("时长", "duration"),
                                 ("黑帧", "black_frames"),
                                 ("爆音", "audio_pop"))
                if v["checks"][key]["pass"]]
    print(f"  [pack] 拼接完成 → {full.name} "
          f"({'/'.join(ok_items) or '全未过'} 过) "
          f"报告 → {rep_path.name}")
    return full


# ---- 分块渲染阈值（内存护栏）：xfade 长链帧排队无界 ----
CHUNK_MAX_CLIPS = 12         # clip 数 > 12 → 分块
CHUNK_MAX_SECONDS = 480      # 成片 > 8min 且多段 → 分块
_CHUNK_TARGET = 130.0        # 每块目标时长下限
_CHUNK_SPAN_MAX = 200.0      # 每块时长上限（超出再二分）


def _chunk_bounds(starts, n):
    """按 clip 边界贪心分块（starts: clip 独占段起点），返回边界索引列表。
    相邻块共享边界 clip：块 (s,e) 渲染 clips s..e 并在 starts[e] 截断，
    下一块从 clip e 重解码起步 —— 衔接处无重叠/无缺口、块间转场完整
    （已在诸暨走马岗 26 段/900s 实拍片上验证）。"""
    bounds = [0]
    while True:
        s = bounds[-1]
        nxt = None
        for k in range(s + 2, n):
            if starts[k] - starts[s] >= _CHUNK_TARGET:
                nxt = k
                break
        if nxt is None:
            break
        bounds.append(nxt)
    i = 0
    while i < len(bounds) - 1:
        s, e = bounds[i], bounds[i + 1]
        if starts[e] - starts[s] > _CHUNK_SPAN_MAX and e - s >= 2:
            mid = (starts[s] + starts[e]) / 2
            k = min(range(s + 1, e), key=lambda kk: abs(starts[kk] - mid))
            bounds.insert(i + 1, k)
        i += 1
    return bounds


def _chunk_events(cap_events, w0, w1):
    """花字事件 [(t, text, dur)] 平移/裁剪到块内 [w0, w1) 局部时间。"""
    out = []
    for t, text, dur in cap_events:
        st, en = max(t, w0), min(t + dur, w1)
        if st < en:
            out.append((st - w0, text, en - st))
    return out


def _render_full_chunked(tmp, out, nvenc, total, tail, t_stage, n, starts,
                         trans, vbody, alines, cap_events,
                         caption_style, W, H, clip_args, input_args):
    """full 档分块渲染（chunk_render_zhuji.py 已验证方案的主干化）：
    1) 音轨单独整条渲染（滤镜只剩音频，内存低）；
    2) 视频按 clip 边界分块渲染 xfade 链（共享边界 clip，转场无损，
       花字/片尾标题时间基平移到块内）；
    3) concat 无损拼接 + 音轨混流。"""
    out = Path(out)
    t0 = time.monotonic()

    def _run(cmdv, timeout=1500):
        r = subprocess.run(cmdv, capture_output=True, text=True,
                           timeout=timeout)
        if r.returncode != 0:
            raise EditError(f"渲染失败（分块）:\n{r.stderr[-800:]}")
        return r

    # 1) 音轨整条（若有音频链）
    audio_out = None
    if alines:
        audio_out = tmp / "audio_track.m4a"
        (tmp / "audio_graph.txt").write_text(";\n".join(alines))
        _run(["ffmpeg", "-y", "-v", "error"] + input_args +
             ["-filter_complex_script", str(tmp / "audio_graph.txt"),
              "-map", "[aout]", "-c:a", "aac", "-b:a", "192k",
              "-t", f"{total:.3f}", str(audio_out)])

    # 2) 视频分块
    bounds = _chunk_bounds(starts, n)
    chunk_files = []
    for bi in range(len(bounds)):
        s = bounds[bi]
        e = bounds[bi + 1] if bi + 1 < len(bounds) else n - 1
        last = (e >= n - 1)
        w0 = starts[s]
        w1 = total if last else starts[e]
        lines = []
        for j, k in enumerate(range(s, e + 1)):
            lines.append(f"[{j}:v]{vbody[k]}[cv{j}]")
        head = "[cv0]"
        for j, k in enumerate(range(s + 1, e + 1), start=1):
            kind, ttype, d = trans[k]
            if kind == "xfade":
                off = starts[k] - d - w0
                lines.append(f"{head}[cv{j}]xfade=transition={ttype}:"
                             f"duration={d:.3f}:offset={off:.3f}[cx{j}]")
            else:
                lines.append(f"{head}[cv{j}]concat=n=2:v=1:a=0,"
                             f"settb=1/24[cx{j}]")
            head = f"[cx{j}]"
        # 花字 → 块内时间基平移后的 ASS
        sub = ""
        ev = _chunk_events(cap_events, w0, w1)
        if ev and caption_style:
            ass = tmp / f"caps_{s:02d}.ass"
            build_ass(ev, caption_style, W, H, ass)
            sub = f",subtitles=filename={ass}:fontsdir={NOTO_DIR}"
        if last and tail.black > 0:
            line = (f"{head}tpad=stop_mode=add:color=black:"
                    f"stop_duration={tail.black:.2f}")
            if tail.title:
                font = next((f for f in AUDIO_FONTS
                             if Path(f).exists()), None)
                if font:
                    st = total - tail.black - w0
                    line += (f",drawtext=fontfile={font}:"
                             f"text='{tail.title}'"
                             f":fontsize={H//12}:fontcolor=white:"
                             f"x=(w-text_w)/2:y=(h-text_h)/2:"
                             f"enable='between(t,{st:.2f},{total - w0:.2f})'")
            lines.append(line + sub + "[vout]")
        else:
            lines.append(f"{head}null{sub}[vout]")
        gpath = tmp / f"graph_{s:02d}.txt"
        gpath.write_text(";\n".join(lines))
        outp = tmp / f"chunk_{s:02d}.mp4"
        chunk_files.append(outp)
        cmdv = ["ffmpeg", "-y", "-v", "error"]
        for k in range(s, e + 1):
            cmdv += clip_args[k]
        cmdv += ["-filter_complex_script", str(gpath), "-map", "[vout]"]
        cmdv += nvenc + ["-an", "-t", f"{w1 - w0:.3f}", str(outp)]
        _run(cmdv)
        print(f"  [chunk] 块{bi + 1}/{len(bounds)} clips {s}-{e} "
              f"({w1 - w0:.1f}s) 完成")

    # 3) 拼接 + 混流
    lst = tmp / "chunk_list.txt"
    lst.write_text("".join(f"file '{p}'\n" for p in chunk_files))
    mux = ["ffmpeg", "-y", "-v", "error", "-f", "concat", "-safe", "0",
           "-i", str(lst)]
    if audio_out:
        mux += ["-i", str(audio_out), "-map", "0:v", "-map", "1:a",
                "-c", "copy", "-movflags", "+faststart", str(out)]
    else:
        mux += ["-map", "0:v", "-c", "copy", "-movflags", "+faststart",
                str(out)]
    _run(mux, timeout=300)
    t_stage["encode"] = time.monotonic() - t0
    print(f"  [render] 分块编码完成 {t_stage['encode']:.1f}s "
          f"（{len(chunk_files)} 块, "
          f"{'含音轨混流' if audio_out else '无音轨'}）")
    return out


def _render_full(edl, src_info, disp, total, tail, tmp, out, args):
    t_stage = {}
    nvenc = ["-c:v", "h264_nvenc", "-preset", "p4", "-b:v", "4M",
             "-pix_fmt", "yuv420p"]

    # ---- 旁白 TTS（edge-tts）----
    nar_wavs = []
    if edl.narration and edl.narration.segments:
        style_voice = (STYLE_RECIPES.get(edl.meta.style, {})
                       .get("narration_voice"))
        v = style_voice or "zh-CN-XiaoxiaoNeural"
        t0 = time.monotonic()
        for k, seg in enumerate(edl.narration.segments):
            wav = tmp / f"nar_{k:02d}.mp3"
            _tts(seg.text, v, str(wav))
            lufs = _integrated_lufs(wav)
            nar_wavs.append((seg, wav, lufs))
            print(f"  [tts] 旁白{k} @{seg.t}s 「{seg.text[:18]}…」 "
                  f"实测 {lufs:.1f} LUFS")
        t_stage["tts"] = time.monotonic() - t0

    # ---- BGM 响度实测 ----
    bgm_db = []
    for m in edl.music:
        lufs = _integrated_lufs(m.src)
        bgm_db.append(-18.0 - lufs)
        print(f"  [bgm] {Path(m.src).name} 实测 {lufs:.1f} LUFS → "
              f"{-18.0:+.1f} dB 增益归一到 -18")

    # ---- ffmpeg 输入（-t 为输入选项，须在 -i 前）----
    # clip_args 供分块渲染单独取每块所需输入；input_args 为全量输入
    clip_args = [["-ss", f"{c.in_}", "-t", f"{c.out - c.in_}", "-i", c.src]
                 for c in edl.timeline]
    input_args = []
    for _ca in clip_args:
        input_args += _ca
    for m in edl.music:
        input_args += ["-stream_loop", "-1", "-i", m.src]
    for _, wav, _ in nar_wavs:
        input_args += ["-i", str(wav)]
    cmd = ["ffmpeg", "-y", "-v", "error"] + input_args

    n = len(edl.timeline)
    bgm_first = n
    nar_first = n + len(edl.music)
    W, H = src_info[edl.timeline[0].src][2:4]

    # ---- 花字（阶段 7a）：配方 → ASS → subtitles 烧录 ----
    sub = ""
    cap_events = []
    caption_style = (edl.packaging.caption_style
                     if (edl.packaging and edl.packaging.caption_style)
                     else None)
    if caption_style:
        cap_events = _caption_events(edl, total)
        if cap_events:
            ass_path = tmp / "captions.ass"
            build_ass(cap_events, edl.packaging.caption_style,
                      W, H, ass_path)
            sub = (f",subtitles=filename={ass_path}:fontsdir="
                   f"{NOTO_DIR}")
            print(f"  [cap] 花字 {len(cap_events)} 条 × "
                  f"{edl.packaging.caption_style} 烧录")
        else:
            print("  [cap] caption_style 已设但无 captions/旁白内容，"
                  "跳过花字")

    # ---- 视频链 ----
    fc = []
    vbody = []                       # 每段 clip 的滤镜体（无输入/输出标签）
    for i, c in enumerate(edl.timeline):
        body = (f"setpts={(1/c.speed):.5f}*PTS,fps=24,settb=1/24,"
                f"scale={W}:{H},setsar=1,format=yuv420p"
                f"{_grade_filters(c)}")
        vbody.append(body)
        fc.append(f"[{i}:v]{body}[v{i}]")
    # starts[k]: clip k 独占段起点（成片时间线秒）；trans[k]: 进入 k 的转场
    starts = [0.0] * n
    trans = [None] * n
    cur = "[v0]"
    L = disp[0]
    for i in range(1, n):
        c = edl.timeline[i]
        starts[i] = L
        if c.transition_in is not None:
            d = c.transition_in.duration
            off = L - d
            fc.append(f"{cur}[v{i}]xfade=transition={c.transition_in.type}:"
                      f"duration={d:.3f}:offset={off:.3f}[x{i}]")
            trans[i] = ("xfade", c.transition_in.type, d)
            L = L + disp[i] - d
        else:
            # concat 输出 timebase 取自首输入（不保证 1/24），xfade 需两侧
            # timebase 一致，故统一 settb=1/24
            fc.append(f"{cur}[v{i}]concat=n=2:v=1:a=0,settb=1/24[x{i}]")
            trans[i] = ("concat", None, 0.0)
            L += disp[i]
        cur = f"[x{i}]"
    # 尾部黑场 + 标题
    if tail.black > 0:
        vpad = f"{cur}tpad=stop_mode=add:color=black:stop_duration={tail.black:.2f}"
        if tail.title:
            font = next((f for f in AUDIO_FONTS if Path(f).exists()), None)
            if font:
                st = total - tail.black
                vpad += (f",drawtext=fontfile={font}:text='{tail.title}'"
                         f":fontsize={H//12}:fontcolor=white:x=(w-text_w)/2:"
                         f"y=(h-text_h)/2:enable='between(t,{st:.2f},{total:.2f})'")
        fc.append(vpad + sub + "[vout]")
    else:
        fc.append(f"{cur}null{sub}[vout]")
    n_v_lines = len(fc)              # 之后均为音频链（分块渲染需拆开）

    # ---- 音频三层 ----
    a_labels = []
    src_db = {}
    for src in {c.src for c in edl.timeline}:
        if src_info[src][1]:
            src_db[src] = _integrated_lufs(src)
    i = 0
    for c in edl.timeline:
        if src_info[c.src][1]:
            db = (-14.0 - src_db[c.src]) if src_db.get(c.src) is not None else 0.0
            # 环境音按该 clip 在成片时间线的起点 adelay 对位
            # （否则 amix 全部从 t=0 混叠，音画错位 —— 全档位默认修复）
            delay = (f",adelay=delays={int(round(starts[i] * 1000))}:all=1"
                     if starts[i] > 0 else "")
            fc.append(f"[{i}:a]aresample=48000{_atempo_chain(c.speed)},"
                      f"volume={db:+.2f}dB,"
                      f"volume={c.audio.src_gain:.3f}{delay}[ao{i}]")
            a_labels.append(f"[ao{i}]")
        i += 1

    bgm_bus = None
    for j, m in enumerate(edl.music):
        seg = (f"[{bgm_first + j}:a]aresample=48000,"
               f"volume={bgm_db[j]:+.2f}dB,volume={m.gain:.3f}")
        if m.start_at > 0:
            seg += f",adelay=delays={int(round(m.start_at*1000))}:all=1"
        seg += f",atrim=0:{total:.3f}"
        if m.fade_in > 0:
            seg += f",afade=t=in:st={m.start_at:.2f}:d={m.fade_in:.2f}"
        if m.fade_out > 0:
            seg += (f",afade=t=out:st={total - m.fade_out:.2f}:"
                    f"d={m.fade_out:.2f}")
        fc.append(seg + f"[bgm{j}]")
    if len(edl.music) == 1:
        bgm_bus = "[bgm0]"
    elif edl.music:
        fc.append("".join(f"[bgm{j}]" for j in range(len(edl.music)))
                  + f"amix=inputs={len(edl.music)}:normalize=0[bgmbus]")
        bgm_bus = "[bgmbus]"

    nar_mix = None  # 进最终 amix 的旁白标签
    nar_key = None  # 给 sidechaincompress 做 duck 触发的旁白标签
    if nar_wavs:
        parts = []
        for k, (seg, wav, lufs) in enumerate(nar_wavs):
            db = -12.0 - lufs
            delay = (f",adelay=delays={int(round(seg.t*1000))}:all=1" if seg.t > 0
                     else "")
            fc.append(f"[{nar_first + k}:a]aresample=48000,"
                      f"volume={db:+.2f}dB,volume={seg.gain:.3f}"
                      f"{delay}[ns{k}]")
            parts.append(f"[ns{k}]")
        fc.append("".join(parts) +
                   f"amix=inputs={len(parts)}:normalize=0,apad=whole_dur="
                   f"{total:.3f},atrim=0:{total:.3f}[narbus]")
        if bgm_bus:
            # 有 BGM：旁白 asplit 分两路，key 给 sidechaincompress 做 duck
            fc[-1] += ";[narbus]asplit=2[nar_key_][nar_mix_]"
            nar_key, nar_mix = "[nar_key_]", "[nar_mix_]"
        else:
            # 无 BGM：不做 duck，旁白直接进最终混音（修复 asplit 输出悬空）
            nar_mix = "[narbus]"

    # duck：BGM 被旁白压（sidechaincompress 只吃 key 流不产出，旁白另走 asplit）
    if bgm_bus and nar_key:
        fc.append(f"{bgm_bus}{nar_key}sidechaincompress=threshold=0.02:"
                  f"ratio=6:attack=10:release=400[bgmdk]")
        a_labels.append("[bgmdk]")
        a_labels.append(nar_mix)
    elif bgm_bus:
        a_labels.append(bgm_bus)
    elif nar_mix:
        a_labels.append(nar_mix)

    map_aout = None
    if a_labels:
        mix_in = "".join(a_labels)
        fc.append(mix_in + f"amix=inputs={len(a_labels)}:normalize=0"
                   f":duration=longest,apad=whole_dur={total:.3f},"
                   f"atrim=0:{total:.3f}")
        if tail.audio_fade > 0:
            fc[-1] += (f",afade=t=out:st={total - tail.audio_fade:.2f}:"
                       f"d={tail.audio_fade:.2f}")
        fc[-1] += ",alimiter=limit=0.95,aresample=48000[aout]"
        map_aout = ["-map", "[aout]"]

    # ---- 分块渲染（内存护栏）：clip 多或片长长 → 按边界分块 ----
    # 长 xfade 链 ffmpeg 解码远快于消费，全片帧在 filtergraph 排队
    # （26 段/900s 实测 RSS 34GB 被内核 oom-killer SIGKILL 且 stderr 为空）
    if n > CHUNK_MAX_CLIPS or (total > CHUNK_MAX_SECONDS and n > 1):
        return _render_full_chunked(
            tmp=tmp, out=out, nvenc=nvenc, total=total, tail=tail,
            t_stage=t_stage, n=n, starts=starts, trans=trans, vbody=vbody,
            alines=fc[n_v_lines:],
            cap_events=cap_events, caption_style=caption_style,
            W=W, H=H, clip_args=clip_args, input_args=input_args)

    graph = ";\n".join(fc)
    (tmp / "graph.txt").write_text(graph)
    cmd += ["-filter_complex_script", str(tmp / "graph.txt"),
            "-map", "[vout]"] + (map_aout or [])
    cmd += nvenc + ["-c:a", "aac", "-b:a", "192k", "-t", f"{total:.3f}",
                    str(out)]
    (tmp / "cmd.txt").write_text(" ".join(cmd))
    t0 = time.monotonic()
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=1200)
    if r.returncode != 0:
        raise EditError(f"渲染失败:\n{r.stderr[-800:]}")
    t_stage["encode"] = time.monotonic() - t0
    print(f"  [render] 编码完成 {t_stage['encode']:.1f}s"
          + (f"（含 TTS {t_stage.get('tts', 0):.1f}s）"))

    # ---- stems 导出（调音证据：duck 后 BGM + 旁白单独成轨）----
    if args.emit_stems and bgm_bus and nar_wavs:
        sfc = []
        for j, m in enumerate(edl.music):
            seg = (f"[{j}:a]aresample=48000,"
                   f"volume={bgm_db[j]:+.2f}dB,volume={m.gain:.3f}")
            if m.start_at > 0:
                seg += f",adelay=delays={int(round(m.start_at*1000))}:all=1"
            seg += f",atrim=0:{total:.3f}"
            if m.fade_in > 0:
                seg += f",afade=t=in:st={m.start_at:.2f}:d={m.fade_in:.2f}"
            if m.fade_out > 0:
                seg += (f",afade=t=out:st={total - m.fade_out:.2f}:"
                        f"d={m.fade_out:.2f}")
            sfc.append(seg + f"[sbgm{j}]")
        bgm_b = ("[sbgm0]" if len(edl.music) == 1 else
                 "".join(f"[sbgm{j}]" for j in range(len(edl.music))) +
                 f"amix=inputs={len(edl.music)}:normalize=0[sbgmbus]")
        if len(edl.music) > 1:
            sfc.append(bgm_b)
        else:
            bgm_b = "[sbgm0]"
        parts = []
        for k, (seg, wav, lufs) in enumerate(nar_wavs):
            db = -12.0 - lufs
            delay = (f",adelay=delays={int(round(seg.t*1000))}:all=1" if seg.t > 0
                     else "")
            sfc.append(f"[{len(edl.music) + k}:a]aresample=48000,"
                       f"volume={db:+.2f}dB,volume={seg.gain:.3f}"
                       f"{delay}[sns{k}]")
            parts.append(f"[sns{k}]")
        sfc.append("".join(parts) +
                   f"amix=inputs={len(parts)}:normalize=0,apad=whole_dur="
                   f"{total:.3f},atrim=0:{total:.3f}[snar]"
                   ";[snar]asplit=2[snark][snarm]")
        sfc.append(f"{bgm_b}[snark]sidechaincompress=threshold=0.02:"
                   f"ratio=6:attack=10:release=400[sbgmdk]")
        sgraph = ";\n".join(sfc)
        Path(args.emit_stems).mkdir(parents=True, exist_ok=True)
        stem_cmd = ["ffmpeg", "-y", "-v", "error"]
        for m in edl.music:
            stem_cmd += ["-stream_loop", "-1", "-i", m.src]
        for _, wav, _ in nar_wavs:
            stem_cmd += ["-i", str(wav)]
        stem_cmd += ["-filter_complex", sgraph,
                     "-map", "[sbgmdk]", "-c:a", "pcm_s16le",
                     str(Path(args.emit_stems) / "bgm_ducked.wav"),
                     "-map", "[snarm]", "-c:a", "pcm_s16le",
                     str(Path(args.emit_stems) / "narration.wav")]
        r2 = subprocess.run(stem_cmd, capture_output=True, text=True,
                            timeout=600)
        if r2.returncode == 0:
            print(f"  [render] stems 已导出 → {args.emit_stems}")
        else:
            print(f"  [render] stems 导出失败（不影响成片）: "
                  f"{r2.stderr[-200:]}")
    return out


# ---------------- 阶段3：auto · LLM EDL 生成器 ----------------

BGM_BY_STYLE = {  # 相对项目根目录
    "wong_kar_wai": "edit_out/bgm/wong_bgm.wav",
    "nature_doc": "edit_out/bgm/nature_bgm.wav",
    "shaw": "edit_out/bgm/shaw_bgm.wav",
}

# 离线 TTS 兜底：edge-tts 彻底失败（断网等）时降级到本地 piper
# 语音包路径取自配置 piper_voice（模块顶部 _RESOLVED["piper_voice"]）。

# --style 未给（custom）时的中性默认，保证 auto 不挑风格也能跑
AUTO_CUSTOM = {
    "label": "自定义", "segment_len": [3, 10], "speed": [1.0, 1.0],
    "transitions": {"types": ["dissolve"], "duration": [0.5, 0.5]},
    "grade_preset": None, "src_gain": 0.4, "bgm": None,
    "narration_voice": "zh-CN-XiaoxiaoNeural", "narration_style": "自由",
    "tail": {"black": 1.0, "audio_fade": 2.0},
}


def _auto_cfg(style):
    """把 STYLE_RECIPES / AUTO_CUSTOM 归一成 auto 用的扁平配置。"""
    if style in STYLE_RECIPES:
        r = STYLE_RECIPES[style]
        return {
            "label": r["label"], "segment_len": r["segment_len"],
            "speed": r["speed"], "transitions": r["transitions"],
            "grade_preset": r["grade_preset"],
            "src_gain": sum(r["audio"]["src_gain"]) / 2,
            "bgm_gain": r["audio"]["bgm_gain"],
            "bgm": BGM_BY_STYLE.get(style),
            "narration_voice": r["narration_voice"] or "zh-CN-XiaoxiaoNeural",
            "narration_style": r["narration_style"], "tail": r["tail"],
        }
    return dict(AUTO_CUSTOM)


def _auto_prompt(segs_digest, prompt, target, cfg, n_hint):
    seg_lo, seg_hi = cfg["segment_len"]
    sp_lo, sp_hi = cfg["speed"]
    t_lo, t_hi = cfg["transitions"]["duration"]
    td_mid = (t_lo + t_hi) / 2
    return (
        "你是资深剪辑师，从素材段列表里选片、排序、掐点，产出一条成片的剪辑单。\n\n"
        f"【素材段】共 {segs_digest.count(chr(10)) + 1} 段候选"
        "（seg_id | 文件 | 源时间范围 | 最高高光分 | 内容摘要）\n"
        f"{segs_digest}\n\n"
        f"【用户要求】{prompt}\n"
        f"【成片风格】{cfg['label']}：片段原速时长 {seg_lo}-{seg_hi}s，"
        f"速度 speed={sp_lo}-{sp_hi}，相邻片段转场约 {td_mid:.1f}s\n"
        f"【目标时长】约 {target:.0f} 秒（成片总时长，转场会吃掉一点，"
        f"建议给约 {n_hint} 个片段，最多不超过 {int(n_hint * 1.4) + 1} 个）\n"
        f"【旁白风格】{cfg['narration_style']}\n"
        "【硬性规则】\n"
        "1. clips 的 in/out 必须落在所选 seg_id 同一行标注的时间范围内（含端点）；"
        "例如素材行 “s058 | … | 3885-3960s” 就只能给 in≥3885 且 out≤3960，"
        "不要用相邻行的时间；\n"
        "2. 顺序完全由叙事设计决定（倒序/插叙/打乱都行，听用户要求的）；"
        "structure_note 必须非空，用一句话说明叙事结构是怎么设计的；\n"
        "3. 选片必须挑选：只选高光分高、最贴合用户叙事的段，"
        "禁止按素材列表顺序把段落从头到尾罗列凑数；"
        "why 里写具体理由，每条 why 不超过 15 字；\n"
        f"4. narration 是成片内的旁白，t 为成片时间轴秒数，要和画面对位；"
        f"该风格不需要旁白就给空数组；\n"
        "5. 只输出一个 JSON 对象，无 markdown，无解释文字，结构：\n"
        '{"title": "成片标题（不超过12字）",\n'
        ' "structure_note": "叙事结构设计说明一句话",\n'
        ' "clips": [{"seg_id": "s012", "in": 130.0, "out": 136.5,'
        ' "speed": 0.7, "why": "选这段的原因"}],\n'
        ' "narration": [{"text": "一句旁白", "t": 5.0}]}'
    )


def _check_cutlist(obj, segs):
    """校验 LLM 剪辑单。返回 (clips, narration, err)：
    err 非 None → 硬性违规（引用不存在的段 / 大幅越界），打回重生成；
    小幅越界（≤2s）就地钳制并打印，不算失败。"""
    if not isinstance(obj, dict):
        return None, "输出不是 JSON 对象"
    clips = obj.get("clips")
    if not isinstance(clips, list) or len(clips) < 2:
        return None, "clips 缺失或少于 2 个片段"
    if len(clips) > 36:
        return None, f"clips 数量 {len(clips)} 超过 36，请精选到建议数量"
    seg_map = {s["seg_id"]: s for s in segs}
    clean, clamped = [], 0
    for i, c in enumerate(clips):
        if not isinstance(c, dict):
            return None, f"clips[{i}] 不是对象"
        sid = c.get("seg_id")
        try:
            a, b = float(c.get("in")), float(c.get("out"))
        except (TypeError, ValueError):
            return None, f"clips[{i}] 的 in/out 不是数字"
        try:
            spd = float(c.get("speed") or 1.0)
        except (TypeError, ValueError):
            return None, f"clips[{i}] 的 speed 不是数字"
        spd = min(2.0, max(0.25, spd))
        seg = seg_map.get(sid)
        if seg is not None and not (seg["in"] - 2 <= a and b <= seg["out"] + 2
                                    and a < seg["out"] - 0.5
                                    and b > seg["in"] + 0.5):
            seg = None  # 声明的段装不下这个时间范围 → 尝试按时间归属
        if seg is None:
            # LLM 常把 seg_id 错位一行但时间戳是对的：按时间范围自动改挂。
            # 候选限定在声明段的同一源文件内——A/B 两个源时间轴重叠，
            # 不限定文件会出现两个候选导致永远打回。
            src_hint = seg_map[sid]["src"] if sid in seg_map else None
            pool = [s for s in segs if s["src"] == src_hint] if src_hint \
                else segs
            cands = [s for s in pool
                     if s["in"] - 2 <= a and b <= s["out"] + 2
                     and a < s["out"] - 0.5 and b > s["in"] + 0.5]
            if len(cands) == 1:
                seg = cands[0]
                print(f"  [auto] clips[{i}] 声明 seg_id={sid} 但时间 "
                      f"[{a:.0f},{b:.0f}] 实际落在段 {seg['seg_id']} "
                      f"[{seg['in']:.0f},{seg['out']:.0f}]，已自动改挂")
                sid = seg["seg_id"]
            else:
                allow = (f"[{seg_map[sid]['in']:.0f}, "
                         f"{seg_map[sid]['out']:.0f}]"
                         if sid in seg_map else "（该 seg_id 不存在）")
                return None, (f"clips[{i}] 时间戳越界: in={a}, out={b}，"
                              f"段 {sid} 只允许 {allow}")
        na, nb = max(seg["in"], a), min(seg["out"], b)
        if (na, nb) != (a, b):
            clamped += 1
        if nb - na < 0.8:
            return None, f"clips[{i}] 有效时长不足 0.8s"
        clean.append({"seg_id": sid, "in": round(na, 3), "out": round(nb, 3),
                      "speed": round(spd, 3),
                      "why": str(c.get("why", ""))[:100]})
    narr_raw = obj.get("narration") or []
    narr = []
    for j, n in enumerate(narr_raw[:10]):
        if not isinstance(n, dict) or not str(n.get("text", "")).strip():
            return None, f"narration[{j}] 缺 text"
        try:
            t = float(n.get("t") or 0)
        except (TypeError, ValueError):
            return None, f"narration[{j}] 的 t 不是数字"
        narr.append({"text": str(n["text"]).strip()[:200],
                     "t": max(0.0, round(t, 2)), "gain": 1.0})
    narr.sort(key=lambda x: x["t"])
    if clamped:
        print(f"  [auto] 钳制 {clamped} 个小幅越界时间戳（≤2s，已贴段边界）")
    title = str(obj.get("title") or "AI CUT")[:24] or "AI CUT"
    note = str(obj.get("structure_note") or "")[:200]
    return {"title": title, "note": note, "clips": clean,
            "narration": narr}, None


def _solve_duration(clips, seg_map, target, trans_d, tail_black):
    """时长约束求解：按比例缩放各片段原速长度，迭代钳制到段边界内，
    使 Σ(out-in)/speed - 转场×(n-1) + tail_black ≈ target。"""
    n_junc = max(0, len(clips) - 1)
    want_disp = target - tail_black + trans_d * n_junc
    if want_disp <= 0:
        return
    for _ in range(12):
        cur = sum((c["out"] - c["in"]) / c["speed"] for c in clips)
        if abs(want_disp - cur) < 0.4:
            break
        k = want_disp / cur
        for c in clips:
            seg = seg_map[c["seg_id"]]
            L = c["out"] - c["in"]
            newL = max(0.8, L * (1 + (k - 1) * 0.85))  # 阻尼防振荡
            mid = (c["in"] + c["out"]) / 2
            ni = max(seg["in"], mid - newL / 2)
            no = min(seg["out"], ni + newL)
            ni = max(seg["in"], no - newL)
            c["in"], c["out"] = round(ni, 3), round(no, 3)


def _place_narration(cut, trans_d, total):
    """旁白落点求解：t 在成片长度内 → 直接用（钳到 [0, total-2]）；
    t 超出成片长度 → 视为源时间锚点，映射回覆盖该时刻的片段的成片位置
    （LLM 常把 t 写成源时间，此映射保住解说与画面的对位关系）。"""
    clips = cut["clips"]
    offs, t0 = [], 0.0
    for i, c in enumerate(clips):
        offs.append(t0)
        t0 += ((c["out"] - c["in"]) / c["speed"]
                - (trans_d if i + 1 < len(clips) else 0))
    out_n, unmapped = [], []
    for n in cut["narration"]:
        t = n["t"]
        if t > total * 1.05:
            hit = None
            for i, c in enumerate(clips):
                if c["in"] - 0.5 <= t <= c["out"] + 0.5:
                    tt = min(max(t, c["in"]), c["out"])
                    hit = offs[i] + (tt - c["in"]) / c["speed"]
                    break
            if hit is None:
                unmapped.append(n)
                continue
            print(f"  [auto] 旁白「{n['text'][:12]}…」t={t:.0f}s 是源时间，"
                  f"映射回成片 {hit:.1f}s")
            t = hit
        t = min(max(0.0, t), max(0.0, total - 2.0))
        out_n.append({**n, "t": round(t, 2)})
    if unmapped:
        # 均布回退：源时间锚点对不上所选片段时，按顺序均匀铺在成片
        # 时间轴上（与已落点保持 ≥2.5s 间距），保证解说词全量混入
        # 而不是整句丢弃。
        taken = [x["t"] for x in out_n]
        k = len(unmapped)
        for j, n in enumerate(unmapped):
            pos = (j + 1) / (k + 1) * max(total, 1.0)
            while any(abs(pos - p) < 2.5 for p in taken) and pos < total - 2:
                pos += 2.7
            pos = min(max(0.0, pos), max(0.0, total - 2.0))
            taken.append(pos)
            out_n.append({**n, "t": round(pos, 2)})
            print(f"  [auto] 旁白「{n['text'][:12]}…」t={n['t']:.0f}s 对不上"
                  f"所选片段，均布回退到成片 {pos:.1f}s")
    out_n.sort(key=lambda x: x["t"])
    cut["narration"] = out_n


def _build_edl(cut, style, cfg, folder, prompt, target, trans_d, seg_map):
    trans_types = cfg["transitions"]["types"]
    timeline = []
    for i, c in enumerate(cut["clips"]):
        seg = seg_map[c["seg_id"]]
        d = {"clip_id": f"a{i+1:02d}", "src": seg["src"],
             "in": c["in"], "out": c["out"], "speed": c["speed"],
             "audio": {"src_gain": round(cfg["src_gain"], 2)}}
        if i > 0:
            d["transition_in"] = {"type": trans_types[(i - 1) % len(trans_types)],
                                  "duration": trans_d}
        if cfg["grade_preset"]:
            d["grade"] = {"preset": cfg["grade_preset"]}
        timeline.append(d)
    music = []
    bgm = cfg["bgm"]
    if bgm and Path(bgm).expanduser().exists():
        music.append({"src": str(Path(bgm).expanduser()),
                      "gain": cfg["bgm_gain"],
                      "fade_in": 0.2 if style == "shaw" else 1.0,
                      "fade_out": cfg["tail"]["audio_fade"], "start_at": 0})
    else:
        print(f"  [auto] 未配置/找不到 BGM（{bgm}），成片将无音乐轨")
    narration = ({"voice": "edge_tts", "segments": cut["narration"]}
                 if cut["narration"] else None)
    cap_style = style if style in CAPTION_RECIPES else None
    return {
        "edl_version": "1.0",
        "meta": {"title": cut["title"], "target_duration": target,
                 "style": style, "source_folder": str(folder),
                 "prompt": prompt},
        "timeline": timeline, "music": music, "narration": narration,
        "packaging": ({"caption_style": cap_style} if cap_style
                      else None),
        "tail": {"black": cfg["tail"]["black"],
                 "title": cut["title"],
                 "audio_fade": cfg["tail"]["audio_fade"]},
    }


def cmd_auto(args):
    from types import SimpleNamespace
    t0 = time.monotonic()
    folder = Path(args.folder).resolve()
    if not folder.is_dir():
        raise EditError(f"素材夹不存在或不是目录: {folder}")

    # ---- timeline 定位 ----
    tl = Path(args.timeline).expanduser() if args.timeline else None
    if tl is None:
        for cand in (list(folder.glob("timeline*.json")) +
                     list((folder.parent / "edit_out").glob("timeline*.json")) +
                     list((folder.parent).glob("timeline*.json")) +
                     list(Path.cwd().glob("timeline*.json")) +
                     list((Path.cwd() / "edit_out").glob("timeline*.json"))):
            if cand.exists():
                tl = cand
                break
    if tl is None or not tl.exists():
        raise EditError(
            f"未找到素材索引 timeline（--timeline 指定，或先跑 index）。"
            f"已找过: {folder} / {folder.parent}/edit_out / 当前目录")
    data = json.loads(tl.read_text())
    segs = [s for s in data.get("segments", [])
            if str(Path(s["src"]).resolve()).startswith(str(folder) + "/")]
    if not segs:
        raise EditError(
            f"timeline 里没有落在素材夹内的段: {folder}"
            f"（空素材夹或素材未索引，先跑 index）")
    print(f"[auto] 素材 {len(segs)} 段（来自 {tl}），"
          f"{len({s['src'] for s in segs})} 个源文件")

    style = args.style or "custom"
    if style != "custom" and style not in STYLE_RECIPES:
        raise EditError(f"未知风格 {style!r}，可选: "
                        f"{'/'.join(STYLE_RECIPES)} 或 custom")
    cfg = _auto_cfg(style)
    # BGM 相对路径挂到工程根（edit_out 的上级）解析。
    # 兼容两种 timeline 布局：<root>/edit_out/xxx.json 与 <root>/edit_out/timelines/xxx.json：
    # 从 timeline 所在目录向上找到名为 edit_out 的目录，取其父级为工程根。
    p = tl.parent
    while p.name and p.name != "edit_out" and p.parent != p:
        p = p.parent
    root = p.parent if p.name == "edit_out" else tl.parent
    if cfg.get("bgm"):
        cfg["bgm"] = str(root / cfg["bgm"])

    # ---- LLM 选片 ----
    def _top_score(s):
        return max((h.get("score", 0) for h in (s.get("highlights") or [])),
                   default=0)

    # 候选池：全量段直接进提示词会让 LLM 顺着列表顺序罗列全部素材（实测），
    # 按高光分 + 时间均匀抽一个候选池，迫使 LLM 真正挑选取舍。
    seg_mid = sum(cfg["segment_len"]) / 2
    sp_mid = sum(cfg["speed"]) / 2 or 1.0
    n_hint = max(3, min(32, int(round((args.target - cfg["tail"]["black"]) /
                                       (seg_mid / sp_mid)))))
    want = min(28, max(10, n_hint * 2))
    by_src = {}
    for s in segs:
        by_src.setdefault(s["src"], []).append(s)
    if sum(len(v) for v in by_src.values()) > want:
        per = max(2, round(want / len(by_src)))
        pool = []
        for _src, lst in by_src.items():
            lst.sort(key=lambda s: s["in"])
            if len(lst) <= per:
                pool.extend(lst)
                continue
            step = len(lst) / per
            for j in range(per):
                b = lst[int(j * step):max(int(j * step) + 1,
                                          int((j + 1) * step))]
                pool.append(max(b, key=_top_score))
        pool.sort(key=lambda s: (s["src"], s["in"]))
        segs = pool
        # n_hint 不能超过池容量太多，否则 LLM 被迫复用片段、顺着池顺序堆砌
        n_hint = min(n_hint, max(3, len(pool) - 2))
        print(f"  [auto] 候选池：{len(segs)} 段"
              f"（高光分+时间均匀抽取，迫使 LLM 挑选取舍）")

    digest = "\n".join(
        f'{s["seg_id"]} | {Path(s["src"]).name} | {s["in"]:.0f}-{s["out"]:.0f}s'
        f' | 高光{_top_score(s)}分 | {s.get("summary", "")[:80]}'
        for s in segs)
    base_prompt = _auto_prompt(digest, args.prompt, args.target, cfg, n_hint)

    if getattr(args, "director", "local") == "cloud":
        ccfg = _load_cloud_cfg(args.cloud_config)
        director = CloudLLM(ccfg)
        print(f"[auto] 云端导演已启用：{ccfg['base_url']} · 模型 {ccfg['model']}")
    else:
        if MODEL_PATH is None:
            raise EditError("尚未配置视觉模型目录，请在工作台设置中选择（或用 --director cloud）")
        director = VLM()
    fault_json = int(os.environ.get("EDIT_AUTO_FAULT_JSON", "0"))
    fault_bounds = os.environ.get("EDIT_AUTO_FAULT_BOUNDS") == "1"
    cut, feedback, gen_total = None, "", 0.0
    attempts = 0
    for attempt in range(1, args.max_retries + 1):
        attempts = attempt
        prompt = base_prompt + (
            f"\n\n【上一轮输出被打回，错误如下，必须修正】\n{feedback}"
            if feedback else "")
        t1 = time.monotonic()
        out = director.chat(prompt, max_new_tokens=4600)
        gen_s = time.monotonic() - t1
        gen_total += gen_s
        print(f"  [auto] LLM 第{attempt}轮生成 {gen_s:.1f}s，"
              f"输出 {len(out)} 字符")
        if fault_json >= attempt:
            print(f"  [auto][注错] 第{attempt}轮响应注入损坏 JSON（重试环测试）")
            out = out[:max(1, len(out) // 2)]  # 从中截断制造非法 JSON
        obj = _parse_json(out)
        if obj is None:
            feedback = ("上次输出不是合法 JSON（可能被截断），"
                        "请控制篇幅、只输出完整 JSON 对象。")
            print(f"  [auto] 第{attempt}轮 JSON 解析失败 → 重试")
            continue
        if fault_bounds and attempt == 1 and isinstance(obj.get("clips"), list) \
                and obj["clips"]:
            obj["clips"][0]["out"] = 99999.0
            print("  [auto][注错] 第1轮有效响应注入越界时间戳（打回重生成测试）")
        cut, err = _check_cutlist(obj, segs)
        if err is None:
            break
        feedback = err
        print(f"  [auto] 第{attempt}轮校验打回: {err} → 重试")
        cut = None
    if cut is None:
        raise EditError(f"LLM 生成 {args.max_retries} 轮仍不合规，放弃。"
                       f"最后错误: {feedback}")

    # 叙事钳制：提示词明确要求倒序时，源时间戳必须非升序；LLM 局部
    # 顺序不对就按源时间降序重排（等价于钳制，不静默——打印说明）。
    if any(k in args.prompt for k in ("倒序", "逆序", "倒叙")):
        if not all(cut["clips"][i]["in"] >= cut["clips"][i + 1]["in"]
                   for i in range(len(cut["clips"]) - 1)):
            cut["clips"].sort(key=lambda c: -c["in"])
            print(f"  [auto] 倒序叙事钳制：LLM 片段顺序未完全降序，"
                  f"已按源时间降序重排 {len(cut['clips'])} 个片段")

    # ---- 时长求解 ----
    seg_map = {s["seg_id"]: s for s in segs}
    t_lo, t_hi = cfg["transitions"]["duration"]
    trans_d = round((t_lo + t_hi) / 2, 2)
    _solve_duration(cut["clips"], seg_map, args.target, trans_d,
                    cfg["tail"]["black"])
    pred_total = (sum((c["out"] - c["in"]) / c["speed"] for c in cut["clips"])
                  - trans_d * max(0, len(cut["clips"]) - 1)
                  + cfg["tail"]["black"])
    _place_narration(cut, trans_d, pred_total)

    # ---- 组装 EDL 并渲染 ----
    edl = _build_edl(cut, style, cfg, folder, args.prompt, args.target,
                     trans_d, seg_map)
    # 阶段 7b：封面设置并入 EDL（packaging.cover；读失败/未启用则跳过）
    if getattr(args, "cover_config", ""):
        cc_path = Path(args.cover_config)
        if cc_path.is_file():
            try:
                cov = json.loads(cc_path.read_text(encoding="utf-8"))
                if isinstance(cov, dict) and cov.get("enabled"):
                    edl.setdefault("packaging", {})["cover"] = cov
                    print("[auto] 封面配置已并入 EDL（packaging.cover）")
            except Exception as e:
                print(f"[auto] 封面配置读取失败，忽略: {e}")
    # 阶段 7c：片头片尾设置并入 EDL（packaging.intro/outro）
    if getattr(args, "intro_config", ""):
        ic_path = Path(args.intro_config)
        if ic_path.is_file():
            try:
                io_cfg = json.loads(ic_path.read_text(encoding="utf-8"))
                if isinstance(io_cfg, dict):
                    pk = edl.setdefault("packaging", {})
                    if io_cfg.get("intro", {}).get("enabled"):
                        pk["intro"] = io_cfg["intro"]
                        print("[auto] 片头配置已并入 EDL"
                              "（packaging.intro）")
                    if io_cfg.get("outro", {}).get("enabled"):
                        pk["outro"] = io_cfg["outro"]
                        print("[auto] 片尾配置已并入 EDL"
                              "（packaging.outro）")
            except Exception as e:
                print(f"[auto] 片头片尾配置读取失败，忽略: {e}")
    # 阶段 7d：贴纸/音效设置并入 EDL（packaging.stickers/sfx）
    if getattr(args, "fx_config", ""):
        fc_path = Path(args.fx_config)
        if fc_path.is_file():
            try:
                fx_cfg = json.loads(fc_path.read_text(encoding="utf-8"))
                if isinstance(fx_cfg, dict):
                    pk2 = edl.setdefault("packaging", {})
                    for k in ("stickers", "sfx"):
                        if isinstance(fx_cfg.get(k), list) and fx_cfg[k]:
                            pk2[k] = fx_cfg[k]
                            print(f"[auto] {k} 配置已并入 EDL"
                                  f"（packaging.{k}）")
            except Exception as e:
                print(f"[auto] 贴纸/音效配置读取失败，忽略: {e}")
    # 阶段 7e：平台导出设置并入 EDL（packaging.platforms）
    if getattr(args, "platforms_config", ""):
        pc_path = Path(args.platforms_config)
        if pc_path.is_file():
            try:
                pl_cfg = json.loads(pc_path.read_text(encoding="utf-8"))
                if (isinstance(pl_cfg, dict)
                        and isinstance(pl_cfg.get("platforms"), list)
                        and pl_cfg["platforms"]):
                    edl.setdefault("packaging", {})["platforms"] = \
                        pl_cfg["platforms"]
                    print("[auto] 平台导出配置已并入 EDL"
                          "（packaging.platforms）")
            except Exception as e:
                print(f"[auto] 平台导出配置读取失败，忽略: {e}")
    if args.out_dir:
        out_dir = Path(args.out_dir)
    elif _RESOLVED["output_root"] is not None:
        out_dir = _RESOLVED["output_root"] / "edit"
    else:
        raise EditError("尚未配置产物目录，请在工作台设置中选择（或用 --out-dir 指定）")
    out_dir.mkdir(parents=True, exist_ok=True)
    slug = (style if style != "custom" else "cut") + f"_{int(args.target)}s"
    edl_path = out_dir / f"{slug}.edl.json"
    edl_path.write_text(json.dumps(edl, ensure_ascii=False, indent=1))
    edl_obj = _load_edl(edl_path)  # 生成物同样过 pydantic 严格校验
    print(f"[auto] EDL 已生成并过校验 → {edl_path}")

    rargs = SimpleNamespace(edl=str(edl_path),
                            out=str(out_dir / f"{slug}.mp4"),
                            emit_stems="", keep_tmp=False)
    out_mp4 = cmd_render(rargs)

    # ---- 时长/选片报告 ----
    dur = ffprobe_meta(Path(out_mp4))["duration"]
    err_pct = (dur - args.target) / args.target * 100
    picks = [{"clip": f"a{i+1:02d}", "seg_id": c["seg_id"],
              "in": c["in"], "out": c["out"], "speed": c["speed"],
              "seg_top_highlight": _top_score(seg_map[c["seg_id"]]),
              "why": c["why"]}
             for i, c in enumerate(cut["clips"])]
    report = {
        "prompt": args.prompt, "style": style, "target_s": args.target,
        "measured_s": round(dur, 2), "duration_error_pct": round(err_pct, 2),
        "llm": {"model": (getattr(args, "director", "local") == "cloud"
                         and _load_cloud_cfg(args.cloud_config).get("model"))
                        or (str(MODEL_PATH) if MODEL_PATH else ""),
                "attempts": attempts,
                "gen_time_s": round(gen_total, 1)},
        "structure_note": cut["note"],
        "timeline_in_order": [c["in"] for c in cut["clips"]],
        "picks": picks, "narration": cut["narration"],
        "total_time_s": round(time.monotonic() - t0, 1),
    }
    (out_dir / f"{slug}.report.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=1))
    print(f"[auto] 成片实测 {dur:.1f}s vs 目标 {args.target:.0f}s "
          f"→ 偏差 {err_pct:+.1f}%（验收线 ±10%）"
          f"{'【达标】' if abs(err_pct) <= 10 else '【超差】'}")
    print(f"[auto] 全流程 {time.monotonic()-t0:.1f}s → {out_mp4}")
    return out_mp4


def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)

    p1 = sub.add_parser("index")
    p1.add_argument("folder")
    p1.add_argument("--mode", choices=["scdet", "fast"], default="scdet")
    p1.add_argument("--threshold", type=float, default=15)
    p1.add_argument("--fast-interval", type=float, default=60)
    p1.add_argument("--max-seg-len", type=float, default=300)
    p1.add_argument("--min-seg-len", type=float, default=2)
    p1.add_argument("--frames", type=int, default=8)
    p1.add_argument("--no-vlm", action="store_true")
    p1.add_argument("--limit-segs", type=int, default=0)
    p1.add_argument("--out", default="timeline.json")
    p1.add_argument("--cache-dir", default="")
    p1.set_defaults(func=cmd_index)

    p2 = sub.add_parser("cuts")
    p2.add_argument("file")
    p2.add_argument("--probe-threshold", type=float, default=8)
    p2.add_argument("--gt")
    p2.add_argument("--key")
    p2.add_argument("--tiers", default="10,15,20")
    p2.add_argument("--save")
    p2.set_defaults(func=cmd_cuts)

    p3 = sub.add_parser("render")
    p3.add_argument("edl")
    p3.add_argument("--out", default="render_out.mp4")
    p3.add_argument("--emit-stems", default="")
    p3.add_argument("--keep-tmp", action="store_true")
    p3.set_defaults(func=cmd_render)

    p4 = sub.add_parser("styles")
    p4.set_defaults(func=cmd_styles)

    p5 = sub.add_parser("auto")
    p5.add_argument("--folder", required=True, help="素材文件夹")
    p5.add_argument("--prompt", required=True, help="剪辑要求（自然语言）")
    p5.add_argument("--target", type=float, required=True, help="目标时长（秒）")
    p5.add_argument("--style", default="", help="风格 key，缺省 custom")
    p5.add_argument("--timeline", default="", help="索引 timeline 路径（缺省自动找）")
    p5.add_argument("--out-dir", default="", help="产物目录；缺省取配置的产物目录/edit")
    p5.add_argument("--max-retries", type=int, default=3)
    p5.add_argument("--director", choices=["local", "cloud"], default="local",
                    help="EDL 导演：local=本地 Qwen3-VL（默认），cloud=云端 OpenAI 兼容接口")
    p5.add_argument("--cloud-config", default="",
                    help="云端导演配置 JSON 路径（--director cloud 时必填）")
    p5.add_argument("--cover-config", default="",
                    help="封面设置 JSON 路径（enabled 时并入 EDL 的 packaging.cover）")
    ap.add_argument("--intro-config", default="",
                    help="片头片尾设置 JSON 路径（enabled 时并入 EDL 的"
                         " packaging.intro/outro）")
    ap.add_argument("--fx-config", default="",
                    help="贴纸/音效设置 JSON 路径（packaging.stickers"
                         "/sfx）")
    p5.add_argument("--platforms-config", default="",
                    help="平台导出设置 JSON 路径（packaging.platforms）")
    p5.set_defaults(func=cmd_auto)

    args = ap.parse_args()
    try:
        args.func(args)
    except EditError as e:
        print(f"{e}", file=sys.stderr)
        sys.exit(2)


if __name__ == "__main__":
    main()
