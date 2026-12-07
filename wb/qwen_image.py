"""Qwen-Image-2.1 文生图工作流（ComfyUI API 格式）。

节点连线与 ComfyUI 官方模板 ``image_qwen_image_2_1_t2i`` 一致：
UNETLoader + CLIPLoader(qwen_image) + VAELoader → TextEncodeQwenImage21
→ EmptyLatentImage → KSampler → VAEDecode → SaveImage。
模型文件来自 Comfy-Org/Qwen-Image-2.1 的 int8_convrot 版本，放在
``image_model_dir`` 下的 diffusion_models / text_encoders / vae 子目录。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

#: 默认扩散模型（Comfy-Org/Qwen-Image-2.1 官方 int8_convrot 版本）；设置页可在
#: ``diffusion_models`` 下的多个 .safetensors 之间切换（见 list_unets / resolve_unet）
UNET = "qwen_image_2.1_int8_convrot.safetensors"
UNET_DIR = "diffusion_models"
CLIP = "qwen3vl_8b_int8_convrot.safetensors"
VAE = "qwen_image_2.1_vae_bf16.safetensors"
CLIP_TYPE = "qwen_image"

#: 文本编码器 / VAE 文件 → 所在子目录（扩散模型单独校验，见 resolve_unet）
MODEL_FILES: Tuple[Tuple[str, str], ...] = (
    ("text_encoders", CLIP),
    ("vae", VAE),
)

#: 画幅比例 → 输出像素（长边 1664 的"标准"档；自定义像素见 resolve_pixels）
RESOLUTIONS: Dict[str, Tuple[int, int]] = {
    "1:1": (1664, 1664),
    "16:9": (1664, 928),
    "9:16": (928, 1664),
}

#: 单边像素范围与对齐步长（DiT 以 16 像素为最小单元）
PIXEL_MIN = 256
PIXEL_MAX = 2048
PIXEL_STEP = 16

STEPS = 25
CFG = 1.0
CFG_MIN = 1.0
CFG_MAX = 10.0
#: 负向提示词留空时送入编码器的占位（单个空格；避免完全空字符串）
NEGATIVE_PLACEHOLDER = " "
SAMPLER = "euler"
SCHEDULER = "simple"
FILENAME_PREFIX = "image/Qwen"


def list_unets(model_dir: Path) -> List[Dict[str, Any]]:
    """列出 ``diffusion_models`` 下的 ``.safetensors``（名称即 ComfyUI 的 ``unet_name``）。

    官方默认排最前，其余按名称排序；每项含 ``name`` / ``size``（字节）/ ``is_default``（是否为 :data:`UNET`）。
    """
    folder = model_dir / UNET_DIR
    try:
        files = [p for p in folder.iterdir() if p.is_file() and p.suffix == ".safetensors"]
    except OSError:
        return []
    files.sort(key=lambda p: (p.name != UNET, p.name.lower()))
    return [{"name": p.name, "size": p.stat().st_size, "is_default": p.name == UNET} for p in files]


def resolve_unet(model_dir: Path, configured: Optional[str] = None) -> str:
    """本次生成使用的扩散模型文件名。

    设置页选定的文件存在则用它；否则回落 :data:`UNET`；再否则取目录中第一个；
    目录里没有任何 ``.safetensors`` 时抛 ValueError（文案面向用户）。
    """
    names = {item["name"] for item in list_unets(model_dir)}
    if configured and configured in names:
        return configured
    if UNET in names:
        return UNET
    if names:
        return sorted(names)[0]
    raise ValueError(f"图片模型目录的 {UNET_DIR} 子目录下没有 .safetensors 扩散模型")


def missing_files(model_dir: Path) -> List[str]:
    """返回模型目录中缺失的文件（相对路径），全部就绪时为空列表。"""
    return [f"{sub}/{name}" for sub, name in MODEL_FILES if not (model_dir / sub / name).is_file()]


def negative_text(text: Any) -> str:
    """负向提示词规范化：去首尾空白；留空时返回单个空格占位（不送完全空字符串）。"""
    return str(text or "").strip() or NEGATIVE_PLACEHOLDER


def snap_pixel(value: int) -> int:
    """单边像素对齐到 PIXEL_STEP 并限制在 [PIXEL_MIN, PIXEL_MAX]。"""
    return max(PIXEL_MIN, min(PIXEL_MAX, int(value) // PIXEL_STEP * PIXEL_STEP))


def resolve_pixels(width: Any, height: Any, ratio: str = "16:9") -> Tuple[int, int]:
    """自定义像素优先；未给像素时按比例查预设表。参数非法抛 ValueError（文案面向用户）。"""
    if width is not None or height is not None:
        try:
            w, h = int(width), int(height)
        except (TypeError, ValueError):
            raise ValueError("像素尺寸必须是整数")
        if w <= 0 or h <= 0:
            raise ValueError("像素尺寸必须为正整数")
        return snap_pixel(w), snap_pixel(h)
    if ratio not in RESOLUTIONS:
        raise ValueError("不支持的画幅比例")
    return RESOLUTIONS[ratio]


def build_workflow(prompt: str, width: int, height: int, seed: int,
                   steps: int = STEPS, negative_prompt: str = "", cfg: float = CFG,
                   unet: str = UNET) -> Dict[str, Any]:
    """组装一次生成用的工作流（每次调用新建，不共享模板）。

    ``negative_prompt`` 留空时以单个空格送入编码器；``cfg=1`` 时采样器不使用负向条件，
    想让负向提示词生效需 ``cfg > 1``。
    """
    workflow: Dict[str, Any] = {
        "1": {"class_type": "UNETLoader",
              "inputs": {"unet_name": unet, "weight_dtype": "default"}},
        "2": {"class_type": "CLIPLoader",
              "inputs": {"clip_name": CLIP, "type": CLIP_TYPE, "device": "default"}},
        "3": {"class_type": "VAELoader", "inputs": {"vae_name": VAE}},
        "4": {"class_type": "TextEncodeQwenImage21",
              "inputs": {"clip": ["2", 0], "prompt": prompt,
                         "negative_prompt": negative_text(negative_prompt), "resolution": 1024,
                         "images": {}}},
        "5": {"class_type": "EmptyLatentImage",
              "inputs": {"width": width, "height": height, "batch_size": 1}},
        "6": {"class_type": "KSampler",
              "inputs": {"model": ["1", 0], "positive": ["4", 0], "negative": ["4", 1],
                         "latent_image": ["5", 0], "seed": seed, "steps": steps, "cfg": float(cfg),
                         "sampler_name": SAMPLER, "scheduler": SCHEDULER, "denoise": 1.0}},
        "7": {"class_type": "VAEDecode", "inputs": {"samples": ["6", 0], "vae": ["3", 0]}},
        "8": {"class_type": "SaveImage",
              "inputs": {"images": ["7", 0], "filename_prefix": FILENAME_PREFIX}},
    }
    return workflow
