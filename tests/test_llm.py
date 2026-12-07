"""wb/llm.py 单元测试：输出整理、消息组装、表单合并与协议层错误映射（不联网）。"""

import os
import shutil
import tempfile
import unittest
from pathlib import Path
from typing import Any, Dict, List

import requests

from wb import config as wb
from wb import llm

TMP_BASE = Path(tempfile.gettempdir()) / "panharmon_tests"


class _FakeResponse:
    def __init__(self, status: int, payload: Any = None, text: str = "") -> None:
        self.status_code = status
        self._payload = payload
        self.text = text
        self.ok = status < 400

    def json(self) -> Any:
        if self._payload is None:
            raise ValueError("no json")
        return self._payload


class LlmUnitTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = TMP_BASE / self._testMethodName
        if self.tmp.exists():
            shutil.rmtree(self.tmp)
        self.tmp.mkdir(parents=True)
        os.environ["PANHARMON_CONFIG"] = str(self.tmp / "workbench.json")

    def tearDown(self) -> None:
        os.environ.pop("PANHARMON_CONFIG", None)
        if self.tmp.exists():
            shutil.rmtree(self.tmp, ignore_errors=True)

    # -- 输出整理 ----------------------------------------------------------

    def test_clean_output_strips_fence_label_and_quotes(self) -> None:
        self.assertEqual(llm.clean_output("```\n优化后：“一轮满月”\n```"), "一轮满月")
        self.assertEqual(llm.clean_output("提示词: 一轮满月"), "一轮满月")
        self.assertEqual(llm.clean_output("「moon over sea」"), "moon over sea")
        # 成对引号只在整段包裹时去除
        self.assertEqual(llm.clean_output("“月亮” 与 “船”"), "“月亮” 与 “船”")
        self.assertEqual(llm.clean_output("   "), "")

    # -- 消息组装 ----------------------------------------------------------

    def test_build_messages_first_round_and_refine(self) -> None:
        msgs = llm.build_messages("海上升明月", "image")
        self.assertEqual([m["role"] for m in msgs], ["system", "user"])
        self.assertIn("图片生成", msgs[0]["content"])
        self.assertIn("海上升明月", msgs[1]["content"])
        self.assertNotIn("上一版", msgs[1]["content"])

        msgs = llm.build_messages("海上升明月", "music", feedback="节奏快一点", previous="上一版文本")
        self.assertIn("音乐生成", msgs[0]["content"])
        self.assertIn("上一版文本", msgs[1]["content"])
        self.assertIn("节奏快一点", msgs[1]["content"])

        # 未给意见但仍要求重优化：提示模型换组织方式
        msgs = llm.build_messages("海上升明月", "video", previous="上一版文本")
        self.assertIn("换一种组织方式", msgs[1]["content"])

    # -- 表单合并 ----------------------------------------------------------

    def test_merge_form_settings_keeps_secret(self) -> None:
        stored = {"base_url": "https://a/v1", "api_key": "sk-1", "model": "m1"}
        merged = llm.merge_form_settings(stored, {"api_key": "", "model": "m2"})
        self.assertEqual(merged, {"base_url": "https://a/v1", "api_key": "sk-1", "model": "m2"})
        merged = llm.merge_form_settings(stored, {"api_key": "***sk-1"})
        self.assertEqual(merged["api_key"], "sk-1")
        merged = llm.merge_form_settings(stored, {"api_key": "sk-new"})
        self.assertEqual(merged["api_key"], "sk-new")
        self.assertEqual(llm.merge_form_settings(stored, None), stored)

    # -- 协议层 ------------------------------------------------------------

    def _chat_with(self, response: Any, exc: Exception = None) -> Dict[str, Any]:
        captured: Dict[str, Any] = {}

        def fake_post(url: str, json: Any = None, headers: Any = None, timeout: Any = None) -> Any:
            captured.update({"url": url, "json": json, "headers": headers})
            if exc is not None:
                raise exc
            return response

        original = llm.requests.post
        llm.requests.post = fake_post
        try:
            result = llm.chat({"base_url": "https://api.example.com/v1/", "api_key": "k", "model": "m"},
                              [{"role": "user", "content": "hi"}])
            return {"result": result, **captured}
        finally:
            llm.requests.post = original

    def test_chat_builds_openai_request(self) -> None:
        payload = {"choices": [{"message": {"content": " OK "}}], "model": "m-2025"}
        out = self._chat_with(_FakeResponse(200, payload))
        self.assertEqual(out["url"], "https://api.example.com/v1/chat/completions")
        self.assertEqual(out["headers"]["Authorization"], "Bearer k")
        self.assertEqual(out["json"]["model"], "m")
        self.assertFalse(out["json"]["stream"])
        self.assertEqual(out["result"], {"content": "OK", "model": "m-2025", "usage": None})

    def test_chat_without_key_sends_no_auth_header(self) -> None:
        payload = {"choices": [{"message": {"content": "OK"}}]}
        captured: Dict[str, Any] = {}
        original = llm.requests.post

        def fake_post(url: str, json: Any = None, headers: Any = None, timeout: Any = None) -> Any:
            captured["headers"] = headers
            return _FakeResponse(200, payload)

        llm.requests.post = fake_post
        try:
            llm.chat({"base_url": "http://127.0.0.1:1234/v1", "api_key": "", "model": "local"}, [])
        finally:
            llm.requests.post = original
        self.assertNotIn("Authorization", captured["headers"])

    def test_chat_error_mapping(self) -> None:
        cases = [
            (_FakeResponse(401, {"error": "bad key"}), "API Key 无效"),
            (_FakeResponse(404, {}), "404"),
            (_FakeResponse(429, {}), "429"),
            (_FakeResponse(500, None, "boom"), "HTTP 500"),
            (_FakeResponse(200, {"choices": [{"message": {"content": ""}}]}), "没有返回正文"),
            (_FakeResponse(200, None, "<html>"), "非 JSON"),
        ]
        for resp, fragment in cases:
            with self.subTest(fragment=fragment):
                with self.assertRaises(llm.LLMError) as ctx:
                    self._chat_with(resp)
                self.assertEqual(ctx.exception.status, 502)
                self.assertIn(fragment, ctx.exception.message)

        with self.assertRaises(llm.LLMError) as ctx:
            self._chat_with(None, exc=requests.ConnectionError("refused"))
        self.assertIn("无法连接", ctx.exception.message)

        with self.assertRaises(llm.LLMError) as ctx:
            llm.chat({"base_url": "api.example.com", "api_key": "", "model": "m"}, [])
        self.assertEqual(ctx.exception.status, 400)

    def test_list_models_sorts_dedupes_and_maps_errors(self) -> None:
        captured: Dict[str, Any] = {}
        original = llm.requests.get

        def fake_get(url: str, headers: Any = None, timeout: Any = None) -> Any:
            captured.update({"url": url, "headers": headers})
            return fake_get.response  # type: ignore[attr-defined]

        fake_get.response = _FakeResponse(200, {"data": [  # type: ignore[attr-defined]
            {"id": "qwen-plus"}, {"id": "Zeta"}, {"id": "alpha"}, {"id": "qwen-plus"}, {"id": "  "},
        ]})
        llm.requests.get = fake_get
        try:
            ids = llm.list_models({"base_url": "https://api.example.com/v1/", "api_key": "k", "model": "x"})
            self.assertEqual(ids, ["alpha", "qwen-plus", "Zeta"])
            self.assertEqual(captured["url"], "https://api.example.com/v1/models")
            self.assertEqual(captured["headers"]["Authorization"], "Bearer k")

            # 兼容直接返回字符串数组的实现；无密钥不带 Authorization
            fake_get.response = _FakeResponse(200, ["b", "a"])  # type: ignore[attr-defined]
            self.assertEqual(llm.list_models({"base_url": "http://127.0.0.1:1234/v1", "api_key": "", "model": ""}), ["a", "b"])
            self.assertNotIn("Authorization", captured["headers"])

            for resp, fragment in [
                (_FakeResponse(401, {}), "API Key 无效"),
                (_FakeResponse(404, {}), "不提供模型列表"),
                (_FakeResponse(500, None, "boom"), "HTTP 500"),
                (_FakeResponse(200, None, "<html>"), "非 JSON"),
                (_FakeResponse(200, {"data": []}), "没有返回任何模型"),
            ]:
                with self.subTest(fragment=fragment):
                    fake_get.response = resp  # type: ignore[attr-defined]
                    with self.assertRaises(llm.LLMError) as ctx:
                        llm.list_models({"base_url": "https://a/v1", "api_key": "", "model": ""})
                    self.assertEqual(ctx.exception.status, 502)
                    self.assertIn(fragment, ctx.exception.message)
        finally:
            llm.requests.get = original
        with self.assertRaises(llm.LLMError) as ctx:
            llm.list_models({"base_url": "a/v1", "api_key": "", "model": ""})
        self.assertEqual(ctx.exception.status, 400)

    def test_optimize_rejects_unknown_capability(self) -> None:
        with self.assertRaises(llm.LLMError):
            llm.optimize({"base_url": "https://a/v1", "api_key": "", "model": "m"}, "x", "tts")

    def test_defaults_contain_llm_section(self) -> None:
        cfg = wb.load()
        self.assertEqual(cfg["llm"], {"base_url": "", "api_key": "", "model": "", "source": "remote"})
        self.assertEqual(wb.llm_source(cfg), "remote")
        self.assertFalse(wb.llm_configured(cfg))
        cfg["llm"].update({"base_url": "https://a/v1", "model": "m", "api_key": "sk-abcd1234"})
        self.assertTrue(wb.llm_configured(cfg))
        self.assertEqual(wb.llm_settings(cfg, mask=True)["api_key"], "***1234")
        public = wb.public_config(cfg)
        self.assertEqual(public["llm"]["api_key"], "***1234")
        self.assertEqual(cfg["llm"]["api_key"], "sk-abcd1234")  # 原配置不被修改
        # 落盘再读回：空值归一为空串；非法 source 回落默认
        cfg["llm"]["api_key"] = None
        cfg["llm"]["source"] = "weird"
        wb.save(cfg)
        reloaded = wb.load()
        self.assertEqual(reloaded["llm"]["api_key"], "")
        self.assertEqual(reloaded["llm"]["source"], "remote")

    # -- 来源解析与本地引擎 --------------------------------------------------

    def test_active_settings_resolves_local_or_remote(self) -> None:
        with self.assertRaises(llm.LLMError) as ctx:
            llm.active_settings({"llm": {"source": "remote", "base_url": "", "api_key": "", "model": ""}})
        self.assertEqual(ctx.exception.status, 400)
        self.assertIn("在线语言模型", ctx.exception.message)

        remote = {"paths": {}, "llm": {"source": "remote", "base_url": "https://a/v1", "api_key": "k", "model": "m"}}
        self.assertEqual(llm.active_settings(remote), {"engine": "remote", "base_url": "https://a/v1", "api_key": "k", "model": "m"})

        # local：未绑定 → 400；已绑定目录含 config.json → engine=local
        with self.assertRaises(llm.LLMError) as ctx:
            llm.active_settings({"paths": {}, "llm": {"source": "local"}})
        self.assertIn("本地语言模型", ctx.exception.message)
        model_dir = self.tmp / "Qwen-Small"
        model_dir.mkdir()
        (model_dir / "config.json").write_text("{}", encoding="utf-8")
        local = {"paths": {"llm_model_dir": str(model_dir)}, "llm": {"source": "local"}}
        self.assertEqual(llm.active_settings(local), {
            "engine": "local", "path": str(model_dir), "model": "Qwen-Small", "base_url": "", "api_key": ""})
        self.assertTrue(wb.llm_ready(local))
        self.assertFalse(wb.llm_ready({**local, "llm": {"source": "remote"}}))

    def test_chat_dispatches_to_local_engine(self) -> None:
        class _FakeModel:
            def generate(self, input_ids, **kwargs):
                captured.update(kwargs)
                # 回显输入后追加两个「新」token
                return _Tensor([row + row[:2] for row in input_ids.data])

        class _FakeTokenizer:
            pad_token_id = None
            eos_token_id = 0

            def apply_chat_template(self, messages, tokenize=False, add_generation_prompt=False):
                return " | ".join(m["content"] for m in messages)

            def __call__(self, text, return_tensors=None):
                return _Batch({"input_ids": _Tensor([[1, 2, 3, 4]])})

            def decode(self, ids, skip_special_tokens=True):
                return " 优化后的提示词 "

        class _Batch(dict):
            def to(self, device):
                return self

        class _Tensor:
            def __init__(self, data):
                self.data = data

            @property
            def shape(self):
                return (len(self.data), len(self.data[0]))

            def to(self, device):
                return self

            def __getitem__(self, idx):
                return self.data[idx]

        captured: Dict[str, Any] = {}
        model_dir = self.tmp / "Qwen-Small"
        model_dir.mkdir()
        (model_dir / "config.json").write_text("{}", encoding="utf-8")
        llm._LOCAL_CACHE[str(model_dir)] = {"tokenizer": _FakeTokenizer(), "model": _FakeModel(), "device": "cpu"}
        try:
            out = llm.chat({"engine": "local", "path": str(model_dir)}, [
                {"role": "system", "content": "s"}, {"role": "user", "content": "u"}], temperature=0.5)
            self.assertEqual(out["content"], "优化后的提示词")
            self.assertEqual(out["model"], "Qwen-Small")
            self.assertEqual(out["usage"], {"prompt_tokens": 4, "completion_tokens": 2})
            self.assertTrue(captured["do_sample"])
            self.assertEqual(captured["temperature"], 0.5)
            self.assertEqual(captured["pad_token_id"], 0)
            self.assertTrue(llm.local_loaded(str(model_dir)))

            # 推理异常 → 502，并清掉缓存以便下次重新加载
            def boom(**kwargs):
                raise RuntimeError("CUDA out of memory")
            llm._LOCAL_CACHE[str(model_dir)]["model"].generate = boom
            with self.assertRaises(llm.LLMError) as ctx:
                llm.chat({"engine": "local", "path": str(model_dir)}, [{"role": "user", "content": "u"}])
            self.assertEqual(ctx.exception.status, 502)
            self.assertIn("推理失败", ctx.exception.message)
            self.assertFalse(llm.local_loaded(str(model_dir)))

            # 目录缺少 config.json → 400，不会尝试加载
            with self.assertRaises(llm.LLMError) as ctx:
                llm._load_local(str(self.tmp / "missing"))
            self.assertEqual(ctx.exception.status, 400)
        finally:
            llm._LOCAL_CACHE.clear()


if __name__ == "__main__":
    unittest.main()
