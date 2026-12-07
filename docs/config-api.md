# 路径配置后端 API（前端对接说明）

本轮只交付后端：配置持久化、目录浏览、模型扫描与校验。前端通过挂载
`wb.config_api.router` 使用，路由自身不设 prefix，端点路径均为 `/api/config...`。

## 挂载方式

```python
from fastapi import FastAPI
from wb.config_api import router

app = FastAPI()
app.include_router(router)
```

## 配置结构

配置文件默认为 `config/workbench.json`（可用环境变量 `PANHARMON_CONFIG` 覆盖）。
项目为**纯工作台**：所有数据目录都由前端手动指定到项目外。路径键留空串 `""`、
`null` 或缺失时即为**未配置**，对应功能不可用，**不会回落项目内默认目录**：

```json
{
  "paths": {
    "h3_model_dir":    "H3 视频模型目录",
    "vlm_model_dir":   "VLM 理解模型目录",
    "image_model_dir": "AI 图片模型目录（Qwen-Image-2.1 等，ComfyUI 加载）",
    "music_model_dir": "音乐模型目录",
    "piper_voice":     "Piper 语音模型文件 (.onnx)",
    "footage_root":    "素材根目录",
    "output_root":     "产物根目录（成片 / 剪辑产物 / 派生目录都在其下）",
    "cache_root":      "缓存根目录（留空则派生自 output_root/.cache）",
    "jobs_root":       "任务产物根目录（留空则派生自 output_root/.jobs）",
    "input_root":      "ComfyUI 参考图/视频/音频与临时文件目录"
  },
  "comfyui": { "host": "127.0.0.1", "port": 8188 },
  "gpu": { "cuda_visible_devices": "0" }
}
```

- **未配置即不可用**：`resolve()` 不创建任何目录；目录只在实际使用点（用户已显式
  配置或派生出有效路径后）创建。项目目录内不会落地素材 / 产物 / 缓存数据。
- **派生规则**：`cache_root` 未单独配置时为 `<output_root>/.cache`；
  `jobs_root` 未单独配置时为 `<output_root>/.jobs`；`output_root` 也未配置时，
  派生项同样为 `null`。
- **模型类**（`h3_model_dir` / `vlm_model_dir` / `image_model_dir` /
  `music_model_dir` / `piper_voice`）：只校验，不自动创建。
- **未配置取值**：代码侧通过 `wb_config.require(key)` 取路径；未配置时抛
  `ConfigError`，中文提示形如「尚未配置「产物目录」，请在工作台设置中选择」。

---

## 端点一览

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/api/config` | 读取当前配置、解析路径、校验结果与默认值 |
| PUT | `/api/config` | 保存配置（部分或完整），非法输入返回 422 |
| GET | `/api/config/browse` | 逐级浏览目录，选择模型/素材/产物/语音路径 |
| GET | `/api/config/scan` | 在指定根目录下递归识别模型候选 |
| POST | `/api/config/validate` | 对空或部分配置做校验，不落盘 |

---

## GET `/api/config`

返回当前生效配置、解析后的绝对路径、逐项校验结果与默认值。

**响应 200**

```json
{
  "config": { "paths": { "...": "..." }, "comfyui": { "...": "..." }, "gpu": { "...": "..." } },
  "resolved": { "footage_root": "/abs/path/footage", "output_root": null },
  "validation": [
    {
      "key": "footage_root",
      "configured": true,
      "path": "/abs/path/footage",
      "exists": true,
      "writable": true,
      "detail": "目录存在"
    },
    {
      "key": "output_root",
      "configured": false,
      "path": null,
      "exists": false,
      "writable": false,
      "detail": "尚未配置，请在工作台设置中选择"
    }
  ],
  "defaults": { "paths": { "...": null }, "comfyui": { "...": "..." }, "gpu": { "...": "..." } }
}
```

- `resolved`：扁平键 → 绝对路径字符串；**未配置项为 `null`**（不落默认目录）。
- `validation`：逐项校验；未配置项 `configured=false`、`path=null`，不报
  `exists=false` 类错误；`detail` 为中文说明，常见取值：
  - `目录存在` / `声音文件存在`
  - `尚未配置，请在工作台设置中选择`
  - `目录不存在`（用户显式指定但不存在）
  - `不是目录` / `不是声音文件` / `声音文件不存在`

---

## PUT `/api/config`

请求体为部分或完整 config，未提交的字段保留当前值。

**请求示例**（只改素材目录）

```json
{ "paths": { "footage_root": "/data/x/footage" } }
```

**校验规则（违反返回 422）**

- 顶层键只允许 `paths` / `comfyui` / `gpu`，其余未知顶层键 → 422。
- `paths` 内只允许上述 10 个路径键。
- 路径值只接受**绝对路径字符串**或**空串**；相对路径、非字符串 → 422。空串表示清空为未配置。
- `comfyui` 只允许 `host` / `port`；`gpu` 只允许 `cuda_visible_devices`。

**响应 200**：结构与 `GET /api/config` 完全一致（保存后重新读取）。

**422 响应**

```json
{ "detail": "路径 footage_root 必须为绝对路径或空串（空串表示清空为未配置）" }
```

---

## GET `/api/config/browse`

逐级浏览目录，供前端目录选择器使用。

**查询参数**

| 参数 | 类型 | 说明 |
| --- | --- | --- |
| `path` | string | 目标目录；为空时列出 `home`（用户主目录） |
| `kind` | `model` / `footage` / `output` / `voice` | 决定条目过滤与建议项；默认 `model` |

**条目过滤**

- 默认只列目录；`kind=voice` 额外列出 `.onnx` 文件。
- 隐藏文件 / 隐藏目录（以 `.` 开头）一律过滤。

**响应 200**

```json
{
  "path": "/abs/dir",
  "parent": "/abs",
  "home": "/home/you",
  "entries": [
    { "name": "Qwen3-VL-8B-Instruct", "path": "/abs/dir/Qwen3-VL-8B-Instruct", "is_dir": true }
  ],
  "suggestions": ["/abs/default/model-dir"],
  "error": null
}
```

### `suggestions` 映射规则

`suggestions` 为当前已解析的、与该 `kind` 相关的默认路径（来自 `resolved`）：

| kind | 对应 `resolved` 键 |
| --- | --- |
| `model` | `h3_model_dir`、`vlm_model_dir`、`image_model_dir`、`music_model_dir` |
| `footage` | `footage_root` |
| `output` | `output_root`、`cache_root`、`jobs_root`、`input_root` |
| `voice` | `piper_voice` |

未配置（`null`）的键不会出现在 `suggestions` 中。

### `error` 字段格式

路径不可读、不存在或不是目录时，**HTTP 仍为 200**，`entries` 为空，`error` 为中文字符串；正常时 `error` 为 `null`：

```json
{ "entries": [], "error": "路径不存在", "path": "/abs/dir", "parent": "/abs", "home": "/home/you", "suggestions": [] }
```

可能取值：`路径不存在`、`不是目录`、`无法读取目录：…`。

---

## GET `/api/config/scan`

在指定根目录下递归识别模型候选（递归深度 ≤3，跳过点目录、`venv`、
`node_modules`、`__pycache__`、`.git`、`.cache`）。

**查询参数**

| 参数 | 类型 | 说明 |
| --- | --- | --- |
| `root` | string | 待扫描根目录；缺失或不存在返回空候选并带 `error` |

**识别规则**

| kind | 判定证据 |
| --- | --- |
| `h3` | 目录含 `fl2va*` / `ref2va*` 的 `.safetensors`；**或**同时含 `text_encoder` 与 `vae` 子目录 |
| `vlm` | 目录名含 `Qwen3-VL`；**或** `config.json` 的 `model_type` 含 `Qwen3VL` |
| `music` | 目录名含 `Music3`；**或** `language_model` 子目录含 `model-0000*.safetensors` |
| `cover` | 同时含 `diffusion_models` 与 `text_encoders` 子目录 |

**响应 200**

```json
{
  "candidates": [
    { "kind": "vlm", "path": "/abs/Qwen3-VL-8B-Instruct", "evidence": "目录名包含 Qwen3-VL" }
  ],
  "error": null
}
```

`root` 缺失/不存在时：

```json
{ "candidates": [], "error": "root 不存在或不是目录" }
```

---

## POST `/api/config/validate`

对空对象或部分配置做校验，**不落盘**。请求体规则与 PUT 相同（非法返回 422）。

**请求示例**

```json
{ "paths": { "jobs_root": "/data/x/jobs" } }
```

**响应 200**

```json
{ "validation": [ { "key": "jobs_root", "configured": true, "path": "/data/x/jobs", "exists": false, "writable": true, "detail": "目录不存在" } ] }
```

---

## 前端推荐流程

1. **读取现状**：`GET /api/config`，拿到 `resolved`（当前绝对路径，未配置为 `null`）
   与 `validation`（哪些已配置、存在/可写），据此渲染状态提示。
2. **逐级选目录**：对目标字段 `GET /api/config/browse?path=&kind=...`；
   - 首次 `path` 留空进入 `home`；
   - 点条目用其 `path` 再次请求进入下一级；`parent` 用于“返回上级”；
   - `suggestions` 作为快捷跳转（当前已配置路径）。
3. **识别模型**（模型类字段）：在候选根目录 `GET /api/config/scan?root=...`，
   按返回的 `kind` 匹配字段，`path` 即为所选模型目录。
4. **保存**：`PUT /api/config`，body 只放改动字段；相对路径会被 422 拒绝，
   前端应保证传入绝对路径或空串。
5. **回读校验**：保存后响应已含最新 `validation`；也可随时
   `POST /api/config/validate` 预演某段配置是否可用，不写入磁盘。

## 错误码汇总

| HTTP | 场景 |
| --- | --- |
| 200 | 成功；浏览/扫描遇到不可读或不存在路径时也返回 200，详情见 `error` |
| 422 | 请求体非对象、未知顶层/子键、路径非绝对路径或非字符串 |

---

## 前端对接要点（webui 已接线）

### 挂载位置

路由由 `webui/app.py` 在应用创建后挂载：

```python
import sys
from pathlib import Path
BASE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE))          # webui 以 --app-dir webui 启动，需先把项目根加入路径
from wb import config, config_api

app = FastAPI(title="Panharmon（万籁）")
app.include_router(config_api.router)
```

路由自身不设 prefix，端点即 `/api/config...`。

### 加载时机与未配置拦截

- **每次请求实时 `load()`**：webui 不在模块级只读一次配置；`PUT /api/config`
  落盘后下一次请求即读到新值，无需重启。`resolve()` 不创建任何目录。
- **未配置即拦截**：
  - 素材列表接口：`footage_root` 未配置 → `{"ok": false, "error": "尚未配置素材目录…"}`；
  - 文生/参考生视频入口：`h3_model_dir` 未配置 → HTTP 400 + 中文提示；
  - 剪辑任务入口：`footage_root` / `output_root` 未配置 → HTTP 400 + 中文提示；
  - 上传入口：`input_root` 未配置 → HTTP 400 + 中文提示。
- ComfyUI 额外模型目录 `config/extra_model_paths.yaml` 按已配置的
  `h3_model_dir` / `image_model_dir` 生成对应段；全部未配置时只写注释模板，
  不回填任何项目内路径。ComfyUI 进程需重启才会重新读取该 yaml。
- CLI 子进程（`edit_cli.py`、`music3_gen.py`）启动时读取同一份配置：
  视觉模型 / 音乐模型 / 产物目录未配置时分别给出中文报错；`--help` 不会触发
  模型加载或报错。

### browse 建议用法

- 模型 / 素材 / 产物目录选择器：首次 `path` 留空进入 `home`；点条目用返回的
  `path` 再次请求进入下一级，`parent` 用于“返回上级”。
- `kind` 与字段对应：`model`（h3/vlm/cover/music）、`footage`（素材）、
  `output`（产物/缓存/任务）、`voice`（piper 语音，额外列 `.onnx`）。
- `suggestions` 是当前已配置路径，可作为“快捷跳转”入口；未配置的键不出现在其中。
- 隐藏条目已被后端过滤；路径不存在 / 不可读时 HTTP 仍为 200，按 `error` 提示即可。

### scan 建议用法

- 对候选根目录（如仓库外的模型盘）调用 `GET /api/config/scan?root=...`，按返回
  `kind` 匹配对应字段，候选 `path` 即所选模型目录，回写时作为绝对路径 `PUT`。
- 扫描深度 ≤3，自动跳过点目录与 `venv` / `node_modules` / `__pycache__` / `.git` /
  `.cache`；大目录请逐层缩小 `root`，避免递归过深。

### 环境变量覆盖

- `PANHARMON_CONFIG`：指向另一份 `workbench.json`（绝对路径），优先级高于
  默认的 `config/workbench.json`；CLI 子进程与 webui 读取同一份配置。

## 相关文档

- 多媒体工作室全部接口（模型注册表、音乐 / 图片 / 语音、任务、资产、媒体代理、
  引擎状态及既有视频 / 剪辑接口）见 [api.md](./api.md)。
