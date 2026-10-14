#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
素材清点（inventory）—— 流水线第 1 步。

对全流程的意义：
    后面所有决策（选片、切点、阈值标定）都建立在「素材到底是什么规格」之上。
    这一步必须全自动、可重复、结果落盘，且**不修改任何源文件**。

针对 DJI 器材的实测发现：
    DJI 会为每个 MP4 同时写一个同名 .LRF —— 这是低码率代理文件。
    也就是说「代理文件生成」这一步**不需要自己做**，直接拿 LRF 做分析即可。
    这能省掉一次全量转码（本例 4 GB 素材，省下大量时间和磁盘）。

用法：
    python inventory.py <目录> [--match 正则] [--out inventory.json]
"""
from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from capabilities import find_ffprobe, find_ffprobe            # noqa: E402

VIDEO_EXT = {".mp4", ".mov", ".mkv", ".avi", ".m4v"}
PROXY_EXT = {".lrf"}                            # DJI 低码率代理
IMAGE_EXT = {".jpg", ".jpeg", ".png", ".dng", ".webp"}
AUDIO_EXT = {".wav", ".mp3", ".m4a", ".aac", ".flac"}


def probe(ffprobe: str, path: Path) -> dict:
    """只取需要的字段，避免 404 个文件逐个解析大 JSON。"""
    cmd = [ffprobe, "-v", "error",
           "-show_entries",
           "format=duration,size,bit_rate:"
           "stream=index,codec_type,codec_name,width,height,r_frame_rate,"
           "sample_rate,channels,bit_rate",
           "-of", "json", str(path)]
    try:
        p = subprocess.run(cmd, capture_output=True, text=True,
                           encoding="utf-8", errors="replace", timeout=60)
    except subprocess.TimeoutExpired:
        return {"error": "ffprobe 超时"}
    if p.returncode != 0:
        return {"error": (p.stderr or "").strip().splitlines()[-1:] or ["ffprobe 失败"]}
    try:
        info = json.loads(p.stdout or "{}")
    except json.JSONDecodeError:
        return {"error": "ffprobe 输出无法解析"}

    out: dict = {}
    fmt = info.get("format", {})
    try:
        out["duration"] = round(float(fmt.get("duration", 0) or 0), 3)
    except (TypeError, ValueError):
        out["duration"] = 0.0
    try:
        out["bitrate_kbps"] = round(int(fmt.get("bit_rate", 0)) / 1000)
    except (TypeError, ValueError):
        out["bitrate_kbps"] = 0

    for st in info.get("streams", []):
        ct = st.get("codec_type")
        if ct == "video" and "width" not in out:
            out["width"] = int(st.get("width", 0) or 0)
            out["height"] = int(st.get("height", 0) or 0)
            out["vcodec"] = st.get("codec_name")
            fr = st.get("r_frame_rate", "0/1")
            try:
                n, d = fr.split("/")
                out["fps"] = round(float(n) / float(d), 3) if float(d) else 0
            except (ValueError, ZeroDivisionError):
                out["fps"] = 0
        elif ct == "audio" and "acodec" not in out:
            out["acodec"] = st.get("codec_name")
            out["sample_rate"] = int(st.get("sample_rate", 0) or 0)
            out["channels"] = int(st.get("channels", 0) or 0)
    return out


def scan(directory: Path, match: str | None = None) -> dict:
    """扫描目录，配对 MP4 与代理文件，逐个探测。

    不做任何写操作 —— 源素材在流水线里始终视为不可变（这条来自调研：
    DaVinci Resolve MCP 把「不修改源素材」定为无例外的硬约束）。
    """
    ffprobe = find_ffprobe()
    if not ffprobe:
        raise FileNotFoundError("找不到 ffprobe")

    rx = re.compile(match) if match else None
    files = [f for f in sorted(directory.iterdir()) if f.is_file()]
    if rx:
        files = [f for f in files if rx.search(f.name)]

    videos: list[dict] = []
    proxies: list[dict] = []
    images: list[dict] = []
    other: list[dict] = []

    for f in files:
        ext = f.suffix.lower()
        stem = f.stem
        rec = {"name": f.name, "stem": stem, "size_mb": round(f.stat().st_size / 1024 / 1024, 1)}
        if ext in PROXY_EXT:
            rec.update(probe(str(ffprobe), f))
            proxies.append(rec)
        elif ext in VIDEO_EXT:
            rec.update(probe(str(ffprobe), f))
            videos.append(rec)
        elif ext in IMAGE_EXT:
            images.append(rec)
        elif ext in AUDIO_EXT:
            rec.update(probe(str(ffprobe), f))
            other.append(rec)

    # 把 LRF 与 MP4 配对（同名即同一镜头）
    pmap = {p["stem"]: p for p in proxies}
    for v in videos:
        pr = pmap.get(v["stem"])
        if pr:
            v["proxy"] = {"name": pr["name"], "size_mb": pr["size_mb"],
                          "width": pr.get("width"), "height": pr.get("height")}
            if v.get("size_mb") and pr.get("size_mb"):
                v["proxy_ratio"] = round(pr["size_mb"] / v["size_mb"], 3)

    total = sum(v["size_mb"] for v in videos)
    total_dur = sum(v.get("duration", 0) for v in videos)
    with_proxy = sum(1 for v in videos if "proxy" in v)

    return {
        "directory": str(directory),
        "n_videos": len(videos), "n_proxies": len(proxies),
        "n_images": len(images), "n_other": len(other),
        "total_gb": round(total / 1024, 2),
        "total_duration_s": round(total_dur, 1),
        "videos_with_proxy": with_proxy,
        "videos": videos, "images": images, "audio": other,
    }


def fmt_dur(s: float) -> str:
    s = int(round(s))
    return f"{s//60}:{s%60:02d}"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("directory")
    ap.add_argument("--match", default=None, help="文件名正则过滤")
    ap.add_argument("--out", default=None)
    ap.add_argument("--json", action="store_true", help="只输出 JSON")
    a = ap.parse_args()

    d = Path(a.directory)
    if not d.is_dir():
        print(f"❌ 目录不存在: {d}")
        return 1

    inv = scan(d, a.match)

    if a.out:
        Path(a.out).write_text(json.dumps(inv, ensure_ascii=False, indent=2),
                               encoding="utf-8")
    if a.json:
        print(json.dumps(inv, ensure_ascii=False, indent=2))
        return 0

    print(f"\n素材清点: {inv['directory']}")
    print(f"  视频 {inv['n_videos']} 个 / 代理 {inv['n_proxies']} 个 / 图片 {inv['n_images']} 个")
    print(f"  合计 {inv['total_gb']} GB，总时长 {fmt_dur(inv['total_duration_s'])}")
    print(f"  带代理的视频: {inv['videos_with_proxy']}/{inv['n_videos']}")
    if inv["videos"]:
        v0 = inv["videos"][0]
        print(f"  规格: {v0.get('width')}x{v0.get('height')} @{v0.get('fps')}fps "
              f"{v0.get('vcodec')} / 音频 {v0.get('acodec')} "
              f"{v0.get('sample_rate')}Hz {v0.get('channels')}ch")
        if v0.get("proxy"):
            px = v0["proxy"]
            print(f"  代理规格: {px.get('width')}x{px.get('height')}  "
                  f"体积比 {v0.get('proxy_ratio')}")
    print()
    print(f"  {'文件名':<42}{'时长':>7}{'MB':>9}{'分辨率':>12}{'码率':>10}")
    print("  " + "-" * 82)
    for v in inv["videos"]:
        res = f"{v.get('width')}x{v.get('height')}" if v.get("width") else "?"
        print(f"  {v['name']:<42}{fmt_dur(v.get('duration', 0)):>7}"
              f"{v['size_mb']:>9}{res:>12}"
              f"{str(v.get('bitrate_kbps','?'))+'k':>10}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())