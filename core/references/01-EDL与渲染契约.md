# 01 · EDL 与渲染契约

> 读这册的时机：第一次写 EDL；想加新字段或新转场类型。

## 为什么要有 EDL

把剪辑拆成"决策"和"执行"两半，中间用一份**文件**接上。这不是为了好看，
是为了修掉三个具体毛病：

| 毛病 | 没有 EDL 时 | 有 EDL 时 |
|:---|:---|:---|
| 不可复现 | 同一句话问两次，模型剪出两个版本 | 文件在，渲染结果唯一 |
| 不可审阅 | 用户只能看成品说"不对"，说不出哪里不对 | 逐段读 `reason`，指出第 3 段 |
| 改一处全重跑 | 改 2 秒要重新分析 30 分钟素材 | 改数值，重渲染，秒级 |

所以 EDL 的设计目标是**给人和 Agent 读**，不是给机器优化。
字段宁多勿少，理由必须写。

## 结构

```jsonc
{
  "version": "1.0",
  "meta": {
    "title": "序号1 · 战斗完整版",
    "reason": "用户要求：战斗尽可能完整、纪录片式，只去掉无交互的长等待",
    "canvas": { "width": 1920, "height": 1080 },
    "fps": 25,
    "loudness": { "target_i": -16.0, "target_tp": -1.0, "target_lra": 11.0 },
    "loudness_note": "机内音频削顶，两遍法 loudnorm；TP 设 -1.0 因高波峰因数素材在 -1.5 会被真峰值卡住"
  },

  "assets": {
    "fight": { "path": "D:/DCIM/DJI_001/DJI_20261006210421_0308_D.MP4", "type": "video" },
    "still": { "path": "插图/地图.png", "type": "image" }
  },

  "segments": [
    { "asset": "fight", "source_start": 72.0, "duration": 248.0,
      "reason": "对抗全程，一整段不切（1:12–5:20）" },
    { "asset": "still", "duration": 4.0,
      "transition_in": { "type": "fade", "duration": 0.5 },
      "reason": "地图卡，标位置。off 应为 248.0 − 0.5 = 247.5" }
  ],

  "texts": [
    { "text": "2026.10.06 · 序号1", "start": 0.6, "duration": 3.8,
      "reason": "片头时间条", "size": 44, "y": "0.86",
      "stroke": 4, "stroke_color": "black@0.7", "fade": 0.4 }
  ],

  "audio": [
    { "asset": "bgm", "gain_db": -18, "fade_in": 1.0, "fade_out": 1.5,
      "reason": "垫底，不抢原声" }
  ],

  "cut_log": [
    { "asset": "fight", "from": 0.0, "to": 72.0, "why": "片头集结区，非对抗" }
  ],

  "kept_unsure": [
    { "from": 78.0, "to": 97.0, "why": "抽帧为胶合板墙近景/暗部，无人物。疑似废段但证据不足，保守保留" }
  ]
}
```

### 字段语义（容易搞错的地方）

| 字段 | 语义 | 坑 |
|:---|:---|:---|
| `source_start` | 在**源素材**里的起点（秒） | 图片素材忽略此字段 |
| `duration` | 这一段的**输出时长** | 不是 `source_end` |
| `transition_in.duration` | 与前一段的**重叠**时长 | 重叠！总时长 = Σduration − Σtransition |
| `_xfade_offset` | 计算出来的，不要手写 | 见下 |
| `texts[].y` | 0=顶 1=底，**字符串** | 传数字会静默失效 |
| `segments[].audio_fade` | 切点淡化秒数，默认 0.03 | 红线 4；设 0 只用于做 A/B 对照 |
| `segments[].speed` | 变速倍率，默认 1.0 | 会连带改变需要的源素材长度（校验按 `source_start + duration*speed`） |
| `segments[].volume` | 片段自身音量倍率，默认 1.0 | 范围 [0, 4]，超范围校验会拦 |
| `segments[].source_audio` | 是否携带素材原声，默认 true | 设为 false 用于静音段 |
| `segments[].grade` | 片段级调色 | 红线 5：优先换镜头，不要靠它救画面 |
| `segments[].kenburns` | 运镜，**只能用于 image 素材** | 字段是 `mode`/`amount`/`pan`，见 06 册 |
| `reason` / `why` | 决策依据 | 写不出来就去抽帧 |
| `kept_unsure` | 你**没剪**但心里没底的地方 | 这是给用户的复核入口，别省 |

## 硬切点与转场的区别

- **硬切**（后一段没有 `transition_in`）：直接切。**必须在切点加 30ms 音频淡化**，
  否则两侧采样值差多少就"啪"多响。实测 1652 → 31（−98.1%）。
- **转场**（有 `transition_in`）：视频用 `xfade`，音频必须用 `acrossfade=d=同一个时长`。
  用 `concat` 接会导成片比预期长 ΣT 秒。

## 转场 offset 的累计算式

`xfade` 的 `offset` 是**相对于已拼接部分的长度**，而转场让两段重叠 T 秒。
所以正确算式是：

```
让 L = 已经拼好的长度
offset = L − T          （有转场）
新的 L = L + duration − T
```

例（最小样例，5s + 6s + 5s，两个 0.5s 转场）：

```
seg0: L=0            → L=5
seg1: offset = 5−0.5 = 4.5    → L = 5+6−0.5 = 10.5
seg2: offset = 10.5−0.5 = 10.0 → L = 10.5+5−0.5 = 15.0   ✅ 与期望一致
```

`edl.py` 会自动算好写进 `_xfade_offset`，`edl.py --check` 会打印出来。**不要手算。**

## 时间基与帧率（这里踩过最久的坑）

两个**看起来像参数写错、实际是 FFmpeg 语义**的错误：

### 1. `First input link main timebase (1/1000000) do not match ... (1/25)`

第一反应是"`-ss` 取值精度不一致"，错的。
真因是 **`concat` 会把输出时基重置成 AVTB（1/1000000）**。
第一次尝试在片段链上写 `settb=1/{fps}` 也没用，因为 concat 之后又变回去了。

**正确做法**：在每个片段链的末尾统一 `settb=AVTB`。

### 2. `First input link main frame rate (25/1) do not match ... (1/1)`

真因是**静态图分支漏了帧率归一**。视频段有帧率概念，一张图没有，
`xfade` 拒绝两个帧率不同的输入。

**正确做法**：图片分支在滤镜链末尾补 `fps={fps}`。
（Ken Burns 分支因为 `zoompan` 自带帧率而侥幸不出问题，所以这个 bug
只在"没有 Ken Burns 的静帧"路径上暴露——**只有最小样例能稳定复现它**。）

> 教训：这两个 bug 都不是靠读代码找出来的，是靠**最小的、能一次跑完的样例**找出来的。
> 所以 `docs/sample/` 必须一直可跑。

## 加新转场类型时

1. 确认目标 FFmpeg 版本的 `xfade` 支持它：`ffmpeg -h filter=xfade`。
2. 在 `edl.py` 的转场白名单里加上。
3. **在 `docs/sample/edl-sample.json` 里加一段用它**，跑通渲染 + 自检。
4. 如果这个转场有特殊音频语义（如 `acrossfade` 的曲线），在 `render.py` 里显式处理。

不要只改白名单就完事——没进最小样例的转场类型等于没验证。
