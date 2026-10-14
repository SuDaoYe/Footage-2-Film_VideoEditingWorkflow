#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
生成最小验证素材 —— 部署后用它自证链路通不通。

**为什么不把测试素材提交进仓库**
    二进制媒体进 git 会让仓库迅速膨胀，而且换台机器还可能因编解码差异对不上。
    改成「脚本现造」：体积为零、可复现、且能在任何机器上生成同样的东西。

**这个样例刻意造出三种情况，用来验证工具真的在干活：**
    clip-a ：明亮的「简报」类素材 —— 有语音节奏的音频
    clip-b ：前亮后暗的素材 —— 用来验证 exposure_scan 能检出偏暗段
    still  ：一张静态图 —— 用来验证图片素材也能进时间线

用法：
    python make_sample.py <输出目录>
"""
from __future__ import annotations

import argparse
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from capabilities import find_ffmpeg                                   # noqa: E402


def _run(cmd: list[str]) -> tuple[bool, str]:
    p = subprocess.run(cmd, capture_output=True, text=True,
                       encoding="utf-8", errors="replace")
    return p.returncode == 0, (p.stderr or "").strip().splitlines()[-3:]


def make_clip(ffmpeg: str, out: Path, dur: int, bright: bool,
              dark_tail: bool = False) -> bool:
    """造一段测试视频。

    亮度用 color 的亮度值控制；dark_tail 让后半段骤暗，
    这样 exposure_scan.py 应当能在后半段报出「偏暗」。
    """
    if dark_tail:
        # 前半亮、后半暗，用 concat 拼
        # 颜色一律用十六进制：ffmpeg 的 color 滤镜不认 `gray60` 这类写法，
        # 只认标准颜色名（gray/silver/…）或 `0xRRGGBB`。用十六进制还能精确控亮度。
        fc = (f"color=c=0x999999:s=640x360:d={dur//2}:r=25[a];"
              f"color=c=0x101010:s=640x360:d={dur - dur//2}:r=25[b];"
              f"[a][b]concat=n=2:v=1:a=0[v]")
    else:
        lvl = "0x999999" if bright else "0x555555"
        fc = f"color=c={lvl}:s=640x360:d={dur}:r=25[v]"

    # 加一层正弦「语音节奏」音频：每 2 秒一个短促音节，便于观察转写/静音行为
    ac = "aevalsrc=exprs='0.4*sin(2*PI*300*t)*exp(-30*mod(t,2))':d=%d:s=48000" % dur

    cmd = [ffmpeg, "-hide_banner", "-nostdin", "-y",
           "-f", "lavfi", "-i", ac,
           "-filter_complex", fc, "-map", "[v]", "-map", "0:a",
           "-c:v", "libx264", "-preset", "veryfast", "-crf", "28",
           "-pix_fmt", "yuv420p",
           "-c:a", "aac", "-b:a", "96k", "-shortest",
           "-t", str(dur), str(out)]
    ok, err = _run(cmd)
    if not ok:
        print("    " + " | ".join(err), file=sys.stderr)
    return ok


def make_still(ffmpeg: str, out: Path) -> bool:
    ok, err = _run([ffmpeg, "-hide_banner", "-nostdin", "-y",
                    "-f", "lavfi", "-i", "color=c=teal:s=640x360:d=1",
                    "-frames:v", "1", str(out)])
    if not ok:
        print("    " + " | ".join(err), file=sys.stderr)
    return ok


def main() -> int:
    ap = argparse.ArgumentParser(description="生成最小验证素材")
    ap.add_argument("outdir", help="输出目录")
    a = ap.parse_args()

    out = Path(a.outdir).resolve()
    out.mkdir(parents=True, exist_ok=True)
    ffmpeg = str(find_ffmpeg())

    print(f"生成到 {out}\n")
    jobs = [
        ("clip-a-明亮.mp4", lambda p: make_clip(ffmpeg, p, 12, True)),
        ("clip-b-前亮后暗.mp4", lambda p: make_clip(ffmpeg, p, 16, True, dark_tail=True)),
        ("still-静态图.png", lambda p: make_still(ffmpeg, p)),
    ]
    bad = 0
    for name, fn in jobs:
        p = out / name
        if fn(p) and p.exists():
            print(f"  ✅ {name:<22} {p.stat().st_size/1024:>8.1f} KB")
        else:
            print(f"  ❌ {name}")
            bad += 1

    print(f"\n{'全部生成成功' if not bad else f'{bad} 个失败'}。")
    print("下一步：跑 docs/最小验证样例.md 里的验证步骤。")
    return 1 if bad else 0


if __name__ == "__main__":
    raise SystemExit(main())