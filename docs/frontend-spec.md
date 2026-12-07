# Panharmon · 前端基础规范（冻结版）

> 本规范由轨道 6B 冻结，后续创作页 / 素材库页 / 剪辑页子 Agent 必须遵循。
> 目标：单端口工作台（`127.0.0.1:8189`），零构建原生 ES Modules + CSS 设计令牌，深色主题，中文界面。

## 1. 技术约束（硬性）

- **零构建**：原生 ES Modules（`import ... from "./xxx.js"`），不引入打包器、不 `npm install`、不使用任何外链 CDN。
- **同源访问**：前端 JS 只请求同源 `/api/*`；静态资源走 `/static/*`。禁止在前端 HTML/JS/CSS 中出现 `http://`、`https://` 外链。
- **禁止端口字样**：前端资源（`webui/static/`）中不得出现 `8188`。`8189` 仅允许出现在 README / 文档，不在代码里硬编码；页面内一律用相对路径。
- **媒体统一代理**：图片 / 视频 / 音频的预览与下载一律经 `/api/media/...` 与 `/api/media/thumb/...`，不直连磁盘路径。
- **图片预览走灯箱**：`ui.lightbox`（全屏遮罩 + 滚轮 / 双指缩放 + 拖拽平移 + 全屏 API），创作页与素材库共用；视频 / 音频仍用普通模态框。
- **浏览器**：目标 Chrome / Edge 最新版；最小宽 1280，设计基准 1440×900。

## 2. 目录结构

```
webui/static/
├── index.html                 # 入口，挂载 CSS 与 main.js
├── css/
│   ├── tokens.css             # 设计令牌（颜色/圆角/动效/字号/字体/尺寸）
│   ├── base.css               # 重置与全局元素
│   ├── layout.css             # 外壳布局：侧栏 / 顶栏 / 内容区
│   └── components.css         # 通用组件样式
├── js/
│   ├── main.js                # 启动、外壳渲染、哈希路由、ctx 装配
│   ├── api.js                 # fetch 封装（统一 {ok,status,data,error}）
│   ├── strings.js             # 全站中文文案（按页面分组）
│   ├── store.js               # 配置 / 校验 / 引擎 + 事件总线
│   ├── ui.js                  # 组件辅助（h / toast / modal / guide / …）
│   ├── icons.js               # 内联 SVG 图标库
│   └── pages/
│       ├── settings.js        # 设置页（路径 / 模型 / 引擎 / 关于）
│       ├── jobs.js            # 任务页
│       ├── create.js           # 创作页（占位，后续整文件替换）
│       ├── library.js          # 素材库页：目录树 / 网格 / 回收站（配套 library.strings.js）
│       └── editor.js           # 剪辑页（占位）
└── ...
```

## 3. 设计令牌

颜色 / 圆角 / 动效 / 字号 / 字体 / 布局尺寸一律取自 `css/tokens.css`，组件与页面不得散落硬编码色值。关键令牌：

- 背景：`--bg-0:#0F1115`（应用底）、`--bg-1:#161A21`（面板）、`--bg-2:#1E242D`（卡片/输入）；`--border:#2A313C`、`--divider:#232933`。
- 文字：`--text-1:#ECEEF2`、`--text-2:#A4ADB8`、`--text-3:#6B7482`。
- 强调（唯一）：`--accent:#E8B84A`、`--accent-hover:#F2CC6B`、`--accent-ink:#1A1407`。
- 状态：`--ok:#4CC38A`、`--warn:#E8B84A`、`--danger:#E5484D`、`--info:#5BA8F5`。
- 圆角：`--r-lg:12px`、`--r-md:8px`、`--r-sm:6px`；动效：`--ease`、`--dur-1:150ms`、`--dur-2:250ms`。
- 风格：细字重大标题、充足留白、2–3 层灰阶、不堆渐变、12px 圆角、克制微动效。

## 4. 布局与路由

- 左侧导航 240px（可折叠到 64px）：品牌行（右侧为折叠 / 展开按钮）、创作 / 素材库 / 剪辑 / 任务 / 设置。
- 顶栏 56px：页面标题 + 右侧灰色页面说明（取各页模块导出的 `desc`）、引擎状态胶囊、配置完整性胶囊（点击跳设置）。页面内容区不再重复渲染标题区。
- 内容区 padding 24px。
- 哈希路由：`#/create`、`#/library`、`#/editor`、`#/jobs`、`#/settings`（支持 `?tab=paths|models|engine|about`）。

## 5. 页面模块契约

每个页面是一个 ES Module，默认导出：

```js
export default {
  id: "settings",
  mount(root, ctx) {
    // root: 内容区容器（已清空）；ctx: 见下
    // 可选返回 { destroy() }：路由离开时清理定时器 / 订阅
  },
};
```

### `ctx` 字段（main.js 装配，页面只读取）

| 字段 | 说明 |
| --- | --- |
| `ctx.api` | `api.js` 封装：`get/post/put/delete`、`qs`、`mediaUrl(slot,path)`、`thumbUrl(slot,path)` |
| `ctx.store` | 全局状态与订阅：`state`、`on(event,cb)`、`refresh()`、`validateEntry(key)`、`isConfigured(key)`、`configReady()`、`engineOnline()` |
| `ctx.ui` | 组件辅助，见第 6 节（`ui` 内亦挂 `h`、`icons`） |
| `ctx.h` | DOM 构造辅助，同 `ui.h`，页面内常用解构 |
| `ctx.icons` | 内联 SVG 图标库，`icons.svg(name, size)` |
| `ctx.strings` | 文案对象（`strings.js`），**页面文案一律从这里取** |
| `ctx.navigate(hash)` | 路由跳转，如 `navigate("/settings?tab=paths")` |
| `ctx.route` | `{ path, params }`，如 `params.tab` |

### 新增页面步骤

1. 在 `js/pages/` 新建 `xxx.js`，按上面的契约导出默认模块。
2. 在 `main.js` 的 `ROUTES` 与 `NAV` 登记路径、标题、图标。
3. 文案补到 `strings.js` 对应分组；图标缺省时在 `icons.js` 的 `PATHS` 追加。
4. 不要直接操作外壳 DOM；内容只渲染进 `root`。

## 6. 组件清单（`ctx.ui`）

| 方法 | 用途 |
| --- | --- |
| `ui.h(tag, attrs, children)` | DOM 构造辅助；`attrs` 支持 `class/text/html/style/dataset/on*`；子节点可为字符串或节点数组 |
| `ui.toast(message, type)` | 轻提示，`type` ∈ `ok` / `danger` |
| `ui.modal({title, body, actions, closable})` | 模态框；`actions: [{label, variant, onClick, closeOnClick}]`；返回 `{close, el, body}` |
| `ui.confirm({title, message, confirmLabel, cancelLabel, danger})` | 二次确认框，返回 `Promise<boolean>`；不可恢复操作（彻底删除 / 清空回收站）必须 `danger: true` 并经过它 |
| `ui.guide({message, actionLabel, onAction})` | 未配置 / 未就绪内联引导卡（琥珀色，按钮跳设置） |
| `ui.emptyState(icon, title, hint)` | 空状态占位 |
| `ui.badge(text, variant)` | 胶囊徽标，`variant` ∈ `ok/warn/danger/info` |
| `ui.dot(variant)` | 状态圆点 |
| `ui.progress(value)` | 进度条（0–100） |
| `ui.thumbnail({slot, path, name, icon})` | 媒体缩略图，加载失败回退 CSS 占位 |
| `ui.dirBrowser({kind, current, onPick})` | 目录浏览器对话框；`kind` ∈ `model/footage/output/voice` |
| `ui.icons.svg(name, size)` | 内联 SVG 字符串 |

## 7. 数据层约定

### API 封装（`api.js`）

- 所有请求返回统一结构：`{ ok, status, data, error }`。
- 400 / 404 / 500 / 网络异常都**不抛裸异常**，由页面据 `ok` 与 `error` 渲染提示。
- 查询串用 `api.qs(params)` 拼接；媒体地址用 `api.mediaUrl` / `api.thumbUrl`，不要手拼路径。

### 全局状态（`store.js`）

- `store.state`：`config`、`resolved`、`validation`、`engine`、`loaded`。
- 事件：`store.on("change", cb)` 响应配置 / 引擎变化；返回取消订阅函数。
- 启动时 `store.refresh()` 拉取配置与引擎状态；设置保存后再次 `refresh()`，顶栏胶囊与校验徽标即时更新，不重启页面。
- 校验条目结构：`{ key, configured, path, exists, writable, detail }`。

## 8. 后端接口速览（字段以后端实现为准）

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/api/config` | `{config, resolved:{key:path\|null}, validation, defaults}` |
| PUT | `/api/config` | body `{paths:{key:"绝对路径"\|""}}`；空串=解绑；返回同 GET 结构 |
| GET | `/api/config/browse?path=&kind=&hidden=1` | `{path,parent,entries:[{name,path,is_dir}],home,suggestions,error}`；`kind=voice` 额外列出 `.onnx`（文件可直接点选） |
| POST | `/api/config/mkdir` | body `{parent,name}` → `{ok,path}` |
| GET | `/api/models/slots` | `{ok, llm_source, slots:[{id,name,capability,kind,active?,bound,loaders,description,providers?,capabilities?}]}`；语言模型两种来源（`llm_local` 本地目录 / `llm` 在线接口 `kind=remote`）始终返回且排最前，`active` 标记当前启用来源；`llm_local.bound` 含 `ready` / `loaded`，`llm.bound` 为接口信息（密钥脱敏），`image.bound` 另含 `diffusion_model`（当前使用）与 `diffusion_models`（候选列表） |
| POST | `/api/models/scan` | body `{root}` → `{ok,candidates:[{kind,name,path,evidence,loader,slots}]}` |
| POST | `/api/models/bind` | body `{slot,path}`；`path` 空串=解绑。`slot="llm"` 时 body 为 `{slot,base_url,model,api_key}`（空 / `***` 密钥=保持原值）；`slot="llm_local"` 目录须含 `config.json` |
| GET | `/api/engine/status` | `{ok, comfyui:{reachable,version}, gpu:{name,used_mib,total_mib}}` |
| GET | `/api/jobs?limit=` | `{ok, items:[{id,kind,status,progress,title,created_at,finished_at,result,error,log,cancelable}]}` |
| POST | `/api/jobs/{id}/cancel` · `/retry` | → `{ok,job}` |
| GET | `/api/media/{slot}/{path}` · `/api/media/thumb/{slot}/{path}` | 媒体代理（slot ∈ `footage/output/input`） |
| GET | `/api/assets/list?slot=&path=&recursive=0\|1` | 逐文件列表 `{ok, items:[{name,path,is_dir,size,mtime,kind}]}`；素材库 / 素材箱文件级来源 |
| POST | `/api/edit/render` | body `{edl, out_name?}`；按时间线 EDL 精编导出，返回 202 `{ok,job}` |
| POST | `/api/llm/source` | body `{source:"local"\|"remote"}` → `{ok,source,config}`；所选来源未就绪 400 |
| POST | `/api/llm/test` | body `{engine:"local"}`（加载本地模型并连通测试）或 `{base_url?,model?,api_key?}`（空值回落已存配置）→ `{ok,reply,model,latency_ms}`；失败 400/502 |
| POST | `/api/llm/optimize` | body `{prompt,capability,feedback?,previous?}` → `{ok,prompt,model,latency_ms}`；使用当前启用来源；未就绪 / 空提示词 400，接口或推理错误 502 |

> 其余生成 / 素材接口（`/api/music/generate`、`/api/image/generate`、`/api/tts/generate`、`/api/edit/folders`、`/api/edit/start`、`/api/generate`、`/api/assets`、`/api/assets/trash`、`/api/assets/restore`、`/api/assets/trash/media|thumb`）见后端契约 `docs/api.md`，本规范不重复定义。

### 扩散模型切换（设置页 · 能力槽位 · 图片生成）

- 卡片在已绑定的模型目录下方显示「扩散模型」下拉：选项来自 `GET /api/models/slots` 的 `image.bound.diffusion_models`
  （`{name, size, is_default}`，官方默认带「· 官方默认」后缀并显示体积），当前值为 `image.bound.diffusion_model`。
- 切换即 `POST /api/image/model {name}`，成功后 `store.applyConfig` 并在下方回显；失败回退到原选项。

### 图片高级选项（创作页 · 图片）

- 「输出像素」下方、「开始生成」上方有「高级选项」折叠区（`.advanced` / `.section-toggle`，默认收起；任一项为非默认值时自动展开）。
- 内容：负向提示词（多行，留空即不排除任何内容）、提示词引导 CFG（1–10，默认 1）、采样步数（4–50，默认 25）。
- 填了负向提示词且 CFG ≤ 1 时显示警示「CFG 为 1 时不使用负向提示词……」。
- 提交 `/api/image/generate` 时附带 `negative_prompt` / `cfg` / `steps`；留空的负向提示词由后端补单个空格。

### 目录浏览流程

1. `GET /api/config` 拿 `resolved` 作为建议起点。
2. `browse` 逐级进目录：点条目用其 `path` 再次请求；`parent` 用于返回上级；`suggestions` 为默认/已配置路径快捷跳转。
3. 模型类字段选定目录后，可用 `POST /api/models/scan` 识别候选，再 `POST /api/models/bind` 绑定。
4. 保存走 `PUT /api/config`；相对路径会被后端 422，前端应保证传入绝对路径或空串。

## 9. 文案与命名

- 所有面向用户的中文文案集中在 `js/strings.js`，页面 / 组件不得内联硬编码业务文案。
- 路径键、槽位 id、任务 kind/status 等枚举以后端契约为准；展示名映射放在 `strings.js`。
- 图标名沿用 `icons.js` 现有集合；新增图标只追加 `PATHS` 键，不改签名。

## 10. 本地验证

- 语法：`node --check webui/static/js/**/*.js` 全部通过。
- 截图 / console：`tools/screenshot.sh <URL> <OUT_PNG> [WIDTH] [HEIGHT]`，日志落在 `<OUT_PNG>.console.log`。
- 临时验证壳只允许起在本地临时端口（如 8199），结束必须杀掉，零残留；不改 `webui/app.py`、`wb/`、`editor/`、`music/`，不动 `ComfyUI/`。

## 11. 页面专属资源与跨页约定

### 页面专属文件

- 每个页面可在 `js/pages/<page>.strings.js` 放本页专属文案（默认导出对象），在 `css/pages/<page>.css` 放本页样式；mount 时动态注入 `<link>`（带固定 id，避免重复注入）。
- 共享文案仍以 `js/strings.js` 为准；页面专属文案只放本页独有内容，不回写共享文件。
- 共享组件（`main.js / ui.js / store.js / api.js / strings.js / index.html`）默认只读；本轮集成已在共享层修正：`ui.h()` 对 `selected/checked/disabled/readonly/multiple` 等布尔属性在值为假时不输出属性，`ui.guide` 支持可选 `title`。后续若仍缺共享组件，先在页面内实现并在交付通知中列出，便于集成阶段上提。

### 跨页 localStorage 键

| 键 | 结构 | 写入方 | 读取方 |
| --- | --- | --- | --- |
| `panharmon.fav` | `string[]`，项为 `${slot}:${path}` | 创作页收藏 | 后续页面 |
| `panharmon.editor.draft` | `{ items: [{ slot, path, name, duration? }], addedAt }` | 创作页「发送到剪辑」 | 剪辑页 |

> 剪辑页约定：读取 `panharmon.editor.draft.items` 加入时间线，读取后可清空 `items`；`slot ∈ footage/output/input`。

### 模型槽位 id（`GET /api/models/slots`）

`llm_local`（本地语言模型目录，`kind="local"`，排第一）、`llm`（在线语言模型，`kind="remote"`，排第二）、
`video`（H3）、`image`（Cover）、`music`、`vision`（VLM）、`tts`（Piper 语音包）；前端按 `slot.id` 匹配，不把槽位写死在 HTML。
语言模型供提示词优化与故事成片全链路编排共用，`llm_source`（`local` / `remote`）决定启用哪一种。

### 语言模型槽位与「LLM 优化」流程

- 设置页「能力槽位」第一排是语言模型的两种来源：**本地语言模型**（通用 `slotCard`：目录绑定 + 「测试连接」+ 移除）与**在线语言模型**（可折叠表单卡）。两张卡头部右侧都有同一组 radio（`.llm-source`，`name="llm-source"`，「使用 / 使用中」）和状态徽标（使用中 / 已绑定 / 已配置 / 未绑定 / 未配置）；该来源未就绪时 radio 禁用。点选 radio 调 `POST /api/llm/source`，启用中的卡片加 `.llm-card.is-active`（琥珀描边）。绑定 / 解绑后的自动选择规则见 api.md。
- 在线语言模型卡：默认收起，与相邻本地模型卡等高（头部 + 「模型 · 接口地址」摘要 + 操作行），点击「配置 / 更换」或标题区域展开表单（服务商预设胶囊 → `base_url` / `model` / `api_key`，`grid-template-rows 0fr→1fr` 过渡），保存走 `POST /api/models/bind {slot:"llm",…}`，测试走 `POST /api/llm/test`（表单值优先，密钥留空=用已存密钥）；「模型名」输入框内嵌「获取」按钮（`.input-affix` + `.input-affix__btn`），点击调用 `POST /api/llm/models` 拉取接口的可用模型，结果以胶囊列表（`.llm-card__model-chips .badge`）显示在输入框下方，点选即回填模型名并高亮（`.is-active`），失败走 toast；保存成功后重新渲染即恢复收起态。`api_key` 永远以脱敏形式回传页面，输入框留空表示保持不变。
- 本地语言模型卡：「更换 / 添加」走目录扫描（识别含 `config.json + tokenizer_config.json + .safetensors` 的 transformers 目录），「测试连接」调 `POST /api/llm/test {engine:"local"}`（状态行提示首次加载较慢）。工作目录页新增「语言模型目录」行（`llm_model_dir`）。
- 创作页视频 / 图片 / 音乐 tab 的提示词字段：标签行右侧「LLM 优化」按钮。点击后弹窗并排展示「原始提示词（只读）」与「优化后（可编辑 textarea）」，底部操作：`重新优化`（可附「修改意见」，把当前编辑框内容作为 `previous` 一并提交）、`取消`、`仅采用，不生成`（回填提示词输入框）、`采用并生成`（回填后直接调用本 tab 的提交）。
- 语言模型未就绪（两种来源都不可用）时按钮仍可见，点击弹说明窗并提供「去配置」跳转 `#/settings?tab=models`。

### 上传

- `POST /api/upload`，`multipart/form-data`：字段 `kind ∈ image|video|audio`、`file`；落 `input_root`。
- 返回 `{ ok, filename, has_audio }`（注意字段是 `filename`，不是 `name`）。

### 素材库与回收站（`library.js`）

- **清单以磁盘为准**：素材 = `/api/assets/list` 的 footage / output / input 并集（`slot:path` 去重）；`/api/jobs` 只用来给文件补充「AI 生成」来源与生成时间，任务引用的文件若已不在磁盘上，不得再生成卡片（避免「删除后仍占格、图片不可见」）。
- `item.source` 表示文件所在目录（`footage` / `output` / `input`），`item.origin === "ai"` 表示由任务生成；来源筛选「AI 生成」按 `origin`，其余按 `source`。
- **轮询不重绘**：每 8 秒重新读取磁盘，只有清单签名（路径 + 大小 + mtime + 回收站计数）变化才重绘，并保留滚动位置与目录树展开状态。
- **回收站入口**：目录树底部「回收站」节点 + 工具栏「回收站」按钮，均带文件数徽标；面板顶部明示存放位置（`<产物目录>/.trash`）与「恢复 / 彻底删除」语义。
- 回收站按批次分组、文件级行（缩略图 / 原位置 / 大小），提供：单个「恢复」「彻底删除」、「恢复整批」「删除整批」、「全部恢复」「清空回收站」；恢复结果按 `restored / missing / failed` 汇总提示（同名冲突会改名保留）。
- 不可恢复操作（彻底删除、删除整批、清空回收站）以及批量删除必须经过 `ui.confirm({ danger: true })`。
- 回收站内文件的预览 / 缩略图走 `/api/assets/trash/media|thumb/{batch}/{slot}/{path}`，不要用 `api.mediaUrl`。
