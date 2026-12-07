"""语言模型客户端与提示词优化：在线 OpenAI 兼容接口 + 本地 transformers 模型。

配置来自 workbench.json 的 ``llm`` 段：``source`` 决定启用哪一种来源——
``remote`` 按 ``base_url`` / ``api_key`` / ``model`` 调用 OpenAI Chat Completions 协议
（可直接用于 DeepSeek、通义千问 DashScope 兼容模式、Moonshot、智谱、OpenAI 以及本地
Ollama / LM Studio / vLLM）；``local`` 用 transformers 加载 ``llm_model_dir`` 指向的
本地模型目录，在空闲显存最大的 GPU 上推理。两种来源共用同一套提示词优化与后续编排逻辑。

提示词优化的系统提示词来自实测经验：文生图 / 文生视频模型对「先构图、再主体、
空间关系可度量、一句一个约束」的提示词遵循度明显更高；负向描述在默认 CFG=1 下无效，
因此要求改写为正面描述。
"""

from __future__ import annotations

import json
import re
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

import requests

from . import config as wb_config

#: 服务商预设（设置页一键填充 base_url / model；均可手改）
PROVIDERS: List[Dict[str, str]] = [
    {"id": "openai", "name": "OpenAI", "base_url": "https://api.openai.com/v1", "model": "gpt-4o-mini"},
    {"id": "deepseek", "name": "DeepSeek", "base_url": "https://api.deepseek.com/v1", "model": "deepseek-chat"},
    {"id": "qwen", "name": "通义千问", "base_url": "https://dashscope.aliyuncs.com/compatible-mode/v1", "model": "qwen-plus"},
    {"id": "moonshot", "name": "Kimi", "base_url": "https://api.moonshot.cn/v1", "model": "moonshot-v1-8k"},
    {"id": "zhipu", "name": "智谱 GLM", "base_url": "https://open.bigmodel.cn/api/paas/v4", "model": "glm-4-flash"},
    {"id": "ollama", "name": "Ollama 本地", "base_url": "http://127.0.0.1:11434/v1", "model": "qwen3:8b"},
    {"id": "lmstudio", "name": "LM Studio 本地", "base_url": "http://127.0.0.1:1234/v1", "model": ""},
]

#: 支持优化的创作能力
CAPABILITIES = ("image", "video", "music")

#: 单次请求超时（秒）
TIMEOUT = 90


class LLMError(Exception):
    """语言模型调用失败；``status`` 为应回给前端的 HTTP 状态码。"""

    def __init__(self, status: int, message: str):
        self.status = status
        self.message = message
        super().__init__(message)


# ---------------------------------------------------------------------------
# 来源解析
# ---------------------------------------------------------------------------


def active_settings(cfg: Optional[Dict[str, Any]] = None) -> Dict[str, str]:
    """当前启用的语言模型调用参数（``llm.source`` 决定来源）。

    本地 → ``{engine: "local", path, model}``；在线 → ``{engine: "remote", base_url, api_key, model}``。
    所选来源未就绪时抛 :class:`LLMError`（400）。
    """
    cfg = cfg if cfg is not None else wb_config.load()
    if wb_config.llm_source(cfg) == "local":
        path = wb_config.llm_local_dir(cfg)
        if path is None:
            raise LLMError(400, "尚未绑定本地语言模型，请在设置的能力槽位中选择模型目录")
        return {"engine": "local", "path": str(path), "model": path.name, "base_url": "", "api_key": ""}
    if not wb_config.llm_configured(cfg):
        raise LLMError(400, "尚未配置在线语言模型，请在设置的能力槽位中接入在线接口")
    return {"engine": "remote", **wb_config.llm_settings(cfg)}


# ---------------------------------------------------------------------------
# 本地语言模型（transformers）
# ---------------------------------------------------------------------------

#: 已加载的本地模型 ``{路径: {tokenizer, model, device}}``，进程内复用
_LOCAL_CACHE: Dict[str, Dict[str, Any]] = {}

#: 串行化本地推理（同一模型不可并行 generate）
_LOCAL_LOCK = threading.Lock()


def local_loaded(path: str) -> bool:
    """本地模型是否已加载进显存 / 内存。"""
    return str(path) in _LOCAL_CACHE


def _pick_device() -> str:
    """选择空闲显存最大的 CUDA 设备；无 GPU 时回退 CPU。"""
    import torch

    if not torch.cuda.is_available():
        return "cpu"
    best, best_free = "cpu", -1
    for index in range(torch.cuda.device_count()):
        try:
            free, _ = torch.cuda.mem_get_info(index)
        except Exception:  # noqa: BLE001 - 驱动异常时跳过该设备
            continue
        if free > best_free:
            best, best_free = f"cuda:{index}", free
    return best


def _load_local(path: str) -> Dict[str, Any]:
    """加载 transformers 格式的本地模型（首次加载后缓存）。"""
    entry = _LOCAL_CACHE.get(path)
    if entry is not None:
        return entry
    if not (Path(path) / "config.json").is_file():
        raise LLMError(400, "本地语言模型目录缺少 config.json（需为 transformers 格式目录）")
    try:
        import torch
        from transformers import AutoModelForCausalLM, AutoTokenizer
    except ImportError as exc:
        raise LLMError(502, "未安装 transformers / torch，无法加载本地语言模型") from exc

    device = _pick_device()
    try:
        tokenizer = AutoTokenizer.from_pretrained(path, local_files_only=True)
        model = AutoModelForCausalLM.from_pretrained(
            path,
            dtype="auto" if device.startswith("cuda") else torch.float32,
            local_files_only=True,
            low_cpu_mem_usage=True,
        )
        model.to(device)
        model.eval()
    except Exception as exc:  # noqa: BLE001 - 把任何加载错误转成可读提示
        raise LLMError(502, f"加载本地语言模型失败：{exc.__class__.__name__}: {str(exc)[:200]}") from exc
    entry = {"tokenizer": tokenizer, "model": model, "device": device}
    _LOCAL_CACHE[path] = entry
    return entry


def _local_chat(path: str, messages: Sequence[Dict[str, str]], *,
                temperature: float, max_tokens: int) -> Dict[str, Any]:
    """本地推理：按聊天模板拼接送入模型，返回与在线接口同结构的 ``{content, model, usage}``。"""
    entry = _load_local(path)
    tokenizer, model = entry["tokenizer"], entry["model"]
    text = tokenizer.apply_chat_template(list(messages), tokenize=False, add_generation_prompt=True)
    inputs = tokenizer(text, return_tensors="pt").to(entry["device"])
    prompt_len = int(inputs["input_ids"].shape[1])
    kwargs: Dict[str, Any] = {
        "max_new_tokens": max_tokens,
        "do_sample": temperature > 0,
        "pad_token_id": tokenizer.pad_token_id if tokenizer.pad_token_id is not None else tokenizer.eos_token_id,
    }
    if temperature > 0:
        kwargs.update(temperature=temperature, top_p=0.9)
    try:
        import torch

        with _LOCAL_LOCK, torch.inference_mode():
            output = model.generate(**inputs, **kwargs)
    except Exception as exc:  # noqa: BLE001 - 显存不足等运行时错误
        _LOCAL_CACHE.pop(path, None)  # 模型状态不可信，下次重新加载
        raise LLMError(502, f"本地语言模型推理失败：{exc.__class__.__name__}: {str(exc)[:200]}") from exc
    content = tokenizer.decode(output[0][prompt_len:], skip_special_tokens=True).strip()
    if not content:
        raise LLMError(502, "模型没有返回正文（思考型模型请关闭思考模式或更换模型）")
    return {
        "content": content,
        "model": Path(path).name,
        "usage": {"prompt_tokens": prompt_len, "completion_tokens": int(output.shape[1]) - prompt_len},
    }


# ---------------------------------------------------------------------------
# 协议层
# ---------------------------------------------------------------------------


def _endpoint(base_url: str) -> str:
    base = (base_url or "").strip().rstrip("/")
    if not base.startswith(("http://", "https://")):
        raise LLMError(400, "接口地址必须以 http:// 或 https:// 开头")
    return f"{base}/chat/completions"


def chat(settings: Dict[str, str], messages: Sequence[Dict[str, str]], *,
         temperature: float = 0.5, max_tokens: int = 2048,
         timeout: float = TIMEOUT) -> Dict[str, Any]:
    """调用一次语言模型，返回 ``{content, model, usage}``。

    ``settings`` 由 :func:`active_settings` 产生：``engine="local"`` 走本地 transformers 推理；
    否则按 OpenAI Chat Completions 调用 ``base_url`` / ``api_key`` / ``model``（``api_key`` 为空时不带鉴权头）。
    网络 / 鉴权 / 限流 / 空回复统一抛 :class:`LLMError`。
    """
    if settings.get("engine") == "local":
        return _local_chat(settings.get("path") or "", messages,
                           temperature=temperature, max_tokens=max_tokens)
    model = (settings.get("model") or "").strip()
    if not model:
        raise LLMError(400, "尚未填写模型名")
    url = _endpoint(settings.get("base_url") or "")
    headers = {"Content-Type": "application/json"}
    api_key = (settings.get("api_key") or "").strip()
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"

    payload = {
        "model": model,
        "messages": list(messages),
        "temperature": temperature,
        "max_tokens": max_tokens,
        "stream": False,
    }
    try:
        resp = requests.post(url, json=payload, headers=headers, timeout=timeout)
    except requests.RequestException as exc:
        raise LLMError(502, f"无法连接语言模型接口：{url}（{exc.__class__.__name__}）") from exc

    if resp.status_code in (401, 403):
        raise LLMError(502, f"API Key 无效或没有权限（HTTP {resp.status_code}）")
    if resp.status_code == 404:
        raise LLMError(502, "接口地址不存在（404），请检查 base_url 是否需要以 /v1 结尾")
    if resp.status_code == 429:
        raise LLMError(502, "请求过于频繁或额度不足（429）")
    if not resp.ok:
        raise LLMError(502, f"语言模型接口返回 HTTP {resp.status_code}：{resp.text[:200]}")

    try:
        data = resp.json()
    except ValueError as exc:
        raise LLMError(502, "语言模型接口返回了非 JSON 内容") from exc

    choices = data.get("choices") if isinstance(data, dict) else None
    message = (choices or [{}])[0].get("message") if isinstance(choices, list) else None
    content = str((message or {}).get("content") or "").strip()
    if not content:
        raise LLMError(502, "模型没有返回正文（思考型模型请关闭思考模式或更换模型）")
    return {"content": content, "model": str(data.get("model") or model), "usage": data.get("usage")}


def ping(settings: Dict[str, str]) -> Dict[str, Any]:
    """连通性测试：发送一条极短消息，返回 ``{reply, model, latency_ms}``。"""
    started = time.time()
    result = chat(settings, [{"role": "user", "content": "请只回复两个字母：OK"}],
                  temperature=0, max_tokens=8, timeout=30)
    return {
        "reply": result["content"][:40],
        "model": result["model"],
        "latency_ms": int((time.time() - started) * 1000),
    }


def list_models(settings: Dict[str, str]) -> List[str]:
    """拉取接口的可用模型列表（``GET {base_url}/models``），按名称排序去重。

    只需要 ``base_url`` 与 ``api_key``（模型名无关）；兼容 OpenAI ``data[].id`` 结构，
    也兼容直接返回字符串数组的实现。
    """
    base = (settings.get("base_url") or "").strip().rstrip("/")
    if not base.startswith(("http://", "https://")):
        raise LLMError(400, "接口地址必须以 http:// 或 https:// 开头")
    url = f"{base}/models"
    headers = {"Accept": "application/json"}
    api_key = (settings.get("api_key") or "").strip()
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"

    try:
        resp = requests.get(url, headers=headers, timeout=30)
    except requests.RequestException as exc:
        raise LLMError(502, f"无法连接语言模型接口：{url}（{exc.__class__.__name__}）") from exc
    if resp.status_code in (401, 403):
        raise LLMError(502, f"API Key 无效或没有权限（HTTP {resp.status_code}）")
    if resp.status_code == 404:
        raise LLMError(502, "接口不提供模型列表（404），请手动填写模型名")
    if not resp.ok:
        raise LLMError(502, f"获取模型列表失败（HTTP {resp.status_code}）：{resp.text[:200]}")
    try:
        data = resp.json()
    except ValueError as exc:
        raise LLMError(502, "模型列表接口返回了非 JSON 内容") from exc

    items = data.get("data") if isinstance(data, dict) else data
    ids: List[str] = []
    for item in items if isinstance(items, list) else []:
        model_id = item.get("id") if isinstance(item, dict) else item
        if isinstance(model_id, str) and model_id.strip():
            ids.append(model_id.strip())
    if not ids:
        raise LLMError(502, "接口没有返回任何模型，请手动填写模型名")
    return sorted(dict.fromkeys(ids), key=str.lower)


# ---------------------------------------------------------------------------
# 提示词优化
# ---------------------------------------------------------------------------

SYSTEM_PROMPT = """你是「万籁」创作工作台的提示词工程师，负责把用户的场景描述改写成生成模型更容易遵循的提示词。

必须遵守：
1. 忠实保留用户的每一个具体意图（主体、数量、动作、空间关系、时间、氛围、风格）。不得删除用户明确要求的元素，不得新增用户没有提到的主体或情节。
2. 只输出改写后的提示词正文：不要解释、不要标题、不要引号、不要 Markdown、不要分点编号。
3. 输出语言与用户输入一致（中文输入→中文提示词）。
4. 组织顺序：先整体构图与画幅，再主体及其空间关系，再环境、光线与色彩，最后风格与质感。每句话只表达一个约束；空间关系用可度量的参照描述（如"月亮直径约占画面高度的三分之一""整艘船从船头到桅杆顶端都落在月亮圆面之内"）。
5. 避免自相矛盾或含糊的表述（如同时说"整轮圆月"和"露出四分之三"）；需要表达遮挡关系时直接写"被海平线遮住"。
6. 不要在提示词里写否定句（"没有文字""不要出现水印"），改用正面描述。
7. 长度控制在 80–220 个汉字（或等价英文），信息密度高，不堆砌形容词。

当前要优化的能力：{capability}
{capability_rules}"""

CAPABILITY_RULES: Dict[str, str] = {
    "image": (
        "文生图：描述单一静态画面；可指定镜头（长焦、广角、微距）、景深、光线方向、色调与质感"
        "（胶片颗粒、高动态范围等）；不描述时间变化。"
    ),
    "video": (
        "文生视频：在静态画面描述之后，补充主体的动作与镜头运动（缓慢推近、跟随、环绕、固定机位等），"
        "按时间顺序描述 5–15 秒内发生的变化；只描述一个连续镜头，不要剪辑点。"
    ),
    "music": (
        "音乐生成：描述曲风、情绪、节奏（快慢或 BPM）、主要配器、人声类型（男声 / 女声 / 语言 / 纯音乐）"
        "与段落结构（前奏、主歌、副歌等）；不要描述画面。"
    ),
}

_CAPABILITY_LABEL = {"image": "图片生成", "video": "视频生成", "music": "音乐生成"}

_FENCE_RE = re.compile(r"^```[a-zA-Z]*\s*|\s*```$")
_LABEL_RE = re.compile(
    r"^\s*(?:优化后(?:的)?(?:提示词|结果)?|改写后(?:的)?(?:提示词)?|提示词)\s*[:：]\s*",
    re.IGNORECASE,
)
_QUOTE_PAIRS = (("“", "”"), ("「", "」"), ('"', '"'), ("'", "'"))


def clean_output(text: str) -> str:
    """整理模型输出：去掉代码围栏、行首「优化后：」标签与整段包裹的引号。"""
    out = str(text or "").strip()
    out = _FENCE_RE.sub("", out).strip()
    out = _LABEL_RE.sub("", out)
    for left, right in _QUOTE_PAIRS:
        inner = out[1:-1] if len(out) >= 2 else ""
        # 仅当引号整段包裹且内部不再出现同类引号时才视为包裹符
        if inner and out.startswith(left) and out.endswith(right) and left not in inner and right not in inner:
            out = inner.strip()
    return out.strip()


def build_messages(prompt: str, capability: str, feedback: str = "",
                   previous: str = "") -> List[Dict[str, str]]:
    """组装优化对话：首轮直接给原提示词；重优化时附上一版结果与用户修改意见。"""
    rules = CAPABILITY_RULES.get(capability, CAPABILITY_RULES["image"])
    system = SYSTEM_PROMPT.format(
        capability=_CAPABILITY_LABEL.get(capability, capability),
        capability_rules=rules,
    )
    if previous.strip():
        note = f"用户修改意见：{feedback.strip()}" if feedback.strip() else \
            "用户没有给出具体意见：请换一种组织方式重新优化，但仍须忠实于原始提示词。"
        user = (
            f"原始提示词：\n{prompt.strip()}\n\n"
            f"上一版优化结果：\n{previous.strip()}\n\n"
            f"{note}\n请在原始提示词基础上重新优化。"
        )
    else:
        user = f"请优化以下提示词：\n\n{prompt.strip()}"
    return [
        {"role": "system", "content": system},
        {"role": "user", "content": user},
    ]


def optimize(settings: Dict[str, str], prompt: str, capability: str,
             feedback: str = "", previous: str = "") -> Dict[str, Any]:
    """优化提示词，返回 ``{prompt, model, latency_ms}``。"""
    if capability not in CAPABILITIES:
        raise LLMError(400, f"不支持的能力类型：{capability}")
    started = time.time()
    result = chat(settings, build_messages(prompt, capability, feedback, previous),
                  temperature=0.5, max_tokens=2048)
    optimized = clean_output(result["content"])
    if not optimized:
        raise LLMError(502, "模型返回的优化结果为空")
    return {
        "prompt": optimized,
        "model": result["model"],
        "latency_ms": int((time.time() - started) * 1000),
    }


def merge_form_settings(stored: Dict[str, str], form: Optional[Dict[str, Any]]) -> Dict[str, str]:
    """把设置页表单值合并到已存配置上：空值与脱敏值（``***`` 开头的 api_key）保持原值。"""
    merged = dict(stored)
    for key in wb_config.LLM_KEYS:
        value = str((form or {}).get(key) or "").strip()
        if not value:
            continue
        if key == "api_key" and value.startswith(wb_config.SECRET_MASK):
            continue
        merged[key] = value
    return merged
