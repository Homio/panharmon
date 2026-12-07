"""路径配置核心：默认值、加载/保存、解析、校验、目录浏览与模型扫描。

设计约定（纯工作台口径）
========================
- 一切相对项目根 :data:`ROOT` 推算，代码内不出现硬编码的机器绝对路径。
- 配置文件默认 ``config/workbench.json``，可用环境变量 ``PANHARMON_CONFIG`` 覆盖
  （旧名 ``ENTERTAINMENT_CONFIG`` 仍兼容读取，但文档与新代码一律使用新名）。
- **未配置的数据类路径一律为 ``None``，``resolve()`` 不创建任何目录**；目录只在
  实际使用点（用户已显式配置或派生出有效路径后）创建。项目目录内不落地任何
  素材 / 产物 / 缓存数据。
- ``jobs_root`` / ``cache_root`` 未单独配置时派生自 ``output_root``
  （``<output_root>/.jobs``、``<output_root>/.cache``）；``output_root`` 未配置则为 None。
- ``llm`` 段保存在线语言模型接口（``base_url`` / ``api_key`` / ``model``），默认全空；
  ``llm.source`` 决定启用哪一种语言模型：``local``（``llm_model_dir`` 本地模型目录）或 ``remote``。
  密钥只在 :func:`public_config` / :func:`llm_settings` 脱敏后才可回传前端。
"""

from __future__ import annotations

import copy
import json
import os
import re
import tempfile
from pathlib import Path
from typing import Any, Dict, List, Optional

# ---------------------------------------------------------------------------
# 常量
# ---------------------------------------------------------------------------

#: 项目根目录（本文件位于 ``<ROOT>/wb/config.py``）
ROOT: Path = Path(__file__).resolve().parents[1]

#: 配置文件名（运行时由 save 生成；模板见 config/workbench.example.json）
CONFIG_RELATIVE = Path("config") / "workbench.json"

#: 全部路径键（扁平名）
PATH_KEYS: List[str] = [
    "h3_model_dir",
    "vlm_model_dir",
    "image_model_dir",
    "music_model_dir",
    "llm_model_dir",
    "piper_voice",
    "footage_root",
    "output_root",
    "cache_root",
    "jobs_root",
    "input_root",
]

#: 路径键 → 中文提示名（require / 校验文案使用）
_PATH_LABELS: Dict[str, str] = {
    "h3_model_dir": "AI 视频模型目录",
    "vlm_model_dir": "视觉模型目录",
    "image_model_dir": "AI 图片模型目录",
    "music_model_dir": "AI 音乐模型目录",
    "llm_model_dir": "语言模型目录",
    "piper_voice": "Piper 语音包",
    "footage_root": "素材目录",
    "output_root": "产物目录",
    "cache_root": "缓存目录",
    "jobs_root": "任务目录",
    "input_root": "输入目录",
}

#: 设置页「工作目录」展示并可编辑的键（其余键为可选能力，暂不在界面暴露）
UI_EDITABLE_KEYS: List[str] = [
    "h3_model_dir",
    "image_model_dir",
    "music_model_dir",
    "llm_model_dir",
    "footage_root",
    "output_root",
]

#: 语言模型（在线 API）配置键：OpenAI 兼容 ``/chat/completions`` 接口
LLM_KEYS: List[str] = ["base_url", "api_key", "model"]

#: 语言模型来源：``local``（本地模型目录，transformers 加载）/ ``remote``（在线接口）
LLM_SOURCES: List[str] = ["local", "remote"]
LLM_SOURCE_KEY = "source"
LLM_SOURCE_DEFAULT = "remote"

#: 图片生成配置键：``diffusion_model`` 为 ``image_model_dir/diffusion_models`` 下的文件名
#: （None / 空串 = 自动：优先 qwen_image.UNET，否则目录中第一个 .safetensors）
IMAGE_KEYS: List[str] = ["diffusion_model"]

#: 默认配置：comfyui / gpu 保留内置默认；数据类路径未配置一律为 None；
#: llm 段默认使用在线接口且未配置；image 段默认自动选择扩散模型。
DEFAULTS: Dict[str, Any] = {
    "paths": {key: None for key in PATH_KEYS},
    "comfyui": {
        "host": "127.0.0.1",
        "port": 8188,
    },
    "gpu": {
        "cuda_visible_devices": "0",
    },
    "llm": {key: "" for key in LLM_KEYS},
    "image": {key: None for key in IMAGE_KEYS},
}
DEFAULTS["llm"][LLM_SOURCE_KEY] = LLM_SOURCE_DEFAULT

#: 扫描时跳过的目录名
_SKIP_DIRS = {"venv", "node_modules", "__pycache__", ".git", ".cache"}

#: 扫描递归最大深度
_SCAN_MAX_DEPTH = 3


class ConfigError(Exception):
    """所需路径尚未在工作台配置中指定。"""

    def __init__(self, key: str):
        self.key = key
        self.label = _PATH_LABELS.get(key, key)
        super().__init__(f"尚未配置「{self.label}」，请在工作台设置中选择")


# ---------------------------------------------------------------------------
# 配置文件定位 / 合并
# ---------------------------------------------------------------------------


def _config_path() -> Path:
    """返回当前配置文件路径（环境变量优先；``PANHARMON_CONFIG`` 为主，旧名 ``ENTERTAINMENT_CONFIG`` 兼容）。"""
    override = os.environ.get("PANHARMON_CONFIG") or os.environ.get("ENTERTAINMENT_CONFIG")
    if override:
        return Path(override).expanduser()
    return ROOT / CONFIG_RELATIVE


def _strip_comments(obj: Any) -> Any:
    """递归移除以下划线开头的键（如 ``_comment``）。"""
    if isinstance(obj, dict):
        return {
            key: _strip_comments(value)
            for key, value in obj.items()
            if not str(key).startswith("_")
        }
    if isinstance(obj, list):
        return [_strip_comments(item) for item in obj]
    return obj


def _merge_defaults(cfg: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """把传入配置覆盖到默认配置上，补齐所有缺失键；路径空串归一为 None，llm 空值归一为空串，image 空值归一为 None。"""
    base: Dict[str, Any] = copy.deepcopy(DEFAULTS)
    if not isinstance(cfg, dict):
        return base
    for section in ("paths", "comfyui", "gpu", "llm", "image"):
        incoming = cfg.get(section)
        if isinstance(incoming, dict):
            for key, value in incoming.items():
                if key not in base[section]:
                    continue
                if section == "paths" and isinstance(value, str) and not value.strip():
                    value = None
                elif section == "llm":
                    value = "" if value is None else str(value)
                    if key == LLM_SOURCE_KEY and value not in LLM_SOURCES:
                        value = LLM_SOURCE_DEFAULT
                elif section == "image":
                    value = str(value).strip() if value is not None else ""
                    value = value or None
                base[section][key] = value
    return base


def _effective_paths(cfg: Dict[str, Any]) -> Dict[str, Optional[str]]:
    """返回生效后的路径字典；未配置（空串/缺失）为 ``None``，不落任何默认目录。"""
    raw_paths = cfg.get("paths") if isinstance(cfg, dict) else None
    raw_paths = raw_paths if isinstance(raw_paths, dict) else {}
    effective: Dict[str, Optional[str]] = {}
    for key in PATH_KEYS:
        value = raw_paths.get(key)
        if isinstance(value, str) and value.strip():
            effective[key] = value
        else:
            effective[key] = None
    return effective


# ---------------------------------------------------------------------------
# 加载 / 保存
# ---------------------------------------------------------------------------


def load() -> Dict[str, Any]:
    """读取配置；文件缺失/损坏时返回全默认（深拷贝），不抛异常。"""
    cfg = copy.deepcopy(DEFAULTS)
    try:
        data = json.loads(_config_path().read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError, UnicodeDecodeError):
        return cfg
    if not isinstance(data, dict):
        return cfg
    data = _strip_comments(data)
    return _merge_defaults(data)


def save(cfg: Dict[str, Any]) -> Dict[str, Any]:
    """合并默认值后原子写入配置文件（临时文件 + ``os.replace``）。

    :return: 实际落盘的配置（合并默认后）。
    """
    effective = _merge_defaults(cfg)
    target = _config_path()
    target.parent.mkdir(parents=True, exist_ok=True)

    fd, tmp_name = tempfile.mkstemp(
        prefix=".workbench.", suffix=".tmp", dir=str(target.parent)
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(effective, fh, ensure_ascii=False, indent=2)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, target)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    return effective


# ---------------------------------------------------------------------------
# 语言模型（在线 API）
# ---------------------------------------------------------------------------

#: api_key 脱敏前缀；前端回传以此开头的值表示「保持原密钥不变」
SECRET_MASK = "***"


def llm_settings(cfg: Optional[Dict[str, Any]] = None, mask: bool = False) -> Dict[str, str]:
    """返回 ``llm`` 段副本（``base_url`` / ``api_key`` / ``model``，缺失补空串）。

    ``mask=True`` 时 ``api_key`` 只保留末 4 位并以 :data:`SECRET_MASK` 开头，
    用于所有可能回传前端的响应。
    """
    cfg = cfg if cfg is not None else load()
    raw = cfg.get("llm") if isinstance(cfg, dict) else None
    raw = raw if isinstance(raw, dict) else {}
    out = {key: str(raw.get(key) or "") for key in LLM_KEYS}
    if mask and out["api_key"]:
        out["api_key"] = SECRET_MASK + out["api_key"][-4:]
    return out


def llm_configured(cfg: Optional[Dict[str, Any]] = None) -> bool:
    """在线语言模型是否可用：接口地址与模型名都已填写（密钥可为空，本地接口通常不需要）。"""
    settings = llm_settings(cfg)
    return bool(settings["base_url"].strip() and settings["model"].strip())


def llm_source(cfg: Optional[Dict[str, Any]] = None) -> str:
    """当前启用的语言模型来源：``local``（本地模型目录）或 ``remote``（在线接口）。"""
    cfg = cfg if cfg is not None else load()
    raw = cfg.get("llm") if isinstance(cfg, dict) else None
    value = str((raw or {}).get(LLM_SOURCE_KEY) or LLM_SOURCE_DEFAULT)
    return value if value in LLM_SOURCES else LLM_SOURCE_DEFAULT


def llm_local_dir(cfg: Optional[Dict[str, Any]] = None) -> Optional[Path]:
    """已绑定的本地语言模型目录；未绑定为 ``None``。"""
    return resolve(cfg)["llm_model_dir"]


def llm_local_ready(cfg: Optional[Dict[str, Any]] = None) -> bool:
    """本地语言模型是否可用：已绑定目录且含 ``config.json``。"""
    path = llm_local_dir(cfg)
    return path is not None and (path / "config.json").is_file()


def llm_ready(cfg: Optional[Dict[str, Any]] = None) -> bool:
    """当前启用的语言模型来源是否可用（本地目录已绑定 / 在线接口已配置）。"""
    if llm_source(cfg) == "local":
        return llm_local_ready(cfg)
    return llm_configured(cfg)


def image_diffusion_model(cfg: Optional[Dict[str, Any]] = None) -> Optional[str]:
    """设置页选定的图片扩散模型文件名（``diffusion_models`` 下）；未选定（自动）为 ``None``。"""
    cfg = cfg if cfg is not None else load()
    raw = cfg.get("image") if isinstance(cfg, dict) else None
    value = str((raw or {}).get("diffusion_model") or "").strip()
    return value or None


def public_config(cfg: Dict[str, Any]) -> Dict[str, Any]:
    """可回传前端的配置副本：``llm.api_key`` 脱敏，其余原样（含 ``llm.source``、``image.diffusion_model``）。"""
    out = copy.deepcopy(cfg)
    out["llm"] = {**llm_settings(cfg, mask=True), LLM_SOURCE_KEY: llm_source(cfg)}
    return out


# ---------------------------------------------------------------------------
# 路径解析 / 校验
# ---------------------------------------------------------------------------


def _resolve_path(raw: str) -> Path:
    p = Path(raw).expanduser()
    if not p.is_absolute():
        p = ROOT / p
    return p.resolve()


def resolve(cfg: Optional[Dict[str, Any]] = None) -> Dict[str, Optional[Path]]:
    """解析为 ``{扁平键: 绝对 Path 或 None}``。

    **不创建任何目录**：目录只在实际使用点创建。``jobs_root`` / ``cache_root``
    未单独配置时派生自 ``output_root``（``<output_root>/.jobs``、``<output_root>/.cache``）；
    ``output_root`` 未配置时派生项同样为 ``None``。
    """
    cfg = cfg if cfg is not None else load()
    effective = _effective_paths(cfg)
    resolved: Dict[str, Optional[Path]] = {
        key: (_resolve_path(value) if value else None)
        for key, value in effective.items()
    }

    out = resolved["output_root"]
    if out is not None:
        if resolved["jobs_root"] is None:
            resolved["jobs_root"] = out / ".jobs"
        if resolved["cache_root"] is None:
            resolved["cache_root"] = out / ".cache"
    return resolved


def require(key: str, cfg: Optional[Dict[str, Any]] = None) -> Path:
    """取已配置的路径；未配置时抛 :class:`ConfigError`（带中文提示）。"""
    resolved = resolve(cfg)
    path = resolved.get(key)
    if path is None:
        raise ConfigError(key)
    return path


def _check_entry(key: str, path: Optional[Path]) -> Dict[str, Any]:
    if path is None:
        return {
            "key": key,
            "configured": False,
            "path": None,
            "exists": False,
            "writable": False,
            "detail": "尚未配置，请在工作台设置中选择",
        }

    exists = path.exists()
    is_dir = path.is_dir()

    if key == "piper_voice":
        noun = "声音文件"
        if exists and path.is_file():
            detail = f"{noun}存在"
        elif exists:
            detail = f"不是{noun}"
        else:
            detail = f"{noun}不存在"
        writable = path.parent.exists() and os.access(path.parent, os.W_OK)
    else:
        if exists and is_dir:
            detail = "目录存在"
        elif exists:
            detail = "不是目录"
        else:
            detail = "目录不存在"
        if exists and is_dir:
            writable = os.access(path, os.W_OK)
        else:
            writable = path.parent.exists() and os.access(path.parent, os.W_OK)

    return {
        "key": key,
        "configured": True,
        "path": str(path),
        "exists": exists,
        "writable": bool(writable),
        "detail": detail,
    }


def validate(cfg: Optional[Dict[str, Any]] = None) -> List[Dict[str, Any]]:
    """逐项校验路径，返回 ``[{key, configured, path, exists, writable, detail}]``。

    未配置项 ``configured=false``、``path=null``，不报 ``exists=false`` 错误；
    本函数不创建目录。
    """
    cfg = cfg if cfg is not None else load()
    resolved = resolve(cfg)
    return [_check_entry(key, resolved[key]) for key in PATH_KEYS]


# ---------------------------------------------------------------------------
# 目录浏览
# ---------------------------------------------------------------------------


def list_dir(path: str, kind: str = "model", hidden: bool = False) -> Dict[str, Any]:
    """列出目录子项；默认只列目录，``kind=voice`` 额外列出 ``.onnx`` 文件。

    隐藏文件/目录（以 ``.`` 开头）默认被过滤；``hidden=True`` 时保留。
    不可读或不存在时返回空条目并带 ``error`` 字段，不抛异常。
    """
    p = Path(path).expanduser() if path else Path.home()
    file_suffix = ".onnx" if kind == "voice" else None
    result: Dict[str, Any] = {
        "path": str(p),
        "parent": str(p.parent),
        "entries": [],
        "home": str(Path.home()),
        "error": None,
    }

    if not p.exists():
        result["error"] = "路径不存在"
        return result
    if not p.is_dir():
        result["error"] = "不是目录"
        return result

    entries: List[Dict[str, Any]] = []
    try:
        children = list(p.iterdir())
    except OSError as exc:
        result["error"] = f"无法读取目录：{exc}"
        return result

    children.sort(key=lambda item: (not item.is_dir(), item.name.lower()))
    for child in children:
        if not hidden and child.name.startswith("."):
            continue
        if child.is_dir():
            entries.append({"name": child.name, "path": str(child), "is_dir": True})
        elif file_suffix and child.suffix == file_suffix:
            entries.append({"name": child.name, "path": str(child), "is_dir": False})

    result["entries"] = entries
    return result


# ---------------------------------------------------------------------------
# 模型扫描
# ---------------------------------------------------------------------------


def _read_model_type(config_path: Path) -> str:
    try:
        data = json.loads(config_path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return ""
    if isinstance(data, dict):
        return str(data.get("model_type", ""))
    return ""


def _scan_dir(current: Path, candidates: List[Dict[str, Any]]) -> None:
    try:
        children = list(current.iterdir())
    except OSError:
        return

    by_name = {child.name: child for child in children}
    safetensors = [name for name in by_name if name.endswith(".safetensors")]

    # --- h3 ----------------------------------------------------------------
    if any(
        name.startswith(("fl2va", "ref2va")) and name.endswith(".safetensors")
        for name in safetensors
    ):
        candidates.append({
            "kind": "h3",
            "path": str(current),
            "evidence": "目录含 fl2va/ref2va 权重（.safetensors）",
        })
    if all(
        by_name.get(d) is not None and by_name[d].is_dir()
        for d in ("text_encoder", "vae")
    ):
        candidates.append({
            "kind": "h3",
            "path": str(current),
            "evidence": "目录同时包含 text_encoder 与 vae 子目录",
        })

    # --- vlm ---------------------------------------------------------------
    if "Qwen3-VL" in current.name:
        candidates.append({
            "kind": "vlm",
            "path": str(current),
            "evidence": "目录名包含 Qwen3-VL",
        })
    config_file = by_name.get("config.json")
    if config_file is not None and config_file.is_file():
        if "Qwen3VL" in _read_model_type(config_file):
            candidates.append({
                "kind": "vlm",
                "path": str(current),
                "evidence": "config.json 中 model_type 含 Qwen3VL",
            })
        # transformers 格式的语言模型目录：config.json + tokenizer_config.json + 权重
        if safetensors and "tokenizer_config.json" in by_name:
            candidates.append({
                "kind": "llm",
                "path": str(current),
                "evidence": "transformers 语言模型目录（config.json + tokenizer_config.json + .safetensors）",
            })

    # --- music -------------------------------------------------------------
    if "Music3" in current.name:
        candidates.append({
            "kind": "music",
            "path": str(current),
            "evidence": "目录名包含 Music3",
        })
    language_model = by_name.get("language_model")
    if language_model is not None and language_model.is_dir():
        try:
            lm_names = [item.name for item in language_model.iterdir()]
        except OSError:
            lm_names = []
        if any(
            re.fullmatch(r"model-0000.*\.safetensors", name) for name in lm_names
        ):
            candidates.append({
                "kind": "music",
                "path": str(current),
                "evidence": "language_model 子目录含 model-0000*.safetensors",
            })

    # --- cover -------------------------------------------------------------
    if all(
        by_name.get(d) is not None and by_name[d].is_dir()
        for d in ("diffusion_models", "text_encoders")
    ):
        candidates.append({
            "kind": "image",
            "path": str(current),
            "evidence": "目录同时包含 diffusion_models 与 text_encoders 子目录",
        })


def _walk(current: Path, depth: int, candidates: List[Dict[str, Any]]) -> None:
    _scan_dir(current, candidates)
    if depth >= _SCAN_MAX_DEPTH:
        return
    try:
        children = list(current.iterdir())
    except OSError:
        return
    for child in children:
        if not child.is_dir():
            continue
        if child.name.startswith(".") or child.name in _SKIP_DIRS:
            continue
        _walk(child, depth + 1, candidates)


def scan_models(root: str) -> List[Dict[str, Any]]:
    """递归扫描（深度 ≤3）识别模型目录，返回 ``[{kind, path, evidence}]``。"""
    candidates: List[Dict[str, Any]] = []
    if not root:
        return candidates
    root_path = Path(root).expanduser()
    if not root_path.exists() or not root_path.is_dir():
        return candidates
    _walk(root_path, 0, candidates)
    return candidates


# ---------------------------------------------------------------------------
# ComfyUI 额外模型目录
# ---------------------------------------------------------------------------


def render_extra_model_paths(cfg: Optional[Dict[str, Any]] = None) -> str:
    """按当前配置渲染 ComfyUI ``extra_model_paths.yaml`` 文本。

    ComfyUI 的 ``utils/extra_config.py`` 遍历 yaml 每个顶层段，每段自带 ``base_path``；
    因此 h3 与 image 目录不同时分两个顶层段写出，各自指向自己的 base_path，并把模型目录下的
    ``diffusion_models / text_encoders / vae / loras`` 子目录映射为对应类型。未配置的模型目录不写段；
    全部未配置时只输出注释模板，绝不回填项目内默认路径。
    """
    resolved = resolve(cfg)
    sections = []
    if resolved["h3_model_dir"] is not None:
        sections.append(("h3_paths", resolved["h3_model_dir"]))
    if resolved["image_model_dir"] is not None:
        sections.append(("image_paths", resolved["image_model_dir"]))

    lines = [
        "# ComfyUI 额外模型目录（按 config/workbench.json 自动生成；未配置的模型目录不写入）",
        "# 在工作台设置中选择模型目录后保存即生效；字段见 docs/config-api.md。",
    ]
    for name, base in sections:
        lines += [
            f"{name}:",
            f"  base_path: {base}",
            "  is_default: false",
            "  diffusion_models: diffusion_models",
            "  text_encoders: text_encoders",
            "  vae: vae",
            "  loras: loras",
        ]
    if not sections:
        lines += [
            "# 全部模型目录未配置：以下段留空（null），保存配置后由 webui 自动填入；",
            "# ComfyUI 读到空段会跳过，不会回填任何项目内路径。",
            "h3_paths:",
            "image_paths:",
        ]
    lines.append("")
    return "\n".join(lines)
