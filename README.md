# footage-to-film

**把一批本地素材剪成成片——可复现、可审阅、可回退的 Agent 工作流。**

你给一个素材目录和一句需求，Agent 看完素材写出一份 **EDL（剪辑决策清单）**，
确定性脚本把 EDL 渲染成 mp4 并自检。同一份 EDL，在任何机器上渲染出同一支片子。

> 名字里有 footage，但**图片素材（PLOG / 截图 / 静帧）同样支持**。

---

## 它解决什么问题

用 LLM 直接"剪视频"的常见失败是：模型的判断不可复现、不可审阅、改一处要全部重跑。

这套流程的分工是：

| 层 | 谁做 | 产物 | 特点 |
|:---|:---|:---|:---|
| **决策** | Agent（读转写、抽帧看图、写理由） | `EDL.json` | 有理由、可审阅、可手改 |
| **执行** | `core/scripts/`（FFmpeg） | `mp4` | 纯函数，无随机性 |
| **验收** | `verify.py` + 客观测量脚本 | 报告 | 不通过不许交付 |
| **否决** | 七条红线（见 `SKILL.md`） | — | 不可静默放宽 |

改需求 = 改 EDL 重渲染（秒级），不需要重跑分析、不需要重掷模型的骰子。

---

## 快速开始

### 1. 装依赖

```bash
# Python 3.10+，以及：
pip install numpy

# FFmpeg：需要 `whisper` 滤镜（转写用）。Gyan 的 full build 自带。
#   https://www.gyan.dev/ffmpeg/builds/   → ffmpeg-release-full.7z
```

不用配 PATH，脚本会自己找（见下方"环境变量"）。

### 2. 自证环境

```bash
python core/scripts/capabilities.py
```

期望看到 ffmpeg 路径、硬件编码器（有则显示 `h264_nvenc` 等）、`whisper_filter: true`。
缺 whisper 滤镜也能跑，见 `docs/部署.md` 的降级方案。

### 3. 跑最小验证样例（约 1 分钟）

```bash
cd docs/sample
python ../../core/scripts/edl.py    --check edl-sample.json
python ../../core/scripts/render.py --edl edl-sample.json --out out.mp4
python ../../core/scripts/verify.py --edl edl-sample.json --video out.mp4
```

（Windows PowerShell 下把 `../../core` 写成 `..\..\core`；先设
`$env:PYTHONIOENCODING='utf-8'` 免得中文输出乱码。）

期望结尾是 `0 个错误 / 0 个警告`。
详细说明与排错见 **`docs/最小验证样例.md`**。

### 4. 用自己的素材

在 Agent 里说：

> 用 footage-to-film 剪 `D:\DCIM\DJI_001\` 里的素材。先给我看分段方案，确认后再渲染。

Agent 会按 `SKILL.md` 的阶段 0→5 走，**并在动手前把 profile、红线、版本数、时长先给你看**。

---

## 目录

```
footage-to-film/
├── SKILL.md                 ← Agent 入口：红线、流水线、失败模式
├── README.md                ← 你正在读的
├── core/
│   ├── scripts/             ← 确定性执行层，每个都能 --help
│   └── references/          ← 七册证据与方法论（按需读，不要全读）
├── profiles/
│   └── wargame-doc/         ← 纪实类模板（军事演习纪录片）
├── docs/
│   ├── 部署.md               ← 新机器怎么装起来
│   ├── 最小验证样例.md        ← 逐条解释那三步在验什么
│   └── sample/              ← 样例素材与 EDL
└── requirements.txt
```

### 脚本一览

| 脚本 | 作用 |
|:---|:---|
| `capabilities.py` | 运行时探测：ffmpeg / 编码器 / whisper 滤镜 / 字体 / 模型目录 |
| `inventory.py` | 素材清点（时长、分辨率、帧率、音轨、码率） |
| `exposure_scan.py` | 亮度扫描，判"前亮后暗""糊成一片"，用于选镜头 |
| `transcribe_funasr.py` | **中文首选**：SenseVoice + VAD + 标点，CER 7.81%，句级时间码，直接出文稿 txt |
| `transcribe.py` | 无 torch 依赖的备份：ffmpeg whisper 滤镜（多语种、可译英文） |
| `analyze_transcript.py` | **幻觉过滤** + 无语音间隔统计（红线 1） |
| `contact_sheet.py` | 全片接触表（带时间码），用于分段 |
| `frame_check.py` | 指定时间点并排抽帧，用于**核对**候选间隔 |
| `detectors.py` | scdet / silencedetect / blackdetect（**高动态素材上不可靠**，见 references） |
| `edl.py` | EDL 数据结构 + 校验 + 检视 |
| `render.py` | EDL → mp4（唯一执行入口） |
| `verify.py` | 成片自检（时长、流、响度、转场），退出码即结论；顺带抽出转场中点帧作证据 |
| `seam_ab.py` | 切点爆音 A/B 实测（红线 4 的验证工具） |
| `make_sample.py` | 生成最小验证素材（不需要任何真实素材） |

### 转写走哪条链路

中文素材**默认用 `transcribe_funasr.py`**。FunASR 官方历史评测（184 条中文长音频）：

```
SenseVoice-Small        7.81%      ← transcribe_funasr.py
Fun-ASR-Nano            8.06%
Paraformer-Large       10.18%
Whisper-large-v3       20.02%      ← transcribe.py 用的是更小的 small，还低一档
Whisper-large-v3-turbo 21.71%
```

实测 89 分钟中文讲座（11 条）：

| 链路 | 耗时 | 质量 |
|:---|:---|:---|
| `transcribe.py`（whisper-small, GPU） | 5.9 分钟 | 「死磕」→「死科」、「庸俗」→「用俗」、专名与数字大量错 |
| `transcribe.py`（whisper-small, CPU） | 约 3.2 小时 | 同上 |
| `transcribe_funasr.py`（SenseVoice, GPU） | **1.7 分钟** | 专名、书名号、数字全对，带标点，一句一行 |

`transcribe_funasr.py` 需要 `funasr` + `torch` + `modelscope`（约 2–3 GB）。
装不上就是 `transcribe.py` 的场合——它只需要 ffmpeg full build。两条链路输出的
SRT 格式一致，下游脚本通吃。

```bash
pip install funasr modelscope
pip install torch --index-url https://download.pytorch.org/whl/cpu   # 无显卡
python core/scripts/transcribe_funasr.py <素材目录> --out 转写 --txt --clean --merge-txt 全部文稿
```

模型走 ModelScope 下载，可用 `MODELSCOPE_CACHE=<大盘路径>` 指到别的盘。

---

## 环境变量

全部可选。不设则按默认顺序自动探测。

| 变量 | 用途 |
|:---|:---|
| `FOOTAGE_FFMPEG` | 指定 ffmpeg 可执行文件 |
| `FOOTAGE_FFPROBE` | 指定 ffprobe |
| `FOOTAGE_FONT` | 指定中文字体 `.ttf`/`.ttc`（渲染文字用；找不到会出方块） |
| `FOOTAGE_MODEL_DIR` | whisper `.bin` 模型目录（默认 `~/.cache/footage-to-film/models`） |
| `FOOTAGE_WORK` | 临时/工作目录 |

---

## 红线（完整版在 `SKILL.md`）

1. 先滤 Whisper 幻觉，再判断"有没有交互"。
2. 战斗段内部不切。
3. 只在句界切。
4. 每个硬切点加 30ms 音频淡化。
5. 优先换镜头，不要加调色滤镜掩盖问题。
6. 运行时探测能力，不硬编码编码器。
7. 阈值必须在自己的素材上标定。

每条都有实测证据，证据在 `core/references/`。**改红线要改证据，不能只在 prompt 里口头放宽。**

---

## 贡献

欢迎补新的片种。规则很简单：

- **`core/` 必须与片种无关。** 它只认 segment / transition / text / loudness / audio，
  不认识"战斗""复盘""简报"。任何片种专属的词都不许进 core。
- **一个片种 = 一个 `profiles/<类型>/` 目录。**
  起手只写 `PROFILE.md`，用它真剪一条片，把踩到的坑补进 `redlines.md`。
  没剪过的红线都是猜的，不要一上来写四个文件。
- **开发中的片种走 `exp/<类型>` 分支**，稳定后合进 main 并删掉该分支。
- **新增红线必须附带可复现的测量**（哪个脚本、什么参数、什么数字），
  不能只写"经验上应该……"。

### 关于 `detectors.py` 的负结果

`scdet` / `silencedetect` 在机内高动态素材上**实测不可用**：`scdet` 默认阈值 10
在这批素材上的实际分数中位数只有 0.14–0.22（P99 约 1.5–2.2），切出来全是碎点；
30 分钟素材的 `silencedetect` 只找到 1 段静音。这个负结果被保留下来，
是为了让后来者不要重走一遍。它仍然适合**低动态素材**（口播、固定机位）。

---

## 许可

MIT，见 `LICENSE`。

## 已知边界

- **字幕烧录尚未实现。** 转写 SRT 在源时间轴上，映射到成片时间轴需要
  `输出时间 = 片段offset + (t − source_start)`，这一步还没做。
- 滤镜链的复杂度上限大概是几十段；上百段的 EDL 建议分场渲染再拼接。
- `render.py` 需要 FFmpeg 有 `xfade` / `acrossfade`（4.3+ 都有）。
