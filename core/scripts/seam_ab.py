#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
切点爆音 A/B 实测 —— 验证「每个切点加 30ms audio fade」到底有没有用。

为什么要做这个：用户决定「音频直接用原声」。原声已在 0 dBFS 削顶，
而切点是用**视觉信号**选的，必然会把音频拦腰砍断。调研里 video-use 的硬规则
是「每个切点加 30ms audio fade 防爆音」—— 但那是别人的经验，这里实测一遍。

判据：切点附近的**最大相邻采样跳变**（|x[n]-x[n-1]|）。
爆音在波形上就是采样值的突跳，所以这个量直接对应听感上的「啪」。
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
from capabilities import find_ffmpeg                                # noqa: E402

SR = 48000
WINDOW = 0.15          # 切点前后各取 0.15s


def decode_seam(ffmpeg: str, path: Path, t: float) -> np.ndarray:
    """抽出切点附近单声道 PCM。"""
    cmd = [ffmpeg, "-hide_banner", "-nostdin", "-v", "error",
           "-ss", f"{max(0.0, t - WINDOW):.4f}", "-t", f"{WINDOW*2:.4f}",
           "-i", str(path), "-vn", "-ac", "1", "-ar", str(SR),
           "-f", "s16le", "-"]
    p = subprocess.run(cmd, capture_output=True)
    return np.frombuffer(p.stdout, dtype=np.int16).astype(np.float64)


def max_jump(x: np.ndarray) -> float:
    if x.size < 2:
        return 0.0
    return float(np.max(np.abs(np.diff(x))))


def boundary_jump(x: np.ndarray, win: float = WINDOW, sr: int = SR,
                  band_ms: float = 1.0) -> float:
    """只测**切点边界附近**的采样跳变。

    ⚠️ 判据修正：初版在整个 ±0.15s 窗口里取最大跳变，结果分辨不出淡化有无 ——
    因为原声本身在 0 dBFS 削顶，窗口内到处都是巨大的自然瞬态，
    把边界那一处的接缝完全淹没。
    爆音是**边界处**的突变，所以只需看边界前后约 1ms。
    """
    n_cut = int(win * sr)
    band = max(2, int(band_ms / 1000.0 * sr))
    lo = max(0, n_cut - band)
    hi = min(x.size, n_cut + band)
    if hi - lo < 2:
        return 0.0
    return float(np.max(np.abs(np.diff(x[lo:hi]))))


def rms(x: np.ndarray) -> float:
    return float(np.sqrt(np.mean(x ** 2))) if x.size else 0.0


def _cuts_from_edl(edl_path: Path) -> list[float]:
    """从 EDL 算出硬切点的输出时间轴位置（只取没有转场的段边界）。"""
    edl = json.loads(edl_path.read_text(encoding="utf-8"))
    cuts, t = [], 0.0
    for i, s in enumerate(edl.get("segments", [])):
        d = float(s["duration"])
        if i > 0 and not s.get("transition_in"):
            cuts.append(t)
        t += d
    return cuts


def main() -> int:
    ap = argparse.ArgumentParser(
        description="切点爆音 A/B 实测：验证「每个切点加 30ms 音频淡化」的效果")
    ap.add_argument("--edl", required=True, help="EDL 文件（用来取硬切点位置）")
    ap.add_argument("--a", required=True, help="有淡化的成片")
    ap.add_argument("--b", default=None, help="无淡化的对照成片（可选）")
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args()

    ff = str(find_ffmpeg())
    edl_path, pa = Path(a.edl), Path(a.a)
    for f in (edl_path, pa):
        if not f.exists():
            print(f"❌ 不存在: {f}", file=sys.stderr)
            return 1
    cuts = _cuts_from_edl(edl_path)
    if not cuts:
        print("❌ 这条 EDL 没有硬切点（全是转场），无法做接缝测量", file=sys.stderr)
        return 1

    variants = [("A_有淡化", pa)]
    if a.b and Path(a.b).exists():
        variants.append(("B_无淡化", Path(a.b)))

    print("=" * 72)
    print("切点爆音 A/B 实测（判据：切点边界附近的最大相邻采样跳变）")
    print("=" * 72)
    print(f"硬切点: {[round(c, 2) for c in cuts]}  采样率 {SR}\n")
    print(f"{'版本':<14}{'切点':>8}{'边界跳变':>12}{'窗口最大跳变':>14}{'局部RMS':>12}")
    print("-" * 72)

    results: dict[str, list] = {}
    for name, path in variants:
        rows = []
        for c in cuts:
            x = decode_seam(ff, path, c)
            bj, j, r = boundary_jump(x), max_jump(x), rms(x)
            rows.append((c, bj, j, r))
            print(f"{name:<14}{c:>8.2f}{bj:>12.0f}{j:>14.0f}{r:>12.0f}")
        results[name] = rows

    summary = {"cuts": cuts, "variants": {}}
    if len(results) == 2:
        (n0, v0), (n1, v1) = list(results.items())
        a0 = [r[1] for r in v0]
        b0 = [r[1] for r in v1]
        print()
        print(f"  {n0} 平均边界跳变: {np.mean(a0):.0f}")
        print(f"  {n1} 平均边界跳变: {np.mean(b0):.0f}")
        if np.mean(b0) > 0:
            red = (1 - np.mean(a0) / np.mean(b0)) * 100
            print(f"  → 30ms 淡化把切点边界跳变降低了 {red:.1f}%")
            print("     （这才是爆音的量度；窗口最大跳变由原声自然瞬态主导，不反映接缝）")
            summary["reduction_pct"] = round(red, 1)
    for n, v in results.items():
        summary["variants"][n] = [{"t": r[0], "boundary_jump": r[1],
                                   "window_max_jump": r[2], "rms": r[3]} for r in v]
    if a.json:
        print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())