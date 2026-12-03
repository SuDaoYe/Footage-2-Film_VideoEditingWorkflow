---
name: footage-to-film
description: 把一批本地素材（视频 / 图片）剪成成片的可复现工作流。适用于"给我把这批素材剪一条片""从 PLOG 照片出一支视频""采访口播精剪""多机位纪实剪辑""按意群/句子把长素材剪短"这类请求。它把剪辑拆成三层——Agent 只做决策（写 EDL），脚本只做执行（FFmpeg 渲染），红线只做否决（不设任何可调松的默认值）。当用户提供本地视频/图片素材目录并要求剪辑、精剪、出片、去废段、批量出多个版本时使用。也适用于询问"自动化剪辑怎么落地""EDL 怎么设计""素材怎么筛选"等问题。
---

# footage-to-film · 本地素材 → 成片

> 虽然名字里有 footage，**图片素材（PLOG / 截图 / 静帧）同样支持**——见 `core/references/06-图片与静帧.md`。

你（Agent）是**剪辑决策者**，不是 ffmpeg 命令生成器。
你的唯一产物是 **EDL（Edit Decision List）文件**。渲染脚本是 EDL 的纯函数：
同一份 EDL 在任何机器上渲染出同一支片子。

```
素材目录 ──(Agent 看/听/读)──> EDL.json ──(确定性脚本)──> mp4 ──(脚本自检)──> 报告
             ↑ 决策层                ↑ 事实层         ↑ 执行层        ↑ 验收层
```

**这条线的意义**：把"AI 觉得该剪哪儿"变成一份**可审阅、可重放、可回退**的契约文件。
用户不满意，改 EDL 重渲染，不需要重跑一遍分析，也不需要重跑一遍模型的随机判断。

---

## 一、动手前必须先展示给用户（硬性要求）

**在写任何 EDL 之前**，用一段话把下面五件事说清楚，等用户确认：

1. **选了哪个 profile**（如 `profiles/wargame-doc/`），它决定了后续所有默认值。
2. **哪些红线适用于这次**（逐条列名字，不要只说"会遵守红线"）。
3. **出几个版本、各多长**（例如：战斗完整版约 4 分半 + 全流程完整版约 11 分）。
4. **打算去掉什么、保留什么**，各举 1–2 个具体时间点作为例子。
5. **哪些地方你不确定、保守保留了**（`kept_unsure` 会写进 EDL）。

不要跳过这一步。本工作流最大的失败模式不是剪错，而是**剪得符合规则但不符合用户意图**——
用户看着成片说"这 40 分钟架枪为什么要留着"，而你是照着自己写的红线留的。

---

## 二、七条红线

这些是**否决项**：违反的 EDL 不允许渲染。每条都有实测证据，证据在 `core/references/`。

| # | 红线 | 为什么（一句话证据） |
|:--|:---|:---|
| 1 | **先滤 Whisper 幻觉，再判断"有没有交互"** | 战场素材幻觉率 38%，幻觉会填满真实静音段，导致"无交互时段"完全测不出 |
| 2 | **战斗段内部不切**（战斗段 = 一整个 segment，不加内部切点） | 转写里 ≥3s 静音共 16 段，抽帧核对**全部有真实动作**（持枪/贴墙/移动）——"没说话" ≠ "没交互" |
| 3 | **只在句界切** | 拦腰切断人声是观感上最刺耳的错误，且无法用淡化补救 |
| 4 | **每个硬切点加 30ms 音频淡化** | 实测把切点边界跳变从 1652 降到 31（−98.1%）；没有淡化的硬切必爆音 |
| 5 | **优先换镜头，不要加调色滤镜掩盖问题** | 素材前亮后暗是渲染事故的常见来源；需要提亮说明该换段素材，而不是给全局挂 curve |
| 6 | **运行时探测能力，不硬编码编码器** | `h264_nvenc` / `whisper` filter 在别的机器上可能不存在；探测失败要降级而不是报错退出 |
| 7 | **阈值必须在自己的素材上标定** | `scdet` 默认阈值 10 在机内高动态素材上完全失效（实测中位数 0.14–0.22）；照抄默认参数 = 得到垃圾 |

红线 1–4 是**成片正确性**；5–7 是**工作流可移植性**。改红线要改 `core/references/` 里的证据，
不能只在 prompt 里口头放宽——口头放宽下次就忘了。

---

## 三、标准流水线

每一步都有对应脚本，都在 `core/scripts/`。所有脚本支持 `--help`。

### 阶段 0 · 环境自证（新机器上只做一次）

```bash
python core/scripts/capabilities.py            # 人读的报告
python core/scripts/capabilities.py --json     # 机读
```

确认三件事：ffmpeg 在哪、有没有硬件编码器、有没有 `whisper` 滤镜。
缺 whisper 滤镜就降级到外挂 whisper.cpp（见 `docs/部署.md`）。

### 阶段 1 · 事实采集（只跑一次，结果落盘复用）

```bash
python core/scripts/inventory.py <素材目录> --out 转写/inventory.json
python core/scripts/exposure_scan.py <素材目录> --interval 8 --out 转写/exposure.json
python core/scripts/transcribe_funasr.py <素材目录> --out 转写/ --txt --clean   # 中文首选
python core/scripts/analyze_transcript.py --dir 转写/ --durations "0308=1151.0,0310=220.8"
```

- `inventory` = 每条的时长/分辨率/帧率/音轨/码率。
- `exposure_scan` = 每条画面的亮度曲线（判"前亮后暗"这类事故）。单次解码走完，很快。
- **转写有两条链路，中文默认用 `transcribe_funasr.py`**（SenseVoice，CER 7.81%）。
  装不上 torch 时才退回 `transcribe.py`（ffmpeg whisper 滤镜，只依赖 ffmpeg）。
  两条都输出 `<tag>.srt`，下游通吃；选型依据见 `core/references/02`。
- **`analyze_transcript` = 幻觉过滤 + 无语音间隔统计**。这是红线 1 的执行者，别跳过。
  它输出的间隔只是**候选**，必须过阶段 2 才能当"无交互"剪掉。

> Windows PowerShell 提示：带前导零的列表要加引号写 `--tags "0307,0308"`，
> 否则 PowerShell 会把它当整数数组、把 `0307` 变成 `307`。

### 阶段 2 · 看图（不可跳过）

数字和转写都不足以判断"这里有没有交互"。**必须真的看图**：

```bash
python core/scripts/contact_sheet.py <某条素材> --out 转写/ --frames 48 --cols 6
python core/scripts/frame_check.py <某条素材> 78,97,132,144 --out 转写/check-0308.jpg --json
```

- `contact_sheet` 给全片概览（输出到目录，每条约一张），用来分段。
- `frame_check` 给指定时间点的并排大图（输出单张 jpg），用来**核对**转写指向的候选间隔里
  到底有没有人。这是红线 2 的证据来源：EDL 的 `reason` 里必须写清"我在 78s 抽帧看到 X"。

### 阶段 3 · 写 EDL（唯一的决策产物）

从 `profiles/<类型>/edl-skeleton.json` 起手，逐段填。
**每个 segment 和每个 cut 都必须写 `reason`**——不是给你自己看的，是给用户复核的。
理由写不出来的段，说明你还没想清楚，回去抽帧。

```bash
python core/scripts/edl.py --check <你的EDL.json>        # 校验时间轴/素材存在性/文本越界
python core/scripts/edl.py --check <你的EDL.json> --json  # 机读，便于 Agent 判断
```

### 阶段 4 · 渲染

```bash
python core/scripts/render.py --edl <你的EDL.json> --out 成片/xxx.mp4
python core/scripts/render.py --edl <你的EDL.json> --out 成片/xxx.mp4 --quality high
```

### 阶段 5 · 自检（不通过不许交付）

```bash
python core/scripts/verify.py --edl <你的EDL.json> --video 成片/xxx.mp4
```

必须 **0 errors**（脚本退出码非 0 即表示有 error）。有 warnings 要看是什么：
响度警告可以接受（说明素材波峰因数太高），转场异常/时长偏差**不可以**接受。

`verify.py` 会顺手在成片同目录的 `_selfcheck/` 下抽出**每个转场中点那一帧**
（`cut_<段号>_<时间>.png`）。这是转场确实生效的物证——
自检报告说"转场中点正常（YAVG=147.0）"时，那张图就是它的依据。
交付时把这几张图一起给用户，比说"我检查过了"有用得多。

### 阶段 6 · 可选：接缝客观测量

```bash
python core/scripts/seam_ab.py --edl <EDL> --a 成片/有淡化.mp4 --b 成片/无淡化.mp4
```

用来看红线 4 到底生效没有。判据是**切点边界跳变**，不是窗口最大跳变
（后者由原声自然瞬态主导，跟接缝无关）。

---

## 四、Profile 机制

**一个片种 = 一个 `profiles/<类型>/` 目录。** core 不知道"战斗""复盘"是什么，
它只知道 segment / transition / text / loudness。

```
profiles/wargame-doc/
├── PROFILE.md          # 这个片种的判据、场景划分、默认参数
├── redlines.md         # 本片种特有的红线（在七条之上叠加）
├── presets.json        # 画布/帧率/响度/编码档位的默认值
└── edl-skeleton.json   # 起手模板
```

给一个新片种写 profile 时：**先只写 PROFILE.md，用它剪一条片，把踩到的坑补进 redlines.md**。
不要一上来写四个文件——没剪过的红线都是猜的。

---

## 五、常见失败模式

| 症状 | 真实原因 | 处置 |
|:---|:---|:---|
| `No option name near 'C:\...'` | 滤镜参数里出现了盘符冒号 | 切 cwd 到模型目录 + 用相对文件名 |
| `First input link main timebase (1/1000000) do not match (1/25)` | **concat 会把时基重置成 AVTB** | 每个片段链末尾加 `settb=AVTB` |
| `... frame rate (25/1) do not match (1/1)` | 静态图分支漏了帧率归一 | 该分支补 `fps={fps}` |
| 图片/文字出现方块 | 没找到中文字体 | 设 `FOOTAGE_FONT` 指向一个 .ttf |
| 成片比预期长 ΣT 秒 | 转场用了 xfade 但音频用了 concat | 音频侧必须用 `acrossfade=d=T` |
| 转写里"无交互时段"测不出来 | Whisper 幻觉填满了静音 | 红线 1：先过 `analyze_transcript.py` |
| 场景检测切出一堆碎点 | `scdet` 用了默认阈值 | 红线 7：先在素材上标定阈值 |
| 响度永远达不到 target | 素材高波峰因数 + TP 上限 | 放宽 `target_tp`，不要硬压 |

---

## 六、目录

```
footage-to-film/
├── SKILL.md                     ← 你正在读的
├── README.md                    ← 给部署者看的
├── core/
│   ├── scripts/                 ← 确定性执行层（全都能 --help）
│   └── references/              ← 七册证据与方法论
├── profiles/
│   └── wargame-doc/             ← 纪实类（军事演习纪录片）模板
└── docs/
    ├── 部署.md                   ← 新机器怎么装起来
    ├── 最小验证样例.md            ← 5 分钟自证链路是通的
    └── sample/                  ← 样例素材与 EDL
```

## 七、参考文献索引

动手写 EDL 前按需读，不要全读。

| 卷 | 什么时候读 |
|:---|:---|
| `core/references/01-EDL与渲染契约.md` | 第一次写 EDL；要加新字段/新转场类型 |
| `core/references/02-转写与幻觉过滤.md` | 有口播/对讲；转写结果看着不对劲 |
| `core/references/03-抽帧与画面核实.md` | 要判断"这里有没有交互"；转写和直觉冲突 |
| `core/references/04-分段与场景判定.md` | 素材很长，要先切简报/正文/收尾 |
| `core/references/05-音频与响度.md` | 响度不达标；有爆音；素材削顶 |
| `core/references/06-图片与静帧.md` | PLOG / 截图 / 静帧要进时间线 |
| `core/references/07-批量出片与版本管理.md` | 一批素材要出多个版本；要复现三个月前的成片 |
