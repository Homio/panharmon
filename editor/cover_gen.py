# -*- coding: utf-8 -*-
r"""阶段 7b 返修 · 封面管线 v2（挑帧+压字档）。

v2 整改（CTO 打回 B1/B2/B3）：
- B1/B2 竖屏构图：blur-fill 三风格统一，背景链改为
  cover 裁切放大 → 暗帧自适应 gamma 提亮（wong 死黑根因）→
  小半径模糊（保留隐约视觉信息，不再泥浆）→ 轻压暗；
  前景 contain + 投影分离。fill_rate() 定量死黑占比。
- B3 字体风格化：wong=衬线 / shaw=楷体书法感 / nature=黑体简洁，
  _load_font() 存在性检查 + 回退链，缺字体不崩（回退内置并告警）。
- xhs 标题上移 0.32（原 0.38 压模特面部）。

四平台尺寸：
- douyin  1080x1920 (9:16)   抖音
- xhs     1242x1656 (3:4)    小红书
- bilibili 1146x717 (16:9)   B站
- sph     1080x1260 (6:7)    视频号
"""
import subprocess
import tempfile
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw, ImageFilter, ImageFont

PLATFORMS = {
    "douyin":   {"size": (1080, 1920), "label": "抖音",
                 "safe": "upper", "max_title_ratio": 0.72,
                 "title_y": 0.38, "font_scale": 1.0},
    "xhs":      {"size": (1242, 1656), "label": "小红书",
                 "safe": "upper", "max_title_ratio": 0.72,
                 "title_y": 0.32, "font_scale": 0.92},
    "bilibili": {"size": (1146, 717), "label": "B站",
                 "safe": "center", "max_title_ratio": 0.80,
                 "title_y": 0.50, "font_scale": 1.0},
    "sph":      {"size": (1080, 1260), "label": "视频号",
                 "safe": "upper", "max_title_ratio": 0.72,
                 "title_y": 0.38, "font_scale": 1.0},
}

# ---- B3：风格化字体链（前→后逐级回退，全断则内置字体+告警）----
F_SERIF = "/usr/share/fonts/opentype/noto/NotoSerifCJK-Bold.ttc"
F_KAI = "/usr/share/fonts/truetype/arphic/ukai.ttc"
F_SANS_BLACK = "/usr/share/fonts/opentype/noto/NotoSansCJK-Black.ttc"
F_SANS_BOLD = "/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc"
FONT_CHAINS = {
    "wong_kar_wai": [F_SERIF, F_SANS_BLACK],   # 衬线：文艺片气质
    "shaw": [F_KAI, F_SERIF, F_SANS_BLACK],    # 楷体：武侠书法感
    "default": [F_SANS_BLACK, F_SANS_BOLD],   # nature 等：简洁黑体
}
FONT_FALLBACKS = [F_SANS_BOLD,
                  "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc"]


def _load_font(style, size):
    """B3：按风格选字体，带存在性检查与回退链；全断不崩（告警+内置）。"""
    chain = list(FONT_CHAINS.get(style, FONT_CHAINS["default"])) + FONT_FALLBACKS
    for p in chain:
        try:
            if p and Path(p).is_file():
                return ImageFont.truetype(p, size)
        except Exception:
            continue
    print(f"[cover][warn] style={style!r} 无可用 CJK 字体（回退链全断），"
          f"已回退内置字体，中文将无法渲染")
    return ImageFont.load_default()


# ---------------- 挑帧（不变） ----------------

def _frame_scores(src, t_list, tmpdir, tag):
    """抽帧并评分：拉普拉斯方差(清晰度) + 亮度适中度。返回 [(t, score)]。"""
    out = []
    for i, t in enumerate(t_list):
        f = Path(tmpdir) / f"{tag}_{i:03d}.png"
        r = subprocess.run(
            ["ffmpeg", "-v", "error", "-y", "-ss", f"{t:.3f}", "-i", src,
             "-frames:v", "1", str(f)], capture_output=True)
        if r.returncode != 0 or not f.exists():
            continue
        im = Image.open(f).convert("L")
        im.thumbnail((480, 480))
        a = np.asarray(im, dtype=np.float32)
        mean = a.mean() / 255.0
        lum = 1.0 - min(abs(mean - 0.5) / 0.5, 1.0) * 0.6
        lap = (-4 * a
               + np.roll(a, 1, 0) + np.roll(a, -1, 0)
               + np.roll(a, 1, 1) + np.roll(a, -1, 1))
        sharp = min(lap.var() / 800.0, 1.0)
        out.append((t, 0.65 * sharp + 0.35 * lum))
        f.unlink(missing_ok=True)
    return out


def pick_cover_frame(timeline, per_clip=4, min_len=1.0):
    """EDL timeline（clip dict 列表，含 src/in/out）→ 最佳封面帧 (src, t, score)。"""
    tmpdir = tempfile.mkdtemp(prefix="cover_pick_")
    best = (None, None, -1.0)
    try:
        for i, c in enumerate(timeline):
            dur = c["out"] - c["in"]
            if dur < min_len:
                continue
            step = max(dur / (per_clip + 1), 0.2)
            ts = [c["in"] + step * (k + 1) for k in range(per_clip)]
            for t, sc in _frame_scores(c["src"], ts, tmpdir, f"c{i}"):
                if sc > best[2]:
                    best = (c["src"], t, sc)
    finally:
        import shutil
        shutil.rmtree(tmpdir, ignore_errors=True)
    return best


def extract_frame(src, t, out_png, W=1920):
    """按时刻抽全分辨率帧（长边 W）。"""
    subprocess.run(
        ["ffmpeg", "-v", "error", "-y", "-ss", f"{t:.3f}", "-i", src,
         "-frames:v", "1", "-vf", f"scale='min({W},iw)':-2",
         str(out_png)], check=True, capture_output=True)
    return out_png


# ---------------- 平台适配 + 压字 ----------------

def _fit(im, tw, th, mode):
    """前景缩放：contain / cover。"""
    sw, sh = im.size
    if mode == "contain":
        s = min(tw / sw, th / sh)
    else:
        s = max(tw / sw, th / sh)
    return im.resize((max(1, round(sw * s)), max(1, round(sh * s))),
                     Image.LANCZOS)


def _gamma_lift(im, gamma):
    """暗帧提亮：v' = 255*(v/255)^(1/gamma)。gamma=1 恒等。"""
    if gamma <= 1.01:
        return im
    lut = [round(255.0 * (i / 255.0) ** (1.0 / gamma)) for i in range(256)]
    return im.point(lut * 3)


def _make_bg(im, tw, th):
    """B1/B2 竖屏背景层：cover 裁切 → 暗帧自适应提亮 → 小半径模糊
    （保留隐约视觉信息）→ 轻压暗。三风格统一链路，无分支。"""
    bg = _fit(im, tw, th, "cover")
    bg = bg.crop(((bg.width - tw) // 2, (bg.height - th) // 2,
                  (bg.width - tw) // 2 + tw, (bg.height - th) // 2 + th))
    mean = np.asarray(bg.convert("L")).mean()
    # 均值 110+ 的帧不提亮；越暗提得越多（wong 挑帧均值 92→gamma≈1.4；
    # 深夜暗帧 60 以下→gamma≈2.1），上限 2.2 防洗白
    gamma = min(max(1.0 + (110.0 - mean) / 60.0, 1.0), 2.2)
    bg = _gamma_lift(bg, gamma)
    # 小半径模糊：约 1.2% 画布宽（1080→13px），保留隐约轮廓不再泥浆
    bg = bg.filter(ImageFilter.GaussianBlur(max(8, round(tw * 0.012))))
    bg = bg.point(lambda v: int(v * 0.92))
    # C4：底部模糊延伸区 gamma 提亮（暗部抬升强于亮部，不洗白），
    # 目标底部带 L 均值 >= 60；上下视觉平衡（顶部亮、底部暗的通病）
    w_, h_ = bg.size
    yb = int(h_ * 0.65)
    b = bg.crop((0, yb, w_, h_))
    m = np.asarray(b.convert("L")).mean()
    g = 1.0
    if m < 60.0:
        g = min(1.0 + (60.0 - m) / 55.0, 1.6)
    if g > 1.01:
        lut = [round(255.0 * (i / 255.0) ** (1.0 / g)) for i in range(256)]
        b = b.point(lut * 3)
        print("      [layout] 底部带 gamma=%.2f（L均值 %.0f→目标60）"
              % (g, m))
    bg.paste(b, (0, yb))
    return bg


def _grad_overlay(size, top_rgba, bottom_rgba):
    """垂直渐变遮罩图。"""
    w, h = size
    g = np.zeros((h, w, 4), dtype=np.uint8)
    for ch in range(4):
        g[:, :, ch] = np.linspace(top_rgba[ch], bottom_rgba[ch], h)[
            :, None].astype(np.uint8)
    return Image.fromarray(g, "RGBA")


def _wrap_title(draw, text, font, max_w):
    """中文标题按宽度断行。"""
    if draw.textlength(text, font=font) <= max_w:
        return text
    lines, cur = [], ""
    for ch in text:
        if draw.textlength(cur + ch, font=font) > max_w:
            lines.append(cur)
            cur = ch
        else:
            cur += ch
    lines.append(cur)
    return "\n".join(lines)


def render_cover(frame_png, title, out_png, platform, subtitle=None,
                 style=""):
    """单平台封面：竖屏 blur-fill（提亮背景+锐前景+投影）+ 风格化压字。"""
    p = PLATFORMS[platform]
    tw, th = p["size"]
    im = Image.open(frame_png).convert("RGB")

    # ---- blur-fill 四平台统一（B1/B2；横屏消除黑边）----
    bg = _make_bg(im, tw, th).convert("RGBA")
    fg = _fit(im, tw, th, "contain")
    # 前景内容暗部自适应轻提亮：整图死黑多源于画面本身过暗（夜空等）
    if np.asarray(fg.convert("L")).mean() < 110.0:
        fg = _gamma_lift(fg, 1.45)
    canvas = bg
    sh = Image.new("RGBA", (tw, th), (0, 0, 0, 0))
    mask = Image.new("L", fg.size, 110)
    sh.paste((0, 0, 0, 110), ((tw - fg.width) // 2 + 8,
                              (th - fg.height) // 2 + 8), mask)
    canvas.alpha_composite(sh)
    canvas.paste(fg, ((tw - fg.width) // 2, (th - fg.height) // 2))
    if th > tw:
        # 竖屏：顶部标题区 + 底部渐变压暗
        top_g = _grad_overlay((tw, int(th * 0.28)), (0, 0, 0, 115),
                              (0, 0, 0, 0))
        canvas.alpha_composite(top_g, (0, 0))
        bot_g = _grad_overlay((tw, int(th * 0.22)), (0, 0, 0, 0),
                              (0, 0, 0, 70))
        canvas.alpha_composite(bot_g, (0, th - bot_g.height))
    else:
        # 横屏 C1/C2：标题带自适应选位——4 候选档测带内亮度，
        # 落最暗带（白字对比最好 + 远离亮部主体），托底带稍宽
        _a = np.asarray(canvas.convert("L"))
        # 7e C2：主体屏蔽——亮度分 + 边缘能量分（细节密度高≈主体）联合
        # 选位，候选档加密到 0.26-0.74，躲开压在主体（如鹿头）上的暗带
        _e = np.asarray(canvas.filter(ImageFilter.FIND_EDGES)
                        .convert("L")).astype(np.float32)
        best_cy, best_score = 0.50, 1e9
        for cyy in (0.26, 0.34, 0.42, 0.50, 0.58, 0.66, 0.74):
            y0b, y1b = int(th * (cyy - 0.09)), int(th * (cyy + 0.09))
            bl = _a[max(0, y0b):min(th, y1b)]
            be = _e[max(0, y0b):min(th, y1b)]
            score = (float(bl.mean()) / 255.0) * 0.55 \
                + min(1.0, float(be.mean()) / 40.0) * 0.45
            if score < best_score:
                best_score, best_cy = score, cyy
        print("      [layout] 横屏标题带自适应 cy=%.2f（亮度+主体屏蔽联合分 %.2f）"
              % (best_cy, best_score))
        y0, y1 = int(th * (best_cy - 0.11)), int(th * (best_cy + 0.11))
        band = _grad_overlay((tw, y1 - y0), (0, 0, 0, 45),
                             (0, 0, 0, 45))
        # 两端淡入淡出：手动 alpha 掩码
        _np = np
        m = _np.ones((y1 - y0, tw), dtype=_np.uint8) * 70
        fade = _np.linspace(0, 1, max(1, y1 - y0) // 3)
        m[:len(fade), :] = (m[:len(fade), :] * fade[:, None]).astype(_np.uint8)
        m[-len(fade):, :] = (m[-len(fade):, :] * fade[::-1][:, None]).astype(_np.uint8)
        band.putalpha(Image.fromarray(m, "L"))
        canvas.alpha_composite(band, (0, y0))

    # ---- B3：风格化标题 ----
    draw = ImageDraw.Draw(canvas)
    max_w = int(tw * p["max_title_ratio"])
    fs = int(min(tw, th) * 0.10 * p["font_scale"])
    font = _load_font(style, fs)
    title2 = _wrap_title(draw, title, font, max_w)
    n_lines = title2.count("\n") + 1
    while n_lines > 3 and fs > int(min(tw, th) * 0.05):
        fs = int(fs * 0.85)
        font = _load_font(style, fs)
        title2 = _wrap_title(draw, title, font, max_w)
        n_lines = title2.count("\n") + 1
    bbox = draw.multiline_textbbox((0, 0), title2, font=font,
                                   align="center", spacing=int(fs * 0.35))
    tw_t, th_t = bbox[2] - bbox[0], bbox[3] - bbox[1]
    _cy = p["title_y"] if th > tw else best_cy
    cy = int(th * _cy)
    x0 = (tw - tw_t) // 2 - bbox[0]
    y0 = cy - th_t // 2 - bbox[1]
    draw.multiline_text((x0, y0), title2, font=font, fill=(255, 255, 255, 255),
                        align="center", spacing=int(fs * 0.35),
                        stroke_width=max(2, fs // 18),
                        stroke_fill=(0, 0, 0, 230))
    if subtitle:
        fs2 = max(18, fs // 3)
        font2 = _load_font("default", fs2)
        sub2 = _wrap_title(draw, subtitle, font2, max_w)
        draw.multiline_text(
            ((tw - draw.textlength(sub2, font=font2)) // 2,
             y0 + th_t + int(fs * 0.5)),
            sub2, font=font2, fill=(255, 255, 255, 225), align="center",
            stroke_width=1, stroke_fill=(0, 0, 0, 200))

    canvas.convert("RGB").save(out_png, quality=92)
    return out_png


def fill_rate(png):
    """B1 定量：返回 (死黑占比 lum<15, 近黑占比 lum<25)。竖屏验收死黑<10%。"""
    a = np.asarray(Image.open(png).convert("L"))
    return float((a < 15).mean()), float((a < 25).mean())


def render_covers(frame_png, title, out_dir, platforms=None, subtitle=None,
                  style=""):
    """四平台批量出图。返回 {platform: path}。"""
    platforms = platforms or list(PLATFORMS)
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    res = {}
    for pf in platforms:
        if pf not in PLATFORMS:
            raise ValueError(f"未知平台 {pf!r}，可选: {'/'.join(PLATFORMS)}")
        o = out_dir / f"cover_{pf}.png"
        render_cover(frame_png, title, o, pf, subtitle, style)
        res[pf] = o
    return res


if __name__ == "__main__":
    # 自检：纯色测试帧 → 四平台出图 + 填充率打印（不留 /tmp 残留）
    import shutil
    import sys
    f = Path(tempfile.mkdtemp(prefix="cover_selftest_")) / "frame.png"
    # 渐变测试帧（模拟暗帧：上半近黑）
    import numpy as _np
    arr = _np.zeros((360, 640, 3), dtype=_np.uint8)
    for y in range(360):
        arr[y, :] = (int(20 + y * 0.4),) * 3
    Image.fromarray(arr).save(f)
    out_dir = f.parent / "out"
    out = render_covers(f, "自检标题", out_dir, subtitle="自检副标")
    for pf, p in out.items():
        im = Image.open(p)
        dead, dark = fill_rate(p)
        print(f"{pf}: {im.size[0]}x{im.size[1]} 死黑{dead*100:.1f}% "
              f"近黑{dark*100:.1f}%")
    if len(sys.argv) > 1 and sys.argv[1] == "--keep":
        print(f"产物保留: {out_dir}")
    else:
        shutil.rmtree(f.parent, ignore_errors=True)
        print("自检产物已清理")
