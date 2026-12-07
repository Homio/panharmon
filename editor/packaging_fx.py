#!/usr/bin/env python3
"""阶段 7d：贴纸 + 音效包装（packaging.stickers / packaging.sfx）。

- 贴纸：Qwen-Image-2.1 RGBA 透明直出（8188，spike 已实证 alpha 干净），
  生成后按 alpha bbox 自动裁边；ffmpeg overlay 按时间窗烧录到正片。
- 音效：离线音效库 sfx_library/（make_sfx_library.py 程序化合成，
  Freesound 无 API 凭证不可达，接口与真实音效库一致可随时替换文件）；
  rubberband 变调（±6 半音）→ 音量 → adelay，混进正片原声（旁白
  sidechain duck 已在 _render_full 内烘好，本模块不动那套逻辑）。
- 设计决策：stickers/sfx 作为正片渲染后的独立 ffmpeg 后处理道，不改
  _render_full 的 filter graph —— 旧 EDL（无 stickers/sfx）零迁移硬约束
  天然成立，7c PASS 项零回退风险。
"""
import subprocess
import urllib.error
from pathlib import Path

from PIL import Image

BASE = Path(__file__).resolve().parent
SFX_DIR = BASE / "sfx_library"

# 九宫格：1=左上 2=上中 3=右上 4=左中 5=中 6=右中 7=左下 8=下中 9=右下
NINE_GRID = {g: (((g - 1) % 3 + 0.5) / 3, ((g - 1) // 3 + 0.5) / 3)
             for g in range(1, 10)}

# 三风格贴纸配方（风格归属与 7c 片尾体系一致）+ 样片音效建议
STICKER_RECIPES = {
    "wong_kar_wai": {
        "prompt": "复古电影票根贴纸，暖黄纸面配霓虹粉描边，做旧质感，"
                  "票面上只有抽象线条装饰不含任何文字，居中构图，"
                  "纯透明背景，PNG alpha 通道，主体边缘干净，无任何底色无边框",
        "grid": 3, "offset_x": -12, "offset_y": 14,
        "scale": 0.26, "opacity": 0.9, "start": 3.0, "end": 9.0,
        "sfx": [("whoosh_soft", 2.90, 0.55, 0.0),
                ("ding", 3.05, 0.50, 0.0)]},
    "nature_doc": {
        "prompt": "手绘水彩风小型罗盘贴纸，米色线稿配淡彩，博物志插画风格，"
                  "圆形罗盘带刻度与指针，居中构图，纯透明背景，"
                  "PNG alpha 通道，主体边缘干净，无任何底色无边框",
        "grid": 7, "offset_x": 14, "offset_y": -10,
        "scale": 0.30, "opacity": 0.85, "start": 8.0, "end": 15.0,
        "sfx": [("birds", 7.90, 0.50, 0.0),
                ("water_drop", 8.60, 0.55, 2.0)]},
    "shaw": {
        "prompt": "朱红色篆刻印章贴纸，方形印面带石纹磨损质感，白色抽象"
                  "印文图形不含任何文字，居中构图，纯透明背景，"
                  "PNG alpha 通道，主体边缘干净，无任何底色无边框",
        "grid": 9, "offset_x": -10, "offset_y": -12,
        "scale": 0.20, "opacity": 0.90, "start": 5.0, "end": 11.0,
        "sfx": [("boom_soft", 4.95, 0.60, -2.0),
                ("chime", 5.10, 0.45, 3.0)]},
}


def gen_sticker(prompt, out_png, size=768, seed=None):
    """Qwen-Image-2.1 RGBA 透明直出 → alpha bbox 自动裁边。
    返回 dict(out, w, h, rgba, semi_pct, opaque_pct, seed)。"""
    from gen_cover_ai import build_workflow, submit_and_wait, _fetch, NEG
    neg = NEG + (", background, white background, black background, "
                 "solid background, border, frame, text, letters")
    out_png = Path(out_png)
    out_png.parent.mkdir(parents=True, exist_ok=True)
    info = submit_and_wait(build_workflow(prompt, neg, size, size, seed))
    raw = out_png.with_suffix(".raw.png")
    raw.write_bytes(_fetch(info))
    im = Image.open(raw)
    rgba = im.mode == "RGBA"
    im = im.convert("RGBA")
    bbox = im.getchannel("A").getbbox()
    if bbox:
        im = im.crop(bbox)
    a = im.getchannel("A")
    n = im.width * im.height
    semi = sum(1 for v in a.getdata() if 0 < v < 250) / max(n, 1)
    opaque = sum(1 for v in a.getdata() if v >= 250) / max(n, 1)
    im.save(out_png)
    raw.unlink()
    return {"out": str(out_png), "w": im.width, "h": im.height,
            "rgba": rgba, "semi_pct": round(semi * 100, 2),
            "opaque_pct": round(opaque * 100, 2)}


def resolve_sfx(name, sfx_dir=None):
    """name（如 whoosh_soft）→ sfx_library 下的 wav 路径；找不到返回 None。"""
    d = Path(sfx_dir) if sfx_dir else SFX_DIR
    if not name or "/" in name or ".." in name or "\\" in name:
        return None
    for p in sorted(d.rglob(f"{name}.wav")):
        return p
    return None


def _ffprobe_dur(p):
    r = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration",
         "-of", "csv=p=0", str(p)], capture_output=True, text=True,
        timeout=60)
    return float(r.stdout.strip())


def apply_fx(src_mp4, dst_mp4, stickers, sfxes, sfx_dir=None,
             vw=None, vh=None):
    """单次 ffmpeg 后处理道：贴纸 overlay + 音效混入。

    stickers: [{image, grid, offset_x, offset_y, start, end, scale, opacity}]
    sfxes:    [{name, start, volume, pitch(半音)}]
    返回 report dict；无 stickers/sfx 时直接返回 None（调用方跳过）。"""
    src_mp4, dst_mp4 = Path(src_mp4), Path(dst_mp4)
    if not stickers and not sfxes:
        return None
    if vw is None or vh is None:
        r = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "v:0",
             "-show_entries", "stream=width,height", "-of", "csv=p=0",
             str(src_mp4)], capture_output=True, text=True, timeout=60)
        vw, vh = (int(x) for x in r.stdout.strip().split(","))
    cmd = ["ffmpeg", "-y", "-v", "error", "-i", str(src_mp4)]
    fc = []
    # ---- 贴纸 ----
    vcur = "0:v"
    for k, st in enumerate(stickers):
        im = Image.open(st["image"])
        sh = max(8, int(vh * float(st["scale"])))
        sw = max(8, round(im.width * sh / max(im.height, 1)))
        cmd += ["-i", str(st["image"])]
        gx, gy = NINE_GRID[int(st.get("grid", 5))]
        ox, oy = int(st.get("offset_x", 0)), int(st.get("offset_y", 0))
        x = int(vw * gx) - sw // 2 + ox
        y = int(vh * gy) - sh // 2 + oy
        op = min(1.0, max(0.05, float(st.get("opacity", 0.9))))
        s, e = float(st["start"]), float(st["end"])
        fc.append(f"[{k + 1}:v]scale={sw}:{sh},format=rgba,"
                  f"colorchannelmixer=aa={op:.3f}[st{k}]")
        nl = f"v{k + 1}"
        fc.append(f"[{vcur}][st{k}]overlay=x={x}:y={y}:"
                   f"enable='between(t,{s:.3f},{e:.3f})'[{nl}]")
        vcur = nl
    if stickers:
        # 末段补像素格式，保证 yuv420p 输出
        fc.append(f"[{vcur}]format=yuv420p[vout]")
        map_v = ["-map", "[vout]"]
        cv = ["-c:v", "libx264", "-preset", "medium", "-crf", "18"]
    else:
        map_v = ["-map", "0:v"]
        cv = ["-c:v", "copy"]
    # ---- 音效 ----
    if sfxes:
        cmd += ["-i", str(src_mp4)]  # 原声一份做 amix 基底
        a0 = len(stickers) + 1        # 原声在输入表的下标
        parts = [f"[{a0}:a]aresample=48000[abase]"]
        for j, sx in enumerate(sfxes):
            wav = resolve_sfx(sx["name"], sfx_dir)
            if wav is None:
                raise FileNotFoundError(f"音效库中找不到 {sx['name']!r}")
            cmd += ["-i", str(wav)]
            pitch = 2 ** (float(sx.get("pitch", 0)) / 12)
            vol = min(2.0, max(0.0, float(sx.get("volume", 0.6))))
            ms = int(round(float(sx["start"]) * 1000))
            ai = a0 + 1 + j
            parts.append(
                f"[{ai}:a]aresample=48000,rubberband=pitch={pitch:.4f},"
                f"volume={vol:.3f},afade=t=in:st=0:d=0.02,"
                f"adelay=delays={ms}:all=1[sx{j}]")
        amix_in = "[abase]" + "".join(f"[sx{j}]" for j in range(len(sfxes)))
        fc.append(";".join(parts) +
                  ";" + amix_in + "amix=inputs=" + str(len(parts)) +
                  ":normalize=0:duration=first,alimiter=limit=0.95,"
                  "aresample=48000[aout]")
        map_a = ["-map", "[aout]"]
        ca = ["-c:a", "aac", "-b:a", "192k"]
    else:
        map_a = ["-map", "0:a?"]
        ca = ["-c:a", "copy"]
    graph = ";\n".join(fc)
    gtxt = dst_mp4.with_suffix(".fxgraph.txt")
    gtxt.write_text(graph)
    cmd += ["-filter_complex_script", str(gtxt)] + map_v + map_a + cv + ca
    cmd += ["-movflags", "+faststart", str(dst_mp4)]
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=900)
    if r.returncode != 0:
        raise RuntimeError("apply_fx 失败: " + r.stderr[-800:])
    gtxt.unlink()
    return {"out": str(dst_mp4), "stickers": len(stickers),
            "sfx": len(sfxes), "vw": vw, "vh": vh}


def sticker_spec_from_recipe(style, image, sfx_list=None):
    """把 STICKER_RECIPES[style] + 实际贴纸图拼成 apply_fx 的 sticker dict。"""
    r = STICKER_RECIPES[style]
    return {"image": str(image), "grid": r["grid"],
            "offset_x": r["offset_x"], "offset_y": r["offset_y"],
            "start": r["start"], "end": r["end"],
            "scale": r["scale"], "opacity": r["opacity"]}, \
        [{"name": n, "start": s, "volume": v, "pitch": p}
         for n, s, v, p in (sfx_list or r["sfx"])]
