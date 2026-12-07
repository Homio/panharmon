#!/usr/bin/env python3
"""MiniMax-Music3 生成 CLI（本地 diffusers 推理）.

用法示例:
    python3 music3_gen.py --lyrics lyrics.txt --prompt "acoustic pop, warm female vocals" \
        --out song.wav --duration 30 --seed 7
"""
import argparse
import os
import sys
import time

# 纯本地加载：主机连不上 huggingface.co，禁止 hub 发远程 HEAD 校验。
# 模型目录直接指向配置中的本地权重目录（见 wb.config 的 music_model_dir），
# 不再依赖 HF_HOME 离线缓存软链树：组件 spec 在加载后被改写为本地绝对目录，
# from_pretrained(local_dir, subfolder=..., local_files_only=True) 全程本地解析。
os.environ.setdefault("HF_HUB_OFFLINE", "1")
os.environ.setdefault("TRANSFORMERS_OFFLINE", "1")
_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))  # music/ 的父目录（项目根）
sys.path.insert(0, _ROOT)
from wb import config as wb_config


def _default_model_dir():
    """配置中的音乐模型目录（music_model_dir）；环境变量 MUSIC3_MODEL_DIR 优先。
    未配置返回 None。"""
    env = os.environ.get("MUSIC3_MODEL_DIR") or ""
    if env.strip():
        return env
    p = wb_config.resolve()["music_model_dir"]
    return str(p) if p is not None else None


def main() -> int:
    parser = argparse.ArgumentParser(description="MiniMax-Music3 text+lyrics to song")
    parser.add_argument("--lyrics", required=True, help="歌词文件路径，含 [Verse]/[Chorus] 等段落标签")
    parser.add_argument("--prompt", required=True, help="音乐风格描述（文本，或 @文件路径）")
    parser.add_argument("--out", required=True, help="输出 WAV 路径")
    parser.add_argument("--duration", type=float, default=30.0, help="目标时长（秒），20~300")
    parser.add_argument("--seed", type=int, default=7, help="随机种子")
    parser.add_argument("--model-dir", default=None,
                        help="模型目录；缺省取配置 music_model_dir（环境变量 MUSIC3_MODEL_DIR 亦可覆盖）")
    parser.add_argument("--low-vram", action="store_true", help="开启 CPU offload（小显存时用，更慢）")
    parser.add_argument("--device", default="cuda", help="推理设备，默认 cuda")
    args = parser.parse_args()

    model_dir = args.model_dir or _default_model_dir()
    if not model_dir:
        print("[ERR] 尚未配置音乐模型目录，请在工作台设置中选择（或用 --model-dir 指定）",
              file=sys.stderr)
        return 2
    if not os.path.isdir(model_dir):
        print(f"[ERR] 模型目录不存在: {model_dir}", file=sys.stderr)
        return 2
    with open(args.lyrics, "r", encoding="utf-8") as f:
        lyrics = f.read().strip()
    if not lyrics:
        print("[ERR] 歌词文件为空", file=sys.stderr)
        return 2
    prompt = args.prompt
    if prompt.startswith("@"):
        with open(prompt[1:], "r", encoding="utf-8") as f:
            prompt = f.read().strip()
    if not prompt:
        print("[ERR] 风格描述为空", file=sys.stderr)
        return 2

    import soundfile as sf
    import torch
    from diffusers import ComponentsManager, ModularPipeline

    t0 = time.time()
    print(f"[1/3] 加载模型: {model_dir} (low_vram={args.low_vram})")
    if args.low_vram:
        manager = ComponentsManager()
        manager.enable_auto_cpu_offload(device=args.device)
        pipe = ModularPipeline.from_pretrained(
            model_dir, components_manager=manager, local_files_only=True)
    else:
        pipe = ModularPipeline.from_pretrained(model_dir, local_files_only=True)
    # 组件 spec 默认指向 HF 仓库名 MiniMaxAI/MiniMax-Music3，本机连不上 huggingface.co；
    # 改写为本地目录后所有组件（含 transformer 分片枚举）都走纯本地分支，不触网
    for spec in getattr(pipe, "_component_specs", {}).values():
        p = getattr(spec, "pretrained_model_name_or_path", None)
        if p and not os.path.isdir(p):
            object.__setattr__(spec, "pretrained_model_name_or_path", os.path.abspath(model_dir))
    pipe.load_components(dtype=torch.bfloat16, local_files_only=True)
    if not args.low_vram:
        pipe.to(args.device)
    print(f"[1/3] 模型加载完成，耗时 {time.time()-t0:.0f}s")

    print(f"[2/3] 生成中: duration={args.duration}s seed={args.seed}")
    t1 = time.time()
    audio = pipe(
        prompt=prompt,
        lyrics=lyrics,
        audio_duration=float(args.duration),
        generator=torch.Generator(args.device).manual_seed(args.seed),
        output="audios",
    )[0]
    print(f"[2/3] 生成完成，耗时 {time.time()-t1:.0f}s")

    out_dir = os.path.dirname(os.path.abspath(args.out))
    os.makedirs(out_dir, exist_ok=True)
    # 兼容 diffusers 返回 torch.Tensor 或 numpy.ndarray，统一转 (frames, channels)
    if hasattr(audio, "detach"):  # torch.Tensor
        data = audio.T.float().cpu().numpy()
    else:
        import numpy as np
        a = np.asarray(audio)
        if a.ndim == 2 and a.shape[0] in (1, 2) and a.shape[0] < a.shape[1]:
            data = a.T  # channels-first -> frames-first
        else:
            data = a
    sr = pipe.sampling_rate
    sf.write(args.out, data, sr)
    dur = data.shape[0] / sr
    print(f"[3/3] 已写出 {args.out} ({dur:.1f}s @ {sr}Hz)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
