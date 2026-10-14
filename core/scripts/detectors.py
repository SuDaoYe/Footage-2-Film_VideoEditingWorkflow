#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
素材分析（analyze）—— 流水线第 4/6 步：把「素材」变成「可检索的索引」。

对全流程的意义（调研结论）：
    **长视频不能把帧丢给模型。** VideoAgent 平均只用 8.4 帧就达到 SOTA；
    video-use 把逐词时间戳压成文本让 agent「读」视频而不是「看」视频。
    所以产出不是「一堆帧」，而是**结构化的时间戳表**。

只做确定性检测，不做审美判断：
    场景切换（scdet）／静音区间（silencedetect）／黑帧（blackdetect）

── 两个必须写下来的工程教训 ──────────────────────────────

1) **管道死锁**：ffmpeg 持续往 stderr 写进度。若把 stderr 设成 PIPE 却只读 stdout，
   64KB 缓冲一满 ffmpeg 就永久阻塞——现象是「卡住不动也不报错」。
   解法：要么只留一路，要么用线程把另一路排空。这里用线程排空，
   因为要和 stderr 里的 blackdetect 日志同时收。

2) **不要一个检测器跑一遍解码**。三个检测器各解一遍 = 3 倍解码量。
   视频类检测器（scdet/blackdetect）合并到同一遍 filter_complex；
   音频类（silencedetect）单独一遍但加 `-vn`，完全不碰视频流，快得多。
"""
from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from capabilities import find_ffmpeg, find_ffprobe, find_ffprobe      # noqa: E402

RE_PTS = re.compile(r"pts_time:([\d.]+)")
RE_SCORE = re.compile(r"lavfi\.scd\.score=([\d.]+)")
RE_SIL_START = re.compile(r"silence_start:\s*(-?[\d.]+)")
RE_SIL_END = re.compile(r"silence_end:\s*(-?[\d.]+)")
RE_SIL_DUR = re.compile(r"silence_duration:\s*([\d.]+)")
RE_BLACK = re.compile(r"black_(start|end):\s*(-?[\d.]+)")


def _run_streaming(cmd: list[str], on_stdout, on_stderr) -> int:
    """跑一个 ffmpeg 命令，stdout/stderr 分别用独立线程消费。

    必须双线程：只读一路会让另一路的管道缓冲填满，ffmpeg 永久阻塞。
    """
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            text=True, encoding="utf-8", errors="replace", bufsize=1)

    def pump(stream, handler):
        if stream is None or handler is None:
            return
        try:
            for line in stream:
                handler(line)
        except (ValueError, OSError):
            pass

    t1 = threading.Thread(target=pump, args=(proc.stdout, on_stdout), daemon=True)
    t2 = threading.Thread(target=pump, args=(proc.stderr, on_stderr), daemon=True)
    t1.start(); t2.start()
    proc.wait()
    t1.join(timeout=10); t2.join(timeout=10)
    return proc.returncode


def analyze_av(ffmpeg: str, path: str, scene_th: float = 2.5,
               noise_db: float = -25.0, min_sil: float = 1.0,
               min_gap: float = 0.4) -> dict:
    """一遍视频 + 一遍音频，拿到场景/黑帧/静音三类结果。"""
    # ---------- 第 1 遍：视频（scdet + blackdetect 合并） ----------
    scenes_raw: list[tuple[float, float]] = []
    black_raw: list[tuple[float, float]] = []
    cur_t: list[float | None] = [None]
    pending_black: list[float | None] = [None]

    def on_stdout(line: str) -> None:               # scdet 元数据走 stdout
        m = RE_PTS.search(line)
        if m:
            cur_t[0] = float(m.group(1))
            return
        m = RE_SCORE.search(line)
        if m and cur_t[0] is not None:
            s = float(m.group(1))
            if s >= scene_th:
                scenes_raw.append((cur_t[0], s))

    def on_stderr(line: str) -> None:               # blackdetect 日志走 stderr
        m = RE_BLACK.search(line)
        if not m:
            return
        if m.group(1) == "start":
            pending_black[0] = float(m.group(2))
        elif pending_black[0] is not None:
            black_raw.append((pending_black[0], float(m.group(2))))
            pending_black[0] = None

    # metadata=print 必须带 `file=-` 才会输出到 **stdout**；
    # 不带时它写进日志（stderr），stdout 处理器会一无所获 —— 这是实测踩到的坑。
    _run_streaming(
        [ffmpeg, "-hide_banner", "-nostdin", "-i", path,
         "-vf", f"scdet=threshold={scene_th},metadata=mode=print:file=-,"
                f"blackdetect=d=0.3:pix_th=0.10",
         "-an", "-f", "null", "-"],
        on_stdout, on_stderr)

    # ---------- 第 2 遍：音频（-vn 完全不碰视频流） ----------
    sil_spans: list[dict] = []
    ps: list[float | None] = [None]

    def on_err2(line: str) -> None:
        m = RE_SIL_START.search(line)
        if m:
            ps[0] = float(m.group(1)); return
        m = RE_SIL_END.search(line)
        if m and ps[0] is not None:
            end = float(m.group(1))
            d = RE_SIL_DUR.search(line)
            sil_spans.append({"start": round(ps[0], 3), "end": round(end, 3),
                              "dur": round(float(d.group(1)) if d else end - ps[0], 3)})
            ps[0] = None

    _run_streaming(
        [ffmpeg, "-hide_banner", "-nostdin", "-i", path,
         "-vn", "-af", f"silencedetect=noise={noise_db}dB:d={min_sil}",
         "-f", "null", "-"],
        None, on_err2)

    # 去抖：间隔小于 min_gap 的只留分数最高的
    scenes: list[dict] = []
    for t, s in sorted(scenes_raw):
        if scenes and t - scenes[-1]["t"] < min_gap:
            if s > scenes[-1]["score"]:
                scenes[-1] = {"t": round(t, 3), "score": round(s, 2)}
        else:
            scenes.append({"t": round(t, 3), "score": round(s, 2)})

    return {"scenes": scenes,
            "black": [{"start": round(a, 3), "end": round(b, 3)} for a, b in black_raw],
            "silence": sil_spans}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("directory")
    ap.add_argument("--match", default=None)
    ap.add_argument("--prefer-proxy", action="store_true")
    ap.add_argument("--scene-threshold", type=float, default=2.5)
    ap.add_argument("--noise-db", type=float, default=-25.0)
    ap.add_argument("--min-silence", type=float, default=1.0)
    ap.add_argument("--out", required=True)
    a = ap.parse_args()

    ffmpeg = str(find_ffmpeg())
    d = Path(a.directory)
    rx = re.compile(a.match) if a.match else None

    if a.prefer_proxy:
        cand = sorted(f for f in d.iterdir() if f.suffix.lower() == ".lrf")
        if not cand:
            print("没找到 .LRF 代理，退回源文件")
            cand = sorted(f for f in d.iterdir() if f.suffix.lower() == ".mp4")
    else:
        cand = sorted(f for f in d.iterdir()
                      if f.suffix.lower() in {".mp4", ".mov", ".mkv"})
    if rx:
        cand = [f for f in cand if rx.search(f.name)]

    print(f"待分析 {len(cand)} 个文件（scene={a.scene_threshold} "
          f"noise={a.noise_db}dB min_sil={a.min_silence}s）\n")

    clips, t_all = [], time.time()
    for i, f in enumerate(cand, 1):
        t0 = time.time()
        print(f"  [{i}/{len(cand)}] {f.name} …", end="", flush=True)
        r = analyze_av(ffmpeg, str(f), a.scene_threshold, a.noise_db, a.min_silence)
        r["file"] = f.name
        r["elapsed_s"] = round(time.time() - t0, 1)
        clips.append(r)
        print(f" 场景 {len(r['scenes'])} / 静音 {len(r['silence'])} / "
              f"黑帧 {len(r['black'])}  ({r['elapsed_s']}s)")

    total_sc = sum(len(r["scenes"]) for r in clips)
    total_sil = sum(len(r["silence"]) for r in clips)
    total_sil_dur = sum(s["dur"] for r in clips for s in r["silence"])
    summary = {
        "directory": str(d), "n_files": len(clips),
        "params": {"scene_threshold": a.scene_threshold, "noise_db": a.noise_db,
                   "min_silence": a.min_silence, "prefer_proxy": a.prefer_proxy},
        "total_scenes": total_sc, "total_silence_spans": total_sil,
        "total_silence_s": round(total_sil_dur, 1),
        "elapsed_s": round(time.time() - t_all, 1),
        "clips": clips,
    }
    Path(a.out).write_text(json.dumps(summary, ensure_ascii=False, indent=2),
                           encoding="utf-8")

    print(f"\n合计：场景 {total_sc} 处 / 静音 {total_sil} 段（{total_sil_dur/60:.1f} 分）"
          f" / 总耗时 {summary['elapsed_s']}s")
    print(f"索引已写入 {a.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())