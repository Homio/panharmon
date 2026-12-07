#!/usr/bin/env python3
"""阶段 7c：片头片尾生成与拼接包装（Spike 文档第四/八节）。

链路：
  片头 = Qwen-Image-2.1 生成风格底图（8188，复用 7b 模型）
         → PIL 压风格片名大字（7a 配方字体）
         → MiniMax H3 I2V（first_frame，fl2va + turbo 快档）出 3-5s 动画
         → 归一化（scale/fps/fade/afade + H264/AAC）
  片尾 = 静态卡（PIL）+ 淡入淡出 + 静音轨（从简）
  拼接 = ffmpeg filter_complex concat + 正片 BGM 头部 0.8s 闪避淡入
  校验 = 时长/黑帧/爆音/声画同步 定量验证（verify_packaged）

红线：GPU0 观察 ComfyUI 换页（H3 与 Qwen 互挤不超物理显存）；
/tmp 不落中间产物（全部落 stage7c 任务目录）。
"""
import argparse
import json
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

from gen_cover_ai import NEG, _fetch, build_workflow, submit_and_wait

COMFY = "http://127.0.0.1:8188"
IW, IH = 1344, 768          # H3 原生横版画幅（16 倍数）

# ---- H3 模型（与 webui/app.py t2v 档一致：fl2va + turbo 8 步）----
H3UNET = "minimax_h3_fl2va_pruned_int8_convrot.safetensors"
H3LORA = "minimax_h3_fl2v_turbo_8step_v1.0_comfyui_bf16.safetensors"
H3CLIP = "qwen3vl_32b_minimax_h3_nvfp4_awq.safetensors"
H3VVAE = "minimax_h3_video_vae_fp16.safetensors"
H3AVAE = "minimax_h3_audio_vae_fp32.safetensors"

F_SERIF = "/usr/share/fonts/opentype/noto/NotoSerifCJK-Bold.ttc"
F_KAI = "/usr/share/fonts/truetype/arphic/ukai.ttc"
F_SANS_BLACK = "/usr/share/fonts/opentype/noto/NotoSansCJK-Black.ttc"
F_SANS_BOLD = "/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc"

# ---- 三风格配方（沿用 7a/7b 字体与配色基因）----
# r2 架构决策：PIL 压字为唯一文字层——motion prompt 一律不含标题
# 文字、去掉「标题卡」字样，并锚定「已有文字静止、不新增文字」，
# H3 I2V 只负责动画（避免 H3 自渲染错字与 PIL 层冗余）。
STYLES = {
    "wong_kar_wai": {
        "bg": ("电影感标题卡背景，城市黄昏雨后街道，霓虹光斑与湿地面倒影，"
               "暖金与墨绿色调，胶片颗粒质感，构图大气留白，无人物"),
        "font": F_SERIF, "fill": (232, 197, 137), "stroke": (38, 22, 8),
        "stroke_w": 4, "size": 168,
        "deco": "i n   t h e   m o o d   f o r   c i n e m a",
        "slogan": "每个黄昏，都值得被记住",
        "motion": ("电影画面：逐帧不连续的抽帧质感，极慢动作镜头推近，"
                   "画面光影轻微呼吸浮动，雨夜霓虹光斑柔和闪烁，胶片颗粒"
                   "微动，画面四周轻微暗角。画面中已有的文字保持静止原样，"
                   "不新增任何文字。声音：慵懒的爵士钢琴独奏，细雨环境声，"
                   "弦乐缓慢渐强。"),
    },
    "nature_doc": {
        # D1/D3①：底图锁「城市天际线+黄昏」，扣题「城市黄昏」正片
        "bg": ("纪录片标题卡背景，黄昏城市天际线航拍，暖橙天光下的高楼"
               "剪影与街道华灯初上，天际线渐染金橙，纪录片质感，色调金黄"
               "温暖，构图开阔大气，无人物"),
        "font": F_SANS_BLACK, "fill": (255, 255, 255), "stroke": (10, 10, 10),
        "stroke_w": 5, "size": 160,
        # 注：deco 与成片标题错位（如「城市黄昏」配 wildlife
        # documentary）属测试数据组合问题，非 bug——CTO 终查裁定③。
        "deco": "w i l d l i f e   d o c u m e n t a r y",
        "slogan": "万物有灵，生生不息",
        "motion": ("纪录片画面：镜头极缓慢平稳横移掠过黄昏城市天际线，"
                   "暮色光影流动，楼宇轮廓渐次亮灯，暖云缓移。画面中已有"
                   "的文字保持静止原样，不新增任何文字。声音：开阔的黄昏"
                   "城市环境声，微风与远处车流，庄重的管弦乐渐起。"),
    },
    "shaw": {
        # D3①：底图锚定正片意象——飞鸟掠过 + 古朴剑器隐现
        "bg": ("邵氏武侠电影片头背景，水墨山水与疾风，远山云海翻涌，"
               "一只飞鸟掠过天际，古朴剑器意象隐现山间，红金色调大气"
               "磅礴，古典武侠气质，无人物无文字"),
        "font": F_KAI, "fill": (255, 255, 255), "stroke": (208, 2, 27),
        "stroke_w": 6, "size": 184,
        "deco": "a   s h a w   s t y l e   f i l m",
        "slogan": "江湖再见，后会有期",
        # 顺手项：「金色的光」显式绑定「远山云海的金色边缘」（治「风」
        # 字光晕伪影）；去文字锚定同上
        "motion": ("邵氏武侠电影画面：镜头缓缓拉开，疾风卷动云雾，远山"
                   "云海的金色边缘泛光流动，飞鸟掠影，水墨晕染层次推移。"
                   "画面中已有的文字保持静止原样，不新增任何文字。声音："
                   "一声浑厚的锣响，武打鼓点渐起，古筝刮奏，气势恢宏。"),
    },
}

NEG_BG = NEG + ", text, watermark, letters, words, characters, subtitles, logo"


def _ffprobe(path, sel, entries):
    r = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", sel,
         "-show_entries", entries, "-of", "csv=p=0", str(path)],
        capture_output=True, text=True, timeout=60)
    if r.returncode != 0:
        raise RuntimeError(f"ffprobe {path} 失败: {r.stderr[-200:]}")
    return r.stdout.strip()


def probe_dur(path):
    return float(_ffprobe(path, "v:0", "stream=duration"))


def probe_vwvh(path):
    w, h = _ffprobe(path, "v:0", "stream=width,height").split(",")[0:2]
    return int(w), int(h)


# ---------------- 片头：底图 → 压字 → I2V ----------------

def gen_bg(style, out_png):
    """Qwen-Image-2.1 风格底图（无文字），1344x768。"""
    t0 = time.time()
    info = submit_and_wait(build_workflow(STYLES[style]["bg"], NEG_BG,
                                          IW, IH))
    out_png.write_bytes(_fetch(info))
    dt = time.time() - t0
    im = Image.open(out_png)
    assert im.size == (IW, IH), f"底图尺寸异常 {im.size}"
    return dt


def compose_card(style, title, out_png, bg_png):
    """底图 + 片名大字 + 英文装饰行（文字 100% 可控，不走 AI 直出）。"""
    st = STYLES[style]
    bg = Image.open(bg_png).convert("RGBA")
    ov = Image.new("RGBA", (IW, IH), (0, 0, 0, 0))
    d = ImageDraw.Draw(ov)
    # 中央暗化托底（提升文字可读性，不动底图主体气质）
    grad = Image.new("L", (1, 256), 0)
    for i in range(256):
        grad.putpixel((0, i), int(90 * (1 - abs(i - 128) / 128)))
    shade = grad.resize((IW, IH))
    ov = Image.alpha_composite(ov, Image.merge("RGBA", (
        Image.new("L", (IW, IH), 0), Image.new("L", (IW, IH), 0),
        Image.new("L", (IW, IH), 0), shade)))
    d = ImageDraw.Draw(ov)
    font = ImageFont.truetype(st["font"], st["size"])
    deco = ImageFont.truetype(F_SANS_BOLD, 30)
    # 片名（含柔和阴影 + 描边）
    bb = d.textbbox((0, 0), title, font=font)
    tw, th = bb[2] - bb[0], bb[3] - bb[1]
    x, y = (IW - tw) // 2 - bb[0], int(IH * 0.40) - bb[1]
    d.text((x + 5, y + 8), title, font=font, fill=(0, 0, 0, 110))
    d.text((x, y), title, font=font, fill=st["fill"],
           stroke_width=st["stroke_w"], stroke_fill=st["stroke"])
    # 英文装饰行
    bb2 = d.textbbox((0, 0), st["deco"], font=deco)
    d.text(((IW - (bb2[2] - bb2[0])) // 2, int(IH * 0.60)),
           st["deco"], font=deco, fill=(255, 255, 255, 200))
    card = Image.alpha_composite(bg, ov).convert("RGB")
    card.save(out_png)
    return out_png


def upload_image(path):
    """上传首帧图到 ComfyUI input，返回服务端文件名。"""
    import uuid
    bnd = uuid.uuid4().hex
    data = Path(path).read_bytes()
    head = (f'--{bnd}\r\nContent-Disposition: form-data; name="image"; '
            f'filename="{Path(path).name}"\r\n'
            f'Content-Type: image/png\r\n\r\n').encode()
    body = head + data + f"\r\n--{bnd}--\r\n".encode()
    req = urllib.request.Request(
        COMFY + "/upload/image", data=body,
        headers={"Content-Type": f"multipart/form-data; boundary={bnd}"})
    resp = json.loads(urllib.request.urlopen(req, timeout=120).read())
    return resp["name"]


def snap_frames(dur, fps=24):
    """H3 帧数吸附 17k+5 网格（124≈5s）。"""
    need = dur * fps
    k = 0
    while 17 * k + 5 < need:
        k += 1
    return 17 * k + 5


def build_i2v(prompt, image_name, length):
    wf = {
        "1": {"class_type": "UNETLoader",
              "inputs": {"unet_name": H3UNET, "weight_dtype": "default"}},
        "2": {"class_type": "LoraLoaderModelOnly",
              "inputs": {"model": ["1", 0], "lora_name": H3LORA,
                         "strength_model": 1.0}},
        "3": {"class_type": "CLIPLoader",
              "inputs": {"clip_name": H3CLIP, "type": "minimax",
                         "device": "default"}},
        "4": {"class_type": "VAELoader", "inputs": {"vae_name": H3VVAE}},
        "5": {"class_type": "VAELoader", "inputs": {"vae_name": H3AVAE}},
        "img": {"class_type": "LoadImage", "inputs": {"image": image_name}},
        "6": {"class_type": "MiniMaxH3ImageToVideo",
              "inputs": {"clip": ["3", 0], "vae": ["4", 0], "prompt": prompt,
                         "width": IW, "height": IH, "length": length,
                         "first_frame": ["img", 0]}},
    }
    import random
    seed = random.randint(0, 2 ** 47)
    wf["n"] = {"class_type": "RandomNoise",
               "inputs": {"noise_seed": seed,
                          "control_after_generate": "fixed"}}
    wf["g"] = {"class_type": "BasicGuider",
               "inputs": {"model": ["2", 0], "conditioning": ["6", 0]}}
    wf["k"] = {"class_type": "KSamplerSelect",
               "inputs": {"sampler_name": "res_multistep"}}
    wf["s"] = {"class_type": "BasicScheduler",
               "inputs": {"model": ["2", 0], "scheduler": "simple",
                          "steps": 8, "denoise": 1.0}}
    wf["x"] = {"class_type": "SamplerCustomAdvanced",
               "inputs": {"noise": ["n", 0], "guider": ["g", 0],
                          "sampler": ["k", 0], "sigmas": ["s", 0],
                          "latent_image": ["6", 1]}}
    wf["vd"] = {"class_type": "VAEDecode",
                "inputs": {"samples": ["x", 0], "vae": ["4", 0]}}
    wf["ad"] = {"class_type": "VAEDecodeAudio",
                "inputs": {"samples": ["x", 0], "vae": ["5", 0]}}
    wf["cv"] = {"class_type": "CreateVideo",
                "inputs": {"images": ["vd", 0], "fps": 24,
                           "audio": ["ad", 0], "bit_depth": "auto",
                           "color_space": "sRGB", "codec": "none"}}
    wf["sv"] = {"class_type": "SaveVideo",
                "inputs": {"video": ["cv", 0],
                           "filename_prefix": "video/stage7c",
                           "format": "auto"}}
    return wf, seed


def submit_and_wait_video(wf, timeout=1800):
    data = json.dumps({"prompt": wf, "client_id": "stage7c"}).encode()
    req = urllib.request.Request(
        COMFY + "/prompt", data=data,
        headers={"Content-Type": "application/json"})
    try:
        body = urllib.request.urlopen(req, timeout=30).read()
    except urllib.error.HTTPError as e:
        raise RuntimeError(
            "ComfyUI /prompt 拒绝(" + str(e.code) + ")" +
            str(e.read(), "utf-8")[:600])
    resp = json.loads(body)
    if resp.get("node_errors"):
        raise RuntimeError("工作流校验失败: " + json.dumps(
            resp["node_errors"], ensure_ascii=False)[:500])
    pid = resp["prompt_id"]
    t0 = time.time()
    while time.time() - t0 < timeout:
        time.sleep(3)
        h = json.loads(urllib.request.urlopen(
            COMFY + f"/history/{pid}", timeout=30).read())
        if pid in h:
            st = h[pid].get("status", {})
            errs = [m for m in st.get("messages", [])
                    if m and m[0] == "execution_error"]
            if errs:
                raise RuntimeError("ComfyUI 执行失败: " + json.dumps(
                    errs[0][1], ensure_ascii=False)[:400])
            for node_out in h[pid].get("outputs", {}).values():
                for key in ("gifs", "videos", "images"):
                    for it in node_out.get(key) or []:
                        if it.get("type", "output") == "output":
                            return it
            if st.get("completed"):
                raise RuntimeError("ComfyUI 完成但无视频输出")
    raise TimeoutError("等待 ComfyUI 出片超时")


def fetch_video(info):
    q = urllib.parse.urlencode(
        {"filename": info["filename"],
         "subfolder": info.get("subfolder", "video"),
         "type": "output"})
    return urllib.request.urlopen(COMFY + "/view?" + q, timeout=300).read()


def _nvenc():
    # 与 edit_cli _render_full 同档：nvenc p4 4M
    return ["-c:v", "h264_nvenc", "-preset", "p4", "-b:v", "4M",
            "-pix_fmt", "yuv420p"]


def normalize_intro(raw_mp4, out_mp4, w, h):
    """H3 原片 → 目标画幅/帧率归一化。视频仅开头淡入（结尾不压黑，
    保证 intro→正片拼接缝无黑帧）；音频尾部 1.2s 闪避淡出至静音，
    与正片 BGM 头部淡入形成交叉淡入感。"""
    src_d = probe_dur(raw_mp4)
    vf = (f"scale={w}:{h}:flags=lanczos,fps=24,"
          f"fade=t=in:d=0.5,format=yuv420p")
    af = f"afade=t=out:st={max(0.0, src_d - 1.2):.3f}:d=1.2"
    r = subprocess.run(
        ["ffmpeg", "-y", "-v", "error", "-i", str(raw_mp4),
         "-vf", vf, "-af", af] + _nvenc() +
        ["-c:a", "aac", "-ar", "48000", "-ac", "2", str(out_mp4)],
        capture_output=True, text=True, timeout=600)
    if r.returncode != 0:
        raise RuntimeError(f"intro 归一化失败: {r.stderr[-300:]}")
    return probe_dur(out_mp4)


def gen_intro(style, title, duration, out_dir, w, h):
    """完整片头链路：底图 → 压字 → I2V → 归一化。返回 (mp4, 报告)。"""
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    rep = {"style": style, "title": title}
    t_bg0 = time.time()
    bg = out_dir / "intro_bg.png"
    rep["bg_s"] = round(gen_bg(style, bg), 1)
    card = compose_card(style, title, out_dir / "intro_card.png", bg)
    rep["card"] = str(card)
    length = snap_frames(duration)
    rep["frames"] = length
    name = upload_image(card)
    wf, seed = build_i2v(STYLES[style]["motion"], name, length)
    rep["seed"] = seed
    t_i2v0 = time.time()
    info = submit_and_wait_video(wf)
    raw = out_dir / "intro_raw.mp4"
    raw.write_bytes(fetch_video(info))
    rep["i2v_s"] = round(time.time() - t_i2v0, 1)
    out = out_dir / "intro.mp4"
    rep["raw_d"] = round(probe_dur(raw), 2)
    rep["out_d"] = round(normalize_intro(raw, out, w, h), 2)
    rep["total_s"] = round(time.time() - t_bg0, 1)
    print(f"[intro] {style}「{title}」 {length}f={rep['out_d']}s "
          f"底图 {rep['bg_s']}s + I2V {rep['i2v_s']}s = {rep['total_s']}s")
    return out, rep


# ---------------- 片尾：静态卡 + 淡入淡出 ----------------

def gen_outro(style, text, credit, duration, out_dir, w, h):
    """阶段 7c r2：三风格差异化片尾卡（UI 顾问 D2 方向落地）。
    wong=竖排繁体+暖黄光晕；nature=地球轮廓+英文摄制组名单（小写）；
    shaw=同心圆径向环晕底+朱红印泥方章（呼应片头红金）。
    静态卡 + 淡入淡出。"""
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    st = STYLES[style]
    card = Image.new("RGB", (IW, IH))
    d = ImageDraw.Draw(card)
    # 风格化暗底渐变（纵向）
    top, bot = {"wong_kar_wai": (28, 22, 16), "nature_doc": (10, 18, 26),
                "shaw": (26, 14, 11)}[style], (6, 6, 8)
    for y in range(IH):
        k = y / IH
        d.line([(0, y), (IW, y)],
               fill=tuple(int(top[i] * (1 - k) + bot[i] * k)
                         for i in range(3)))
    ov = Image.new("RGBA", (IW, IH), (0, 0, 0, 0))

    if style == "wong_kar_wai":
        # 暖黄光晕（径向渐变）
        glow = Image.new("L", (IW, IH), 0)
        gd = ImageDraw.Draw(glow)
        cx, cy, R = IW // 2, int(IH * 0.42), int(IH * 0.62)
        for r in range(R, 0, -3):
            gd.ellipse([cx - r, cy - int(r * 0.85), cx + r, cy + int(r * 0.85)],
                       fill=int(58 * (1 - r / R)))
        warm = Image.new("RGBA", (IW, IH), (238, 192, 122, 0))
        warm.putalpha(glow)
        ov = Image.alpha_composite(ov, warm)
        do = ImageDraw.Draw(ov)
        # 竖排繁体（双列，右起）：「每個黃昏」｜「都值得被記住」
        tmap = {"个": "個", "黄": "黃", "记": "記", "书": "書",
                "里": "裡", "后": "後"}
        vt = "".join(tmap.get(c, c) for c in text if c not in "，。！？,、")
        cols = [vt[:4], vt[4:]] if len(vt) > 4 else [vt]
        f_v = ImageFont.truetype(st["font"], 48)
        y_top = int(IH * 0.20)
        x_right = IW // 2 + 40
        x_left = IW // 2 - 40 - 48
        for col, xx in zip(cols, (x_right, x_left)):
            for i, ch in enumerate(col):
                do.text((xx, y_top + i * 66), ch, font=f_v,
                        fill=st["fill"], stroke_width=3,
                        stroke_fill=(30, 18, 6))
        f_credit = ImageFont.truetype(F_SANS_BOLD, 28)
        bb = do.textbbox((0, 0), credit, font=f_credit)
        do.text(((IW - (bb[2] - bb[0])) // 2 - bb[0],
                 int(IH * 0.86) - bb[1]), credit, font=f_credit,
                fill=(222, 200, 160, 220), stroke_width=1,
                stroke_fill=(0, 0, 0, 140))

    elif style == "nature_doc":
        do = ImageDraw.Draw(ov)
        # 地球轮廓（圆 + 赤道 + 两条经纬弧）
        cx, cy, R = IW // 2, int(IH * 0.28), int(IH * 0.17)
        lc = (168, 208, 188)
        do.ellipse([cx - R, cy - R, cx + R, cy + R], outline=lc, width=3)
        do.line([cx - R, cy, cx + R, cy], fill=lc, width=2)
        do.ellipse([cx - R // 2, cy - R, cx + R // 2, cy + R],
                   outline=lc, width=2)
        do.ellipse([cx - R, cy - R // 2, cx + R, cy + R // 2],
                   outline=lc, width=2)
        # 中文 slogan + 英文摄制组名单（小写）
        f_main = ImageFont.truetype(st["font"], 56)
        bb = do.textbbox((0, 0), text, font=f_main)
        do.text(((IW - (bb[2] - bb[0])) // 2 - bb[0], int(IH * 0.50) - bb[1]),
                text, font=f_main, fill=(255, 255, 255, 235),
                stroke_width=2, stroke_fill=(0, 0, 0, 150))
        f_en = ImageFont.truetype(F_SANS_BOLD, 27)
        for j, ln in enumerate(("filmed & edited by ai studio",
                                "original music & sound by ai",
                                "© 2026")):
            bb = do.textbbox((0, 0), ln, font=f_en)
            do.text(((IW - (bb[2] - bb[0])) // 2 - bb[0],
                     int(IH * 0.63) + j * 42 - bb[1]), ln, font=f_en,
                    fill=(198, 224, 208, 210))
        f_credit = ImageFont.truetype(F_SANS_BOLD, 25)
        bb = do.textbbox((0, 0), credit, font=f_credit)
        do.text(((IW - (bb[2] - bb[0])) // 2 - bb[0],
                 int(IH * 0.85) - bb[1]), credit, font=f_credit,
                fill=(235, 235, 235, 220), stroke_width=1,
                stroke_fill=(0, 0, 0, 140))

    else:  # shaw：同心圆径向环晕底 + 朱红印泥方章（呼应片头红金）
        ink = Image.new("L", (IW, IH), 0)
        ik = ImageDraw.Draw(ink)
        for r, a in ((int(IH * 0.52), 24), (int(IH * 0.38), 16),
                     (int(IH * 0.26), 10)):
            ik.ellipse([IW // 2 - r * 2, int(IH * 0.44) - r,
                        IW // 2 + r * 2, int(IH * 0.44) + r], fill=a)
        inko = Image.new("RGBA", (IW, IH), (150, 138, 126, 0))
        inko.putalpha(ink)
        ov = Image.alpha_composite(ov, inko)
        do = ImageDraw.Draw(ov)
        f_main = ImageFont.truetype(st["font"], 56)
        bb = do.textbbox((0, 0), text, font=f_main)
        do.text(((IW - (bb[2] - bb[0])) // 2 - bb[0], int(IH * 0.22) - bb[1]),
                text, font=f_main, fill=(240, 236, 228, 240),
                stroke_width=3, stroke_fill=(60, 30, 20))
        # 朱红印泥方章 + 竖排「出品」白字
        S = 150
        sx, sy = (IW - S) // 2, int(IH * 0.48)
        do.rounded_rectangle([sx, sy, sx + S, sy + S], radius=12,
                            fill=(196, 26, 34, 255))
        f_seal = ImageFont.truetype(st["font"], 56)
        for j, ch in enumerate("出品"):
            bb = do.textbbox((0, 0), ch, font=f_seal)
            do.text((sx + (S - (bb[2] - bb[0])) // 2 - bb[0],
                     sy + 14 + j * 66), ch, font=f_seal,
                    fill=(255, 250, 244, 255))
        f_credit = ImageFont.truetype(F_SANS_BOLD, 27)
        bb = do.textbbox((0, 0), credit, font=f_credit)
        do.text(((IW - (bb[2] - bb[0])) // 2 - bb[0],
                 int(IH * 0.86) - bb[1]), credit, font=f_credit,
                fill=(235, 228, 220, 220), stroke_width=1,
                stroke_fill=(0, 0, 0, 140))

    card = Image.alpha_composite(card.convert("RGBA"), ov).convert("RGB")
    png = out_dir / "outro_card.png"
    card.save(png)
    out = out_dir / "outro.mp4"
    r = subprocess.run(
        ["ffmpeg", "-y", "-v", "error", "-loop", "1", "-t", str(duration),
         "-i", str(png), "-f", "lavfi", "-t", str(duration),
         "-i", "anullsrc=r=48000:cl=stereo",
         "-vf", (f"scale={w}:{h}:flags=lanczos,fps=24,"
                 f"fade=t=in:d=0.6,fade=t=out:st={duration - 0.8:.3f}:"
                 f"d=0.8,format=yuv420p")] + _nvenc() +
        ["-c:a", "aac", "-ar", "48000", "-ac", "2", "-shortest",
         str(out)],
        capture_output=True, text=True, timeout=600)
    if r.returncode != 0:
        raise RuntimeError(f"outro 生成失败: {r.stderr[-300:]}")
    rep = {"style": style, "text": text, "out_d": round(
        probe_dur(out), 2)}
    print(f"[outro] {style}「{text}」 {rep['out_d']}s")
    return out, rep


# ---------------- 拼接 + 定量验证 ----------------

XFADE_D = 0.4   # seam A 交叉淡化时长（CTO D3②：0.3-0.5s 区间取中）


def concat_packaged(intro, main, outro, out_mp4, fade=XFADE_D):
    """片头+正片+片尾拼接（一次重编码统一参数）。
    r2 D3②：intro→main 改 xfade 交叉淡化（fade 秒），视频缩短 fade 秒；
    音频对 intro 尾部同步 atrim 同长，保持 A/V 一致。正片 BGM 头部
    0.8s 淡入保留（与片头尾部淡出形成交叉淡入感）。"""
    intro = Path(intro) if intro else None
    main = Path(main)
    outro = Path(outro) if outro else None
    w, h = probe_vwvh(main)
    if not ((intro and intro.is_file()) or (outro and outro.is_file())):
        return main
    present = [p for p in (intro, main, outro)
               if p is not None and Path(p).is_file()]
    idx = {p: i for i, p in enumerate(present)}
    n = len(present)
    use_x = intro is not None and intro in idx
    di = probe_dur(intro) if use_x else 0.0
    ins = []
    for p in present:
        ins += ["-i", str(p)]
    chains_v, chains_a = [], []
    for p in present:
        i = idx[p]
        chains_v.append(f"[{i}:v]scale={w}:{h},fps=24,setsar=1,"
                        f"settb=AVTB[v{i}]")
        a = f"[{i}:a]aformat=sample_rates=48000:channel_layouts=stereo"
        if p == main:                    # 闪避：正片 BGM 头部淡入
            a += ",afade=t=in:d=0.8"
            # 7e：正片尾部环境音突降 → 接片尾前补 0.3s 微淡出
            #（7c 复核实测片尾前 -32~-54dB 突降，属正片自带特性）
            if outro is not None and outro in idx:
                md = probe_dur(main)
                a += (f",afade=t=out:"
                      f"st={max(0.0, md - 0.3):.3f}:d=0.3")
        if use_x and p == intro:        # xfade 缩短量对齐：intro 音频截尾
            a += f",atrim=0:{max(0.0, di - fade):.3f},asetpts=PTS-STARTPTS"
        a += f"[a{i}]"
        chains_a.append(a)
    joins = []
    if use_x:
        off = max(0.0, di - fade)
        joins.append(f"[v{idx[intro]}][v{idx[main]}]"
                     f"xfade=transition=fade:duration={fade}:"
                     f"offset={off:.3f}[vx]")
        v_in = ["[vx]"] + [f"[v{i}]" for p, i in idx.items()
                           if p not in (intro, main)]
    else:
        v_in = [f"[v{i}]" for i in range(n)]
    if len(v_in) > 1:
        joins.append("".join(v_in) + f"concat=n={len(v_in)}:v=1:a=0[vout]")
    else:
        joins.append(f"{v_in[0]}null[vout]")
    joins.append("".join(f"[a{i}]" for i in range(n)) +
                 f"concat=n={n}:v=0:a=1[a]")
    fc = ";".join(chains_v + chains_a + joins)
    r = subprocess.run(
        ["ffmpeg", "-y", "-v", "error"] + ins +
        ["-filter_complex", fc, "-map", "[vout]", "-map", "[a]"] + _nvenc() +
        ["-c:a", "aac", "-ar", "48000", "-ac", "2", str(out_mp4)],
        capture_output=True, text=True, timeout=900)
    if r.returncode != 0:
        raise RuntimeError(f"concat 拼接失败: {r.stderr[-300:]}")
    return out_mp4


def _luma(png):
    im = Image.open(png).convert("L")
    px = list(im.getdata())
    n = len(px)
    mean = sum(px) / n
    var = sum((v - mean) ** 2 for v in px) / n
    return mean, var ** 0.5


def _vol_window(mp4, t0, t1, tmpdir):
    r = subprocess.run(
        ["ffmpeg", "-v", "info", "-ss", f"{t0}", "-t", f"{t1 - t0}",
         "-i", str(mp4), "-af", "volumedetect", "-f", "null", "-"],
        capture_output=True, text=True, timeout=120)
    mean = peak = None
    for ln in r.stderr.splitlines():
        if "mean_volume" in ln:
            mean = float(ln.split("mean_volume:")[1].split("dB")[0])
        if "max_volume" in ln:
            peak = float(ln.split("max_volume:")[1].split("dB")[0])
    return mean, peak


def verify_packaged(out_mp4, part_durs, tmpdir):
    """定量验证：时长/声画同步/拼接处黑帧/爆音。
    part_durs: 按顺序 [intro_d, main_d, outro_d]（None 段传 0）。"""
    out_mp4 = Path(out_mp4)
    tmpdir = Path(tmpdir)
    tmpdir.mkdir(parents=True, exist_ok=True)
    rep = {"parts": part_durs, "checks": {}}
    vd = float(_ffprobe(out_mp4, "v:0", "stream=duration"))
    ad = float(_ffprobe(out_mp4, "a:0", "stream=duration"))
    exp = sum(part_durs)
    rep["checks"]["duration"] = {
        "expect": round(exp, 2), "video": round(vd, 2),
        "audio": round(ad, 2),
        "pass": abs(vd - exp) <= 0.15 and abs(vd - ad) <= 0.05}
    # 拼接边界（intro→main、main→outro）
    b1 = part_durs[0]
    b2 = part_durs[0] + part_durs[1]
    bounds = [b for b in (b1, b2) if b > 0.5]
    # 黑帧缺陷口径：相邻采样帧 luma 悬崖>70 且其一为黑帧（硬切/闪黑）；
    # 渐变过渡（淡入淡出，含正片自带黑尾）不算缺陷。
    OFFS = (-0.083, -0.042, 0.0, 0.042, 0.083)
    bf = {"pass": True, "frames": []}
    pop = {"pass": True, "windows": []}
    for b in bounds:
        lumas = []
        for off in OFFS:
            png = tmpdir / f"bf_{b:.2f}_{off}.png"
            subprocess.run(["ffmpeg", "-y", "-v", "error", "-ss",
                            f"{max(0, b + off):.3f}", "-i", str(out_mp4),
                            "-frames:v", "1", str(png)],
                           capture_output=True, timeout=60)
            if png.exists():
                m, sd = _luma(png)
                black = m < 16 and sd < 8
                lumas.append(m)
                bf["frames"].append({"t": round(b + off, 3),
                                      "luma": round(m, 1),
                                      "std": round(sd, 1), "black": black})
        for i in range(1, len(lumas)):
            if abs(lumas[i] - lumas[i - 1]) > 70 and (
                    min(lumas[i], lumas[i - 1]) < 16):
                bf["pass"] = False
        for side in ((b - 0.5, b), (b, b + 0.5)):
            m, p = _vol_window(out_mp4, max(0, side[0]), side[1], tmpdir)
            pop["windows"].append({"t": round(side[0], 2),
                                   "mean_db": m, "peak_db": p})
        ws = pop["windows"][-2:]
        if all(w["mean_db"] is not None for w in ws):
            signed = ws[1]["mean_db"] - ws[0]["mean_db"]
            clip = any(w["peak_db"] is not None and w["peak_db"] > -0.1
                       for w in ws)
            # 爆音口径：削波 或 向上跳变>15dB（突然变响）；
            # 向下跳变是淡出方向，不构成爆音。
            if clip or signed > 15.0:
                pop["pass"] = False
            pop.setdefault("jumps", []).append(
                {"boundary": round(b, 2), "jump_db": round(signed, 1),
                 "clipping": clip})
    rep["checks"]["black_frames"] = bf
    rep["checks"]["audio_pop"] = pop
    rep["pass"] = all(rep["checks"][k]["pass"] for k in
                      ("duration", "black_frames", "audio_pop"))
    (out_mp4.parent / "packaging_report.json").write_text(
        json.dumps(rep, ensure_ascii=False, indent=1))
    return rep


def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    p1 = sub.add_parser("intro")
    p1.add_argument("--style", required=True, choices=list(STYLES))
    p1.add_argument("--title", required=True)
    p1.add_argument("--duration", type=float, default=4.0)
    p1.add_argument("--out-dir", required=True)
    p1.add_argument("--w", type=int, default=640)
    p1.add_argument("--h", type=int, default=360)
    p2 = sub.add_parser("outro")
    p2.add_argument("--style", required=True, choices=list(STYLES))
    p2.add_argument("--text", default="")
    p2.add_argument("--credit", default="AI 剪辑工坊 · 出品")
    p2.add_argument("--duration", type=float, default=3.0)
    p2.add_argument("--out-dir", required=True)
    p2.add_argument("--w", type=int, default=640)
    p2.add_argument("--h", type=int, default=360)
    args = ap.parse_args()
    if args.cmd == "intro":
        out, rep = gen_intro(args.style, args.title, args.duration,
                             args.out_dir, args.w, args.h)
    else:
        text = args.text or STYLES[args.style]["slogan"]
        out, rep = gen_outro(args.style, text, args.credit,
                             args.duration, args.out_dir, args.w, args.h)
    print(json.dumps(rep, ensure_ascii=False))


if __name__ == "__main__":
    main()
