"""路径配置后端单元测试（unittest，不依赖 pytest）。

隔离方式：通过 ``PANHARMON_CONFIG`` 指向项目内 ``.tmp_*`` 临时目录，
测试结束整体删除，不在 /tmp 残留文件。
"""

import json
import os
import shutil
import stat
import unittest
from pathlib import Path

from fastapi import FastAPI
from fastapi.testclient import TestClient

from wb import config as wb
from wb.config_api import router

ROOT = wb.ROOT


def _build_client() -> TestClient:
    app = FastAPI()
    app.include_router(router)
    return TestClient(app)


class ConfigCoreTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = ROOT / ".tmp_test_config"
        if self.tmp.exists():
            shutil.rmtree(self.tmp)
        self.tmp.mkdir(parents=True)
        self.config_file = self.tmp / "workbench.json"
        os.environ["PANHARMON_CONFIG"] = str(self.config_file)

    def tearDown(self) -> None:
        os.environ.pop("PANHARMON_CONFIG", None)
        if self.tmp.exists():
            shutil.rmtree(self.tmp, ignore_errors=True)

    # -- 默认回落：未配置一律 None，不建目录 -------------------------------

    def test_default_fallback_when_missing(self) -> None:
        self.assertFalse(self.config_file.exists())
        cfg = wb.load()
        self.assertEqual(cfg["paths"], wb.DEFAULTS["paths"])
        self.assertTrue(v is None for v in cfg["paths"].values())
        self.assertEqual(cfg["comfyui"], wb.DEFAULTS["comfyui"])
        self.assertEqual(cfg["gpu"], wb.DEFAULTS["gpu"])

    def test_default_fallback_when_corrupt(self) -> None:
        self.config_file.write_text("{ not json", encoding="utf-8")
        cfg = wb.load()
        self.assertEqual(cfg["paths"], wb.DEFAULTS["paths"])

    def test_comment_keys_ignored(self) -> None:
        payload = {
            "_comment": "顶层注释应被忽略",
            "paths": {
                "_comment": "路径段注释也应被忽略",
                "footage_root": str(self.tmp / "footage"),
            },
        }
        self.config_file.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        cfg = wb.load()
        self.assertNotIn("_comment", cfg)
        self.assertNotIn("_comment", cfg["paths"])
        self.assertEqual(cfg["paths"]["footage_root"], str(self.tmp / "footage"))
        # 其余键仍为未配置（None）
        self.assertIsNone(cfg["paths"]["h3_model_dir"])

    def test_empty_string_is_unconfigured(self) -> None:
        payload = {"paths": {"footage_root": ""}}
        self.config_file.write_text(
            json.dumps(payload, ensure_ascii=False), encoding="utf-8"
        )
        cfg = wb.load()
        effective = wb._effective_paths(cfg)
        self.assertIsNone(effective["footage_root"])
        entry = next(e for e in wb.validate(cfg) if e["key"] == "footage_root")
        self.assertFalse(entry["configured"])
        self.assertIsNone(entry["path"])

    # -- resolve 不建目录；派生规则 ----------------------------------------

    def test_image_section_merges_and_normalizes(self) -> None:
        """image.diffusion_model：缺省 / null / 空白 → None（自动选择）；非空去首尾空白。"""
        self.assertEqual(wb._merge_defaults(None)["image"], {"diffusion_model": None})
        self.assertEqual(wb._merge_defaults({"image": {"diffusion_model": None}})["image"], {"diffusion_model": None})
        self.assertEqual(wb._merge_defaults({"image": {"diffusion_model": "   "}})["image"], {"diffusion_model": None})
        self.assertEqual(wb._merge_defaults({"image": {"diffusion_model": " a.safetensors "}})["image"],
                         {"diffusion_model": "a.safetensors"})
        # 未知键忽略
        self.assertEqual(wb._merge_defaults({"image": {"other": 1}})["image"], {"diffusion_model": None})
        # PUT /api/config 接受 image 段：null 与字符串，拒绝数字
        client = _build_client()
        r = client.put("/api/config", json={"image": {"diffusion_model": "x.safetensors"}})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["config"]["image"]["diffusion_model"], "x.safetensors")
        r = client.put("/api/config", json={"image": {"diffusion_model": None}})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertIsNone(r.json()["config"]["image"]["diffusion_model"])
        r = client.put("/api/config", json={"image": {"diffusion_model": 3}})
        self.assertEqual(r.status_code, 422)

    def test_resolve_does_not_create_dirs(self) -> None:
        cfg = wb.load()
        cfg["paths"].update({
            "footage_root": str(self.tmp / "footage"),
            "output_root": str(self.tmp / "outputs"),
            "cache_root": str(self.tmp / "cache"),
            "jobs_root": str(self.tmp / "jobs"),
        })
        resolved = wb.resolve(cfg)
        for key in ("footage_root", "output_root", "cache_root", "jobs_root"):
            self.assertFalse(resolved[key].exists(), key)
        # output_root 下不再自动创建 video/music/edit 子目录
        for sub in ("video", "music", "edit"):
            self.assertFalse((resolved["output_root"] / sub).exists(), sub)

    def test_derive_jobs_and_cache_from_output(self) -> None:
        cfg = wb.load()
        cfg["paths"]["output_root"] = str(self.tmp / "outputs")
        resolved = wb.resolve(cfg)
        self.assertEqual(resolved["jobs_root"], self.tmp / "outputs" / ".jobs")
        self.assertEqual(resolved["cache_root"], self.tmp / "outputs" / ".cache")

    def test_no_derive_when_output_unconfigured(self) -> None:
        resolved = wb.resolve(wb.load())
        self.assertIsNone(resolved["output_root"])
        self.assertIsNone(resolved["jobs_root"])
        self.assertIsNone(resolved["cache_root"])

    def test_require_raises_when_unconfigured(self) -> None:
        with self.assertRaises(wb.ConfigError) as ctx:
            wb.require("output_root")
        self.assertIn("产物目录", str(ctx.exception))
        self.assertIn("工作台设置", str(ctx.exception))

    def test_require_returns_configured_path(self) -> None:
        cfg = wb.load()
        cfg["paths"]["footage_root"] = str(self.tmp / "footage")
        path = wb.require("footage_root", cfg)
        self.assertEqual(path, (self.tmp / "footage").resolve())

    # -- 覆盖 / 往返 / 原子写 --------------------------------------------

    def test_override_loaded(self) -> None:
        custom = str(self.tmp / "footage")
        payload = {"paths": {"footage_root": custom}, "gpu": {"cuda_visible_devices": "1"}}
        self.config_file.write_text(
            json.dumps(payload, ensure_ascii=False), encoding="utf-8"
        )
        cfg = wb.load()
        self.assertEqual(cfg["paths"]["footage_root"], custom)
        self.assertEqual(cfg["gpu"]["cuda_visible_devices"], "1")
        self.assertEqual(cfg["comfyui"]["port"], 8188)

    def test_save_load_roundtrip_and_no_tmp_residue(self) -> None:
        cfg = wb.load()
        cfg["paths"]["jobs_root"] = str(self.tmp / "jobs")
        cfg["comfyui"]["port"] = 8190
        wb.save(cfg)

        reloaded = wb.load()
        self.assertEqual(reloaded["paths"]["jobs_root"], str(self.tmp / "jobs"))
        self.assertEqual(reloaded["comfyui"]["port"], 8190)

        leftover = [p.name for p in self.tmp.iterdir() if p.name.endswith(".tmp")]
        self.assertEqual(leftover, [], f"临时文件残留: {leftover}")
        self.assertTrue(self.config_file.exists())

    # -- 校验 -------------------------------------------------------------

    def test_validate_configured_dirs_and_files(self) -> None:
        footage = self.tmp / "footage"
        outputs = self.tmp / "outputs"
        voice = self.tmp / "voice.onnx"
        footage.mkdir()
        outputs.mkdir()
        voice.write_bytes(b"fake")

        cfg = wb.load()
        cfg["paths"].update({
            "footage_root": str(footage),
            "output_root": str(outputs),
            "piper_voice": str(voice),
        })
        entries = {e["key"]: e for e in wb.validate(cfg)}

        self.assertTrue(entries["footage_root"]["configured"])
        self.assertTrue(entries["footage_root"]["exists"])
        self.assertTrue(entries["footage_root"]["writable"])
        self.assertEqual(entries["footage_root"]["detail"], "目录存在")

        self.assertTrue(entries["piper_voice"]["exists"])
        self.assertEqual(entries["piper_voice"]["detail"], "声音文件存在")

        missing = entries["h3_model_dir"]
        self.assertFalse(missing["configured"])
        self.assertFalse(missing["exists"])
        self.assertIsNone(missing["path"])
        self.assertIn("尚未配置", missing["detail"])

    def test_validate_not_a_directory(self) -> None:
        file_path = self.tmp / "a_file"
        file_path.write_text("x", encoding="utf-8")
        cfg = wb.load()
        cfg["paths"]["footage_root"] = str(file_path)
        entries = {e["key"]: e for e in wb.validate(cfg)}
        self.assertEqual(entries["footage_root"]["detail"], "不是目录")

    # -- 模型扫描 ---------------------------------------------------------

    def _build_scan_tree(self) -> Path:
        root = self.tmp / "scan"

        # h3：fl2va 权重
        (root / "h3_fl2va").mkdir(parents=True)
        (root / "h3_fl2va" / "fl2va-model.safetensors").write_bytes(b"x")

        # h3：text_encoder + vae 组件目录
        (root / "h3_components" / "text_encoder").mkdir(parents=True)
        (root / "h3_components" / "vae").mkdir(parents=True)

        # vlm：目录名命中 Qwen3-VL
        (root / "vlm_name" / "Qwen3-VL-8B-Instruct").mkdir(parents=True)

        # vlm：config.json 的 model_type 命中 Qwen3VL
        vlm_cfg = root / "vlm_config"
        vlm_cfg.mkdir()
        (vlm_cfg / "config.json").write_text(
            json.dumps({"model_type": "Qwen3VLForCausalLM"}), encoding="utf-8"
        )

        # music：目录名命中 Music3
        (root / "music_name" / "MiniMax-Music3").mkdir(parents=True)

        # music：language_model 下的分片权重
        lm = root / "music_lm" / "language_model"
        lm.mkdir(parents=True)
        (lm / "model-00001-of-00003.safetensors").write_bytes(b"x")

        # cover：diffusion_models + text_encoders
        (root / "cover" / "diffusion_models").mkdir(parents=True)
        (root / "cover" / "text_encoders").mkdir(parents=True)

        # 隐藏目录应被跳过
        (root / ".hidden" / "fl2va-x.safetensors").parent.mkdir(parents=True)
        (root / ".hidden" / "fl2va-x.safetensors").write_bytes(b"x")

        return root

    def test_scan_models_four_kinds(self) -> None:
        root = self._build_scan_tree()
        candidates = wb.scan_models(str(root))
        by_kind: dict[str, list[str]] = {}
        for item in candidates:
            by_kind.setdefault(item["kind"], []).append(item["path"])

        self.assertIn("h3", by_kind)
        self.assertIn("vlm", by_kind)
        self.assertIn("music", by_kind)
        self.assertIn("image", by_kind)

        # 隐藏目录不得出现在结果中
        self.assertFalse(any(".hidden" in p for paths in by_kind.values() for p in paths))
        # 每条候选都带 evidence
        self.assertTrue(all(item["evidence"] for item in candidates))

    def test_scan_missing_root_returns_empty(self) -> None:
        self.assertEqual(wb.scan_models(str(self.tmp / "no_such_dir")), [])
        self.assertEqual(wb.scan_models(""), [])

    # -- 目录浏览 ---------------------------------------------------------

    def test_list_dir_filters_dot_entries(self) -> None:
        base = self.tmp / "browse"
        (base / "visible_dir").mkdir(parents=True)
        (base / "visible.txt").write_text("x", encoding="utf-8")
        (base / ".hidden_dir").mkdir()
        (base / ".secret").write_text("x", encoding="utf-8")
        (base / "voice.onnx").write_bytes(b"x")

        model_list = wb.list_dir(str(base), "model")
        model_names = [e["name"] for e in model_list["entries"]]
        self.assertEqual(model_names, ["visible_dir"])

        voice_list = wb.list_dir(str(base), "voice")
        voice_names = [e["name"] for e in voice_list["entries"]]
        self.assertIn("voice.onnx", voice_names)
        self.assertIn("visible_dir", voice_names)
        self.assertFalse(any(n.startswith(".") for n in voice_names))

    def test_list_dir_missing_and_not_dir(self) -> None:
        missing = wb.list_dir(str(self.tmp / "nope"), "model")
        self.assertEqual(missing["entries"], [])
        self.assertIsNotNone(missing["error"])

        file_only = self.tmp / "file.txt"
        file_only.write_text("x", encoding="utf-8")
        not_dir = wb.list_dir(str(file_only), "model")
        self.assertEqual(not_dir["entries"], [])
        self.assertIsNotNone(not_dir["error"])


class ConfigApiTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = ROOT / ".tmp_test_api"
        if self.tmp.exists():
            shutil.rmtree(self.tmp)
        self.tmp.mkdir(parents=True)
        self.config_file = self.tmp / "workbench.json"
        os.environ["PANHARMON_CONFIG"] = str(self.config_file)
        self.client = _build_client()

    def tearDown(self) -> None:
        os.environ.pop("PANHARMON_CONFIG", None)
        if self.tmp.exists():
            shutil.rmtree(self.tmp, ignore_errors=True)

    def test_get_config_all_null_when_unconfigured(self) -> None:
        resp = self.client.get("/api/config")
        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        self.assertEqual(
            sorted(body.keys()),
            ["config", "defaults", "resolved", "validation"],
        )
        self.assertTrue(all(v is None for v in body["resolved"].values()))
        self.assertTrue(all(e["configured"] is False for e in body["validation"]))

    def test_put_rejects_relative_path(self) -> None:
        resp = self.client.put(
            "/api/config", json={"paths": {"footage_root": "relative/path"}}
        )
        self.assertEqual(resp.status_code, 422)

    def test_put_rejects_unknown_top_level_key(self) -> None:
        resp = self.client.put("/api/config", json={"h3_somewhere": "/x"})
        self.assertEqual(resp.status_code, 422)

    def test_put_accepts_absolute_path(self) -> None:
        target = self.tmp / "footage_new"
        resp = self.client.put(
            "/api/config", json={"paths": {"footage_root": str(target)}}
        )
        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        self.assertEqual(body["resolved"]["footage_root"], str(target.resolve()))

    def test_browse_lists_entries_and_suggestions(self) -> None:
        (self.tmp / "clip_a").mkdir()
        resp = self.client.get(
            "/api/config/browse",
            params={"path": str(self.tmp), "kind": "footage"},
        )
        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        self.assertIn("clip_a", [e["name"] for e in body["entries"]])
        self.assertIn("parent", body)
        self.assertIn("home", body)
        # 未配置时 suggestions 为空
        self.assertEqual(body["suggestions"], [])
        self.assertEqual(body["error"], None)

    def test_browse_missing_path_returns_empty_with_error(self) -> None:
        resp = self.client.get(
            "/api/config/browse",
            params={"path": str(self.tmp / "nope"), "kind": "model"},
        )
        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        self.assertEqual(body["entries"], [])
        self.assertIsNotNone(body["error"])

    def test_scan_endpoint(self) -> None:
        model_dir = self.tmp / "models"
        (model_dir / "Qwen3-VL-8B-Instruct").mkdir(parents=True)
        ok = self.client.get("/api/config/scan", params={"root": str(model_dir)})
        self.assertEqual(ok.status_code, 200)
        self.assertTrue(ok.json()["candidates"])

        bad = self.client.get("/api/config/scan", params={"root": str(self.tmp / "nope")})
        self.assertEqual(bad.status_code, 200)
        self.assertEqual(bad.json()["candidates"], [])
        self.assertIsNotNone(bad.json()["error"])

        empty = self.client.get("/api/config/scan")
        self.assertEqual(empty.json()["candidates"], [])
        self.assertIsNotNone(empty.json()["error"])

    def test_validate_endpoint(self) -> None:
        resp = self.client.post("/api/config/validate", json={})
        self.assertEqual(resp.status_code, 200)
        entries = resp.json()["validation"]
        self.assertTrue(all(e["configured"] is False for e in entries))

        target = self.tmp / "jobs_new"
        resp2 = self.client.post(
            "/api/config/validate", json={"paths": {"jobs_root": str(target)}}
        )
        self.assertEqual(resp2.status_code, 200)
        entry = next(e for e in resp2.json()["validation"] if e["key"] == "jobs_root")
        self.assertEqual(entry["path"], str(target.resolve()))

    def test_browse_unreadable_dir(self) -> None:
        locked = self.tmp / "locked"
        locked.mkdir()
        os.chmod(locked, 0o000)
        try:
            resp = self.client.get(
                "/api/config/browse", params={"path": str(locked), "kind": "model"}
            )
            self.assertEqual(resp.status_code, 200)
            body = resp.json()
            self.assertEqual(body["entries"], [])
            self.assertIsNotNone(body["error"])
        finally:
            os.chmod(locked, stat.S_IRWXU)


if __name__ == "__main__":
    unittest.main()
