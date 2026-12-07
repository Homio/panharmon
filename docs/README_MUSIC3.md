# MiniMax-Music3 本地生成（家里主机 · Panharmon 目录）

MiniMax-Music3：音乐风格描述 + 歌词 → 完整歌曲（实测 44.1kHz 16bit 立体声 WAV，官方标称最长约 5 分钟）。
模型来自 ModelScope（`MiniMax/MiniMax-Music3`，全仓 89 个文件共 57,353,381,818 字节 ≈ 53.4GiB，2026-09-26 下载并逐文件核对一致）。

## 目录结构

```
<项目根>/
├── python-venv/             # 全工作台共用的 Python 虚拟环境，由 ./setup.sh 按 requirements.txt 创建（不入库）
├── music/
│   ├── music3_gen.py        # 生成 CLI
│   ├── music3_gen.sh        # 一键包装脚本
│   └── diffusers-pr-dafe3733.tar.gz  # diffusers PR 固定版（由 setup.sh 安装）
└── docs/README_MUSIC3.md    # 本文档
```

> 模型权重放在**项目外**的本地目录，路径在工作台配置 `music_model_dir` 中指定；项目目录内不预置模型目录。

## 快速使用

```bash
cd /path/to/panharmon

# 1) 写歌词（[Verse]/[Chorus] 等标签独占一行）
cat > my_lyrics.txt <<'EOF'
[Verse]
晨光穿过松林的缝隙
安静的街道只属于你
[Chorus]
世界轻轻地开始呼吸
EOF

# 2) 生成 30 秒
./music/music3_gen.sh my_lyrics.txt \
  "Genre: acoustic pop. BPM: 96. Warm and intimate. Vocals: soft female lead. Arrangement: fingerpicked guitar and soft piano." \
  outputs/my_song.wav 30 7
```

直接调 Python CLI 可用全部参数：

```bash
python-venv/bin/python3 music/music3_gen.py --lyrics my_lyrics.txt \
  --prompt "风格描述" --out outputs/my_song.wav --duration 60 --seed 7
```

## 参数说明

| 参数 | 说明 | 默认 |
|---|---|---|
| `--lyrics` | 歌词文件，`[Verse]/[Chorus]/[Bridge]` 等标签独占一行 | 必填 |
| `--prompt` | 音乐风格描述；传 `@文件路径` 可从文件读 | 必填 |
| `--out` | 输出 WAV 路径 | 必填 |
| `--duration` | 目标时长秒（建议 20~300） | 30 |
| `--seed` | 随机种子 | 7 |
| `--model-dir` | 模型目录；缺省取配置 `music_model_dir` | 未配置时报错 |
| `--low-vram` | 开 CPU offload（<24GB 显存时用，明显变慢） | 关 |

本机 RTX PRO 6000（96GB）全精度直接跑，**不需要** `--low-vram`。

## 实测性能（2026-09-26 冒烟）

- 模型加载：约 15 秒（BF16 全量常驻显存，与 yuhuang-backend 的 3.7GB 共存无压力）
- 生成 30 秒歌曲：约 25 秒（flow matching 210 步）
- 产物校验：30.02s、44100Hz、立体声、PCM_16、peak 0.99 / rms 0.118（正常动态，非静音）

## 环境要点（重装时看这里）

- 环境：**与 ComfyUI / AI 剪辑共用 `python-venv`**（2026-12-02 合并，原独立 `venv/` 已删除），由 `./setup.sh` 创建、`./setup.sh --update` 统一升级、`./setup.sh --rebuild` 重建。ComfyUI 不依赖 diffusers，两边 torch / transformers / accelerate 版本本就一致，合并零冲突。Music3 额外依赖 soundfile + diffusers（官方 PR 分支 `huggingface/diffusers@dafe3733`，即 PR #14456 合并前的版本）：`diffusers` **不在 requirements.txt 里**，`setup.sh` 会固定从仓库内的 `music/diffusers-pr-dafe3733.tar.gz` 安装，`--update` 时也会跳过它并强制重装 PR 版——千万别手动 `pip install -U diffusers`，会把 `ModularPipeline` 升没
- **主机直连 PyPI 官方源与 huggingface.co 均不可用**：pip 一律走 `--index-url https://mirrors.aliyun.com/pypi/simple/`；HF 侧只保留 `HF_HUB_OFFLINE=1 / TRANSFORMERS_OFFLINE=1`，模型目录直接指向配置中选择的本地权重目录（`music_model_dir`），不再需要 `hf_home/` 软链缓存树
- 脚本内加载流程：`ModularPipeline.from_pretrained(本地目录, local_files_only=True)`；组件 spec 默认指向 HF 仓库名，加载后被改写为本地绝对目录，再 `load_components(..., local_files_only=True)`——全程本地解析，不触网
- 推理必须 CUDA

## 冒烟验证

`outputs/smoke_test.wav` —— 2026-09-26 首次真实生成（歌词见 `smoke_lyrics.txt`，seed=7，duration=30）。
