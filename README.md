# Panharmon（万籁）

> **One studio where every muse plays in tune.**
> **百艺同台，声画和鸣。**

一套纯本地运行的内容工作台：MiniMax H3 视频生成、AI 自动剪辑、MiniMax-Music3 音乐生成。
模型权重、素材、产物与缓存均不放在项目目录内（见下文「开源说明」）。

**名字由来**：Panharmon 取自希腊语 *pan*（全部）+ *harmonia*（接合、拼合），并致敬
19 世纪第一台能独自模仿整支乐团的机器 **Panharmonicon**——把影像、声音、剪辑各路
“乐手”收进同一间工作室，各声部彼此和鸣。

## 目录结构

```
panharmon/
├── start.sh                 # 一键启动：ComfyUI 引擎（内部 8188）+ 工作室网页（8189）
├── setup.sh                 # 环境一键安装 / 更新 / 重建 / 自检
├── requirements.txt          # Python 依赖锁（diffusers 除外，由 setup.sh 从本地 PR 包安装）
├── .gitignore
├── README.md                # 本文档
│
├── config/                  # 本地配置
│   ├── extra_model_paths.yaml   # ComfyUI 额外模型目录（指向仓库外的 MiniMax-H3 权重）
│   └── workbench.example.json    # 工作台配置模板（workbench.json 为本地私有配置，不入库）
│
├── webui/                   # 多媒体工作室网页（FastAPI，端口 8189）
│   ├── app.py
│   ├── cloud_director.json / cloud_director.example.json
│   └── cover_cfg.json / fx_cfg.json / intro_cfg.json / platforms_cfg.json
│
├── editor/                  # AI 自动剪辑 CLI 及其子模块、离线音效库
│   ├── edit_cli.py
│   ├── caption_recipes.py / cover_gen.py / gen_cover_ai.py
│   ├── intro_outro_gen.py / packaging_fx.py / platform_export.py
│   ├── make_sfx_library.py
│   └── sfx_library/
│
├── music/                   # MiniMax-Music3 音乐生成
│   ├── music3_gen.py
│   ├── music3_gen.sh
│   └── diffusers-pr-dafe3733.tar.gz  # diffusers 固定 PR 版安装包
│
├── docs/                    # 模块文档
│   ├── README_H3.md
│   ├── README_MUSIC3.md
│   └── config-api.md        # 配置接口说明（并行轨道提供）
│
├── wb/                      # 工作台配置层（并行轨道提供）
├── tests/                   # 测试（并行轨道提供）
│
├── ComfyUI/                 # 视频引擎本体：上游 v0.37.0 原样拷贝（GPL-3.0，见 ComfyUI/LICENSE；模型 / 输入 / 输出 / 用户数据不入库）
├── logs/                    # 运行日志（start.sh 自动创建）
└── python-venv/             # 共用 Python 虚拟环境（不入库，由 setup.sh 创建）
```

## 安装

```bash
./setup.sh
```

脚本会在不存在 `python-venv/` 时创建虚拟环境，按 `requirements.txt` 安装依赖，
并从 `music/diffusers-pr-dafe3733.tar.gz` 安装固定 PR 版 diffusers；最后跑一遍自检。

- `./setup.sh --check`：只验证现有环境可导入、CUDA 可用，不改动任何东西。
- `./setup.sh --update` / `./setup.sh --rebuild`：升级依赖 / 重建环境。

> 全程使用 `python-venv/bin/python3`，请勿手动 `pip install` 改动环境。

## 启动

```bash
./start.sh
```

- 工作室网页（唯一入口）：http://127.0.0.1:8189 ；默认监听 `0.0.0.0`，同一局域网内可用 `http://<主机IP>:8189` 远程访问（启动时会打印该地址）。只想本机访问时运行 `PANHARMON_WEB_HOST=127.0.0.1 ./start.sh`。工作台没有登录鉴权，请仅在可信网络中开放。
- ComfyUI 引擎端口 8188 仅监听本机 127.0.0.1，由后端代理访问，**无需在浏览器打开**。

日志写在 `logs/comfyui.log`、`logs/h3page.log`。在启动窗口按 `Ctrl+C` 停止全部服务。

## 配置

工作台的模型 / 素材 / 产物路径、ComfyUI 端口与 CUDA 设备都由路径配置后端
（`wb/`）统一管理。配置文件默认为 `config/workbench.json`（本地私有，不入库）；
首次使用可复制模板：

```bash
cp config/workbench.example.json config/workbench.json
```

- **配置位置**：`config/workbench.json`；也可用环境变量
  `PANHARMON_CONFIG=/abs/path/to/workbench.json` 指向别处。
- **纯工作台口径**：首次使用必须先在设置中指定模型目录、素材目录、产物目录与
  输入目录；**未配置时相应功能不可用，项目目录内不会生成任何数据目录或文件**，
  也没有项目内默认路径可回落。以下划线开头的字段（如 `_comment`）加载时被忽略。
- **路径键**（`paths` 段）：
  - 模型 / 语音：`h3_model_dir`、`vlm_model_dir`、`image_model_dir`、
    `music_model_dir`、`piper_voice`；
  - 数据目录：`footage_root`（素材）、`output_root`（产物根目录）、
    `input_root`（ComfyUI 参考图 / 视频 / 音频与临时文件）；
  - 派生目录：`cache_root`、`jobs_root` 未单独配置时派生自 `output_root`
    （`<output_root>/.cache`、`<output_root>/.jobs`）；`output_root` 也未配置时为未配置。
- **其他键**：`comfyui.host` / `comfyui.port`（本地引擎连接信息，`start.sh` 端口
  取自 `comfyui.port`，命令行参数优先）；`gpu.cuda_visible_devices`（等价环境变量
  `CUDA_VISIBLE_DEVICES`，`start.sh` 据此导出）。
- **Web 接口流程**：网页（8189）挂载 `wb.config_api.router` 与工作室路由，提供
  配置读写、模型注册表、音乐 / 语音 / 任务 / 资产 / 媒体代理等接口。配置**每次请求
  实时读取**，`PUT` 保存后立即生效，无需重启。未配置项在 `resolved` 中为 `null`；
  配置字段见 `docs/config-api.md`，全部接口清单见 `docs/api.md`。
- **ComfyUI 模型目录**：`config/extra_model_paths.yaml` 按已配置的
  `h3_model_dir` / `image_model_dir` 生成对应段；全部未配置时只写注释模板，
  一般无需手改。

引擎侧额外模型目录见 `config/extra_model_paths.yaml`；网页内各模块参数
（封面 / 片头片尾 / 音效包装 / 平台导出 / 云端导演）保存在 `webui/` 下对应的 `*_cfg.json`。

## 工作室页面导览

- **创作（`#/create`）**：视频 / 图片 / 音乐 / 语音四个子页签，提交生成任务并在右侧结果网格预览、下载、发送到剪辑或收藏。
- **素材库（`#/library`）**：按类型与来源浏览素材目录、产物目录与 AI 产物，支持网格 / 列表、多选删除进回收站、预览与恢复。
- **剪辑（`#/editor`）**：素材箱拖片段到多轨时间线，可精编导出（按时间线 EDL 合成）或发起 AI 自动剪辑。
- **任务（`#/jobs`）**：统一队列查看各生成 / 剪辑任务的进度、结果、日志，可取消或重试。
- **设置（`#/settings`）**：管理模型槽位绑定、素材 / 产物 / 输入路径、引擎状态与关于信息，保存后即时生效。

## 开源说明

- **模型权重不入库**：H3 权重、Music3 权重、VLM 与 piper 语音包等均放在仓库外的
  本地目录，路径在工作台配置中指向；项目内不携带、也不预设这些目录。
- **素材与产物不入库、不落地**：素材、成片、剪辑产物、缓存都写到配置中指定的
  项目外目录；`.gitignore` 不再保留项目内数据目录占位条目（保留会掩盖误写入）。
- 仓库内只包含代码、配置模板与固定版本的 diffusers PR 安装包；克隆后运行 `./setup.sh` 即可复现环境。
