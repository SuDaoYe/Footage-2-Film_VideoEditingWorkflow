#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
转写分析 —— 幻觉过滤 + 无语音间隔统计。

为什么单独一个脚本：**「过滤幻觉」是前置条件，不是优化。**
战场素材实测 Whisper 幻觉率 38%（室内简报 0–3%）。幻觉会把真实的无语音间隔**填满**，
不过滤会得出「0 段无交互」的完全相反结论 —— 这是本工作流最贵的一次教训。

链条：
    转写 → 过滤幻觉 → 找无语音间隔 → 【另一步】抽帧核对 → 才能写进 EDL

用法：
    python analyze_transcript.py --dir 转写/ --durations "0308=1151.0,0310=220.8"
    python analyze_transcript.py --dir 转写/ --tags 0307,0308,0310 --min-gap 5 --json
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from dataclasses import dataclass, asdict
from pathlib import Path

RE_TIME = re.compile(r"(\d{2}):(\d{2}):(\d{2})[,.](\d{3})\s*-->\s*(\d{2}):(\d{2}):(\d{2})[,.](\d{3})")

HALLUCINATION_PATTERNS = [
    # —— 字幕组 / 平台水印类 ——
    r"字幕\s*[製制]作", r"字幕\s*[組组]", r"字幕[:：]", r"翻譯[:：]", r"校对",
    r"訂閱", r"按讚", r"点赞", r"分享", r"請不吝", r"请不吝", r"收看",
    r"^\s*MING\s*PAO", r"Amara\.org",
    # —— 结尾套话：Whisper 在带字幕语料上训练过，听不清就吐 YouTube 式结语 ——
    # 必须覆盖变体，否则会混进可信段，把真实的静音间隔填满。
    r"^\s*[（(]?\s*(謝謝|感谢|多谢|感謝)[^）)]{0,8}[!！。~～]*\s*[)）]?\s*$",
    r"^\s*[（(]?\s*(下次再見|下次再见|下回見|下回见|下集見|下集见|再見|再见)[^）)]{0,4}[!！。~～]*\s*[)）]?\s*$",
    r"^\s*[（(]?\s*(拜拜|掰掰|bye\s*bye)[^）)]{0,4}[!！。~～]*\s*[)）]?\s*$",
    # —— 纯音效/语气括号 ——
    r"^\s*[（(]\s*(台語|台语|鼓掌|音樂|音乐|笑聲|笑声|笑|嘆氣|叹气)\s*[)）]\s*$",
    r"^\s*[（(]\s*$",
]
_HALL_RE = [re.compile(p) for p in HALLUCINATION_PATTERNS]
_PAREN_RE = re.compile(r"^\s*[（(].*[)）]\s*$")


@dataclass
class Seg:
    start: float
    end: float
    text: str


def _t(h, m, s, ms) -> float:
    return int(h) * 3600 + int(m) * 60 + int(s) + int(ms) / 1000.0


def parse_srt(path: Path) -> list[Seg]:
    raw = path.read_text(encoding="utf-8-sig", errors="replace")
    segs: list[Seg] = []
    for b in re.split(r"\n\s*\n", raw.replace("\r\n", "\n")):
        lines = [ln for ln in b.split("\n") if ln.strip()]
        ti = next((i for i, ln in enumerate(lines) if RE_TIME.search(ln)), None)
        if ti is None:
            continue
        m = RE_TIME.search(lines[ti])
        txt = " ".join(lines[ti + 1:]).strip()
        if txt:
            segs.append(Seg(_t(*m.group(1, 2, 3, 4)), _t(*m.group(5, 6, 7, 8)), txt))
    return sorted(segs, key=lambda s: s.start)


def merge_dupes(segs: list[Seg], max_gap: float = 0.35) -> list[Seg]:
    if not segs:
        return []
    out = [segs[0]]
    for s in segs[1:]:
        p = out[-1]
        if s.start - p.end <= max_gap and (s.end - s.start) < 1.2:
            out[-1] = Seg(p.start, max(p.end, s.end), (p.text + s.text).strip())
        else:
            out.append(s)
    return out


def classify(segs: list[Seg]) -> tuple[list[Seg], list[Seg], list[Seg]]:
    good, hall, unsure = [], [], []
    for s in segs:
        if any(r.search(s.text) for r in _HALL_RE):
            hall.append(s)
        elif _PAREN_RE.match(s.text):
            unsure.append(s)
        else:
            good.append(s)
    return good, hall, unsure


def gaps(segs: list[Seg], total: float | None, min_gap: float) -> list[dict]:
    out = []
    if not segs:
        return out
    if segs[0].start >= min_gap:
        out.append({"start": 0.0, "end": round(segs[0].start, 2),
                    "dur": round(segs[0].start, 2), "where": "片头"})
    for a, b in zip(segs, segs[1:]):
        d = b.start - a.end
        if d >= min_gap:
            out.append({"start": round(a.end, 2), "end": round(b.start, 2),
                        "dur": round(d, 2), "where": "片中"})
    if total and total - segs[-1].end >= min_gap:
        out.append({"start": round(segs[-1].end, 2), "end": round(total, 2),
                    "dur": round(total - segs[-1].end, 2), "where": "片尾"})
    return out


def fmt(t: float) -> str:
    m, s = divmod(int(t), 60)
    return f"{m}:{s:02d}"


def main() -> int:
    ap = argparse.ArgumentParser(
        description="转写分析：幻觉过滤 + 无语音间隔统计（红线 1 的执行者）")
    ap.add_argument("--dir", required=True, help="转写目录（内含 <tag>.srt）")
    ap.add_argument("--tags", default=None,
                    help="逗号分隔的 tag 列表；默认取目录下所有 *.srt 的文件名")
    ap.add_argument("--durations", default="",
                    help='可选，形如 "0308=1151.0,0310=220.8"，用于算出片尾间隔')
    ap.add_argument("--min-gap", type=float, default=4.0, help="无语音间隔阈值秒（默认 4）")
    ap.add_argument("--out", default=None, help="JSON 输出路径（默认 <dir>/analysis.json）")
    a = ap.parse_args()

    trans = Path(a.dir).resolve()
    if not trans.is_dir():
        print(f"❌ 不是目录: {trans}", file=sys.stderr)
        return 1

    totals: dict[str, float] = {}
    for kv in a.durations.split(","):
        if "=" in kv:
            k, v = kv.split("=", 1)
            totals[k.strip()] = float(v)

    if a.tags:
        tags = [t.strip() for t in a.tags.split(",") if t.strip()]
    else:
        tags = sorted(p.stem for p in trans.glob("*.srt"))
    if not tags:
        print(f"❌ {trans} 下没有 .srt 文件", file=sys.stderr)
        return 1

    report: list[str] = []
    result: dict = {}
    for tag in tags:
        p = trans / f"{tag}.srt"
        if not p.exists():
            report.append(f"[{tag}] 还没有转写结果")
            continue
        allseg = merge_dupes(parse_srt(p))
        good, hall, unsure = classify(allseg)
        g = gaps(good, totals.get(tag), a.min_gap)
        speech = sum(s.end - s.start for s in good)
        span = (good[-1].end - good[0].start) if good else 0
        gap_min = sum(x["dur"] for x in g) / 60

        report += ["", "=" * 74, f"[{tag}]", "=" * 74]
        report.append(f"  原始 {len(allseg)} 条 → 可信 {len(good)} / "
                      f"⚠️幻觉 {len(hall)} / 存疑 {len(unsure)}")
        if allseg:
            report.append(f"  **幻觉占比 {len(hall)/len(allseg)*100:.0f}%**")
        if span > 0:
            report.append(f"  说话占比 {speech/span*100:.0f}%（{fmt(speech)} / {fmt(span)}）")
        report.append(f"  ★ 无语音间隔（≥{a.min_gap}s，{len(g)} 段，合计 {gap_min:.1f} 分）"
                      "  —— 注意：这只是**候选**，必须抽帧核对后才能当无交互段剪掉")
        for x in g:
            bar = "█" * min(40, int(x["dur"] / 2))
            report.append(f"    {fmt(x['start']):>7} → {fmt(x['end']):>7}  "
                          f"{x['dur']:>6.1f}s [{x['where']}] {bar}")
        report.append("  ── 可信字幕全文 ──")
        for s in good:
            report.append(f"    {fmt(s.start):>7}-{fmt(s.end):<7} {s.text}")

        result[tag] = {"segments": [asdict(s) for s in good],
                       "hallucinations": [asdict(s) for s in hall],
                       "unsure": [asdict(s) for s in unsure], "gaps": g,
                       "hallucination_rate": (len(hall) / len(allseg)) if allseg else 0.0}
        print(f"[{tag}] 幻觉 {len(hall)}/{len(allseg)} · 可信 {len(good)} · "
              f"无语音 {len(g)} 段 {gap_min:.1f} 分 · "
              + (f"说话占比 {speech/span*100:.0f}%" if span else "无有效段"))

    out_txt = trans / "分析全文.txt"
    out_json = Path(a.out) if a.out else trans / "analysis.json"
    out_txt.write_text("\n".join(report), encoding="utf-8")
    out_json.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\n全文 → {out_txt}\nJSON → {out_json}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())