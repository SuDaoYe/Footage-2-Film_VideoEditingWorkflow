#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
成片技术自检 —— 设计中的「第 14 步」。

为什么要有这一步（调研结论）：
    **审美无法自动评测。** Crayotter 自己的数据是 Human 3.40 vs AI 2.39，
    模型打分与人工偏好存在明显落差。所以自动化的正确位置不是「判断片子好不好」，
    而是**抓技术性错误**——跳帧、黑帧、爆音、响度不达标、时长与 EDL 不符。

    这里的每条检查都必须能给出「带时间码的具体问题」，否则对剪辑者无用。

检查项：
    1. 时长是否与 EDL 期望一致（转场重叠算错会立刻暴露）
    2. 流完整性（分辨率/帧率/音视频轨是否都在）
    3. 响度与真峰值（EBU R128）
    4. 每个转场点的画面是否出现黑帧/异常
    5. 图片段是否真的在运动（Ken Burns 没生效是最隐蔽的静默失败）
"""
from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from capabilities import Capabilities                     # noqa: E402, find_ffmpeg
from edl import EDL                                       # noqa: E402


class Issue(dict):
    """一条问题：级别 + 带时间码的描述 + 建议动作。"""

    def __init__(self, level: str, where: str, what: str, fix: str = ""):
        super().__init__(level=level, where=where, what=what, fix=fix)

    def __str__(self) -> str:
        icon = {"error": "❌", "warn": "⚠️ ", "info": "ℹ️ "}[self["level"]]
        s = f"{icon} [{self['where']}] {self['what']}"
        if self["fix"]:
            s += f"\n      建议: {self['fix']}"
        return s


def _run(args: list[str], timeout: int = 600) -> tuple[int, str]:
    p = subprocess.run(args, capture_output=True, text=True,
                       encoding="utf-8", errors="replace", timeout=timeout)
    return p.returncode, (p.stdout or "") + (p.stderr or "")


def _probe(caps: Capabilities, path: str) -> dict:
    if not caps.ffprobe:
        return {}
    import json
    code, out = _run([str(caps.ffprobe), "-v", "error", "-show_streams",
                      "-show_format", "-of", "json", path])
    return json.loads(out) if code == 0 else {}


def check_duration(edl: EDL, info: dict) -> list[Issue]:
    issues: list[Issue] = []
    fmt = info.get("format", {})
    try:
        actual = float(fmt.get("duration", 0))
    except (TypeError, ValueError):
        actual = 0.0
    expect = edl.video_duration
    delta = abs(actual - expect)
    # 容差 1 帧。转场 offset 算错会差出半个转场时长，远超这个阈值。
    tol = 1.0 / edl.fps + 0.01
    if delta > tol:
        issues.append(Issue(
            "error", "总时长",
            f"成片 {actual:.3f}s，EDL 期望 {expect:.3f}s，差 {delta:.3f}s（容差 {tol:.3f}s）",
            "转场重叠时间没算对；检查 plan_transitions() 的 offset 累计"))
    else:
        issues.append(Issue("info", "总时长", f"{actual:.3f}s，与 EDL 期望一致 ✅"))
    return issues


def check_streams(edl: EDL, info: dict) -> list[Issue]:
    issues: list[Issue] = []
    streams = info.get("streams", [])
    v = [s for s in streams if s.get("codec_type") == "video"]
    a = [s for s in streams if s.get("codec_type") == "audio"]

    if not v:
        issues.append(Issue("error", "视频流", "成片里没有视频流"))
        return issues

    vs = v[0]
    w, h = int(vs.get("width", 0)), int(vs.get("height", 0))
    if (w, h) != edl.canvas:
        issues.append(Issue("error", "分辨率",
                            f"成片 {w}x{h}，EDL 要求 {edl.canvas[0]}x{edl.canvas[1]}"))

    fr = vs.get("r_frame_rate", "0/1")
    try:
        num, den = fr.split("/")
        fps = float(num) / float(den) if float(den) else 0
    except (ValueError, ZeroDivisionError):
        fps = 0
    if abs(fps - edl.fps) > 0.01:
        issues.append(Issue("error", "帧率", f"成片 {fps}fps，EDL 要求 {edl.fps}fps",
                            "手机/录屏的 VFR 素材必须先转 CFR，否则 concat/xfade 会漂移"))

    if edl.audio and not a:
        issues.append(Issue("error", "音频流",
                            "EDL 声明了音轨但成片里没有音频流",
                            "查看渲染报告里的 warnings，音频挂载那一步可能静默退回了纯视频"))
    if a:
        issues.append(Issue("info", "流", f"视频 {w}x{h}@{fps:g}fps + 音频 {a[0].get('codec_name')} ✅"))
    return issues


TARGET_I = -16.0      # 默认目标，实际以 EDL 的 meta.loudness 为准
TARGET_TP = -1.5


def check_loudness(caps: Capabilities, path: str, loud: dict | None = None) -> list[Issue]:
    """EBU R128 响度与真峰值。

    ⚠️ 这里曾经给过**错误诊断**：一看到响度不达标就归因于「用了单遍 loudnorm」。
    实测证明不是——改成两遍后结果一模一样（都是 -17.9 LUFS）。

    真正的原因是**真峰值上限约束**：本机测试素材的波峰因数约 17 LU，
    要推到 -16 LUFS 需要 +19.4 dB，峰值会被顶到 +1.3 dBTP，
    超过 TP=-1.5 的上限，于是 loudnorm 主动限增益。
    证据：成片的真峰值恰好是 -1.5 dBFS，正压在上限上。

    所以诊断必须看真峰值，而不是猜遍数。错误的诊断比没有诊断更糟。
    """
    issues: list[Issue] = []
    loud = loud or {"target_i": -16.0, "target_tp": -1.5, "target_lra": 11.0}
    ti, ttp = loud["target_i"], loud["target_tp"]

    code, out = _run([str(caps.ffmpeg), "-hide_banner", "-nostdin", "-i", path,
                      "-af", "ebur128=peak=true:framelog=quiet", "-f", "null", "-"])
    if code != 0:
        issues.append(Issue("warn", "响度", "ebur128 测量失败"))
        return issues

    def grab(key: str) -> float | None:
        # 不能依赖 "Summary:" 分段 —— ffmpeg 的 ebur128 并不打印这个词。
        # 直接从全文抓，且不要在后面写死单位（\r 与多余空格会干扰）。
        m = re.search(rf"{key}:\s*(-?[\d.]+)", out)
        return float(m.group(1)) if m else None

    I, lra, tp = grab("I"), grab("LRA"), grab("Peak")
    if I is None:
        issues.append(Issue("warn", "响度", "无法解析 EBU R128 结果"))
        return issues

    # 真峰值顶到上限，且**响度偏低**，才说明是「想加增益但被真峰值拦住」。
    # 必须同时满足这两个条件：若响度反而是偏高的，那与真峰值约束无关
    # （需要衰减时永远够得着目标），此时不该给波峰因数的解释。
    near_ceiling = tp is not None and tp >= ttp - 0.3
    too_quiet = I < ti - 1.0

    if abs(I - ti) <= 1.0:
        issues.append(Issue("info", "响度", f"{I:.1f} LUFS ✅（目标 {ti}）"))
    elif near_ceiling and too_quiet:
        issues.append(Issue(
            "warn", "响度",
            f"整轨 {I:.1f} LUFS，目标 {ti}（差 {I - ti:+.1f} LU）；"
            f"真峰值 {tp:.1f} dBFS 已顶到上限 {ttp}",
            f"这是**波峰因数约束**，不是 loudnorm 没生效 —— 加大增益就会削波，"
            f"所以 loudnorm 主动停手。若必须达到 {ti} LUFS，"
            f"在 EDL 的 meta.loudness 里放宽 target_tp（实测放到 -0.1 可得 -16.7）；"
            f"或接受当前值 —— 多数流媒体平台并不要求 -16"))
    else:
        issues.append(Issue(
            "warn", "响度",
            f"整轨 {I:.1f} LUFS，目标 {ti}（差 {I - ti:+.1f} LU），"
            f"真峰值 {tp} dBFS，未构成真峰值约束",
            "loudnorm 确实没生效。检查 render 报告里的 loudnorm_mode "
            "是否为 two-pass(fallback 说明测量失败)"))

    if tp is not None and not near_ceiling and tp > ttp:
        issues.append(Issue("warn", "真峰值", f"{tp:.2f} dBFS 超过 {ttp}，有削波风险"))
    if lra is not None:
        issues.append(Issue("info", "响度范围", f"LRA {lra:.1f} LU"))
    return issues


def check_cut_points(caps: Capabilities, edl: EDL, path: str, workdir: Path) -> list[Issue]:
    """在每个转场点抽帧，检查是否出现异常黑帧。

    调研结论要求「对成片（不是素材）在每个切点 ±1.5s 抽帧查跳帧/闪光/字幕被遮」。
    这里做最核心的一项：转场中点不能是纯黑（除非转场本来就是 fadeblack）。
    """
    issues: list[Issue] = []
    workdir.mkdir(parents=True, exist_ok=True)

    for i, seg in enumerate(edl.segments):
        if not seg.transition_in or seg.transition_in.duration <= 0:
            continue
        mid = seg._xfade_offset + seg.transition_in.duration / 2.0
        frame = workdir / f"cut_{i}_{mid:.2f}.png"
        code, _ = _run([str(caps.ffmpeg), "-hide_banner", "-nostdin", "-y",
                        "-ss", f"{mid:.3f}", "-i", path, "-frames:v", "1", str(frame)])
        if code != 0 or not frame.exists():
            issues.append(Issue("warn", f"切点 {mid:.2f}s", "抽帧失败"))
            continue

        # 用 signalstats 算平均亮度，判断是不是黑帧
        code2, out2 = _run([str(caps.ffmpeg), "-hide_banner", "-nostdin",
                            "-i", str(frame), "-vf", "signalstats,metadata=print",
                            "-f", "null", "-"])
        m = re.search(r"YAVG=([\d.]+)", out2)
        yavg = float(m.group(1)) if m else None

        if yavg is not None:
            if yavg < 12 and seg.transition_in.type != "fadeblack":
                issues.append(Issue(
                    "warn", f"切点 {mid:.2f}s",
                    f"转场（{seg.transition_in.type}）中点几乎全黑（YAVG={yavg:.1f}）",
                    "检查 xfade 的 offset 是否让两段错位，或转场时长超过了前段时长"))
            else:
                issues.append(Issue(
                    "info", f"切点 {mid:.2f}s",
                    f"{seg.transition_in.type} 中点正常（YAVG={yavg:.1f}）"))
    return issues


def check_kenburns(caps: Capabilities, edl: EDL, path: str, workdir: Path) -> list[Issue]:
    """检查 Ken Burns 是否真的在动。

    这是最隐蔽的静默失败：zoompan 参数写错时 ffmpeg 不报错，只是输出一张静止图，
    整条片子「看起来渲染成功了」但没有运镜。
    """
    issues: list[Issue] = []
    for i, seg in enumerate(edl.segments):
        if not seg.kenburns or seg.kenburns.mode == "none":
            continue
        # 段 i 在输出时间轴上的区间是 [offset, offset+duration]，
        # 其中开头的 t 秒与上一段重叠（正在转场）。所以**完全可见**的区间是
        # [offset+t, offset+duration]，抽帧必须落在这里面。
        # （初版把 duration 的比例直接加到 offset+t 上，导致最后一段抽到 12.95s
        #   而全片只有 12.6s —— 越界失败。）
        start = seg._xfade_offset
        if i > 0 and seg.transition_in:
            start += seg.transition_in.duration
        usable = seg.duration - (seg.transition_in.duration if (i > 0 and seg.transition_in) else 0.0)
        if usable < 0.3:
            continue
        a_t = start + usable * 0.15
        b_t = start + usable * 0.85
        if b_t - a_t < 0.2:
            continue

        fa = workdir / f"kb_{i}_a.png"
        fb = workdir / f"kb_{i}_b.png"
        for t, f in ((a_t, fa), (b_t, fb)):
            _run([str(caps.ffmpeg), "-hide_banner", "-nostdin", "-y",
                  "-ss", f"{t:.3f}", "-i", path, "-frames:v", "1", str(f)])

        if not (fa.exists() and fb.exists()):
            issues.append(Issue("warn", f"段{i} 运镜", "抽帧失败"))
            continue

        # 用 ffmpeg 的 PSNR 比较两帧：完全静止会得到 inf
        code, out = _run([str(caps.ffmpeg), "-hide_banner", "-nostdin",
                          "-i", str(fa), "-i", str(fb),
                          "-lavfi", "psnr", "-f", "null", "-"])
        m = re.search(r"average:([\d.]+|inf)", out)
        psnr = m.group(1) if m else "?"

        if psnr == "inf":
            issues.append(Issue(
                "error", f"段{i} 运镜({seg.kenburns.mode})",
                "画面完全静止 —— Ken Burns 没有生效",
                "检查 zoompan 的表达式：z/x/y 必须含 on 变量；"
                "图片输入需为单帧，由 d= 生成全部帧"))
        else:
            issues.append(Issue(
                "info", f"段{i} 运镜({seg.kenburns.mode})",
                f"画面在动 ✅（两帧 PSNR {psnr} dB）"))
    return issues


def verify(edl: EDL, caps: Capabilities, path: str,
           workdir: str | Path | None = None,
           deep: bool = True) -> dict:
    """跑完整自检，返回 {issues: [...], ok: bool}。"""
    path = str(path)
    wd = Path(workdir) if workdir else Path(path).parent / "_selfcheck"
    info = _probe(caps, path)

    issues: list[Issue] = []
    issues += check_duration(edl, info)
    issues += check_streams(edl, info)
    issues += check_loudness(caps, path, edl.loudness)
    if deep:
        issues += check_cut_points(caps, edl, path, wd)
        issues += check_kenburns(caps, edl, path, wd)

    errors = [i for i in issues if i["level"] == "error"]
    warns = [i for i in issues if i["level"] == "warn"]
    return {"issues": issues, "ok": not errors,
            "n_error": len(errors), "n_warn": len(warns),
            "n_info": len(issues) - len(errors) - len(warns)}


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="成片技术自检（时长/流/响度/转场），退出码非0表示有 error")
    ap.add_argument("--edl", required=True, help="当初渲染用的 EDL")
    ap.add_argument("--video", required=True, help="渲染出来的成片")
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args()

    from capabilities import probe
    e = EDL.load(a.edl)
    e.validate()
    caps = probe()
    rep = verify(e, caps, a.video)

    print(f"\n技术自检：{rep['n_error']} 个错误 / {rep['n_warn']} 个警告 / {rep['n_info']} 条通过\n")
    for i in rep["issues"]:
        print(" ", i)
    if a.json:
        print(json.dumps(rep, ensure_ascii=False, indent=2))
    raise SystemExit(0 if rep["ok"] else 1)