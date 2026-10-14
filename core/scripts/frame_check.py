#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
抽帧核对 —— 把若干时间点抽帧拼成一张带时间码的图。

**为什么这个工具是流程里的关键一环（不是辅助）**
    「没说话」只是「无交互」的必要条件，不是充分条件。
    本项目在三批素材上各验证过一次抽帧推翻了转写结论：
      · 序号2 的 0316 @ 0:54  —— 转写显示无语音，实际是队员蹲姿端枪卡角
      · 序号1 的 0308 @ 152.5s —— 实际是队员持枪在走廊
      · 序号3 的 0322 @ 147.0s —— 实际是有人在仓库走廊行走
    三处都是动作密度最高的片段。只看转写就会剪错，所以这一步不能省。

用法：
    python frame_check.py <视频> 10,20,30 --out sheet.jpg
    python frame_check.py <视频> 10,20,30,40,50,60,70 --out s.jpg --cols 3
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from capabilities import find_cjk_font, find_ffmpeg, ff_filter_path   # noqa: E402


def build_layout(n: int, cols: int) -> str:
    """生成 xstack 的 layout 表达式。

    必须用加法拼偏移（`w0+w1_0`），不能用乘法（`w0*1_0`）——
    后者会让后续格子解析失败，表现为**只渲染出前几格而不报错**（踩过）。
    """
    def xy(i: int) -> str:
        cx, cy = i % cols, i // cols
        x = "+".join(f"w{j}" for j in range(cx)) if cx else "0"
        y = "+".join(f"h{j}" for j in range(cy)) if cy else "0"
        return f"{x}_{y}"
    return "|".join(xy(i) for i in range(n))


def extract(video: Path, times: list[float], out: Path,
            cols: int = 4, width: int = 430, timeout: int = 900) -> dict:
    ffmpeg = str(find_ffmpeg())
    font = ff_filter_path(find_cjk_font())

    args: list[str] = [ffmpeg, "-hide_banner", "-nostdin", "-y"]
    for t in times:
        args += ["-ss", str(t), "-i", str(video)]

    label = (f"drawtext=fontfile='{font}':text='t=%{{pts\\:hms}}'"
             f":x=6:y=6:fontsize=22:fontcolor=white:box=1:boxcolor=black@0.8")
    n = len(times)
    fc = "".join(f"[{i}:v]scale={width}:-2,{label}[v{i}];" for i in range(n))
    srcs = "".join(f"[v{i}]" for i in range(n))
    fc += f"{srcs}xstack=inputs={n}:layout={build_layout(n, cols)}[out]"

    args += ["-filter_complex", fc, "-map", "[out]",
             "-frames:v", "1", "-q:v", "3", str(out)]
    p = subprocess.run(args, capture_output=True, text=True,
                       encoding="utf-8", errors="replace", timeout=timeout)
    ok = p.returncode == 0 and out.exists()
    return {
        "ok": ok,
        "output": str(out) if ok else None,
        "size_kb": round(out.stat().st_size / 1024, 1) if ok else 0,
        "times": times,
        "error": None if ok else "\n".join((p.stderr or "").strip().splitlines()[-6:]),
    }


def main() -> int:
    ap = argparse.ArgumentParser(description="抽帧拼图，用于核对无交互时段")
    ap.add_argument("video", help="视频文件路径")
    ap.add_argument("times", help="逗号分隔的时间点（秒），如 10,20,30")
    ap.add_argument("--out", required=True, help="输出图片路径")
    ap.add_argument("--cols", type=int, default=4, help="每行几格（默认 4）")
    ap.add_argument("--width", type=int, default=430, help="每格宽度像素（默认 430）")
    ap.add_argument("--json", action="store_true", help="以 JSON 输出结果")
    a = ap.parse_args()

    video = Path(a.video)
    if not video.exists():
        print(f"❌ 视频不存在: {video}", file=sys.stderr)
        return 1
    try:
        times = [float(x) for x in a.times.split(",") if x.strip()]
    except ValueError:
        print("❌ times 必须是逗号分隔的数字", file=sys.stderr)
        return 1
    if not times:
        print("❌ times 为空", file=sys.stderr)
        return 1

    rep = extract(video, times, Path(a.out), a.cols, a.width)
    if a.json:
        print(json.dumps(rep, ensure_ascii=False, indent=2))
    elif rep["ok"]:
        print(f"✅ {Path(rep['output']).name}  {rep['size_kb']} KB")
        print(f"   抽帧时刻: {times}")
    else:
        print("失败:\n" + (rep["error"] or ""), file=sys.stderr)
    return 0 if rep["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())