# -*- coding: utf-8 -*-
r"""阶段 7a · 花字配方库（CAPTION_RECIPES + pysubs2 ASS 生成器）r2 返修版。

r1 双过审打回项落点：
- B1 nature：effect 改 keyword_fade——主色白、*关键词* 语法静态标红，
  移除逐字 \k（红=关键词语义，不再与逐字高亮混淆）。
- B2 shaw：outline 5→3 + 字号 80→110——r1 白芯被 5px 红描边吃掉
  （黑底白712px/红描边2769px，白红比0.26 视觉呈红字），放大字号
  收窄描边让白芯占笔画主体。
- B3 nature：主色白 + 关键词红 + outline 2→3.5（暖背景色块坍塌对策）。
- 调优：三风格字号 1.35-1.38x；wong \frz-4.5 微斜 + 暖金提饱和；
  shaw 弹跳净增幅 18%→40%（over_scale 150）、斜排 \frz-7；
  nature fad 150→350ms。

用法:
    from caption_recipes import CAPTION_RECIPES, build_ass
    build_ass([(t, text, dur), ...], "wong_kar_wai", W, H, out_path)

text 支持 *关键词* 标记（渲染为静态红色强调），\N 手动断行。
"""
import re
from pathlib import Path

import pysubs2
from pysubs2 import SSAEvent, SSAFile, SSAStyle

# 字体目录（渲染时 subtitles= 滤镜的 fontsdir）
NOTO_DIR = "/usr/share/fonts/opentype/noto"

CAPTION_RECIPES = {
    "wong_kar_wai": {
        "label": "王家卫 · 暖金衬线微斜慢出字",
        "fontname": "Noto Serif CJK SC",
        "fontsize": 88,            # 720p 基准（r2: 64→88）
        "primary_rgb": "FAC65A",   # 提饱和暖金 RGB(250,198,90)
        "secondary_rgb": "FFFFFF",
        "outline_rgb": "3A2410",   # 深褐描边
        "back_rgb": "000000",
        "bold": -1, "outline": 2.5, "shadow": 1,   # r2: 4→2.5 黑底定量
        # 实测 4px 描边吃掉 2/3 暖金芯（1481px vs 墨水面积推算 ~4600px）
        "alignment": 2,
        "margin_l": 60, "margin_r": 60, "margin_v": 80,
        "spacing": 2,
        "effect": "slow_fade",
        "fad_in": 800, "fad_out": 400,
        "scale_from": 94, "scale_t": 900,
        "frz": -4.5,               # r2: 微斜排落地
    },
    "nature_doc": {
        "label": "动物世界 · 白字关键词红强调",
        "fontname": "Noto Sans CJK SC",
        "fontsize": 60,            # r2: 44→60
        "primary_rgb": "FFFFFF",   # 主色纯白（B3）
        "secondary_rgb": "C8C8C8",
        "outline_rgb": "1A1414",   # 深描边 r2: outline 2→3.5（B3）
        "back_rgb": "000000",
        "bold": -1, "outline": 3.5, "shadow": 1,
        "alignment": 2,
        "margin_l": 70, "margin_r": 70, "margin_v": 60,
        "spacing": 0,
        "effect": "keyword_fade",  # r2: karaoke→keyword_fade（B1）
        "keyword_rgb": "FF2A2A",   # *关键词* 静态红
        "fad_in": 350, "fad_out": 350,   # r2: 150→350
    },
    "shaw": {
        "label": "邵氏 · 白字红描边弹跳",
        "fontname": "Noto Serif CJK SC",
        "fontsize": 110,           # r2: 80→110
        "primary_rgb": "FFFFFF",
        "secondary_rgb": "FFFFFF",
        "outline_rgb": "C82828",   # 红描边
        "back_rgb": "000000",
        "bold": -1, "outline": 3, "shadow": 2,   # r2: outline 5→3（B2）
        "alignment": 2,
        "margin_l": 100, "margin_r": 100, "margin_v": 100,
        "spacing": 3,
        "effect": "bounce",
        "fad_in": 100, "fad_out": 200,
        "scale_from": 60,
        "over_scale": 150,         # 7e: 140→150（弹跳入场峰值再放大）
        "over_ms": 280, "settle_ms": 140,
        "frz": -7,                 # r2: -4→-7
    },
}


def _color(rgb_hex: str):
    """RGB 语义十六进制（如 'E8D8A0'）→ pysubs2.Color。

    配方一律写 RGB 语义色；ASS 是 &HAABBGGRR（BGR 字节序），由本函数
    负责转换，杜绝手写 BGR 写反的坑（7a 黑底定量实验实锤过两次）。
    alpha 恒 0（ASS 语义=不透明）。"""
    v = rgb_hex.lstrip("#").zfill(6)[0:6]
    r, g, b = (int(v[i:i + 2], 16) for i in (0, 2, 4))
    return pysubs2.Color(r, g, b, 0)


def _ass_hex(rgb_hex: str) -> str:
    r"""RGB 语义 → ASS override tag 色值 '\c&H00BBGGRR&'。"""
    v = rgb_hex.lstrip("#").zfill(6)[0:6]
    r, g, b = v[0:2], v[2:4], v[4:6]
    return "\\c&H00%s%s%s&" % (b, g, r)


def _apply_keywords(text: str, recipe: dict) -> str:
    r"""*关键词* → {\c&H00BBGGRR&}关键词{\c&H00..主色..&}。

    关键词用配方 keyword_rgb；恢复色回主色（primary_rgb）。
    无 * 标记的文本原样返回（兼容 narration 派生路径）。"""
    kw_hex = recipe.get("keyword_rgb")
    if not kw_hex or "*" not in text:
        return text

    def repl(m):
        return "{%s}%s{%s}" % (_ass_hex(kw_hex), m.group(1),
                               _ass_hex(recipe["primary_rgb"]))
    return re.sub(r"\*([^*\n]+)\*", repl, text)


def _karaoke_tags(text: str, dur_ms: int, fad_in: int, fad_out: int) -> str:
    r"""\k 逐字均分（厘秒单位）。r2 起无配方引用，保留作库能力。

    \k 单位是厘秒(1/100s)——7a 参数化时曾误写毫秒导致高亮不推进，
    钉死注释防复发。"""
    core = [ch for ch in text if not ch.isspace()]
    n = max(1, len(core))
    per = max(1, round(dur_ms / n / 10))
    parts = []
    for ch in text:
        if ch.isspace():
            parts.append(ch)
        else:
            parts.append("{\\k%d}%s" % (per, ch))
    head = "{\\fad(%d,%d)}" % (fad_in, fad_out)
    return head + "".join(parts)


def _event_tags(recipe: dict, dur: float) -> str:
    """按配方的 effect 生成 override tag 头（不含正文文本）。"""
    eff = recipe["effect"]
    fi, fo = recipe.get("fad_in", 150), recipe.get("fad_out", 150)
    if eff == "slow_fade":
        sf, st = recipe["scale_from"], recipe["scale_t"]
        return ("{\\frz%.1f\\fscx%d\\fscy%d\\t(0,%d,\\fscx100\\fscy100)"
                "\\fad(%d,%d)}"
                % (recipe["frz"], sf, sf, st,
                   recipe["fad_in"], recipe["fad_out"]))
    if eff == "keyword_fade":
        return "{\\fad(%d,%d)}" % (fi, fo)
    if eff == "karaoke":
        return "{\\fad(%d,%d)}" % (fi, fo)
    if eff == "bounce":
        sf, ov, om, sm = (recipe["scale_from"], recipe["over_scale"],
                          recipe["over_ms"], recipe["settle_ms"])
        return ("{\\fscx%d\\fscy%d\\t(0,%d,\\fscx%d\\fscy%d)"
                "\\t(%d,%d,\\fscx100\\fscy100)\\frz%.0f"
                "\\fad(%d,%d)}"
                % (sf, sf, om, ov, ov, om, om + sm, recipe["frz"],
                   fi, fo))
    return "{\\fad(%d,%d)}" % (fi, fo)


def build_ass(events, style_id: str, W: int, H: int, out_path):
    r"""events=[(t秒, text, dur秒)] → 写 ASS 文件，返回 out_path。

    W/H 用成片实际分辨率作 PlayRes，字号按 720p 基准等比缩放。
    text 支持 *关键词*（keyword_rgb 静态标红）与 \N 手动断行；
    超宽单行自动降字号兜底（只缩不放，宽≈fontsize/字）。"""
    if style_id not in CAPTION_RECIPES:
        raise ValueError(f"未知花字配方 {style_id!r}，"
                         f"可选: {'/'.join(CAPTION_RECIPES)}")
    r = CAPTION_RECIPES[style_id]
    scale = H / 720.0
    fs = round(r["fontsize"] * scale)
    ssa = SSAFile()
    ssa.info["PlayResX"] = int(W)
    ssa.info["PlayResY"] = int(H)
    ssa.info["WrapStyle"] = 2
    ssa.styles["Cap"] = SSAStyle(
        fontname=r["fontname"],
        fontsize=fs,
        primarycolor=_color(r["primary_rgb"]),
        secondarycolor=_color(r["secondary_rgb"]),
        outlinecolor=_color(r["outline_rgb"]),
        backcolor=_color(r["back_rgb"]),
        bold=bool(r["bold"] < 0),
        outline=r["outline"], shadow=r["shadow"],
        alignment=r["alignment"],
        marginl=r["margin_l"], marginr=r["margin_r"],
        marginv=round(r["margin_v"] * scale),
        spacing=r["spacing"],
        encoding=1,
    )
    max_px = W * 0.90
    for t, text, dur in events:
        # 超宽兜底：可见字符数 × 字号 > 90% 宽 → per-event 降字号
        core = [ch for ch in text if not ch.isspace()]
        ov = ""
        if len(core) * fs > max_px:
            ov = "\\fs%d" % max(18, round(max_px / len(core)))
        head = _event_tags(r, dur)
        assert head.startswith("{") and head.endswith("}")
        ev = SSAEvent(start=int(t * 1000), end=int((t + dur) * 1000),
                      style="Cap")
        ev.text = head[:-1] + ov + "}" + _apply_keywords(text, r)
        ssa.events.append(ev)
    ssa.save(str(out_path))
    return out_path


if __name__ == "__main__":
    demo = [(0.5, "王家卫式慢出字", 2.4),
            (3.0, "动物世界的*城市*夜景", 2.4),
            (5.5, "邵氏弹跳花字", 2.0)]
    for sid in CAPTION_RECIPES:
        p = Path(f"/tmp/cap_selftest_{sid}.ass")
        build_ass(demo, sid, 1280, 720, p)
        print(sid, "OK", p.stat().st_size, "bytes")
