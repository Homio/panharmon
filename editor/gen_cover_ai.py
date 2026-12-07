#!/usr/bin/env python3
"""阶段 7b：AI 直出档封面（Qwen-Image-2.1 @ ComfyUI 8188，复用现有实例）

- 走 /prompt API 提交工作流 → 轮询 /history → /view 取图，不常驻进程
- 平台尺寸：EmptySD3LatentImage 需 16 倍数 → 就近取整生成，再 Lanczos 精缩到平台精确尺寸
- --transparent：透明底直出特性验证（7d 前置），检查 RGBA alpha 通道
红线：GPU0 增量 ≤25GB（bf16 13.6G + w4a8 6G + vae 0.6G ≈ 21G 峰值，实测记录见交付）
"""
import argparse
import json
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path

from PIL import Image

COMFY = "http://127.0.0.1:8188"
UNET = "qwen_image_2.1_bf16.safetensors"
CLIP = "qwen3vl_8b_w4a8.safetensors"
VAE = "qwen_image_2.1_vae_bf16.safetensors"
STEPS, CFG, SHIFT = 25, 2.5, 3.0
SEED = None  # None=每次随机（修样张同 seed 像素级重复）

PLATFORMS = {
    "douyin": (1080, 1920),   # 抖音
    "xhs": (1242, 1656),      # 小红书
    "bilibili": (1146, 717),  # B站
    "sph": (1080, 1260),      # 视频号
}
SCENES = {
    "wong_kar_wai": "城市黄昏霓虹、雨后街道倒影、暖金色调",
    "nature_doc": "自然纪录片风光、金色草原与远山",
    "shaw": "邵氏武侠电影质感、剑影与疾风",
}
NEG = ("low quality, blurry, watermark, jpeg artifacts, distorted text, "
       "garbled characters, wrong characters, extra limbs, deformed")


def _r16(v):
    return max(16, round(v / 16) * 16)


def build_workflow(prompt, neg, w, h, seed=None):
    import random
    if seed is None:
        seed = random.randint(0, 2**31 - 1)
        print(f"[ai] seed={seed}")
    return {
        "1": {"class_type": "UNETLoader",
              "inputs": {"unet_name": UNET, "weight_dtype": "default"}},
        "2": {"class_type": "ModelSamplingAuraFlow",
              "inputs": {"model": ["1", 0], "shift": SHIFT}},
        "3": {"class_type": "CLIPLoader",
              "inputs": {"clip_name": CLIP, "type": "qwen_image",
                         "device": "default"}},
        "4": {"class_type": "VAELoader", "inputs": {"vae_name": VAE}},
        "5": {"class_type": "TextEncodeQwenImage21",
              "inputs": {"clip": ["3", 0], "prompt": prompt,
                         "negative_prompt": neg, "resolution": 1024}},
        "6": {"class_type": "EmptySD3LatentImage",
              "inputs": {"width": _r16(w), "height": _r16(h),
                         "batch_size": 1}},
        "7": {"class_type": "KSampler",
              "inputs": {"model": ["2", 0], "seed": seed, "steps": STEPS,
                         "cfg": CFG, "sampler_name": "euler",
                         "scheduler": "simple", "denoise": 1.0,
                         "positive": ["5", 0], "negative": ["5", 1],
                         "latent_image": ["6", 0]}},
        "8": {"class_type": "VAEDecode",
              "inputs": {"samples": ["7", 0], "vae": ["4", 0]}},
        "9": {"class_type": "SaveImage",
              "inputs": {"filename_prefix": "stage7b_ai",
                         "images": ["8", 0]}},
    }


def submit_and_wait(wf, timeout=1200):
    data = json.dumps({"prompt": wf, "client_id": "stage7b"}).encode()
    req = urllib.request.Request(
        COMFY + "/prompt", data=data,
        headers={"Content-Type": "application/json"})
    try:
        body = urllib.request.urlopen(req, timeout=30).read()
    except urllib.error.HTTPError as e:
        raise RuntimeError("ComfyUI /prompt 拒绝("")" + str(e.code) + ")" + str(e.read(), "utf-8")[:800])
    resp = json.loads(body)
    if resp.get("node_errors"):
        raise RuntimeError("工作流校验失败: " + json.dumps(
            resp["node_errors"], ensure_ascii=False)[:600])
    pid = resp["prompt_id"]
    print(f"[ai] 已提交 ComfyUI prompt_id={pid}")
    t0 = time.time()
    while time.time() - t0 < timeout:
        time.sleep(3)
        h = json.loads(urllib.request.urlopen(
            COMFY + f"/history/{pid}", timeout=30).read())
        if pid in h:
            outs = h[pid].get("outputs", {})
            for node in outs.values():
                if node.get("images"):
                    return node["images"][0]
            status = h[pid].get("status", {})
            errs = [m for m in status.get("messages", [])
                    if m and m[0] == "execution_error"]
            if errs:
                raise RuntimeError("ComfyUI 执行失败: " + json.dumps(
                    errs[0][1], ensure_ascii=False)[:500])
            if status.get("completed"):
                raise RuntimeError("ComfyUI 完成但无图像输出")
    raise TimeoutError("等待 ComfyUI 出图超时")


def _fetch(info):
    q = urllib.parse.urlencode(
        {"filename": info["filename"],
         "subfolder": info.get("subfolder", ""),
         "type": info.get("type", "output")})
    return urllib.request.urlopen(COMFY + "/view?" + q, timeout=120).read()


def gen_ai_cover(prompt, neg, w, h, out_path, seed=SEED):
    """生成 → 缩放到精确平台尺寸 → 存 PNG。
    返回 dict(out, w, h, rgba, alpha_pct)。"""
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    info = submit_and_wait(build_workflow(prompt, neg, w, h, seed))
    raw = out_path.with_suffix(".raw.png")
    raw.write_bytes(_fetch(info))
    im = Image.open(raw)
    rgba = im.mode == "RGBA"
    im2 = im.convert("RGBA").resize((w, h), Image.LANCZOS)
    im2.save(out_path)
    raw.unlink()
    alpha_pct = 0.0
    if rgba:
        a = im2.getchannel("A")
        alpha_pct = sum(1 for v in a.getdata() if v < 250) / (w * h)
    return {"out": str(out_path), "w": w, "h": h, "rgba": rgba,
            "alpha_pct": round(alpha_pct, 4)}


def cover_prompt(title, subtitle, platform, style=""):
    w, h = PLATFORMS[platform]
    orient = "竖版" if h >= w else "横版"
    pos = "画面中上部" if h >= w else "画面中央"
    scene = SCENES.get(style, "电影感画面")
    p = (f"{orient}短视频封面海报，{scene}。"
         f"大号粗体中文标题「{title}」压在{pos}，排版工整、笔画清晰、无错字")
    if subtitle:
        p += f"，标题下方配小号中文副标题「{subtitle}」"
    p += ("，高对比配色，构图干净，专业海报级设计，4k 画质，"
          "标题文字带柔和阴影与细暗描边，避免生硬平贴感")
    return p


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--title", default="落日独白")
    ap.add_argument("--subtitle", default="")
    ap.add_argument("--style", default="wong_kar_wai")
    ap.add_argument("--platform", default="douyin",
                    choices=list(PLATFORMS))
    ap.add_argument("--out", default="", help="输出 PNG 路径（须指定到项目外目录）")
    ap.add_argument("--transparent", action="store_true",
                    help="透明底直出验证模式（7d 前置特性验证）")
    args = ap.parse_args()

    if not args.out:
        print("[ERR] 请用 --out 指定输出路径（项目外目录）", file=sys.stderr)
        sys.exit(2)

    if args.transparent:
        prompt = ("一个红色立体爱心图标，居中，纯透明背景，"
                  "PNG alpha 通道，主体边缘干净，无任何底色")
        neg = NEG + ", background, white background, solid background"
        w, h = 768, 768
        r = gen_ai_cover(prompt, neg, w, h, args.out)
        print(f"[ai][transparent] out={r['out']} rgba={r['rgba']} "
              f"alpha<250 占比={r['alpha_pct']*100:.2f}%")
        print("透明直出特性: " + (
            "✅ 支持直出 RGBA" if r["rgba"] and r["alpha_pct"] > 0.05
            else "❌ 未直出 alpha（7d 需 BiRefNet 兜底）"))
        return
    w, h = PLATFORMS[args.platform]
    p = cover_prompt(args.title, args.subtitle, args.platform, args.style)
    r = gen_ai_cover(p, NEG, w, h, args.out)
    print(f"[ai] {args.platform} → {r['out']} ({r['w']}x{r['h']}) "
          f"rgba={r['rgba']}")


if __name__ == "__main__":
    main()
