"""Qwen-Image-2.1 工作流构造与 ComfyUI 产物收集的单元测试（不联网、不碰 GPU）。"""

import tempfile
import unittest
from pathlib import Path

from wb import comfyui, qwen_image


class QwenWorkflowTest(unittest.TestCase):
    def test_wiring_matches_official_template(self) -> None:
        wf = qwen_image.build_workflow("海上生明月", 1664, 928, seed=3, steps=12)
        self.assertEqual(wf["1"]["inputs"]["unet_name"], qwen_image.UNET)
        self.assertEqual(wf["2"]["inputs"]["type"], "qwen_image")
        self.assertEqual(wf["2"]["inputs"]["clip_name"], qwen_image.CLIP)
        self.assertEqual(wf["3"]["inputs"]["vae_name"], qwen_image.VAE)
        enc = wf["4"]["inputs"]
        self.assertEqual((enc["clip"], enc["prompt"], enc["resolution"]), (["2", 0], "海上生明月", 1024))
        self.assertEqual(wf["5"]["inputs"], {"width": 1664, "height": 928, "batch_size": 1})
        ks = wf["6"]["inputs"]
        self.assertEqual((ks["model"], ks["positive"], ks["negative"], ks["latent_image"]),
                         (["1", 0], ["4", 0], ["4", 1], ["5", 0]))
        self.assertEqual((ks["seed"], ks["steps"], ks["cfg"]), (3, 12, qwen_image.CFG))
        self.assertEqual((wf["7"]["inputs"]["samples"], wf["7"]["inputs"]["vae"]), (["6", 0], ["3", 0]))
        self.assertEqual(wf["8"]["inputs"]["images"], ["7", 0])

    def test_resolutions_cover_ui_ratios(self) -> None:
        self.assertEqual(set(qwen_image.RESOLUTIONS), {"1:1", "16:9", "9:16"})
        for width, height in qwen_image.RESOLUTIONS.values():
            self.assertEqual(width % 16, 0)
            self.assertEqual(height % 16, 0)
        self.assertEqual(qwen_image.RESOLUTIONS["9:16"], qwen_image.RESOLUTIONS["16:9"][::-1])

    def test_missing_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.assertEqual(len(qwen_image.missing_files(root)), len(qwen_image.MODEL_FILES))
            for sub, name in qwen_image.MODEL_FILES:
                (root / sub).mkdir(parents=True, exist_ok=True)
                (root / sub / name).write_bytes(b"FAKE")
            self.assertEqual(qwen_image.missing_files(root), [])

    def test_negative_prompt_defaults_to_single_space(self) -> None:
        """负向提示词留空 / 全空白 → 送入单个空格；有内容 → 去首尾空白后原样送入。"""
        for empty in ("", None, "   ", "\n\t"):
            self.assertEqual(qwen_image.negative_text(empty), " ")
        self.assertEqual(qwen_image.negative_text("  模糊，水印  "), "模糊，水印")
        wf = qwen_image.build_workflow("moon", 1024, 1024, seed=1)
        self.assertEqual(wf["4"]["inputs"]["negative_prompt"], " ")
        wf = qwen_image.build_workflow("moon", 1024, 1024, seed=1, negative_prompt="lowres")
        self.assertEqual(wf["4"]["inputs"]["negative_prompt"], "lowres")

    def test_cfg_and_unet_are_injected_into_workflow(self) -> None:
        wf = qwen_image.build_workflow("moon", 1024, 1024, seed=1, cfg=4.5, unet="other.safetensors")
        self.assertEqual(wf["6"]["inputs"]["cfg"], 4.5)
        self.assertEqual(wf["1"]["inputs"]["unet_name"], "other.safetensors")

    def test_list_and_resolve_unets(self) -> None:
        """候选按名称排序并标记官方默认；选用顺序：设置页选定 > 官方默认 > 目录中第一个。"""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.assertEqual(qwen_image.list_unets(root), [])
            with self.assertRaises(ValueError):
                qwen_image.resolve_unet(root, None)
            unet_dir = root / qwen_image.UNET_DIR
            unet_dir.mkdir()
            (unet_dir / "b-other.safetensors").write_bytes(b"FAKE")
            (unet_dir / "notes.txt").write_text("ignored", encoding="utf-8")
            self.assertEqual([m["name"] for m in qwen_image.list_unets(root)], ["b-other.safetensors"])
            self.assertFalse(qwen_image.list_unets(root)[0]["is_default"])
            # 目录里没有官方默认：回落到唯一文件
            self.assertEqual(qwen_image.resolve_unet(root, None), "b-other.safetensors")
            self.assertEqual(qwen_image.resolve_unet(root, "missing.safetensors"), "b-other.safetensors")
            (unet_dir / qwen_image.UNET).write_bytes(b"FAKE")
            self.assertEqual([m["name"] for m in qwen_image.list_unets(root)],
                             [qwen_image.UNET, "b-other.safetensors"])
            self.assertTrue(qwen_image.list_unets(root)[0]["is_default"])
            self.assertEqual(qwen_image.resolve_unet(root, None), qwen_image.UNET)
            self.assertEqual(qwen_image.resolve_unet(root, "b-other.safetensors"), "b-other.safetensors")

    def test_resolve_pixels_prefers_custom_size_and_snaps(self) -> None:
        self.assertEqual(qwen_image.resolve_pixels(1000, 1500), (992, 1488))
        self.assertEqual(qwen_image.resolve_pixels("1664", 928.0), (1664, 928))
        self.assertEqual(qwen_image.resolve_pixels(100, 4096), (256, 2048))
        with self.assertRaises(ValueError):
            qwen_image.resolve_pixels("wide", 928)
        with self.assertRaises(ValueError):
            qwen_image.resolve_pixels(-1, 928)

    def test_resolve_pixels_falls_back_to_ratio_table(self) -> None:
        self.assertEqual(qwen_image.resolve_pixels(None, None, "9:16"), (928, 1664))
        self.assertEqual(qwen_image.resolve_pixels(None, None), (1664, 928))
        with self.assertRaises(ValueError):
            qwen_image.resolve_pixels(None, None, "4:1")


class ComfyCollectTest(unittest.TestCase):
    ENTRY = {
        "outputs": {
            "8": {"images": [
                {"filename": "Qwen_00001_.png", "subfolder": "image", "type": "output"},
                {"filename": "ref.png", "subfolder": "", "type": "input"},
            ]},
            "9": {"gifs": [{"filename": "H3_00001_.mp4", "subfolder": "video", "type": "output"}]},
        },
    }

    def test_collect_only_output_files_and_prefix_video_dir(self) -> None:
        images = comfyui.collect_outputs(self.ENTRY, ("images",))
        self.assertEqual(images, [{"slot": "output", "path": "video/image/Qwen_00001_.png",
                                   "name": "Qwen_00001_.png"}])
        videos = comfyui.collect_outputs(self.ENTRY, ("gifs", "videos"))
        self.assertEqual(videos[0]["path"], "video/video/H3_00001_.mp4")

    def test_execution_error(self) -> None:
        self.assertIsNone(comfyui.execution_error({"status": {"messages": []}}))
        entry = {"status": {"messages": [["execution_error", {"exception_message": "CUDA OOM"}]]}}
        self.assertEqual(comfyui.execution_error(entry), "CUDA OOM")


if __name__ == "__main__":
    unittest.main()
