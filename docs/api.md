# 接口参考（Web 后端，端口 8189）

前端只访问 `http://127.0.0.1:8189`；ComfyUI 引擎端口 `8188` 为内部端口，
**前端禁止直连**，所有预览 / 下载均经本文媒体代理接口。

- 成功响应统一为 `{"ok": true, ...}`。
- 新工作室接口错误返回 HTTP 状态码 + `{"detail": "中文提示"}`；
  既有视频 / 剪辑接口错误沿用 `{"ok": false, "message": "中文提示"}` 与相应状态码。
- 配置读写、目录浏览 / 扫描 / 校验的字段口径见 [config-api.md](./config-api.md)。

## 任务对象（job）结构

`/api/jobs`、`/api/music/status/{id}` 返回的 `job`：

| 字段 | 类型 | 说明 |
| --- | --- | --- |
| `id` | string | 任务 ID |
| `kind` | `video`/`image`/`music`/`tts`/`edit`/`export` | 任务种类 |
| `status` | `queued`/`running`/`done`/`failed`/`cancelled` | 状态 |
| `progress` | int | 0–100 |
| `title` | string | 任务标题（输入摘要） |
| `created_at` | string(ISO) | 创建时间 |
| `finished_at` | string(ISO)\|null | 结束时间 |
| `result` | object\|null | `{"files": [{"slot","path","name"}], "error"?}` |
| `error` | string\|null | 失败原因 |
| `log` | string[] | 日志末 200 行 |
| `cancelable` | bool | 是否可取消 |

---

## 1. 模型注册表

### `GET /api/models/slots`

七种固定槽位及当前绑定情况（以后新增模型种类不改 UI）。本地模型槽位 `kind="local"`；
语言模型有两种来源、二选一启用，始终返回且排在最前：`llm_local`（本地 transformers 目录，`kind="local"`）
与 `llm`（在线接口，`kind="remote"`，附带 `providers` 预设与 `capabilities`）。两者都带 `active`
（是否为当前启用来源），顶层 `llm_source` 给出当前来源（`local` / `remote`）。

```json
{
  "ok": true,
  "llm_source": "local",
  "slots": [{
    "id": "llm_local",
    "name": "本地语言模型",
    "capability": "llm",
    "kind": "local",
    "active": true,
    "bound": {"path": "/abs/dir", "name": "dir", "exists": true, "ready": true, "loaded": false} | null,
    "loaders": ["transformers"],
    "description": "..."
  }, {
    "id": "llm",
    "name": "在线语言模型",
    "capability": "llm",
    "kind": "remote",
    "active": false,
    "bound": {"base_url": "https://…/v1", "model": "qwen-plus", "api_key": "***1234", "has_key": true} | null,
    "loaders": ["openai"],
    "description": "...",
    "providers": [{"id": "qwen", "name": "通义千问", "base_url": "https://…/v1", "model": "qwen-plus"}],
    "capabilities": ["image", "video", "music"]
  }]
}
```

槽位 → 配置键：`llm_local`→`llm_model_dir`；`video`→`h3_model_dir`；`image`→`image_model_dir`；
`music`→`music_model_dir`；`vision`→`vlm_model_dir`；`tts`→`piper_voice`；
`llm`→`llm.{base_url, api_key, model}`（`api_key` 回传时脱敏为 `***` + 末 4 位）。
`llm_local.bound.ready` 表示目录含 `config.json`（transformers 格式），`loaded` 表示已载入显存 / 内存。

### `POST /api/models/scan`

请求体 `{"root": "<绝对目录>"}`。识别 diffusers / ComfyUI 权重目录、Music3、
VLM、Piper 语音包。

```json
{
  "ok": true,
  "candidates": [{
    "kind": "diffusers|h3|vlm|cover|music|tts",
    "name": "目录或文件名",
    "path": "/abs/path",
    "evidence": "识别依据",
    "loader": "comfyui|diffusers|transformers|piper",
    "slots": ["image"]
  }]
}
```

`root` 缺失 / 不存在：`{"ok": false, "candidates": [], "error": "..."}`（HTTP 200）。

### `POST /api/models/bind`

请求体 `{"slot": "<槽位 id>", "path": "<绝对路径，空串=解绑>"}`。部分更新配置，
不覆盖其它键。

```json
{
  "ok": true,
  "slot": "video",
  "path": "/abs/dir" | null,
  "config": { ...完整配置（llm.api_key 脱敏）... },
  "resolved": { "h3_model_dir": "/abs/dir", "...": null },
  "validation": [ ...校验项... ]
}
```

非法槽位 / 非绝对路径 → 400 `{"detail": "..."}`。

`slot="llm"`（在线语言模型）改为保存接口配置：请求体
`{"slot": "llm", "base_url": "https://…/v1", "model": "qwen-plus", "api_key": "sk-…"}`；
`api_key` 为空或以 `***` 开头时保持原密钥；`base_url` 须以 `http(s)://` 开头、`model` 必填，
否则 400。`{"slot": "llm", "path": ""}` 表示清除全部字段。响应 `bound` 为脱敏后的接口信息。

`slot="llm_local"`（本地语言模型）走通用目录绑定，但目录必须含 `config.json`（transformers 格式），否则 400。
两种来源绑定 / 解绑后会自动选择启用来源：刚配置好的来源在另一来源未就绪（或当前来源不可用）时启用；
被移除的来源若正启用则切到另一来源（若其就绪）；其余情况保持用户的选择。

### `GET /api/models`

```json
{"ok": true, "models": [{"slot": "video", "path": "/abs/dir" | null, "name": "dir", "exists": true}]}
```

### 1b. 语言模型（提示词优化 / 全链路编排）

语言模型供提示词优化与故事成片全链路编排共用，有两种来源（`workbench.json` 的 `llm.source`，二选一）：

- `remote`：`llm.{base_url, api_key, model}`，按 OpenAI `/chat/completions` 协议调用
  （兼容 DeepSeek、DashScope 兼容模式、Moonshot、智谱、OpenAI 及本地 Ollama / LM Studio）；
- `local`：`paths.llm_model_dir` 指向的 transformers 格式模型目录，首次调用时加载到空闲显存最大的 GPU（无 GPU 则 CPU），进程内常驻复用。

`GET /api/config` 与所有绑定响应中的 `llm.api_key` 均脱敏（`***` + 末 4 位）。

#### `POST /api/llm/source`

请求体 `{"source": "local" | "remote"}`，切换启用的来源；所选来源未就绪（本地未绑定 / 在线未配置）→ 400。

#### `POST /api/llm/test`

- `{"engine": "local"}`：加载已绑定的本地模型并发送一条极短消息（首次加载需数秒到数分钟，取决于模型大小）；未绑定 → 400。
- 否则测试在线接口：请求体可为空或携带表单值 `{base_url?, model?, api_key?}`（空值 / 脱敏密钥回落到已存配置）。

```json
{"ok": true, "reply": "OK", "model": "qwen-plus", "latency_ms": 812}
```

未填接口地址 / 模型名 → 400；连接失败、鉴权失败（401/403）、404、429、空回复、本地模型加载失败 → 502 `{"detail": "..."}`。

#### `POST /api/llm/models`

请求体可为空或携带表单值 `{base_url?, api_key?}`（空值 / 脱敏密钥回落到已存配置；只需接口地址，模型名无关）。
请求 OpenAI 兼容的 `GET {base_url}/models`，返回排序去重后的模型 id 列表，供设置页「模型名」输入框内嵌的「获取」按钮使用：

```json
{"ok": true, "models": ["deepseek-chat", "deepseek-reasoner"]}
```

未填接口地址 → 400；连接失败、鉴权失败、404（接口不提供模型列表）、非 JSON、空列表 → 502 `{"detail": "..."}`。

#### `POST /api/llm/optimize`

请求体：

```json
{"prompt": "<原始提示词>", "capability": "image|video|music", "feedback": "<修改意见，可选>", "previous": "<上一版优化结果，可选>"}
```

`previous` 与 `feedback` 同时出现时按修改意见重优化；只给 `previous` 则换一种组织方式重写。
模型输出会自动去掉代码围栏、「优化后：」标签与整段包裹的引号。

```json
{"ok": true, "prompt": "<优化后的提示词>", "model": "qwen-plus", "latency_ms": 1830}
```

使用当前启用的来源（`llm.source`）优化；该来源未就绪 / 提示词为空 / 超过 `MAX_PROMPT_CHARS` / `capability` 非法 → 400；接口错误或本地推理失败 → 502。

## 2. 音乐生成

### `POST /api/music/generate`

请求体：

| 字段 | 类型 | 说明 |
| --- | --- | --- |
| `prompt` | string | 音乐风格描述（必填） |
| `lyrics` | string? | 歌词；缺省用 prompt 兜底 |
| `duration` | number? | 时长（秒），默认 30 |
| `instrumental` | bool? | 预留字段，当前不参与 CLI 参数 |
| `seed` | int? | 随机种子 |

未配置 `music_model_dir` 或 `output_root` → 400。成功返回 **202**：

```json
{"ok": true, "job": { "id": "...", "kind": "music", ... }}
```

产物落在 `<output_root>/music/<job_id>.wav`。

### `GET /api/music/status/{job_id}`

```json
{"ok": true, "job": { ...任务对象... }}
```

任务不存在 → 404。

## 3. 统一任务

### `GET /api/jobs?limit=`

```json
{"ok": true, "items": [ { ...任务对象... } ]}
```

### `POST /api/jobs/{id}/cancel`

取消队列中 / 运行中的任务；已结束任务保持终态。返回 `{"ok": true, "job": ...}`；
未知 id → 404。

### `POST /api/jobs/{id}/retry`

按原任务元数据新建一个 `queued` 任务。返回 `{"ok": true, "job": ...}`；
未知 id → 404。

## 4. 资产回收站

回收站固定在 `<output_root>/.trash/<批次>/<slot>/<原相对路径>`，目录结构本身记录了原位置，
不依赖登记表；批次目录名即删除时间（`YYYYMMDD_HHMMSS_xxxxxx`）。

### `DELETE /api/assets`

请求体 `{"items": [{"slot": "footage|output|input", "path": "<相对该根的路径>"}]}`。
先校验全部文件再移动：任一文件不存在 → 404 且不移动任何文件；同一文件重复出现只处理一次。
文件移入 `<output_root>/.trash/<批次>/`；路径穿越 / 隐藏路径一律拒绝。

```json
{"ok": true, "moved": [{"slot": "footage", "path": "clip.mp4"}], "batch": "2026..._abcd1234"}
```

`output_root` 未配置 → 400。

### `GET /api/assets/trash`

以磁盘为准逐文件列出回收站（新 → 旧），同时清掉恢复 / 删除后遗留的空批次目录。

```json
{
  "ok": true,
  "root": "/abs/output/.trash",
  "items": [
    {"batch": "20261204_195939_c2c569", "time": "2026-12-04 19:59:39", "count": 1, "bytes": 3288520,
     "files": [{"slot": "output", "path": "video/image/a.png", "name": "a.png", "kind": "image", "size": 3288520, "mtime": 1765233579}]}
  ],
  "count": 1,
  "bytes": 3288520
}
```

`output_root` 未配置 → `{"ok": true, "root": null, "items": [], "count": 0, "bytes": 0}`。

### `POST /api/assets/restore`

- `{"batch": "<批次>"}`：恢复整批；
- `{"items": [{"batch": "...", "slot": "...", "path": "..."}]}`：恢复指定文件（单个文件缺失不影响其余文件）。

原位置已有同名文件时不覆盖，改名为 `名字 (1).ext` 保留两者，`restored_to` 给出实际落点。

```json
{"ok": true, "restored": [{"batch": "...", "slot": "footage", "path": "a.mp4", "status": "restored", "restored_to": "a (1).mp4"}],
 "missing": [], "failed": []}
```

批次 / 文件不存在 → 404；一个都没恢复成功且有失败项 → 400；两者都没传 → 400。

### `DELETE /api/assets/trash`

彻底删除（不可恢复）：`{"items": [...]}` 删指定文件（404：一个都不存在）/ `{"batch": "..."}` 删整批（404：批次不存在）/ 不传请求体 = 清空整个回收站。

```json
{"ok": true, "removed": 14, "bytes": 55064921}
```

### `GET /api/assets/trash/media/{batch}/{slot}/{path}` · `GET /api/assets/trash/thumb/{batch}/{slot}/{path}`

回收站内文件的原文件 / 缩略图（与素材库缩略图共用 `.cache/thumbs` 缓存）；批次非法 → 400，文件不存在 → 404。

### `GET /api/assets/list?slot=&path=&recursive=0|1`

逐文件列出某槽位目录（素材库 / 剪辑素材箱的文件级来源）。

| 参数 | 说明 |
| --- | --- |
| `slot` | `footage`/`output`/`input`；未知槽位或槽位未配置 → 400 |
| `path` | 相对该根的路径，可空（根目录）；穿越 / 绝对路径 → 400 |
| `recursive` | `1` 递归列出子目录全部条目；默认 `0` 仅当前层 |

隐藏条目（`.` 开头，如 `.trash` / `.cache` / `.jobs`）跳过。

```json
{
  "ok": true,
  "items": [{
    "name": "clip.mp4",
    "path": "sub/clip.mp4",
    "is_dir": false,
    "size": 123456,
    "mtime": 1735800000,
    "kind": "video|image|audio|other|dir"
  }]
}
```

目录不存在 → 404。

## 5. 图片生成（Qwen-Image-2.1 · ComfyUI）

### `POST /api/image/generate` → 202

请求体 `{prompt, ratio?, width?, height?, seed?, steps?, negative_prompt?, cfg?}`。

- 给了 `width` / `height` 即按自定义像素出图：单边自动对齐到 16 的倍数并限制在 256–2048，
  此时 `ratio` 仅作记录（如 `21:9`）。
- 未给像素时按 `ratio` 查预设表：`1:1` / `16:9` / `9:16` → 1664×1664 / 1664×928 / 928×1664。
- `seed`、`steps`（4–50，默认 25）可选。
- `negative_prompt` 可选：描述「不想要的元素」，去首尾空白后送入编码器；**留空时后端送入单个空格**（不送完全空字符串）。
- `cfg`（1–10，默认 1）可选。CFG=1 时采样器不使用负向条件，负向提示词不生效；想让它生效需 `cfg > 1`（常用 3–5）。
- 扩散模型取自设置页「能力槽位 → 图片生成 → 扩散模型」（`image_model_dir/diffusion_models/*.safetensors`），
  未选定或选定的文件不存在时回落官方默认 `qwen_image_2.1_int8_convrot.safetensors`，再回落目录中第一个文件；
  目录为空 → 400。任务 `meta` 记录 `unet` / `cfg` / `negative_prompt` 供排查。

后端按 ComfyUI 官方 `image_qwen_image_2_1_t2i` 模板组装工作流提交引擎，
任务 `kind=image`、`id=ComfyUI prompt_id`，后台轮询 history 回写状态；
完成后 `result.files` 为 `[{slot: "output", path: "video/image/Qwen_xxxxx_.png", name}]`。

- 图片模型 / 产物目录未配置 → 400；模型目录缺 diffusion_models / text_encoders / vae 任一文件 → 400 `图片模型文件缺失：…`。
- `prompt` 为空或超过 100000 字 → 400；未给像素且 `ratio` 不在预设表内 → 400 `不支持的画幅比例`；像素非正整数 → 400。
- 任务 `title` 即完整提示词（文本编码器不做截断，长提示词原样送入模型），前端按行截断展示、点击可查看全文。
- 引擎不可达 → 503；工作流校验失败 → 400（附 node_errors）；执行出错 → 任务 `failed`，`error` 为引擎异常。
- 取消：`POST /api/jobs/{id}/cancel` 会同时从 ComfyUI 队列移除并中断执行。

### `GET /api/image/models` → `{ok, current, models:[{name, size, is_default}]}`

列出图片模型目录 `diffusion_models` 下的全部 `.safetensors`（官方默认排最前）与当前使用的文件；图片模型目录未配置 → 400。

### `POST /api/image/model` → `{ok, current, config}`

请求体 `{name}`：`diffusion_models` 下的文件名；空串 = 自动选择。文件不存在 → 400。
写入 `config.image.diffusion_model`，对下一次生成生效（无需重启 ComfyUI）。

## 6. 语音合成

### `POST /api/tts/generate`

请求体：

| 字段 | 类型 | 说明 |
| --- | --- | --- |
| `text` | string | 合成文本（必填） |
| `engine` | `edge`\|`piper` | 默认 `edge`（需联网，任务运行） |
| `voice` | string? | edge 音色；缺省 `zh-CN-XiaoxiaoNeural` |
| `speed` | number? | 语速倍率（1.0 为基准） |

`output_root` 未配置 → 400；`engine=piper` 且 `piper_voice` 未配置 → 400。
成功返回 **202** `{"ok": true, "job": ...}`；产物落在 `<output_root>/tts/`
（edge → `.mp3`，piper → `.wav`）。

## 7. 媒体代理 / 缩略图

### `GET /api/media/{slot}/{path:path}`

`slot ∈ footage|output|input`，`path` 为相对该根的路径；校验穿越。
返回 `FileResponse`（支持 Range）。槽位未配置 → 400；文件不存在 → 404。

### `GET /api/media/thumb/{slot}/{path:path}`

- 视频：ffmpeg 抽第 1 秒帧（失败回退第 0 秒）；
- 图片：PIL 缩到 480px 长边；输出 JPEG。
- `output_root` 已配置时缓存到 `<output_root>/.cache/thumbs/`，未配置则直接返回不缓存。

## 8. 引擎状态

### `GET /api/engine/status`

内部探测 8188，不向前端暴露端口。

```json
{
  "ok": true,
  "comfyui": {"reachable": false, "version": null},
  "gpu": {"name": "GPU 型号", "used_mib": 1234, "total_mib": 81880}
}
```

## 9. 目录浏览器补充

### `POST /api/config/mkdir`

请求体 `{"parent": "<已存在目录的绝对路径>", "name": "<不含分隔符的子目录名>"}`。

```json
{"ok": true, "path": "/abs/new/dir"}
```

父目录不存在 / `name` 含 `/`、`\` 或为 `.`/`..` → 400。

### `GET /api/config/browse?path=&kind=&hidden=1`

新增可选参数 `hidden=1`：一并列出以 `.` 开头的条目；默认（不传或 `hidden=0`）
行为不变。其余字段口径见 [config-api.md](./config-api.md)。

---

## 既有接口（视频 / 剪辑 / 上传）

### `GET /api/recent`

产物目录最近 12 个成片：

```json
{"ok": true, "items": [{"name": "x.mp4", "time": "12-01 10:00", "url": "...", "download": "/api/download?filename=..."}]}
```

### `POST /api/upload`

`multipart/form-data`：`kind=image|video|audio`，`file` 文件。写入 `input_root`，
返回 `{"ok": true, "filename": "...", "has_audio": true|false|null}`；类型 / 格式 /
大小不符 → 400。

### `POST /api/generate`

提交 ComfyUI 文生 / 参考生视频任务。请求体（`GenReq`）：

| 字段 | 默认 | 说明 |
| --- | --- | --- |
| `mode` | `t2v` | `t2v` 文生 / `r2v` 参考生 |
| `prompt` | 必填 | 画面描述 |
| `seconds` | 5 | 5–15 |
| `quality` | `quick` | `quick` / `final` |
| `orientation` | `wide` | `wide` / `tall` |
| `images` | [] | r2v 参考图文件名 |
| `videos` | [] | r2v 参考视频 `[{name, has_audio}]` |
| `audios` | [] | 独立音频文件名 |

成功：`{"ok": true, "job_id": "<ComfyUI prompt_id>", "estimate": "..."}`；
`h3_model_dir` 未配置、模式 / 参考素材不符 → 400；连不上引擎 → 503。

### `GET /api/status/{job_id}`

轮询 ComfyUI history：`{"done": false}`；完成后
`{"done": true, "ok": true, "filename": "...", "url": "...", "download": "..."}`
或 `{"done": true, "ok": false, "message": "..."}`。

### `GET /api/download?filename=`

下载产物目录中的成片（仅取文件名，防穿越）；不存在 → 404。

### 剪辑系列

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/api/edit/folders` | 列出素材夹 `[{name, videos, indexed}]`；未配置素材目录返回 `ok:false` + `error` |
| POST | `/api/edit/start` | 请求体 `{folder, prompt, target=60, style=""}`；返回 `{"ok": true, "job_id"}`；素材/产物未配置 400，已有剪辑任务 429 |
| POST | `/api/edit/render` | 精编导出：请求体 `{edl:<edit_cli EDL json>, out_name?}`，返回 202 `{"ok": true, "job"}`；产物落 `<output_root>/edit/` |
| GET | `/api/edit/progress/{job_id}` | 读取任务 `progress.json`；不存在返回 `ok:false` |
| GET | `/api/edit/media/{job_id}/{name}` | 任务目录内成片文件（mp4）；404 |
| GET | `/api/edit/edl/{job_id}` | 读取剪辑单 `{"ok": true, "file", "edl"}`；未生成 `ok:false` |
| POST | `/api/edit/edl/{job_id}` | 保存手动剪辑单，请求体须含 `timeline`（≥2 片段）；400/404 |
| GET | `/api/edit/cover-config` | 封面设置 `{"ok": true, "cfg": {...}}` |
| POST | `/api/edit/cover-config` | 保存封面；`{enabled, mode: pick|ai, title, subtitle, platforms: [...]}` |
| GET | `/api/edit/intro-config` | 片头片尾设置 |
| POST | `/api/edit/intro-config` | 保存；`{intro_enabled, intro_title, intro_duration, outro_enabled, outro_text, outro_duration}` |
| GET | `/api/edit/fx-config` | 贴纸 / 音效配置 |
| POST | `/api/edit/fx-config` | 保存；`{stickers: "<JSON 数组文本>", sfx: "<JSON 数组文本>"}` |
| GET | `/api/edit/platforms-config` | 平台多版本导出设置 |
| POST | `/api/edit/platforms-config` | 保存；`{enabled, platforms: [...]}` |
| GET | `/api/edit/fx-defaults?style=` | 各风格贴纸 / 音效默认配方 |
| GET | `/api/edit/covers/{job_id}` | 任务封面图列表 `[{name, rel, platform}]` |
| GET | `/api/edit/cover-img/{job_id}?rel=` | 封面图片文件（防穿越）；400/404 |
| POST | `/api/edit/rerender/{job_id}` | 按手动剪辑单重渲；无 `manual.edl.json` → 400 |
| GET | `/api/edit/recent` | 最近剪辑作品列表 |
| GET | `/api/edit/cloud-config` | 云端导演配置（key 掩码回显） |
| POST | `/api/edit/cloud-config` | 保存云端配置 `{base_url, api_key, model, enabled}` |
| POST | `/api/edit/cloud-models` | 拉取云端模型列表 `{base_url, api_key, model}` |
| POST | `/api/edit/cloud-test` | 测试云端连通性 |

### `POST /api/edit/render`（精编导出）

按前端时间线序列化的 EDL 直接合成，纳入统一任务队列（`kind=edit`）。

- 请求体：`{ "edl": <EDL json>, "out_name": "cut.mp4" }`（`out_name` 可省）。
- EDL 结构与校验口径同 `editor/edit_cli.py` 的 `EDL` 模型；片段引用
  `timeline[].src` / `music[].src` 使用 `"slot:相对路径"` 形式，后端解析为磁盘
  绝对路径并校验存在；直接传绝对路径也可。
- 无转场 / 调色 / 变速 / 音频混入 / 字幕包装时走 `fast` 档（ffmpeg `-c copy`
  拼接，离线可用）；其余走 `full` 档。封面 / 片头片尾 / 平台多版本仅在 EDL
  `packaging` 中显式启用时才生成，否则跳过。
- 产物：`<output_root>/edit/<out_name>`，任务 `result.files` 为
  `{slot:"output", path, name}`。
- 校验：`output_root` 未配置 → 400；时间线为空 → 400；引用片段不存在 → 404。

## 页面路由

- `GET /`：SPA 首页（`webui/static/index.html`）；前端资源未就绪时返回 200 文本提示。
- `GET /classic`：既有内联“简易出片”页面（保留可用，内容未改）。
- `/static/*`：SPA 静态资源目录（前端构建产物）。

## 未覆盖项 / 已知限制

- **图片生成**：仅文生图（Qwen-Image-2.1），参考图编辑、背景移除等模板尚未接入。
- **AI 自动剪辑 `/api/edit/start`**：仅接收 `{folder, prompt, target, style}`，
  时间线的入出点、倍速、音量、字幕与多轨编排**不随该任务下发**；片段级精编请走
  `/api/edit/render`（按时间线 EDL 合成）。
- **精编导出包装**：EDL 的封面 AI 直出、片头片尾生成、贴纸 AI 素材、平台多版本
  依赖对应模型 / 素材；未配置或未启用时对应节点跳过，不会阻断正片合成。
- **视频生成**：依赖已绑定的 H3 模型槽位与可达的 ComfyUI 引擎；未绑定 / 连不上
  分别返回 400 / 503。
