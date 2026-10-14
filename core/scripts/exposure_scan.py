#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
曝光扫描 —— 扫一条素材的亮度分布，用于**选镜头**。

**为什么需要它**
    本项目实测：同一批素材里，相邻镜头的平均亮度可以差 3 倍以上。
        · 0316 @ 1s/24s/64s  YAVG 103/97/95   ← 正常
        · 0316 @ 266s        YAVG 33，且 YMAX 仅 110  ← 动态范围被压死，救不回来
    把后者放进成片，观众看到的就是一段「糊成一片」的画面。
    **在缩略图接触表上看不出来** —— 8 秒间隔的小图上它只是「偏暗」，
    量了 YAVG 才知道它和邻居差了三倍。

**修法优先级**：换镜头 > 加滤镜。昏暗室内素材的暗部噪点本来就重，
提亮会把它一起放大；素材里通常能找到曝光正常的替代镜头。

**实现要点**：一次解码扫完（`fps=1/N` + `signalstats`），
不要每个采样点单独起一次 ffmpeg —— 后者在 19 分钟的片子上要跑几百次。

用法：
    python exposure_scan.py <视频> --interval 8            # 每 8 秒一个采样
    python exposure_scan.py <视频> --interval 8 --from 150 --to 345
    python exposure_scan.py <素材目录或文件...> --out exposure.json   # 批量，落盘复用
"""
from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from capabilities import find_ffmpeg                                   # noqa: E402

RE_PTS = re.compile(r"pts_time:([\d.]+)")
RE_YAVG = re.compile(r"lavfi\.signalstats\.YAVG=([\d.]+)")
RE_YMIN = re.compile(r"lavfi\.signalstats\.YMIN=([\d.]+)")
RE_YMAX = re.compile(r"lavfi\.signalstats\.YMAX=([\d.]+)")

# 判定档位（YAVG，0–255）。
# 这些阈值是**本项目在自有素材上标定的**，不是普适标准 —— 换素材应重新标定。
GOOD, OK, DARK = 85.0, 70.0, 55.0


def scan(video: Path, interval: float = 8.0,
         t_from: float | None = None, t_to: float | None = None,
         timeout: int = 1800) -> list[dict]:
    ffmpeg = str(find_ffmpeg())
    args = [ffmpeg, "-hide_banner", "-nostdin"]
    if t_from is not None:
        args += ["-ss", str(t_from)]
    args += ["-i", str(video)]
    if t_to is not None:
        args += ["-t", str(max(0.0, t_to - (t_from or 0.0)))]
    args += ["-vf", f"fps=1/{interval},signalstats,metadata=mode=print:file=-",
             "-an", "-f", "null", "-"]

    p = subprocess.run(args, capture_output=True, text=True,
                       encoding="utf-8", errors="replace", timeout=timeout)
    samples: list[dict] = []
    cur: float | None = None
    pending: dict = {}

    for line in (p.stdout or "").splitlines():
        m = RE_PTS.search(line)
        if m:
            # 上一帧收尾
            if cur is not None and "yavg" in pending:
                samples.append({"t": round(cur + (t_from or 0.0), 2), **pending})
            cur = float(m.group(1))
            pending = {}
            continue
        for key, rx in (("yavg", RE_YAVG), ("ymin", RE_YMIN), ("ymax", RE_YMAX)):
            m = rx.search(line)
            if m:
                pending[key] = float(m.group(1))
    if cur is not None and "yavg" in pending:
        samples.append({"t": round(cur + (t_from or 0.0), 2), **pending})

    for s in samples:
        y = s.get("yavg", 0)
        s["grade"] = ("good" if y >= GOOD else
                      "ok" if y >= OK else
                      "dark" if y >= DARK else "very_dark")
    return samples


def fmt(t: float) -> str:
    m, s = divmod(int(t), 60)
    return f"{m}:{s:02d}"


VIDEO_EXT = {".mp4", ".mov", ".mkv", ".avi", ".m4v", ".mts", ".insv"}


def expand(inputs: list[str]) -> list[Path]:
    """目录 → 目录下所有视频；文件 → 原样。"""
    out: list[Path] = []
    for raw in inputs:
        p = Path(raw).resolve()
        if p.is_dir():
            out += sorted(q for q in p.iterdir()
                          if q.is_file() and q.suffix.lower() in VIDEO_EXT)
        elif p.is_file():
            out.append(p)
        else:
            print(f"⚠️  跳过不存在的输入: {p}", file=sys.stderr)
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description="扫描素材亮度分布，用于选镜头")
    ap.add_argument("inputs", nargs="+", help="视频文件或素材目录，可多个")
    ap.add_argument("--interval", type=float, default=8.0, help="采样间隔秒（默认 8）")
    ap.add_argument("--from", dest="t_from", type=float, default=None,
                    help="起始时间秒（可选）")
    ap.add_argument("--to", dest="t_to", type=float, default=None,
                    help="结束时间秒（可选）")
    ap.add_argument("--out", default=None, help="把结果写成 JSON（批量推荐，可复用）")
    ap.add_argument("--json", action="store_true", help="把结果打到 stdout")
    a = ap.parse_args()

    videos = expand(a.inputs)
    if not videos:
        print("❌ 没有找到任何视频", file=sys.stderr)
        return 1

    all_res: dict[str, dict] = {}
    for v in videos:
        samples = scan(v, a.interval, a.t_from, a.t_to)
        if not samples:
            print(f"⚠️  {v.name}: 未取到任何采样（检查是否有视频流）", file=sys.stderr)
            continue
        all_res[v.name] = {"path": str(v), "interval": a.interval, "samples": samples}

        good = [s for s in samples if s["grade"] == "good"]
        dark = [s for s in samples if s["grade"] in ("dark", "very_dark")]
        if len(videos) > 1:
            print(f"{v.name}  采样 {len(samples)} 点 · 好 {len(good)} · "
                  f"偏暗 {sum(1 for s in samples if s['grade'] == 'dark')} · "
                  f"很暗 {sum(1 for s in samples if s['grade'] == 'very_dark')}")
        else:
            print(f"\n{v.name}  采样 {len(samples)} 点 / 间隔 {a.interval}s")
            print(f"  亮度分布：好 {len(good)}  可用 "
                  f"{sum(1 for s in samples if s['grade'] == 'ok')}  "
                  f"偏暗 {sum(1 for s in samples if s['grade'] == 'dark')}  "
                  f"很暗 {sum(1 for s in samples if s['grade'] == 'very_dark')}")
            print(f"\n  {'时间':>8}  {'YAVG':>7}  {'YMIN':>6}  {'YMAX':>6}  判定")
            for s in samples:
                mark = {"good": "✅", "ok": "🟡", "dark": "❌", "very_dark": "⛔"}[s["grade"]]
                print(f"  {fmt(s['t']):>8}  {s['yavg']:>7.1f}  {s.get('ymin', 0):>6.0f}  "
                      f"{s.get('ymax', 0):>6.0f}  {mark}")
        if dark:
            print(f"\n  ⚠️ {len(dark)} 个采样点偏暗。**优先在素材里换镜头，不要靠提亮救** ——"
                  f"\n     昏暗室内素材的暗部噪点重，提亮会一起放大。")

    if a.out:
        Path(a.out).write_text(json.dumps(all_res, ensure_ascii=False, indent=2),
                               encoding="utf-8")
        print(f"\n→ {a.out}")
    if a.json and len(videos) == 1:
        print(json.dumps(next(iter(all_res.values())), ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())