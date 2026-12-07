"""接线回归测试：extra_model_paths.yaml 生成、edit_cli 常量从配置取值、
未配置时 webui 拦截。

隔离方式：通过 ``PANHARMON_CONFIG`` 指向项目内 ``.tmp_test_wiring`` 临时目录，
测试结束整体删除，不在 /tmp 残留文件；不依赖 CUDA / 网络 / 模型权重。
"""

import importlib.util
import json
import os
import shutil
import sys
import unittest
from pathlib import Path

from wb import config as wb

ROOT = wb.ROOT


def _load_module(name: str, rel_path: Path):
    """按路径全新加载一个模块（绕过 sys.modules 缓存，保证读到最新常量）。"""
    sys.modules.pop(name, None)
    sys.path.insert(0, str(rel_path.parent))  # 脚本内的同目录兄弟模块可被导入
    spec = importlib.util.spec_from_file_location(name, str(rel_path))
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


class WiringTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = ROOT / ".tmp_test_wiring"
        if self.tmp.exists():
            shutil.rmtree(self.tmp)
        self.tmp.mkdir(parents=True)
        self.cfg_file = self.tmp / "workbench.json"
        os.environ["PANHARMON_CONFIG"] = str(self.cfg_file)
        # 导入 webui.app 时会同步 extra_model_paths.yaml：指向临时文件，不碰项目内的真实文件
        os.environ["PANHARMON_EXTRA_YAML"] = str(self.tmp / "extra_model_paths.yaml")

        cfg = wb.load()
        cfg["paths"].update({
            "footage_root": str(self.tmp / "footage"),
            "output_root": str(self.tmp / "outputs"),
            "cache_root": str(self.tmp / "cache"),
            "jobs_root": str(self.tmp / "jobs"),
            "vlm_model_dir": str(self.tmp / "vlm"),
            "piper_voice": str(self.tmp / "voice.onnx"),
        })
        wb.save(cfg)

    def tearDown(self) -> None:
        os.environ.pop("PANHARMON_CONFIG", None)
        for mod_name in ("webui_app", "webui_app2", "edit_cli"):
            sys.modules.pop(mod_name, None)
        for parent in (str(ROOT / "editor"), str(ROOT / "webui")):
            while parent in sys.path:
                sys.path.remove(parent)
        if self.tmp.exists():
            shutil.rmtree(self.tmp, ignore_errors=True)

    # -- edit_cli 常量从配置取值 -----------------------------------------

    def test_edit_cli_constants_from_config(self) -> None:
        mod = _load_module("edit_cli", ROOT / "editor" / "edit_cli.py")
        resolved = wb.resolve()
        self.assertEqual(mod.MODEL_PATH, resolved["vlm_model_dir"])
        self.assertEqual(mod.DEFAULT_CACHE, resolved["cache_root"])
        self.assertEqual(str(mod.PIPER_VOICE), str(resolved["piper_voice"]))

    # -- extra_model_paths.yaml 生成 -------------------------------------

    def test_render_yaml_uses_configured_dirs(self) -> None:
        app_mod = _load_module("webui_app", ROOT / "webui" / "app.py")
        cfg = wb.load()
        cfg["paths"].update({
            "h3_model_dir": str(self.tmp / "fake_h3"),
            "image_model_dir": str(self.tmp / "fake_cover"),
        })
        text = app_mod._render_extra_yaml(cfg)
        self.assertIn("h3_paths:", text)
        self.assertIn("image_paths:", text)
        self.assertIn(f"base_path: {self.tmp / 'fake_h3'}", text)
        self.assertIn(f"base_path: {self.tmp / 'fake_cover'}", text)
        for folder in ("diffusion_models", "text_encoders", "vae", "loras"):
            self.assertIn(folder, text)

    def test_render_yaml_empty_when_nothing_model_configured(self) -> None:
        app_mod = _load_module("webui_app", ROOT / "webui" / "app.py")
        text = app_mod._render_extra_yaml(wb.load())
        # 未配置任何模型目录：不写 base_path，只保留注释模板
        self.assertNotIn("base_path", text)
        self.assertIn("未配置", text)

    def test_ensure_yaml_idempotent(self) -> None:
        app_mod = _load_module("webui_app", ROOT / "webui" / "app.py")
        target = self.tmp / "extra_model_paths.yaml"
        app_mod.EXTRA_YAML = target
        app_mod._ensure_extra_model_paths()
        first = target.read_text(encoding="utf-8")
        app_mod._ensure_extra_model_paths()
        self.assertEqual(target.read_text(encoding="utf-8"), first)

    def test_config_router_mounted(self) -> None:
        from fastapi.testclient import TestClient

        app_mod = _load_module("webui_app", ROOT / "webui" / "app.py")
        client = TestClient(app_mod.app)
        self.assertEqual(client.get("/api/config").status_code, 200)
        self.assertEqual(client.get("/api/config/browse").status_code, 200)
        self.assertEqual(client.get("/api/config/scan").status_code, 200)
        self.assertEqual(client.post("/api/config/validate", json={}).status_code, 200)

    # -- 未配置时 webui 入口拦截 -------------------------------------------

    def test_webui_intercepts_unconfigured_entries(self) -> None:
        from fastapi.testclient import TestClient

        empty_cfg = self.tmp / "empty.json"
        empty_cfg.write_text(json.dumps({"paths": {}}), encoding="utf-8")
        os.environ["PANHARMON_CONFIG"] = str(empty_cfg)

        app_mod = _load_module("webui_app2", ROOT / "webui" / "app.py")
        client = TestClient(app_mod.app)

        # 素材列表：ok:false + 中文提示
        folders = client.get("/api/edit/folders").json()
        self.assertFalse(folders["ok"])
        self.assertIn("素材目录", folders.get("error", ""))

        # 文生视频：h3_model_dir 未配置 → 400
        gen = client.post("/api/generate", json={"mode": "t2v", "prompt": "x"})
        self.assertEqual(gen.status_code, 400)
        self.assertIn("模型目录", gen.json()["message"])

        # 剪辑任务：素材/产物未配置 → 400
        edit = client.post("/api/edit/start",
                           json={"folder": "a", "prompt": "b"})
        self.assertEqual(edit.status_code, 400)

        # 成片列表未配置时返回空列表，不报错
        recent = client.get("/api/recent").json()
        self.assertTrue(recent["ok"])
        self.assertEqual(recent["items"], [])


if __name__ == "__main__":
    unittest.main()
