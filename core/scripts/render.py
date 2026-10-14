#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
EDL -> 成片 渲染器。

设计为**纯函数**：render(EDL) -> mp4。撤销 = 改 JSON 重渲染，天然可复现。

分两遍，而不是一遍塞进 filter_complex —— 这是刻意的：
    第 1 遍：只渲染视频（转场 + 中文文字）
    第 2 遍：视频流直接 copy，只挂音频（BGM 增益/淡入淡出/loudnorm）

理由来自调研中的实测教训：**loudnorm 内联进同时处理视频的 filter_complex 会改变音频
时长与时间戳，导致音画不同步**。分成两遍后视频是 stream copy，音频滤镜再重也影响不到画面。
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from capabilities import Capabilities, ff_filter_path, find_cjk_font, find_ffmpeg, probe          # noqa: E402
from edl import EDL, EDLError                          # noqa: E402

# ---------------------------------------------------------------- 中文字体
_FONT_CANDIDATES = ["msyh.ttc", "msyhbd.ttc", "simhei.ttf", "simkai.ttf",
                    "Deng.ttf", "simsun.ttc"]


def find_cjk_font() -> str:
    """找一个可用的中文字体。drawtext 不指定 fontfile 会画不出中文方块。"""
    windir = os.environ.get("WINDIR", r"C:\Windows")
    for f in _FONT_CANDIDATES:
        p = Path(windir) / "Fonts" / f
        if p.exists():
            return str(p)
    raise FileNotFoundError("找不到中文字体，drawtext 无法渲染中文")


def _ff_path(p: str) -> str:
    """把 Windows 路径转成 ffmpeg 滤镜里能用的形式：反斜杠→斜杠，转义冒号。"""
    return p.replace("\\", "/").replace(":", "\\:")


def _esc_text(s: str) -> str:
    """转义 drawtext 的 text 值。

    需要处理的字符（顺序重要）：反斜杠 -> 单引号 -> 冒号 -> 百分号。
    漏掉任何一个都会让 ffmpeg 报 'Unable to parse option value' 且提示极难懂。
    """
    s = s.replace("\\", "\\\\")
    s = s.replace("'", "\\'")
    s = s.replace(":", "\\:")
    s = s.replace("%", "\\%")
    return s


def _axis_expr(v: str, axis: str, size: int) -> str:
    """把 x/y 参数转成 drawtext 表达式。
    'center' 或 0~1 的归一化值。"""
    if v == "center":
        return f"(w-text_w)/2" if axis == "x" else "(h-text_h)/2"
    try:
        f = float(v)
    except ValueError:
        return v                       # 允许直接写表达式
    if axis == "x":
        return f"(w-text_w)*{f}"
    return f"(h-text_h)*{f}"


# ---------------------------------------------------------------- 片段滤镜
def _kenburns_expr(kb, frames: int, out_w: int, out_h: int) -> tuple[str, str, str]:
    """生成 zoompan 的 z/x/y 表达式。

    注意 zoompan 的抖动问题：它按整数像素裁切，直接在目标分辨率上缩放会出现
    台阶感。所以调用方会先把输入放大 2 倍再交给 zoompan，由 s= 参数缩回目标尺寸。
    """
    mode = kb.mode or "zoom_in"
    amt = max(0.0, float(kb.amount))
    pan = max(0.0, min(1.0, float(kb.pan)))
    N = max(1, frames)

    # 中心锚点（静止不平移时用）
    cx = "iw/2-(iw/zoom/2)"
    cy = "ih/2-(ih/zoom/2)"

    if mode == "none":
        return "1.0", cx, cy

    if mode == "zoom_in":
        return f"1+{amt}*on/{N}", cx, cy
    if mode == "zoom_out":
        return f"{1 + amt}-{amt}*on/{N}", cx, cy

    # 平移：zoom 固定，裁切窗口移动。p 从 0 线性走到 pan
    z = f"{1 + amt * 0.5}"
    p = f"({pan}*on/{N})"
    if mode == "pan_right":
        return z, f"(iw-iw/zoom)*({p})", cy
    if mode == "pan_left":
        return z, f"(iw-iw/zoom)*(1-({p}))", cy
    if mode == "pan_down":
        return z, cx, f"(ih-ih/zoom)*({p})"
    if mode == "pan_up":
        return z, cx, f"(ih-ih/zoom)*(1-({p}))"
    if mode == "zoom_in_pan_right":
        return f"1+{amt}*on/{N}", f"(iw-iw/zoom)*({p})", cy
    if mode == "zoom_out_pan_left":
        return f"{1 + amt}-{amt}*on/{N}", f"(iw-iw/zoom)*(1-({p}))", cy

    return f"1+{amt}*on/{N}", cx, cy


def seg_filter(seg, edl: EDL) -> str:
    """构造单个片段的滤镜链，输出**严格等于 seg.duration 时长**的流。

    末尾的 trim + setpts 是刻意的保险：无论前面生成多少帧，这里强制裁到目标时长。
    转场 offset 的数学全部依赖每段时长精确，所以这一步不能省。
    """
    W, H = edl.canvas
    fps = edl.fps
    d = seg.duration
    frames = max(1, int(round(d * fps)))

    parts: list[str] = []

    if seg._asset_type == "image":
        # 先放大 2 倍再交给 zoompan，抑制整数裁切造成的抖动
        parts.append(f"scale={W*2}:{H*2}:force_original_aspect_ratio=increase")
        parts.append(f"crop={W*2}:{H*2}")
        if seg.kenburns:
            z, x, y = _kenburns_expr(seg.kenburns, frames, W, H)
            parts.append(f"zoompan=z='{z}':x='{x}':y='{y}':d={frames}:s={W}x{H}:fps={fps}")
        else:
            parts.append(f"scale={W}:{H}")
            # ★ 必须补 fps 归一化。图片输入是 `-framerate 1`，
            #   有 Ken Burns 时 zoompan 的 fps= 顺带统一了帧率，
            #   **没有 Ken Burns 的静态图就漏了**，xfade 会拒绝：
            #     "First input link main frame rate (25/1) do not match
            #      the corresponding second input link xfade frame rate (1/1)"
            #   实验一（PLOG 全用运镜）与 wargame（全视频段）都恰好绕过了这条路径，
            #   只有「无运镜的静态图」才触发。最小验证样例正是这个组合。
            parts.append(f"fps={fps}")
    else:
        # 视频：先统一几何，再处理变速，最后统一帧率
        parts.append(f"scale={W}:{H}:force_original_aspect_ratio=increase")
        parts.append(f"crop={W}:{H}")
        if abs(seg.speed - 1.0) > 1e-6:
            parts.append(f"setpts=PTS/{seg.speed}")
        parts.append(f"fps={fps}")

    # 片段级调色。放在几何归一之后、格式转换之前，作用于最终分辨率。
    if seg.grade and not seg.grade.is_identity:
        g = seg.grade
        parts.append(f"eq=brightness={g.brightness}:contrast={g.contrast}"
                     f":saturation={g.saturation}:gamma={g.gamma}")

    parts.append("setsar=1")
    parts.append("format=yuv420p")
    # ★ 时基必须统一为 **AVTB（1/1000000）**，而不是帧率 1/fps。
    # 报错形式：
    #   "First input link main timebase (1/1000000) do not match the
    #    corresponding second input link xfade timebase (1/25)"
    #
    # 真因是 **concat 滤镜会把输出时基重置为 AVTB**。于是：
    #   片段（设成 1/25） → concat（变成 1/1000000） → xfade（两路不一致，报错）
    # 所以片段端也要用 AVTB 才能与 concat 的输出对齐。
    #
    # 为什么实验一没暴露：PLOG 全是图片，走 zoompan 路径、时基由 fps= 统一，
    # 且全程用 xfade 没有 concat；只有视频段混合拼接时才触发。
    parts.append("settb=AVTB")
    # 强制精确时长
    parts.append(f"trim=duration={d:.6f}")
    parts.append("setpts=PTS-STARTPTS")
    return ",".join(parts)


# ---------------------------------------------------------------- 组装命令
def build_inputs(edl: EDL) -> tuple[list[str], list[str]]:
    """为每个片段生成一路输入，并返回对应的输入标签顺序。

    图片：用单帧输入（-framerate 1 -t 1），让 zoompan 的 d= 负责生成全部帧。
          这是实测可行的做法（见实验 00）。
    视频：-ss 放在 -i 之前 = 输入定位。转码路径下 ffmpeg ≥2.1 是帧精确的，
          比放 -i 之后快得多（不必从文件头逐帧解码丢弃）。
    """
    args: list[str] = []
    order: list[str] = []
    for seg in edl.segments:
        p = seg._resolved_path
        idx = len(order)
        if seg._asset_type == "image":
            args += ["-loop", "1", "-framerate", "1", "-t", "1", "-i", p]
        else:
            args += ["-ss", f"{seg.source_start:.6f}",
                     "-t", f"{seg.duration * seg.speed + 0.5:.6f}", "-i", p]
        order.append(f"{idx}:v")
    return args, order


def build_video_filter(edl: EDL, font: str) -> tuple[str, str]:
    """返回 (filter_complex 字符串, 最终视频输出标签)。"""
    W, H = edl.canvas
    fps = edl.fps
    chains: list[str] = []

    for i, seg in enumerate(edl.segments):
        chains.append(f"[{i}:v]{seg_filter(seg, edl)}[v{i}]")

    # 拼接：有转场用 xfade，没有用 concat
    cur = "v0"
    for i in range(1, len(edl.segments)):
        seg = edl.segments[i]
        nxt = f"x{i}"
        t = seg.transition_in
        if t and t.duration > 0:
            chains.append(
                f"[{cur}][v{i}]xfade=transition={t.type}:"
                f"duration={t.duration:.6f}:offset={seg._xfade_offset:.6f}[{nxt}]")
        else:
            chains.append(f"[{cur}][v{i}]concat=n=2:v=1:a=0[{nxt}]")
        cur = nxt

    # 中文文字：必须放在滤镜链最后（调研结论：字幕在最后，且用输出时间轴的时间）
    if edl.texts:
        fontfile = _ff_path(font)
        expr = []
        for t in edl.texts:
            st, en = t.start, t.start + t.duration
            fd = max(0.001, t.fade)
            # alpha 表达式实现淡入淡出；enable 控制出现区间
            alpha = (f"if(lt(t,{st:.3f}+{fd:.3f}),(t-{st:.3f})/{fd:.3f},"
                     f"if(gt(t,{en:.3f}-{fd:.3f}),({en:.3f}-t)/{fd:.3f},1))")
            d = (f"drawtext=fontfile='{fontfile}':text='{_esc_text(t.text)}'"
                 f":fontsize={t.size}:fontcolor={t.color}"
                 f":x={_axis_expr(t.x, 'x', W)}:y={_axis_expr(t.y, 'y', H)}"
                 f":alpha='{alpha}'"
                 f":enable='between(t,{st:.3f},{en:.3f})'")
            if t.stroke > 0:
                d += (f":borderw={t.stroke}:bordercolor={t.stroke_color}")
            expr.append(d)
        if expr:
            chains.append(f"[{cur}]" + ",".join(expr) + "[vtxt]")
            cur = "vtxt"

    # 编码器要求偶数尺寸，且明确标记为完整帧
    chains.append(f"[{cur}]format=yuv420p[vout]")
    return ";".join(chains), "vout"


def build_audio_filter(edl: EDL) -> tuple[str, str, bool]:
    """构造与视频段**逐段对应**的音频链，携带素材原声。

    为什么必须与视频段一一对应：
        切点是用视觉信号选的，音频却是连续的。如果音频不跟着视频段切，
        两者一上来就失同步，而且越到后面偏得越多。

    三条处理规则（都来自调研中实测过的经验）：

    1. **硬切处加 30ms 淡入淡出防爆音。** 原声本来就在 0 dBFS 削顶，
       直接切断会是一记爆音。video-use 的硬规则就是「每个切点加 30ms audio fade」。
    2. **转场处用 acrossfade，不用 concat。** xfade 让相邻画面重叠 T 秒，
       音频必须用 acrossfade=d=T 重叠同样的时长，否则总时长会比画面多出 ΣT。
       acrossfade 自带交叉淡化曲线，所以那里不再另加 30ms fade。
    3. **无音轨的段（图片）用等长静音补位**，否则整条音频会短一截。

    返回 (filter_complex 片段, 输出标签, 是否含任何原声)。
    """
    chains: list[str] = []
    labels: list[str] = []
    has_source = False

    for i, seg in enumerate(edl.segments):
        d = seg.duration
        use_src = seg.source_audio and seg._asset_type == "video"
        if use_src:
            has_source = True
            parts = [f"atrim=duration={d:.6f}", "asetpts=PTS-STARTPTS"]
            if abs(seg.speed - 1.0) > 1e-6:
                # 变速时音频要跟着变速；atempo 只接受 0.5~2.0，超出需串联
                parts.append(_atempo_chain(seg.speed))
            if seg.volume != 1.0:
                parts.append(f"volume={seg.volume}")
            # 切点防爆音淡化。**必须读 seg.audio_fade，不能写死常量** ——
            # 初版这里用了模块常量，导致 Segment.audio_fade 这个字段从未生效，
            # 于是「有淡化 / 无淡化」两个版本渲染出来一模一样（A/B 实测差 0.0%）。
            f = min(max(0.0, seg.audio_fade), d / 4.0)
            if f > 0:
                parts.append(f"afade=t=in:st=0:d={f:.4f}")
                parts.append(f"afade=t=out:st={d - f:.6f}:d={f:.4f}")
            chains.append(f"[{i}:a]" + ",".join(parts) + f"[a{i}]")
        else:
            # 图片段没有音轨 → 补等长静音，保证时间轴对齐
            chains.append(f"anullsrc=r=48000:cl=stereo,atrim=duration={d:.6f},"
                          f"asetpts=PTS-STARTPTS[a{i}]")
        labels.append(f"a{i}")

    if len(labels) == 1:
        return ";".join(chains + [f"[{labels[0]}]anull[aout]"]), "aout", has_source

    cur = labels[0]
    for i in range(1, len(edl.segments)):
        t = edl.segments[i].transition_in
        nxt = f"ax{i}"
        if t and t.duration > 0:
            chains.append(f"[{cur}][{labels[i]}]acrossfade=d={t.duration:.6f}[{nxt}]")
        else:
            chains.append(f"[{cur}][{labels[i]}]concat=n=2:v=0:a=1[{nxt}]")
        cur = nxt

    chains.append(f"[{cur}]anull[aout]")
    return ";".join(chains), "aout", has_source


def _atempo_chain(speed: float) -> str:
    """把任意倍速拆成 atempo 能接受的链（atempo 单项限 0.5~2.0）。"""
    parts, s = [], speed
    while s > 2.0:
        parts.append("atempo=2.0"); s /= 2.0
    while s < 0.5:
        parts.append("atempo=0.5"); s /= 0.5
    parts.append(f"atempo={s:.6f}")
    return ",".join(parts)


def _measure_loudness(ffmpeg: str, path: str, loud: dict) -> dict | None:
    """第一遍 loudnorm：只测量，不改动。

    单遍 loudnorm 达不到目标值 —— 实测单遍掉到 -18.0 LUFS（目标 -16）。
    所以实现正规的两遍法。

    但要注意：**两遍法也不保证达标**。若素材波峰因数高，真峰值上限（TP）会成为
    约束瓶颈——实测节拍音乐（波峰因数约 17 LU）在 TP=-1.5 下最多到 -17.9 LUFS。
    这不是 bug，是 loudnorm 在保护不削波。要达标得放宽 TP 或做带补偿增益的限幅。
    """
    cmd = [ffmpeg, "-hide_banner", "-nostdin", "-i", path,
           "-af", (f"loudnorm=I={loud['target_i']}:TP={loud['target_tp']}"
                   f":LRA={loud['target_lra']}:print_format=json"),
           "-f", "null", "-"]
    p = subprocess.run(cmd, capture_output=True, text=True,
                       encoding="utf-8", errors="replace")
    out = (p.stderr or "") + (p.stdout or "")
    start = out.rfind("{\n")
    end = out.rfind("}")
    if start < 0 or end <= start:
        return None
    try:
        data = json.loads(out[start:end + 1])
    except json.JSONDecodeError:
        return None
    if data.get("input_i") in (None, "-inf"):
        return None
    return data


def render(edl: EDL, caps: Capabilities, out_path: str | Path,
           quality: str = "medium", keep_temp: bool = False,
           progress: bool = True) -> dict:
    """把 EDL 渲染成 mp4。返回执行报告（含耗时、命令、告警）。"""
    errs = edl.validate()
    if errs:
        raise EDLError("EDL 校验失败：\n  - " + "\n  - ".join(errs))

    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_video = out_path.with_name(out_path.stem + ".video-only.mp4")

    font = find_cjk_font()
    if progress:
        print(f"  渲染器: {caps.ffmpeg.name}  编码器: {caps.hw_encoder or 'libx264'}")
        if not caps.hw_encoder:
            print(f"  ⚠️  {caps.hw_note}")

    # ---------------- 第 1 遍：视频 ----------------
    in_args, _ = build_inputs(edl)
    fc, vout = build_video_filter(edl, font)
    cmd1 = [str(caps.ffmpeg), "-hide_banner", "-nostdin", "-y",
            *in_args,
            "-filter_complex", fc, "-map", f"[{vout}]",
            *caps.video_encoder_args(quality),
            "-r", str(edl.fps), "-an",
            "-t", f"{edl.video_duration:.6f}",
            str(tmp_video)]

    t0 = time.time()
    p1 = subprocess.run(cmd1, capture_output=True, text=True,
                        encoding="utf-8", errors="replace")
    t_video = time.time() - t0
    if p1.returncode != 0:
        tail = "\n".join((p1.stderr or "").strip().splitlines()[-12:])
        raise RuntimeError(f"视频渲染失败（退出码 {p1.returncode}）:\n{tail}")

    report = {"video_seconds": round(t_video, 2), "encoder": caps.hw_encoder or "libx264",
              "cmd_video": cmd1, "warnings": [], "audio_seconds": 0.0,
              "loudness_measured": None, "loudnorm_mode": "none"}

    # ---------------- 第 2 遍：音频处理 ----------------
    # 两条来源：① 视频段自带的原声（用户要求「直接用原声」）② EDL 里外挂的 BGM 轨
    tmp_audio = out_path.with_name(out_path.stem + ".audio.wav")

    # 素材输入要重新声明一遍 —— 第 1 遍已经用掉了，这里是一次独立的 ffmpeg 调用。
    # 用与视频段完全相同的 -ss/-t，保证音频与画面切在同一帧上。
    seg_in_args, _ = build_inputs(edl)
    src_fc, src_label, has_source = build_audio_filter(edl)

    a_args: list[str] = [*seg_in_args]
    n_seg_inputs = len(edl.segments)

    bgm_labels: list[str] = []
    bgm_filters: list[str] = []

    for k, au in enumerate(edl.audio):
        if au.loop:
            a_args += ["-stream_loop", "-1"]
        a_args += ["-i", au._resolved_path]
        idx = n_seg_inputs + k
        chain = [f"volume={au.gain_db}dB"]
        if au.fade_in > 0:
            chain.append(f"afade=t=in:st=0:d={au.fade_in}")
        if au.fade_out > 0:
            st = max(0.0, edl.video_duration - au.fade_out)
            chain.append(f"afade=t=out:st={st:.3f}:d={au.fade_out}")
        chain.append(f"atrim=duration={edl.video_duration:.6f}")
        chain.append("asetpts=PTS-STARTPTS")
        bgm_filters.append(f"[{idx}:a]" + ",".join(chain) + f"[b{k}]")
        bgm_labels.append(f"[b{k}]")

    # 没有原声也没有 BGM → 不挂音轨，直接出纯视频（明确说明，不静默）
    if not has_source and not bgm_labels:
        report["warnings"].append("EDL 既未启用原声也没有 BGM 轨，输出为纯视频")
        shutil.move(str(tmp_video), str(out_path))
        report["output"] = str(out_path)
        report["size_mb"] = round(out_path.stat().st_size / 1024 / 1024, 3)
        report["duration_expected"] = round(edl.video_duration, 3)
        return report

    afilters: list[str] = [src_fc, *bgm_filters]      # 先定义所有支路，再引用它们的标签
    final_labels: list[str] = []
    if has_source:
        final_labels.append(f"[{src_label}]")
    final_labels += bgm_labels

    if len(final_labels) > 1:
        afilters.append("".join(final_labels)
                        + f"amix=inputs={len(final_labels)}:normalize=0:"
                          f"duration=longest[amix]")
        afilters.append("[amix]atrim=duration="
                        f"{edl.video_duration:.6f},asetpts=PTS-STARTPTS[aout]")
    else:
        afilters.append(f"{final_labels[0]}atrim=duration="
                        f"{edl.video_duration:.6f},asetpts=PTS-STARTPTS[aout]")

    cmd_a = [str(caps.ffmpeg), "-hide_banner", "-nostdin", "-y",
             *a_args, "-filter_complex", ";".join(afilters), "-map", "[aout]",
             "-ar", "48000", "-ac", "2", "-c:a", "pcm_s16le", str(tmp_audio)]
    report["has_source_audio"] = has_source
    report["n_bgm_tracks"] = len(bgm_labels)

    cmd_a = [str(caps.ffmpeg), "-hide_banner", "-nostdin", "-y",
             *a_args, "-filter_complex", ";".join(afilters), "-map", "[aout]",
             "-ar", "48000", "-ac", "2", "-c:a", "pcm_s16le", str(tmp_audio)]

    t0 = time.time()
    p2 = subprocess.run(cmd_a, capture_output=True, text=True,
                        encoding="utf-8", errors="replace")
    report["audio_seconds"] = round(time.time() - t0, 2)
    report["cmd_audio"] = cmd_a
    if p2.returncode != 0:
        tail = "\n".join((p2.stderr or "").strip().splitlines()[-12:])
        report["warnings"].append(f"音频处理失败，退回纯视频输出：{tail}")
        tmp_audio.unlink(missing_ok=True)
        shutil.move(str(tmp_video), str(out_path))
        report["output"] = str(out_path)
        report["size_mb"] = round(out_path.stat().st_size / 1024 / 1024, 3)
        report["duration_expected"] = round(edl.video_duration, 3)
        return report

    # ---------------- 第 3 遍：测量（loudnorm 两遍法的第一遍） ----------------
    loud = edl.loudness
    measured = _measure_loudness(str(caps.ffmpeg), str(tmp_audio), loud)
    if measured:
        report["loudness_measured"] = {
            k: measured.get(k) for k in
            ("input_i", "input_tp", "input_lra", "input_thresh", "target_offset")}
        # 波峰因数：预判最终能不能达标，便于给出正确解释而不是让人乱调参数
        try:
            crest = float(measured["input_tp"]) - float(measured["input_i"])
            report["crest_factor_lu"] = round(crest, 1)
            headroom = loud["target_tp"] - float(measured["input_tp"])
            report["max_achievable_gain_db"] = round(headroom, 2)
            report["needed_gain_db"] = round(
                loud["target_i"] - float(measured["input_i"]), 2)
            if report["needed_gain_db"] > 0 and \
                    report["needed_gain_db"] > headroom + 0.5:
                # 只有当需要**增益**时才可能被真峰值卡住。
                # 需要**衰减**（needed < 0）时永远够得着目标 —— 初版漏了这个前提，
                # 于是对本来就偏响的原声报了个假警报。
                report["warnings"].append(
                    f"响度可能达不到 {loud['target_i']} LUFS：素材波峰因数 {crest:.1f} LU，"
                    f"需 +{report['needed_gain_db']} dB，但真峰值上限 "
                    f"{loud['target_tp']} dBTP 只允许 +{headroom:.1f} dB。"
                    f"若需严格达标，请在 EDL 的 meta.loudness 放宽 target_tp")
        except (KeyError, TypeError, ValueError):
            pass

        ln = (f"loudnorm=I={loud['target_i']}:TP={loud['target_tp']}:LRA={loud['target_lra']}"
              f":measured_I={measured['input_i']}"
              f":measured_TP={measured['input_tp']}"
              f":measured_LRA={measured['input_lra']}"
              f":measured_thresh={measured['input_thresh']}"
              f":offset={measured['target_offset']}:linear=true")
        report["loudnorm_mode"] = "two-pass"
    else:
        ln = (f"loudnorm=I={loud['target_i']}:TP={loud['target_tp']}"
              f":LRA={loud['target_lra']}")
        report["loudnorm_mode"] = "single-pass(fallback)"
        report["warnings"].append("响度测量失败，退回单遍 loudnorm（会达不到目标值）")

    # ---------------- 第 4 遍：挂音频（视频 stream copy） ----------------
    # 视频走 stream copy，所以音频滤镜再重也影响不到画面同步 —— 这是刻意的分遍设计。
    cmd3 = [str(caps.ffmpeg), "-hide_banner", "-nostdin", "-y",
            "-i", str(tmp_video), "-i", str(tmp_audio),
            "-map", "0:v", "-map", "1:a",
            "-c:v", "copy", "-af", ln, "-c:a", "aac", "-b:a", "192k",
            "-t", f"{edl.video_duration:.6f}",
            "-movflags", "+faststart",
            str(out_path)]

    p3 = subprocess.run(cmd3, capture_output=True, text=True,
                        encoding="utf-8", errors="replace")
    report["cmd_mux"] = cmd3
    if p3.returncode != 0:
        tail = "\n".join((p3.stderr or "").strip().splitlines()[-12:])
        report["warnings"].append(f"音频挂载失败，退回纯视频输出：{tail}")
        shutil.move(str(tmp_video), str(out_path))
    elif not keep_temp:
        tmp_video.unlink(missing_ok=True)
        tmp_audio.unlink(missing_ok=True)

    report["output"] = str(out_path)
    report["size_mb"] = round(out_path.stat().st_size / 1024 / 1024, 3)
    report["duration_expected"] = round(edl.video_duration, 3)
    return report


# -------------------------------------------------------------------- CLI
def main() -> int:
    ap = argparse.ArgumentParser(description="按 EDL 渲染成片（唯一执行入口，确定性）")
    ap.add_argument("--edl", required=True, help="EDL json 路径")
    ap.add_argument("--out", required=True, help="输出 mp4 路径")
    ap.add_argument("--quality", default="medium",
                    choices=["low", "medium", "high", "lossless"],
                    help="编码档位（默认 medium）")
    ap.add_argument("--keep-temp", action="store_true",
                    help="保留中间文件，便于排查 xfade/concat 问题")
    a = ap.parse_args()

    e = EDL.load(a.edl)
    caps = probe()
    from edl import autofill_assets
    if caps.ffprobe:
        autofill_assets(e, str(caps.ffprobe))
    rep = render(e, caps, a.out, quality=a.quality, keep_temp=a.keep_temp)
    print(f"\n✅ 输出 {rep['output']}  ({rep['size_mb']} MB, 视频耗时 {rep['video_seconds']}s)")
    for w in rep["warnings"]:
        print("  ⚠️ ", w)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())