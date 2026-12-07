"""多媒体工作室后端接口测试（unittest + FastAPI TestClient）。

隔离方式：``PANHARMON_CONFIG`` 指向项目外临时目录
``<系统临时目录>/panharmon_tests/<测试名>``，tearDown 整体删除。
子进程类任务用同步执行器 + 假执行钩子，不真跑模型 / 不联网 / 不碰 GPU。
"""

import importlib.util
import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any, Dict, List

from fastapi import FastAPI
from fastapi.testclient import TestClient

from wb import config as wb
from wb import comfyui, jobs, llm, model_registry, qwen_image, routes_studio
from wb.config_api import router as config_router

TMP_BASE = Path(tempfile.gettempdir()) / "panharmon_tests"


def _build_client() -> TestClient:
    app = FastAPI()
    app.include_router(config_router)
    app.include_router(routes_studio.router)
    return TestClient(app)


class StudioApiTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = TMP_BASE / self._testMethodName
        if self.tmp.exists():
            shutil.rmtree(self.tmp)
        self.tmp.mkdir(parents=True)
        os.environ["PANHARMON_CONFIG"] = str(self.tmp / "workbench.json")
        # 导入 webui.app 时会同步 extra_model_paths.yaml：指向临时文件，不碰项目内的真实文件
        os.environ["PANHARMON_EXTRA_YAML"] = str(self.tmp / "extra_model_paths.yaml")

        jobs._jobs.clear()
        self._original_executor = jobs.executor
        jobs.executor = lambda _job, runner: runner()  # 同步跑完，避免后台线程竞态
        self._original_spawn = routes_studio._spawn
        self._original_edge = routes_studio._tts_edge
        self._original_piper = routes_studio._tts_piper

        self.client = _build_client()

    def tearDown(self) -> None:
        os.environ.pop("PANHARMON_CONFIG", None)
        jobs.executor = self._original_executor
        routes_studio._spawn = self._original_spawn
        routes_studio._tts_edge = self._original_edge
        routes_studio._tts_piper = self._original_piper
        jobs._jobs.clear()
        if self.tmp.exists():
            shutil.rmtree(self.tmp, ignore_errors=True)

    # -- 配置辅助 ----------------------------------------------------------

    def _save_paths(self, **paths: str) -> None:
        cfg = wb.load()
        cfg["paths"].update(paths)
        wb.save(cfg)

    def _path(self, name: str) -> str:
        return str(self.tmp / name)

    def _mkfile(self, rel: str, data: bytes) -> Path:
        p = self.tmp / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)
        return p

    # -- 1. 模型注册表 -----------------------------------------------------

    def test_slots_required_three_and_optional_hidden(self) -> None:
        # 默认返回三个必备槽位 + 语言模型的两种来源（本地目录 / 在线接口，始终展示并排在最前）；
        # 可选本地模型槽位（视觉理解 / 语音合成）需 all=1
        r = self.client.get("/api/models/slots")
        self.assertEqual(r.status_code, 200)
        data = r.json()
        self.assertTrue(data["ok"])
        self.assertEqual(data["llm_source"], "remote")
        ids = [s["id"] for s in data["slots"]]
        self.assertEqual(ids, ["llm_local", "llm", "video", "image", "music"])
        for slot in data["slots"]:
            self.assertIsNone(slot["bound"])
            self.assertTrue(slot["loaders"])
            self.assertTrue(slot["description"])
        llm_slots = {s["id"]: s for s in data["slots"] if s["capability"] == "llm"}
        self.assertEqual(llm_slots["llm"]["kind"], "remote")
        self.assertEqual(llm_slots["llm_local"]["kind"], "local")
        self.assertEqual(llm_slots["llm_local"]["loaders"], ["transformers"])
        self.assertFalse(llm_slots["llm_local"]["active"])
        r_all = self.client.get("/api/models/slots", params={"all": 1})
        ids_all = [s["id"] for s in r_all.json()["slots"]]
        self.assertEqual(ids_all, ["llm_local", "llm", "video", "image", "music", "vision", "tts"])
        llm_slot = next(s for s in r_all.json()["slots"] if s["id"] == "llm")
        self.assertEqual(llm_slot["kind"], "remote")
        self.assertIsNone(llm_slot["bound"])
        self.assertTrue(llm_slot["providers"])
        self.assertEqual(llm_slot["capabilities"], ["image", "video", "music"])

    def test_scan_missing_or_missing_dir(self) -> None:
        r = self.client.post("/api/models/scan", json={"root": ""})
        self.assertFalse(r.json()["ok"])
        self.assertEqual(r.json()["candidates"], [])
        self.assertTrue(r.json()["error"])

        r = self.client.post("/api/models/scan",
                             json={"root": str(self.tmp / "nope")})
        self.assertFalse(r.json()["ok"])
        self.assertEqual(r.json()["candidates"], [])

    def test_scan_detects_image_piper_music(self) -> None:
        root = self.tmp / "models"
        (root / "diff_img").mkdir(parents=True)
        (root / "diff_img" / "model_index.json").write_text(
            json.dumps({"_class_name": "StableDiffusionPipeline"}), encoding="utf-8")
        (root / "voice").mkdir()
        (root / "voice" / "voice.onnx").write_bytes(b"onnx")
        (root / "voice" / "voice.onnx.json").write_text("{}", encoding="utf-8")
        (root / "MiniMax-Music3").mkdir()

        r = self.client.post("/api/models/scan", json={"root": str(root)})
        self.assertTrue(r.json()["ok"])
        candidates = r.json()["candidates"]
        slots = {tuple(c["slots"]) for c in candidates}
        self.assertIn(("image",), slots)
        self.assertIn(("tts",), slots)
        self.assertIn(("music",), slots)
        for c in candidates:
            self.assertIn("evidence", c)
            self.assertIn("loader", c)

    def test_bind_validates_and_persists(self) -> None:
        h3 = self.tmp / "h3"
        h3.mkdir()
        r = self.client.post("/api/models/bind",
                              json={"slot": "video", "path": str(h3)})
        self.assertEqual(r.status_code, 200)
        body = r.json()
        self.assertTrue(body["ok"])
        self.assertEqual(body["slot"], "video")
        self.assertEqual(body["path"], str(h3))
        self.assertEqual(body["resolved"]["h3_model_dir"], str(h3))

        models = self.client.get("/api/models").json()["models"]
        video = next(m for m in models if m["slot"] == "video")
        self.assertTrue(video["exists"])

        # 空串 = 解绑
        r = self.client.post("/api/models/bind",
                             json={"slot": "video", "path": ""})
        self.assertIsNone(r.json()["path"])
        video = next(m for m in self.client.get("/api/models").json()["models"]
                     if m["slot"] == "video")
        self.assertIsNone(video["path"])

        # 非法槽位 / 相对路径
        self.assertEqual(
            self.client.post("/api/models/bind",
                             json={"slot": "ghost", "path": str(h3)}).status_code, 400)
        self.assertEqual(
            self.client.post("/api/models/bind",
                             json={"slot": "video", "path": "relative/dir"}).status_code, 400)

    # -- 1b. 语言模型槽位（在线 API） ------------------------------------------

    def _bind_llm(self, **overrides: str) -> Dict[str, Any]:
        payload = {"slot": "llm", "base_url": "https://api.example.com/v1",
                   "model": "demo-model", "api_key": "sk-secret-1234"}
        payload.update(overrides)
        r = self.client.post("/api/models/bind", json=payload)
        self.assertEqual(r.status_code, 200, r.text)
        return r.json()

    def test_llm_bind_persists_masks_key_and_keeps_existing(self) -> None:
        body = self._bind_llm()
        self.assertTrue(body["ok"])
        self.assertEqual(body["slot"], "llm")
        self.assertEqual(body["bound"]["model"], "demo-model")
        self.assertEqual(body["bound"]["api_key"], "***1234")  # 脱敏
        self.assertTrue(body["bound"]["has_key"])
        self.assertEqual(body["config"]["llm"]["api_key"], "***1234")
        # 落盘的是完整密钥；GET /api/config 回传脱敏值
        self.assertEqual(wb.load()["llm"]["api_key"], "sk-secret-1234")
        cfg_res = self.client.get("/api/config").json()["config"]["llm"]
        self.assertEqual(cfg_res["api_key"], "***1234")
        # 已绑定后默认槽位列表包含 llm（无需 all=1）
        ids = [s["id"] for s in self.client.get("/api/models/slots").json()["slots"]]
        self.assertIn("llm", ids)

        # 空密钥 / 脱敏值回传 = 保持原密钥
        self._bind_llm(api_key="")
        self.assertEqual(wb.load()["llm"]["api_key"], "sk-secret-1234")
        self._bind_llm(api_key="***1234", model="demo-model-2")
        self.assertEqual(wb.load()["llm"]["api_key"], "sk-secret-1234")
        self.assertEqual(wb.load()["llm"]["model"], "demo-model-2")

        # PUT /api/config 同样不会把脱敏值落盘
        r = self.client.put("/api/config", json={"llm": {"api_key": "***1234", "model": "via-put"}})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(wb.load()["llm"]["api_key"], "sk-secret-1234")
        self.assertEqual(wb.load()["llm"]["model"], "via-put")

        # 移除：path 为空串且无任何字段 → 全部清空
        r = self.client.post("/api/models/bind", json={"slot": "llm", "path": ""})
        self.assertEqual(r.status_code, 200)
        self.assertIsNone(r.json()["bound"])
        self.assertEqual(wb.load()["llm"], {"base_url": "", "api_key": "", "model": "", "source": "remote"})
        llm_slot = next(s for s in self.client.get("/api/models/slots").json()["slots"] if s["id"] == "llm")
        self.assertIsNone(llm_slot["bound"])  # 槽位仍展示，便于重新配置

    def test_llm_bind_validates_fields(self) -> None:
        r = self.client.post("/api/models/bind", json={
            "slot": "llm", "base_url": "ftp://x", "model": "m", "api_key": "k"})
        self.assertEqual(r.status_code, 400)
        r = self.client.post("/api/models/bind", json={
            "slot": "llm", "base_url": "https://api.example.com/v1", "model": "", "api_key": "k"})
        self.assertEqual(r.status_code, 400)

    def test_llm_local_bind_scan_and_source_switch(self) -> None:
        # 扫描能识别 transformers 语言模型目录（config.json + tokenizer_config.json + 权重）
        root = self.tmp / "models"
        llm_dir = root / "Qwen-Small"
        llm_dir.mkdir(parents=True)
        (llm_dir / "config.json").write_text(json.dumps({"model_type": "qwen3"}), encoding="utf-8")
        (llm_dir / "tokenizer_config.json").write_text("{}", encoding="utf-8")
        (llm_dir / "model.safetensors").write_bytes(b"st")
        r = self.client.post("/api/models/scan", json={"root": str(root)})
        self.assertIn(("llm_local",), {tuple(c["slots"]) for c in r.json()["candidates"]})

        # 缺少 config.json 的目录不能绑定；未就绪的来源不能切换
        bad = self.tmp / "bad"
        bad.mkdir()
        self.assertEqual(self.client.post(
            "/api/models/bind", json={"slot": "llm_local", "path": str(bad)}).status_code, 400)
        r = self.client.post("/api/llm/source", json={"source": "local"})
        self.assertEqual(r.status_code, 400)
        self.assertEqual(self.client.post("/api/llm/source", json={"source": "cloud"}).status_code, 400)

        # 绑定本地模型：另一来源（在线）未配置 → 自动启用本地
        r = self.client.post("/api/models/bind", json={"slot": "llm_local", "path": str(llm_dir)})
        self.assertEqual(r.status_code, 200, r.text)
        body = r.json()
        self.assertEqual(body["bound"], {"path": str(llm_dir), "name": "Qwen-Small", "exists": True,
                                         "ready": True, "loaded": False})
        self.assertEqual(body["resolved"]["llm_model_dir"], str(llm_dir))
        self.assertEqual(wb.load()["llm"]["source"], "local")
        data = self.client.get("/api/models/slots").json()
        self.assertEqual(data["llm_source"], "local")
        active = {s["id"]: s["active"] for s in data["slots"] if s["capability"] == "llm"}
        self.assertEqual(active, {"llm_local": True, "llm": False})
        summary = {m["slot"]: m for m in self.client.get("/api/models").json()["models"]}
        self.assertEqual(summary["llm_local"]["path"], str(llm_dir))
        self.assertTrue(summary["llm_local"]["exists"])

        # 在线接口配置好后不抢占用户选择（仍为本地）；手动切换后生效
        self._bind_llm()
        self.assertEqual(wb.load()["llm"]["source"], "local")
        r = self.client.post("/api/llm/source", json={"source": "remote"})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["config"]["llm"]["source"], "remote")
        self.assertEqual(self.client.get("/api/models/slots").json()["llm_source"], "remote")

        # 移除正启用的在线配置 → 自动切到已就绪的本地；再移除本地 → 无可切换项，来源保持 local（未就绪）
        self.client.post("/api/models/bind", json={"slot": "llm", "path": ""})
        self.assertEqual(wb.load()["llm"]["source"], "local")
        self.client.post("/api/models/bind", json={"slot": "llm_local", "path": ""})
        self.assertEqual(wb.load()["llm"]["source"], "local")
        self.assertIsNone(self.client.get("/api/models/slots").json()["slots"][0]["bound"])

    def test_llm_test_and_optimize_use_local_engine(self) -> None:
        model_dir = self.tmp / "Qwen-Small"
        model_dir.mkdir()
        (model_dir / "config.json").write_text("{}", encoding="utf-8")
        self.client.post("/api/models/bind", json={"slot": "llm_local", "path": str(model_dir)})
        captured: Dict[str, Any] = {}

        def fake_ping(settings: Dict[str, str]) -> Dict[str, Any]:
            captured.update(settings)
            return {"reply": "OK", "model": "Qwen-Small", "latency_ms": 1200}

        def fake_chat(settings: Dict[str, str], messages: List[Dict[str, str]], **kwargs: Any) -> Dict[str, Any]:
            captured.update(settings)
            return {"content": "优化后的提示词", "model": "Qwen-Small", "usage": None}

        original_ping, original_chat = llm.ping, llm.chat
        llm.ping, llm.chat = fake_ping, fake_chat
        try:
            r = self.client.post("/api/llm/test", json={"engine": "local"})
            self.assertEqual(r.status_code, 200, r.text)
            self.assertEqual(captured["engine"], "local")
            self.assertEqual(captured["path"], str(model_dir))
            r = self.client.post("/api/llm/optimize", json={"prompt": "月亮", "capability": "image"})
            self.assertEqual(r.status_code, 200, r.text)
            self.assertEqual(r.json()["prompt"], "优化后的提示词")
            self.assertEqual(captured["engine"], "local")
        finally:
            llm.ping, llm.chat = original_ping, original_chat

        # 未绑定本地时测试本地引擎 → 400
        self.client.post("/api/models/bind", json={"slot": "llm_local", "path": ""})
        self.assertEqual(self.client.post("/api/llm/test", json={"engine": "local"}).status_code, 400)

    def test_config_rejects_invalid_llm_source(self) -> None:
        r = self.client.put("/api/config", json={"llm": {"source": "cloud"}})
        self.assertEqual(r.status_code, 422)
        r = self.client.put("/api/config", json={"llm": {"source": "local"}})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(wb.load()["llm"]["source"], "local")
        # 未知 llm 键 / 非字符串值 → 422
        self.assertEqual(self.client.put("/api/config", json={"llm": {"foo": "x"}}).status_code, 422)
        self.assertEqual(self.client.put("/api/config", json={"llm": {"model": 1}}).status_code, 422)

    def test_llm_test_uses_form_or_stored_settings(self) -> None:
        captured: Dict[str, Any] = {}

        def fake_ping(settings: Dict[str, str]) -> Dict[str, Any]:
            captured.update(settings)
            return {"reply": "OK", "model": settings["model"], "latency_ms": 12}

        original = llm.ping
        llm.ping = fake_ping
        try:
            # 未配置且表单为空 → 400
            r = self.client.post("/api/llm/test", json={})
            self.assertEqual(r.status_code, 400)
            # 表单值优先，密钥留空回落到已存配置
            self._bind_llm()
            r = self.client.post("/api/llm/test", json={"base_url": "http://127.0.0.1:1234/v1",
                                                         "model": "local-model", "api_key": ""})
            self.assertEqual(r.status_code, 200, r.text)
            self.assertEqual(r.json()["reply"], "OK")
            self.assertEqual(captured["base_url"], "http://127.0.0.1:1234/v1")
            self.assertEqual(captured["api_key"], "sk-secret-1234")
        finally:
            llm.ping = original

    def test_llm_models_uses_form_or_stored_settings_and_maps_error(self) -> None:
        captured: Dict[str, Any] = {}

        def fake_list(settings: Dict[str, str]) -> List[str]:
            captured.update(settings)
            return ["b-model", "a-model"]

        original = llm.list_models
        llm.list_models = fake_list
        try:
            # 未配置且表单为空 → 400（接口地址缺失）
            r = self.client.post("/api/llm/models", json={})
            self.assertEqual(r.status_code, 400)
            # 表单地址优先，密钥留空回落到已存配置
            self._bind_llm()
            r = self.client.post("/api/llm/models", json={"base_url": "http://127.0.0.1:1234/v1", "api_key": ""})
            self.assertEqual(r.status_code, 200, r.text)
            self.assertEqual(r.json(), {"ok": True, "models": ["b-model", "a-model"]})
            self.assertEqual(captured["base_url"], "http://127.0.0.1:1234/v1")
            self.assertEqual(captured["api_key"], "sk-secret-1234")
            # 客户端错误 → 同状态码透出
            llm.list_models = lambda s: (_ for _ in ()).throw(llm.LLMError(502, "接口不提供模型列表"))
            r = self.client.post("/api/llm/models", json={})
            self.assertEqual(r.status_code, 502)
            self.assertIn("不提供模型列表", r.json()["detail"])
        finally:
            llm.list_models = original

    def test_llm_optimize_requires_config_prompt_and_capability(self) -> None:
        r = self.client.post("/api/llm/optimize", json={"prompt": "月亮", "capability": "image"})
        self.assertEqual(r.status_code, 400)
        self.assertIn("尚未配置在线语言模型", r.json()["detail"])
        self._bind_llm()
        self.assertEqual(self.client.post("/api/llm/optimize", json={"prompt": "   "}).status_code, 400)
        self.assertEqual(self.client.post(
            "/api/llm/optimize", json={"prompt": "月亮", "capability": "tts"}).status_code, 400)

    def test_llm_optimize_happy_path_with_fake_client(self) -> None:
        self._bind_llm()
        calls: List[Dict[str, Any]] = []

        def fake_chat(settings: Dict[str, str], messages: List[Dict[str, str]], **kwargs: Any) -> Dict[str, Any]:
            calls.append({"settings": dict(settings), "messages": list(messages), "kwargs": kwargs})
            return {"content": "```\n优化后：“一轮巨大的满月悬在海平面上方……”\n```",
                    "model": "demo-model", "usage": {}}

        original = llm.chat
        llm.chat = fake_chat
        try:
            r = self.client.post("/api/llm/optimize", json={
                "prompt": "海上升明月，巨轮在月亮里", "capability": "image",
                "feedback": "月亮再大一些", "previous": "上一版……"})
            self.assertEqual(r.status_code, 200, r.text)
            data = r.json()
            self.assertTrue(data["ok"])
            self.assertEqual(data["prompt"], "一轮巨大的满月悬在海平面上方……")  # 围栏 / 标签 / 引号已清理
            self.assertEqual(data["model"], "demo-model")
            self.assertIsInstance(data["latency_ms"], int)

            messages = calls[0]["messages"]
            self.assertEqual(messages[0]["role"], "system")
            self.assertIn("图片生成", messages[0]["content"])
            user = messages[1]["content"]
            self.assertIn("海上升明月", user)
            self.assertIn("上一版……", user)
            self.assertIn("月亮再大一些", user)
            # 调用使用的是落盘的完整密钥
            self.assertEqual(calls[0]["settings"]["api_key"], "sk-secret-1234")
        finally:
            llm.chat = original

    def test_llm_optimize_maps_client_error(self) -> None:
        self._bind_llm()
        original = llm.chat
        llm.chat = lambda *a, **k: (_ for _ in ()).throw(llm.LLMError(502, "无法连接语言模型接口"))
        try:
            r = self.client.post("/api/llm/optimize", json={"prompt": "月亮", "capability": "image"})
            self.assertEqual(r.status_code, 502)
            self.assertIn("无法连接", r.json()["detail"])
        finally:
            llm.chat = original

    # -- 2. 音乐 -----------------------------------------------------------

    def test_music_blocked_when_unconfigured(self) -> None:
        r = self.client.post("/api/music/generate", json={"prompt": "lofi"})
        self.assertEqual(r.status_code, 400)
        self.assertIn("音乐模型", r.json()["detail"])

        self._save_paths(music_model_dir=self._path("music_model"))
        r = self.client.post("/api/music/generate", json={"prompt": "lofi"})
        self.assertEqual(r.status_code, 400)
        self.assertIn("产物目录", r.json()["detail"])

    def test_music_job_happy_path_with_fake_spawn(self) -> None:
        self._save_paths(music_model_dir=self._path("music_model"),
                         output_root=self._path("outputs"))

        def fake_spawn(cmd: List[str], job_id: str, cwd=None) -> int:
            out = next(a for a in cmd if a.endswith(".wav"))
            Path(out).write_bytes(b"RIFFFAKE")
            return 0

        routes_studio._spawn = fake_spawn
        r = self.client.post("/api/music/generate",
                             json={"prompt": "warm lofi", "duration": 24, "seed": 3})
        self.assertEqual(r.status_code, 202)
        job = r.json()["job"]
        self.assertEqual(job["kind"], "music")

        status = self.client.get(f"/api/music/status/{job['id']}").json()
        self.assertEqual(status["job"]["status"], "done")
        files = status["job"]["result"]["files"]
        self.assertEqual(files[0]["slot"], "output")
        self.assertTrue(files[0]["name"].endswith(".wav"))

    # -- 2. 图片生成（Qwen-Image-2.1 · ComfyUI，假引擎） ---------------------

    def _prepare_image_model(self, unet: str = qwen_image.UNET) -> None:
        for sub, name in qwen_image.MODEL_FILES:
            self._mkfile(f"image_model/{sub}/{name}", b"FAKE")
        self._mkfile(f"image_model/{qwen_image.UNET_DIR}/{unet}", b"FAKE")
        self._save_paths(image_model_dir=self._path("image_model"),
                         output_root=self._path("outputs"))

    def _patch_engine(self, submit, wait) -> None:
        self._orig_engine = (routes_studio.comfyui.submit, routes_studio.comfyui.wait)
        routes_studio.comfyui.submit, routes_studio.comfyui.wait = submit, wait

    def _restore_engine(self) -> None:
        routes_studio.comfyui.submit, routes_studio.comfyui.wait = self._orig_engine

    def test_image_blocked_when_unconfigured(self) -> None:
        r = self.client.post("/api/image/generate", json={"prompt": "moon", "ratio": "16:9"})
        self.assertEqual(r.status_code, 400)
        self.assertIn("图片模型", r.json()["detail"])

    def test_image_rejects_bad_input(self) -> None:
        self._prepare_image_model()
        r = self.client.post("/api/image/generate", json={"prompt": "   ", "ratio": "16:9"})
        self.assertEqual(r.status_code, 400)
        r = self.client.post("/api/image/generate", json={"prompt": "moon", "ratio": "4:1"})
        self.assertEqual(r.status_code, 400)
        self.assertIn("画幅", r.json()["detail"])

    def test_image_reports_missing_model_files(self) -> None:
        self._save_paths(image_model_dir=self._path("image_model"),
                         output_root=self._path("outputs"))
        r = self.client.post("/api/image/generate", json={"prompt": "moon", "ratio": "1:1"})
        self.assertEqual(r.status_code, 400)
        # 没有任何扩散模型：先报 diffusion_models 为空
        self.assertIn("diffusion_models", r.json()["detail"])
        # 有扩散模型但缺文本编码器 / VAE：报缺失文件
        self._mkfile(f"image_model/{qwen_image.UNET_DIR}/{qwen_image.UNET}", b"FAKE")
        r = self.client.post("/api/image/generate", json={"prompt": "moon", "ratio": "1:1"})
        self.assertEqual(r.status_code, 400)
        self.assertIn("缺失", r.json()["detail"])

    def test_image_job_happy_path_with_fake_engine(self) -> None:
        self._prepare_image_model()
        captured: Dict[str, Any] = {}

        def fake_submit(workflow: Dict[str, Any]) -> str:
            captured["wf"] = workflow
            return "prompt-1"

        def fake_wait(prompt_id: str, kinds: Any, **kwargs: Any) -> List[Dict[str, str]]:
            self.assertEqual(kinds, ("images",))
            return [{"slot": "output", "path": "video/image/Qwen_00001_.png",
                     "name": "Qwen_00001_.png"}]

        self._patch_engine(fake_submit, fake_wait)
        try:
            r = self.client.post("/api/image/generate",
                                 json={"prompt": "海上生明月", "ratio": "9:16", "seed": 7})
        finally:
            self._restore_engine()
        self.assertEqual(r.status_code, 202)
        job = r.json()["job"]
        self.assertEqual((job["kind"], job["status"], job["id"]), ("image", "done", "prompt-1"))
        self.assertEqual(job["result"]["files"][0]["path"], "video/image/Qwen_00001_.png")
        wf = captured["wf"]
        self.assertEqual(wf["4"]["inputs"]["prompt"], "海上生明月")
        self.assertEqual(wf["5"]["inputs"], {"width": 928, "height": 1664, "batch_size": 1})
        self.assertEqual(wf["6"]["inputs"]["seed"], 7)

    def test_image_custom_pixels_override_ratio(self) -> None:
        self._prepare_image_model()
        captured: Dict[str, Any] = {}

        def fake_submit(workflow: Dict[str, Any]) -> str:
            captured["wf"] = workflow
            return "prompt-3"

        self._patch_engine(fake_submit, lambda *a, **k: [])
        try:
            r = self.client.post("/api/image/generate",
                                 json={"prompt": "moon", "ratio": "5:4", "width": 1000, "height": 800})
            self.assertEqual(r.status_code, 202)
            r2 = self.client.post("/api/image/generate", json={"prompt": "moon", "ratio": "4:1"})
            self.assertEqual(r2.status_code, 400)
            self.assertIn("画幅", r2.json()["detail"])
            r3 = self.client.post("/api/image/generate", json={"prompt": "moon", "width": "wide"})
            self.assertEqual(r3.status_code, 400)
        finally:
            self._restore_engine()
        # 自定义像素按 16 对齐后进入工作流
        self.assertEqual(captured["wf"]["5"]["inputs"]["width"], 992)
        self.assertEqual(captured["wf"]["5"]["inputs"]["height"], 800)

    def test_image_keeps_full_prompt_and_rejects_overlong(self) -> None:
        self._prepare_image_model()
        long_prompt = "海上升明月，" * 40  # 240 字，远超旧版 40 字截断
        self._patch_engine(lambda wf: "prompt-4", lambda *a, **k: [])
        try:
            r = self.client.post("/api/image/generate", json={"prompt": long_prompt, "ratio": "1:1"})
            self.assertEqual(r.status_code, 202)
            self.assertEqual(r.json()["job"]["title"], long_prompt)  # 标题即完整提示词，由前端截断展示
            r2 = self.client.post("/api/image/generate",
                                  json={"prompt": "月" * (routes_studio.MAX_PROMPT_CHARS + 1)})
            self.assertEqual(r2.status_code, 400)
            self.assertIn("过长", r2.json()["detail"])
        finally:
            self._restore_engine()

    def test_image_engine_failure_marks_job_failed(self) -> None:
        self._prepare_image_model()

        def fake_wait(prompt_id: str, kinds: Any, **kwargs: Any) -> None:
            raise comfyui.ComfyError("生成失败：boom")

        self._patch_engine(lambda wf: "prompt-2", fake_wait)
        try:
            r = self.client.post("/api/image/generate", json={"prompt": "moon", "ratio": "1:1"})
        finally:
            self._restore_engine()
        self.assertEqual(r.status_code, 202)
        job = r.json()["job"]
        self.assertEqual(job["status"], "failed")
        self.assertIn("boom", job["error"])

    def test_image_engine_unreachable_is_503(self) -> None:
        self._prepare_image_model()

        def fake_submit(workflow: Dict[str, Any]) -> str:
            raise comfyui.ComfyError("连不上生成引擎", 503)

        self._patch_engine(fake_submit, lambda *a, **k: [])
        try:
            r = self.client.post("/api/image/generate", json={"prompt": "moon", "ratio": "1:1"})
        finally:
            self._restore_engine()
        self.assertEqual(r.status_code, 503)
        self.assertEqual(jobs.list_items(), [])

    # -- 3. 统一任务 -------------------------------------------------------

    def test_jobs_list_cancel_retry_404(self) -> None:
        job = jobs.create("tts", "测试任务")
        listing = self.client.get("/api/jobs").json()
        self.assertTrue(listing["ok"])
        self.assertEqual(len(listing["items"]), 1)

        r = self.client.post(f"/api/jobs/{job['id']}/cancel")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["job"]["status"], "cancelled")

        r = self.client.post(f"/api/jobs/{job['id']}/retry")
        self.assertEqual(r.status_code, 200)
        self.assertNotEqual(r.json()["job"]["id"], job["id"])
        self.assertEqual(r.json()["job"]["status"], "queued")

        self.assertEqual(
            self.client.post("/api/jobs/ghost/cancel").status_code, 404)
        self.assertEqual(
            self.client.post("/api/jobs/ghost/retry").status_code, 404)

    # -- 4. 资产回收站 ------------------------------------------------------

    def test_assets_trash_and_restore(self) -> None:
        self._save_paths(footage_root=self._path("footage"),
                         output_root=self._path("outputs"),
                         input_root=self._path("input"))
        clip = self._mkfile("footage/clip.mp4", b"video")

        r = self.client.request(
            "DELETE", "/api/assets",
            json={"items": [{"slot": "footage", "path": "clip.mp4"}]})
        self.assertEqual(r.status_code, 200)
        body = r.json()
        self.assertTrue(body["ok"])
        self.assertEqual(body["moved"][0]["path"], "clip.mp4")
        batch = body["batch"]
        self.assertFalse(clip.exists())

        trash = self.client.get("/api/assets/trash").json()
        self.assertTrue(any(e["batch"] == batch for e in trash["items"]))

        r = self.client.post("/api/assets/restore", json={"batch": batch})
        self.assertEqual(r.status_code, 200)
        self.assertTrue(clip.exists())

    def test_assets_reject_traversal(self) -> None:
        self._save_paths(footage_root=self._path("footage"),
                         output_root=self._path("outputs"))
        r = self.client.request(
            "DELETE", "/api/assets",
            json={"items": [{"slot": "footage", "path": "../evil.mp4"}]})
        self.assertEqual(r.status_code, 400)

    def test_assets_blocked_without_output_root(self) -> None:
        r = self.client.request(
            "DELETE", "/api/assets",
            json={"items": [{"slot": "output", "path": "x.mp4"}]})
        self.assertEqual(r.status_code, 400)
        self.assertEqual(self.client.get("/api/assets/trash").json()["count"], 0)

    def test_assets_delete_validates_before_moving(self) -> None:
        self._save_paths(footage_root=self._path("footage"),
                         output_root=self._path("outputs"))
        clip = self._mkfile("footage/clip.mp4", b"video")
        r = self.client.request(
            "DELETE", "/api/assets",
            json={"items": [{"slot": "footage", "path": "clip.mp4"},
                            {"slot": "footage", "path": "ghost.mp4"}]})
        self.assertEqual(r.status_code, 404)
        self.assertTrue(clip.exists(), "任一文件缺失时不应移动任何文件")
        r = self.client.request(
            "DELETE", "/api/assets",
            json={"items": [{"slot": "footage", "path": ".trash/x.mp4"}]})
        self.assertEqual(r.status_code, 400)

    def test_assets_trash_lists_files_and_location(self) -> None:
        self._save_paths(footage_root=self._path("footage"),
                         output_root=self._path("outputs"),
                         input_root=self._path("input"))
        import io
        from PIL import Image
        buf = io.BytesIO()
        Image.new("RGB", (16, 16), (200, 30, 30)).save(buf, "PNG")
        png = buf.getvalue()
        img = self._mkfile("outputs/video/image/a.png", png)
        clip = self._mkfile("footage/clip.mp4", b"video")
        for slot, rel in (("output", "video/image/a.png"), ("footage", "clip.mp4")):
            r = self.client.request("DELETE", "/api/assets",
                                    json={"items": [{"slot": slot, "path": rel}]})
            self.assertEqual(r.status_code, 200)
        # 旧版本遗留的空壳批次目录 / 登记表：不应出现在清单里
        (self.tmp / "outputs/.trash/20200101_000000_stale/output").mkdir(parents=True)

        trash = self.client.get("/api/assets/trash").json()
        self.assertTrue(trash["ok"])
        self.assertEqual(trash["count"], 2)
        self.assertEqual(trash["bytes"], len(png) + len(b"video"))
        self.assertEqual(Path(trash["root"]), self.tmp / "outputs/.trash")
        files = {f["path"]: (e["batch"], f) for e in trash["items"] for f in e["files"]}
        self.assertEqual(set(files), {"video/image/a.png", "clip.mp4"})
        batch_img, meta = files["video/image/a.png"]
        self.assertEqual(meta["slot"], "output")
        self.assertEqual(meta["kind"], "image")
        self.assertEqual(meta["size"], len(png))
        self.assertRegex(meta["name"], r"a\.png")
        self.assertRegex(trash["items"][0]["time"], r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}$")
        self.assertFalse(img.exists())
        self.assertFalse(clip.exists())
        self.assertFalse((self.tmp / "outputs/.trash/20200101_000000_stale").exists())
        self.assertTrue((self.tmp / f"outputs/.trash/{batch_img}/output/video/image/a.png").is_file())

        # 回收站内文件可预览 / 生成缩略图；越界与缺失分别 400 / 404
        base = f"/api/assets/trash/media/{batch_img}/output/"
        self.assertEqual(self.client.get(base + "video/image/a.png").content, png)
        self.assertEqual(self.client.get(
            f"/api/assets/trash/thumb/{batch_img}/output/video/image/a.png").headers["content-type"], "image/jpeg")
        self.assertEqual(self.client.get(
            f"/api/assets/trash/thumb/{batch_img}/output/video/image/a.png").status_code, 200)
        self.assertEqual(self.client.get(base + "../a.png").status_code, 400)
        self.assertEqual(self.client.get(base + "ghost.png").status_code, 404)
        # 客户端会把 ../ 规范化；无论规范化与否，非法批次都不能命中文件
        self.assertIn(self.client.get("/api/assets/trash/media/%2e%2e/output/x.png").status_code, (400, 404))

    def test_assets_restore_single_file_without_overwriting(self) -> None:
        self._save_paths(footage_root=self._path("footage"),
                         output_root=self._path("outputs"))
        self._mkfile("footage/clip.mp4", b"old")
        self._mkfile("footage/other.mp4", b"other")
        r = self.client.request(
            "DELETE", "/api/assets",
            json={"items": [{"slot": "footage", "path": "clip.mp4"},
                            {"slot": "footage", "path": "other.mp4"}]})
        batch = r.json()["batch"]

        # 原位置已有同名新文件：恢复时改名保留两者，其余文件继续留在回收站
        self._mkfile("footage/clip.mp4", b"new")
        r = self.client.post("/api/assets/restore", json={
            "items": [{"batch": batch, "slot": "footage", "path": "clip.mp4"}]})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["restored"][0]["restored_to"], "clip (1).mp4")
        self.assertEqual((self.tmp / "footage/clip.mp4").read_bytes(), b"new")
        self.assertEqual((self.tmp / "footage/clip (1).mp4").read_bytes(), b"old")
        self.assertEqual(self.client.get("/api/assets/trash").json()["count"], 1)

        # 整批恢复：剩下的文件回到原位，空批次目录随之消失
        r = self.client.post("/api/assets/restore", json={"batch": batch})
        self.assertEqual(r.status_code, 200)
        self.assertEqual((self.tmp / "footage/other.mp4").read_bytes(), b"other")
        trash = self.client.get("/api/assets/trash").json()
        self.assertEqual(trash["count"], 0)
        self.assertEqual(trash["items"], [])
        self.assertEqual([p.name for p in (self.tmp / "outputs/.trash").iterdir()], [])

        # 批次已不存在 / 回收文件被手动删掉 → 404
        self.assertEqual(self.client.post("/api/assets/restore", json={"batch": batch}).status_code, 404)
        self.assertEqual(self.client.post("/api/assets/restore", json={}).status_code, 400)

    def test_assets_purge_file_batch_and_empty_all(self) -> None:
        self._save_paths(footage_root=self._path("footage"),
                         output_root=self._path("outputs"))
        self._mkfile("footage/a.mp4", b"aaa")
        self._mkfile("footage/b.mp4", b"bb")
        r = self.client.request("DELETE", "/api/assets", json={"items": [{"slot": "footage", "path": "a.mp4"}]})
        batch_a = r.json()["batch"]
        r = self.client.request("DELETE", "/api/assets", json={"items": [{"slot": "footage", "path": "b.mp4"}]})
        batch_b = r.json()["batch"]

        # 彻底删除单个文件
        r = self.client.request("DELETE", "/api/assets/trash",
                                json={"items": [{"batch": batch_a, "slot": "footage", "path": "a.mp4"}]})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["removed"], 1)
        self.assertEqual(r.json()["bytes"], 3)
        self.assertFalse((self.tmp / "footage/a.mp4").exists())
        self.assertEqual(self.client.get("/api/assets/trash").json()["count"], 1)

        # 彻底删除整批
        r = self.client.request("DELETE", "/api/assets/trash", json={"batch": batch_b})
        self.assertEqual(r.json()["removed"], 1)
        self.assertEqual(self.client.get("/api/assets/trash").json()["count"], 0)
        self.assertEqual(self.client.request("DELETE", "/api/assets/trash", json={"batch": batch_b}).status_code, 404)

        # 清空回收站（不传条件）
        self._mkfile("footage/c.mp4", b"ccc")
        self.client.request("DELETE", "/api/assets", json={"items": [{"slot": "footage", "path": "c.mp4"}]})
        r = self.client.request("DELETE", "/api/assets/trash")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["removed"], 1)
        self.assertFalse((self.tmp / "outputs/.trash").exists())
        self.assertEqual(self.client.get("/api/assets/trash").json()["count"], 0)
        self.assertEqual(self.client.request("DELETE", "/api/assets/trash").json()["removed"], 0)

    # -- 5. 图片生成的参数校验见「2. 图片生成」；此处补充请求体校验 -------------

    # -- 2b. 扩散模型切换 / 负向提示词 / CFG ----------------------------------------

    def _capture_workflow(self, body: Dict[str, Any]) -> tuple:
        captured: Dict[str, Any] = {}
        self._patch_engine(lambda wf: captured.setdefault("wf", wf) and "prompt-x", lambda *a, **k: [])
        try:
            r = self.client.post("/api/image/generate", json=body)
        finally:
            self._restore_engine()
        return r, captured.get("wf")

    def test_image_uses_selected_diffusion_model(self) -> None:
        self._prepare_image_model(unet="b-step90000.safetensors")
        r, wf = self._capture_workflow({"prompt": "moon", "ratio": "1:1"})
        self.assertEqual(r.status_code, 202)
        self.assertEqual(wf["1"]["inputs"]["unet_name"], "b-step90000.safetensors")
        # 设置页选定文件
        r = self.client.post("/api/image/model", json={"name": "b-step90000.safetensors"})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["current"], "b-step90000.safetensors")
        self.assertEqual(r.json()["config"]["image"]["diffusion_model"], "b-step90000.safetensors")
        self._prepare_image_model(unet=qwen_image.UNET)  # 目录换成只有官方默认
        self._mkfile(f"image_model/{qwen_image.UNET_DIR}/b-step90000.safetensors", b"FAKE")
        r, wf = self._capture_workflow({"prompt": "moon", "ratio": "1:1"})
        self.assertEqual(wf["1"]["inputs"]["unet_name"], "b-step90000.safetensors")
        # 清空选择 = 自动（官方默认优先）
        r = self.client.post("/api/image/model", json={"name": ""})
        self.assertEqual(r.json()["current"], qwen_image.UNET)
        r, wf = self._capture_workflow({"prompt": "moon", "ratio": "1:1"})
        self.assertEqual(wf["1"]["inputs"]["unet_name"], qwen_image.UNET)

    def test_image_model_rejects_unknown_file(self) -> None:
        self._prepare_image_model()
        r = self.client.post("/api/image/model", json={"name": "ghost.safetensors"})
        self.assertEqual(r.status_code, 400)
        self.assertIn("不存在", r.json()["detail"])
        r = self.client.get("/api/image/models")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["current"], qwen_image.UNET)
        self.assertEqual([m["name"] for m in r.json()["models"]], [qwen_image.UNET])

    def test_slots_expose_diffusion_models(self) -> None:
        self._prepare_image_model()
        bound = {s["id"]: s["bound"] for s in self.client.get("/api/models/slots").json()["slots"]}
        self.assertEqual(bound["image"]["diffusion_model"], qwen_image.UNET)
        self.assertEqual([m["name"] for m in bound["image"]["diffusion_models"]], [qwen_image.UNET])

    def test_image_negative_prompt_and_cfg(self) -> None:
        self._prepare_image_model()
        r, wf = self._capture_workflow({"prompt": "moon", "ratio": "1:1"})
        self.assertEqual(wf["4"]["inputs"]["negative_prompt"], " ")
        self.assertEqual(wf["6"]["inputs"]["cfg"], qwen_image.CFG)
        r, wf = self._capture_workflow({"prompt": "moon", "ratio": "1:1",
                                        "negative_prompt": "  模糊，水印 ", "cfg": 4})
        self.assertEqual(wf["4"]["inputs"]["negative_prompt"], "模糊，水印")
        self.assertEqual(wf["6"]["inputs"]["cfg"], 4.0)
        # cfg 越界收敛到 [1, 10]，非法值回落默认
        r, wf = self._capture_workflow({"prompt": "moon", "ratio": "1:1", "cfg": 99})
        self.assertEqual(wf["6"]["inputs"]["cfg"], qwen_image.CFG_MAX)
        r, wf = self._capture_workflow({"prompt": "moon", "ratio": "1:1", "cfg": "abc"})
        self.assertEqual(wf["6"]["inputs"]["cfg"], qwen_image.CFG)
        r = self.client.post("/api/image/generate", json={"prompt": "moon", "ratio": "1:1",
                                                          "negative_prompt": "长" * 100001})
        self.assertEqual(r.status_code, 400)
        self.assertIn("负向提示词", r.json()["detail"])

    def test_image_requires_json_body(self) -> None:
        r = self.client.post("/api/image/generate")
        self.assertEqual(r.status_code, 422)

    # -- 6. 语音 -----------------------------------------------------------

    def test_tts_blocked_when_unconfigured(self) -> None:
        r = self.client.post("/api/tts/generate",
                             json={"text": "你好", "engine": "edge"})
        self.assertEqual(r.status_code, 400)

        self._save_paths(output_root=self._path("outputs"))
        r = self.client.post("/api/tts/generate",
                             json={"text": "你好", "engine": "piper"})
        self.assertEqual(r.status_code, 400)
        self.assertIn("语音包", r.json()["detail"])

    def test_tts_edge_happy_path(self) -> None:
        self._save_paths(output_root=self._path("outputs"))

        def fake_edge(text: str, voice, speed, out_file: Path) -> None:
            out_file.write_bytes(b"MP3FAKE")

        routes_studio._tts_edge = fake_edge
        r = self.client.post("/api/tts/generate",
                             json={"text": "你好世界", "engine": "edge"})
        self.assertEqual(r.status_code, 202)
        job = r.json()["job"]
        status = jobs.get(job["id"])
        self.assertEqual(status["status"], "done")
        self.assertEqual(status["result"]["files"][0]["slot"], "output")

    # -- 7. 精编导出 EDL --------------------------------------------------

    def test_edit_render_empty_timeline_400(self) -> None:
        self._save_paths(output_root=self._path("outputs"))
        r = self.client.post("/api/edit/render", json={"edl": {"timeline": []}})
        self.assertEqual(r.status_code, 400)

    def test_edit_render_missing_source_404(self) -> None:
        self._save_paths(footage_root=self._path("footage"),
                         output_root=self._path("outputs"))
        edl = {"meta": {"title": "t"},
               "timeline": [{"clip_id": "c1", "src": "footage/nope.mp4",
                             "in": 0, "out": 2}]}
        self.assertEqual(
            self.client.post("/api/edit/render", json={"edl": edl}).status_code, 404)

    def test_edit_render_happy_path_fake_spawn(self) -> None:
        self._save_paths(footage_root=self._path("footage"),
                         output_root=self._path("outputs"))
        self._mkfile("footage/clip.mp4", b"video")

        def fake_spawn(cmd: List[str], job_id: str, cwd=None) -> int:
            out = next(a for a in cmd if a.endswith(".mp4"))
            Path(out).parent.mkdir(parents=True, exist_ok=True)
            Path(out).write_bytes(b"MP4FAKE")
            return 0

        routes_studio._spawn = fake_spawn
        edl = {"meta": {"title": "成片", "target_duration": 4},
               "timeline": [{"clip_id": "c1", "src": "footage:clip.mp4",
                             "in": 0, "out": 2, "speed": 1.0,
                             "audio": {"src_gain": 1.0}}]}
        r = self.client.post("/api/edit/render",
                             json={"edl": edl, "out_name": "cut.mp4"})
        self.assertEqual(r.status_code, 202)
        job = r.json()["job"]
        self.assertEqual(job["kind"], "edit")
        status = jobs.get(job["id"])
        self.assertEqual(status["status"], "done")
        files = status["result"]["files"]
        self.assertEqual(files[0]["slot"], "output")
        self.assertTrue(files[0]["path"].startswith("edit/"))
        self.assertEqual(files[0]["name"], "cut.mp4")

    # -- 7. 媒体代理 / 缩略图 -----------------------------------------------

    def test_media_proxy_and_traversal(self) -> None:
        self._save_paths(output_root=self._path("outputs"),
                         footage_root=self._path("footage"))
        sample = self._mkfile("outputs/sample.mp4", b"video-bytes")

        r = self.client.get("/api/media/output/sample.mp4")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.content, b"video-bytes")

        self.assertEqual(
            self.client.get("/api/media/output/../sample.mp4").status_code, 400)
        self.assertEqual(
            self.client.get("/api/media/output/missing.mp4").status_code, 404)

        # input_root 未配置 → 400
        self.assertEqual(
            self.client.get("/api/media/input/x.txt").status_code, 400)

    def test_thumb_image_cached(self) -> None:
        from PIL import Image
        self._save_paths(output_root=self._path("outputs"))
        pic = self.tmp / "outputs" / "pic.png"
        pic.parent.mkdir(parents=True, exist_ok=True)
        Image.new("RGB", (64, 64), (120, 60, 200)).save(pic)

        r = self.client.get("/api/media/thumb/output/pic.png")
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r.headers["content-type"].startswith("image/jpeg"))

        cache = self.tmp / "outputs" / ".cache" / "thumbs"
        self.assertTrue(cache.is_dir())
        self.assertTrue(list(cache.glob("*.jpg")))

    # -- 8. 引擎状态 --------------------------------------------------------

    def test_engine_status_shape(self) -> None:
        r = self.client.get("/api/engine/status")
        self.assertEqual(r.status_code, 200)
        data = r.json()
        self.assertTrue(data["ok"])
        self.assertIn("reachable", data["comfyui"])
        self.assertIn("version", data["comfyui"])
        for key in ("name", "used_mib", "total_mib"):
            self.assertIn(key, data["gpu"])

    # -- 9. 目录浏览补充 ----------------------------------------------------

    def test_mkdir(self) -> None:
        parent = self.tmp / "docs"
        parent.mkdir()
        r = self.client.post("/api/config/mkdir",
                             json={"parent": str(parent), "name": "sub"})
        self.assertEqual(r.status_code, 200)
        self.assertTrue(Path(r.json()["path"]).is_dir())

        self.assertEqual(
            self.client.post("/api/config/mkdir",
                             json={"parent": str(parent), "name": "a/b"}).status_code, 400)
        self.assertEqual(
            self.client.post("/api/config/mkdir",
                             json={"parent": str(self.tmp / "ghost"), "name": "x"}).status_code, 400)

    def test_browse_hidden_flag(self) -> None:
        d = self.tmp / "browse"
        d.mkdir(parents=True)
        (d / "normal").mkdir()
        (d / ".hidden").mkdir()

        visible = self.client.get(f"/api/config/browse?path={d}&hidden=0").json()
        self.assertEqual([e["name"] for e in visible["entries"]], ["normal"])

        shown = self.client.get(f"/api/config/browse?path={d}&hidden=1").json()
        names = [e["name"] for e in shown["entries"]]
        self.assertIn("normal", names)
        self.assertIn(".hidden", names)

    # -- 11. 逐文件列表 ----------------------------------------------------

    def test_assets_list_classifies_and_filters_hidden(self) -> None:
        self._save_paths(footage_root=self._path("footage"),
                         output_root=self._path("outputs"),
                         input_root=self._path("input"))
        self._mkfile("footage/clip.mp4", b"v")
        self._mkfile("footage/sub/a.png", b"i")
        self._mkfile("outputs/bgm.wav", b"a")
        self._mkfile("outputs/.trash/x.mp4", b"t")

        r = self.client.get("/api/assets/list?slot=footage")
        self.assertEqual(r.status_code, 200)
        items = r.json()["items"]
        by_name = {x["name"]: x for x in items}
        self.assertEqual(by_name["clip.mp4"]["kind"], "video")
        self.assertTrue(by_name["sub"]["is_dir"])
        self.assertEqual(by_name["sub"]["kind"], "dir")

        out = self.client.get("/api/assets/list?slot=output").json()["items"]
        out_by_name = {x["name"]: x for x in out}
        self.assertEqual(out_by_name["bgm.wav"]["kind"], "audio")
        self.assertNotIn(".trash", [x["name"] for x in out])

        # recursive=0 不展开子目录；recursive=1 展开
        top = self.client.get("/api/assets/list?slot=footage&recursive=0").json()["items"]
        self.assertFalse(any(x["path"] == "sub/a.png" for x in top))
        deep = self.client.get("/api/assets/list?slot=footage&recursive=1").json()["items"]
        self.assertTrue(any(x["path"] == "sub/a.png" for x in deep))

    def test_assets_list_rejects_traversal_and_missing_slot(self) -> None:
        self._save_paths(footage_root=self._path("footage"))
        self.assertEqual(
            self.client.get("/api/assets/list?slot=footage&path=../evil").status_code, 400)
        self.assertEqual(
            self.client.get("/api/assets/list?slot=ghost").status_code, 400)
        # input_root 未配置 → 400
        self.assertEqual(
            self.client.get("/api/assets/list?slot=input").status_code, 400)

    # -- 10. SPA / classic 托管 --------------------------------------------

    def test_spa_and_classic_routes(self) -> None:
        spec = importlib.util.spec_from_file_location(
            "webui_app_studio", str(wb.ROOT / "webui" / "app.py"))
        mod = importlib.util.module_from_spec(spec)
        sys.modules["webui_app_studio"] = mod
        spec.loader.exec_module(mod)
        client = TestClient(mod.app)

        self.assertEqual(client.get("/").status_code, 200)
        self.assertEqual(client.get("/classic").status_code, 200)


if __name__ == "__main__":
    unittest.main()
