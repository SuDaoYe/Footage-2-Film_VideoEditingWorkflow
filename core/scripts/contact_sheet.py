#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
批量接触表 —— 把每条素材压成一张带时间码的缩略图网格，**用眼睛定结构**。

**为什么每条的采样间隔不同**
    片长从 10 秒到 19 分钟都有。固定间隔要么让短片只有两三帧、
    要么让长片拼出几百帧。所以按 duration/frames 自动选间隔，
    保证每条都是一张固定格数的图，可以直接横向对比。

**这一步在看什么**
    不是看细节，是看**结构**：
      · 哪些段是室内讲解、哪些是场地内、哪些是人群集结
      · 同一条素材里画风何时切换（那就是天然的幕边界）
    本项目靠它定出了三批素材的三幕归属 —— 而这一步**不需要任何 AI**，
    只需要把图看一眼。

用法：
    python contact_sheet.py <素材目录或文件...> --out <输出目录>
    python contact_sheet.py D:/footage --out work/sheets --frames 48 --cols 6
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from capabilities import find_cjk_font, find_ffmpeg, find_ffprobe, ff_filter_path   # noqa: E402

VIDEO_EXT = {".mp4", ".mov", ".mkv", ".avi", ".m4v", ".lrf", ".ts", ".webm"}
FONT_SIZE = 19


def collect(inputs: list[str]) -> list[Path]:
    out: list[Path] = []
    for s in inputs:
        p = Path(s)
        if p.is_dir():
            out += sorted(f for f in p.iterdir()
                          if f.is_file() and f.suffix.lower() in VIDEO_EXT)
        elif p.is_file():
            out.append(p)
    return out


def duration_of(ffprobe: str, path: Path) -> float:
    r = subprocess.run([ffprobe, "-v", "error", "-show_entries", "format=duration",
                        "-of", "default=nw=1:nk=1", str(path)],
                       capture_output=True, text=True, encoding="utf-8",
                       errors="replace")
    try:
        return float((r.stdout or "0").strip())
    except ValueError:
        return 0.0


def make_sheet(ffmpeg: str, src: Path, dst: Path, dur: float,
               frames: int, cols: int, width: int) -> bool:
    interval = max(0.5, round(dur / max(1, frames), 2))
    rows = (frames + cols - 1) // cols
    font = ff_filter_path(find_cjk_font())
    vf = (f"fps=1/{interval},scale={width}:-2,"
          f"drawtext=fontfile='{font}':text='%{{pts\\:hms}}'"
          f":x=5:y=5:fontsize={FONT_SIZE}:fontcolor=white"
          f":box=1:boxcolor=black@0.75,"
          f"tile={cols}x{rows}:padding=4:color=black")
    r = subprocess.run([ffmpeg, "-hide_banner", "-nostdin", "-y", "-i", str(src),
                        "-vf", vf, "-frames:v", "1", "-q:v", "3", str(dst)],
                       capture_output=True, text=True, encoding="utf-8",
                       errors="replace")
    return r.returncode == 0 and dst.exists()


def main() -> int:
    ap = argparse.ArgumentParser(description="生成带时间码的接触表")
    ap.add_argument("inputs", nargs="+", help="素材目录或文件，可多个")
    ap.add_argument("--out", required=True, help="输出目录")
    ap.add_argument("--frames", type=int, default=48,
                    help="每条抽几帧（默认 48 = 6×8）")
    ap.add_argument("--cols", type=int, default=6, help="每行几格（默认 6）")
    ap.add_argument("--width", type=int, default=300, help="每格宽度像素（默认 300）")
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args()

    out = Path(a.out).resolve()
    out.mkdir(parents=True, exist_ok=True)
    ffmpeg = str(find_ffmpeg())
    ffprobe = find_ffprobe()
    if not ffprobe:
        print("❌ 找不到 ffprobe（需要它读时长来算采样间隔）", file=sys.stderr)
        return 1

    files = collect(a.inputs)
    if not files:
        print("❌ 没有找到素材", file=sys.stderr)
        return 1

    print(f"输出: {out}\n")
    results = []
    for src in files:
        dur = duration_of(str(ffprobe), src)
        dst = out / f"{src.stem}.jpg"
        if dur <= 0:
            print(f"  ❌ {src.name}  读不到时长")
            results.append({"file": str(src), "ok": False})
            continue
        ok = make_sheet(ffmpeg, src, dst, dur, a.frames, a.cols, a.width)
        if ok:
            interval = max(0.5, round(dur / max(1, a.frames), 2))
            print(f"  ✅ {src.name[:40]:<42} {dur/60:>6.1f} 分  "
                  f"间隔 {interval:>6}s  {dst.stat().st_size/1024:>6.0f} KB")
        else:
            print(f"  ❌ {src.name}")
        results.append({"file": str(src), "sheet": str(dst) if ok else None,
                        "duration": round(dur, 1), "ok": ok})

    good = sum(1 for r in results if r["ok"])
    print(f"\n完成 {good}/{len(results)}")
    if a.json:
        print(json.dumps({"out": str(out), "results": results},
                         ensure_ascii=False, indent=2))
    print("\n下一步：**把图打开看**，定出每条的幕结构（室内讲解 / 场内 / 集结）。"
          "\n这一步不需要 AI，只需要眼睛。")
    return 0 if good == len(results) else 1


if __name__ == "__main__":
    raise SystemExit(main())