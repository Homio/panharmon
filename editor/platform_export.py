#!/usr/bin/env python3
"""阶段 7e：平台多版本导出（edit_cli packaging.platforms 钩子调用）。

规格来自 Spike 文档第六节四平台视频规格表：
  抖音   1080×1920（9:16）码率带 8-12Mbps
  小红书 1080×1440（3:4） 码率带 8-12Mbps
  B站    1920×1080（16:9）码率带 6-8Mbps
  视频号 1080×1920（9:16）码率带 6-8Mbps
全部 H.264 High yuv420p + AAC 192k（B站要求 AAC ≤320k，满足）。

画幅适配策略（沿 7b 封面 B1 已双过审的 backdrop-blur 口径）：
  源与目标画幅一致（16:9→16:9）→ lanczos 直缩；
  竖版 9:16 / 3:4 目标 → 放大模糊铺满画布作背景 + 原画幅锐帧居中。

码率用两遍编码（two-pass ABR）钉在目标带内，导出后 ffprobe 实测复核
（尺寸 + 码率带），不达标直接抛错——不产出「带病」平台件。"""
import json
import subprocess
from pathlib import Path

EXPORT_PLATFORMS = {
    "douyin":   {"video": (1080, 1920), "target_kbps": 10000,
                 "band_kbps": (8000, 12000), "aspect": "9:16"},
    "xhs":      {"video": (1080, 1440), "target_kbps": 10000,
                 "band_kbps": (8000, 12000), "aspect": "3:4"},
    "bilibili": {"video": (1920, 1080), "target_kbps": 7000,
                 "band_kbps": (6000, 8000), "aspect": "16:9"},
    "sph":      {"video": (1080, 1920), "target_kbps": 7000,
                 "band_kbps": (6000, 8000), "aspect": "9:16"},
}


def probe(path):
    """ffprobe 实测：宽、高、时长（秒）、总码率（bps，含音轨与容器）。"""
    r = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "v:0",
         "-show_entries", "stream=width,height",
         "-show_entries", "format=duration,bit_rate",
         "-of", "json", str(path)],
        capture_output=True, text=True, timeout=60)
    if r.returncode != 0:
        raise RuntimeError(f"ffprobe 失败 {path}: {r.stderr[-200:]}")
    j = json.loads(r.stdout)
    s = j["streams"][0]
    return (s["width"], s["height"],
            float(j["format"]["duration"]), int(j["format"]["bit_rate"]))


def export_platform(src, platform, dst):
    """把成片按平台规格导出；返回带实测数据的报告 dict（不达标抛错）。"""
    spec = EXPORT_PLATFORMS[platform]
    W, H = spec["video"]
    tk = spec["target_kbps"]
    src, dst = Path(src), Path(dst)
    dst.parent.mkdir(parents=True, exist_ok=True)
    sw, sh = probe(src)[:2]
    src_ar, dst_ar = sw / sh, W / H
    if abs(src_ar - dst_ar) < 0.01:
        vf = f"[0:v]scale={W}:{H}:flags=lanczos,setsar=1[vout]"
        mode = "scale"
    else:
        # backdrop-blur：模糊底铺满 + 原画幅锐帧居中（与 7b 封面同口径）
        sigma = max(8, int(min(W, H) * 0.02))
        vf = (f"[0:v]split=2[bgS][fgS];"
              f"[bgS]scale={W}:{H}:force_original_aspect_ratio=increase,"
              f"crop={W}:{H},gblur=sigma={sigma},eq=brightness=-0.06[bg];"
              f"[fgS]scale={W}:-2:flags=lanczos[fg];"
              f"[bg][fg]overlay=x=(W-w)/2:y=(H-h)/2,setsar=1[vout]")
        mode = "backdrop_blur"
    common = ["ffmpeg", "-hide_banner", "-v", "error", "-y", "-i", str(src),
              "-filter_complex", vf, "-map", "[vout]", "-map", "0:a"]
    passes = [
        common + ["-c:v", "libx264", "-preset", "medium", "-b:v", f"{tk}k",
                  "-pass", "1", "-passlogfile", str(dst) + ".x264log",
                  "-an", "-f", "null", "-"],
        common + ["-c:v", "libx264", "-preset", "medium", "-b:v", f"{tk}k",
                  "-pass", "2", "-passlogfile", str(dst) + ".x264log",
                  "-pix_fmt", "yuv420p", "-movflags", "+faststart",
                  "-c:a", "aac", "-b:a", "192k", "-ar", "48000", "-ac", "2",
                  str(dst)],
    ]
    for cmd in passes:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=1800)
        if r.returncode != 0:
            dst.unlink(missing_ok=True)  # 清掉失败导出的半成品，不产出带病文件
            raise RuntimeError(f"{platform} 编码失败: {r.stderr[-400:]}")
    for lg in list(dst.parent.glob(dst.name + ".x264log*")):
        lg.unlink(missing_ok=True)
    w, h, dur, br = probe(dst)
    kbps = br // 1000
    lo, hi = spec["band_kbps"]
    ok_dim = (w, h) == (W, H)
    ok_band = lo <= kbps <= hi
    rep = {"src": str(src), "out": str(dst), "platform": platform,
           "mode": mode, "w": w, "h": h, "aspect": spec["aspect"],
           "duration_s": round(dur, 3), "bitrate_kbps": kbps,
           "band_kbps": [lo, hi], "dim_ok": ok_dim, "bitrate_ok": ok_band}
    if not (ok_dim and ok_band):
        raise RuntimeError(f"{platform} 导出未达规格: {json.dumps(rep)}")
    return rep


if __name__ == "__main__":
    import sys
    print(json.dumps(export_platform(sys.argv[1], sys.argv[2], sys.argv[3]),
                     ensure_ascii=False, indent=1))
