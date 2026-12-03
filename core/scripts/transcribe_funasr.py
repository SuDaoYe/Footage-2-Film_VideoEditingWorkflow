#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
批量转写（FunASR / SenseVoice 后端）—— **中文推荐走这一条**。

**为什么有第二个转写脚本**

    原来那条用 ffmpeg 的 whisper 滤镜 + ggml-small。中文实测不够用：
    同音错字多（「肯援助李罗一」=「啃原著、啃马列」）、繁简混杂、
    断句碎。FunASR 官方历史评测（184 条中文长音频，CER）：

        SenseVoice-Small        7.81%     ← 本脚本默认
        Fun-ASR-Nano            8.06%
        Paraformer-Large       10.18%
        Whisper-large-v3       20.02%
        Whisper-large-v3-turbo 21.71%

    而 whisper.cpp 的 **small** 比 whisper-large-v3 还弱一档。
    实测同一段 60 秒中文讲座：

        whisper-small  ： 专名/数字/术语大量错，「求是」→「求视」，
                          人名错，出现无法还原的乱码短语
        SenseVoiceSmall： 专名、书名号、数字（677个亿、1.3亿条）全对，
                          带标点，13–25 倍实时

**什么时候仍用 transcribe.py（whisper）**

    - 装不上 torch（本脚本依赖 funasr + torch，约 2–3 GB）
    - 需要 whisper 生态的东西（多语种混说、翻译成英文）
    - 只想要一个最小依赖的链路

用法：
    python transcribe_funasr.py <素材目录或文件...> --out 转写/
    python transcribe_funasr.py D:/footage --out 转写 --txt --clean --merge-txt 全部文稿
    python transcribe_funasr.py D:/footage --out 转写 --device cpu     # 无显卡时

输出：
    <tag>.txt   纯文本文稿，一句一行（**主要产物**）
    <tag>.srt   带时间码（句级）
"""
from __future__ import annotations

import argparse
import contextlib
import io
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from capabilities import find_ffmpeg, work_dir                            # noqa: E402

VIDEO_EXT = {".mp4", ".mov", ".mkv", ".avi", ".m4v", ".lrf", ".ts", ".webm"}
DEFAULT_MODEL = "iic/SenseVoiceSmall"
DEFAULT_VAD = "fsmn-vad"
DEFAULT_PUNC = "ct-punc"

# SenseVoice 输出的富文本标签：<|zh|><|NEUTRAL|><|Speech|><|withitn|>
RE_RICH_TAG = re.compile(r"<\|[^|]*\|>")
# 连续重复的标点（SenseVoice 常出「，，，」「。。」「，。」这种混合串）
RE_DUP_PUNC = re.compile(r"[，,。、！!？?；;：:]{2,}")


def _pick_punc(m: re.Match) -> str:
    """一串标点里挑最有信息量的一个。句号 > 问号 > 感叹号 > 逗号。"""
    s = m.group(0)
    for ch in ("。", "？", "！"):
        if ch in s:
            return ch
    if "?" in s:
        return "？"
    if "!" in s:
        return "！"
    return s[0]
# 句末标点，用于切句
RE_SENT_END = re.compile(r"(?<=[。！？!?])")


def log(msg: str) -> None:
    print(msg, flush=True)


def collect(inputs: list[str]) -> list[Path]:
    out: list[Path] = []
    for s in inputs:
        p = Path(s).resolve()
        if p.is_dir():
            out += sorted(f for f in p.iterdir()
                          if f.is_file() and f.suffix.lower() in VIDEO_EXT)
        elif p.is_file():
            out.append(p)
        else:
            print(f"  ⚠️ 跳过不存在的路径: {p}", file=sys.stderr)
    return out


def extract_audio(ffmpeg: str, src: Path, dst: Path) -> bool:
    """16kHz 单声道 PCM。FunASR 内部就是这个采样率。"""
    cmd = [ffmpeg, "-hide_banner", "-nostdin", "-y",
           "-i", str(src), "-vn", "-ac", "1", "-ar", "16000",
           "-c:a", "pcm_s16le", str(dst)]
    r = subprocess.run(cmd, capture_output=True)
    return r.returncode == 0 and dst.exists()


def clean_text(t: str) -> str:
    t = RE_RICH_TAG.sub("", t)
    t = RE_DUP_PUNC.sub(_pick_punc, t)
    t = t.replace(" ", "").strip()
    return t


def to_sentences(t: str) -> list[str]:
    """一段文字切成一句一行，便于当文稿读。

    切句后会出现「。，我们……」→ 第二句以逗号开头的情况，要把行首标点剥掉。
    """
    parts = [p.strip() for p in RE_SENT_END.split(t)]
    out = []
    for p in parts:
        p = RE_LEAD_PUNC.sub("", p).strip()
        if p and not RE_PAREN_ONLY.match(p):
            out.append(p)
    return out


RE_PAREN_ONLY = re.compile(r"^\s*[（(][^)）]*[)）]\s*[。，]?\s*$")
RE_LEAD_PUNC = re.compile(r"^[，,。、；;：:！!？?~～\s]+")


def fmt_ts(ms: float) -> str:
    s, ms = divmod(int(ms), 1000)
    m, s = divmod(s, 60)
    h, m = divmod(m, 60)
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


def write_srt(chunks: list[dict], dst: Path) -> None:
    rows = []
    for i, c in enumerate(chunks, 1):
        txt = clean_text(c.get("text", ""))
        if not txt:
            continue
        rows.append(f"{len(rows)+1}\n{fmt_ts(c['start'])} --> {fmt_ts(c['end'])}\n{txt}\n")
    dst.write_text("\n".join(rows), encoding="utf-8")


def main() -> int:
    ap = argparse.ArgumentParser(description="批量转写（FunASR SenseVoice，中文推荐）")
    ap.add_argument("inputs", nargs="+", help="素材目录或文件，可多个")
    ap.add_argument("--out", required=True, help="输出目录")
    ap.add_argument("--model", default=DEFAULT_MODEL, help=f"ASR 模型（默认 {DEFAULT_MODEL}）")
    ap.add_argument("--vad", default=DEFAULT_VAD, help=f"VAD 模型（默认 {DEFAULT_VAD}）")
    ap.add_argument("--punc", default=DEFAULT_PUNC, help=f"标点模型（默认 {DEFAULT_PUNC}）")
    ap.add_argument("--device", default="cuda", choices=["cuda", "cpu", "mps"])
    ap.add_argument("--txt", action="store_true", help="导出纯文本文稿 <tag>.txt（一句一行）")
    ap.add_argument("--clean", action="store_true",
                    help="套用 Whisper/静音段幻觉过滤（去掉「字幕製作:」「謝謝大家」这类）")
    ap.add_argument("--merge-txt", default=None, metavar="NAME",
                    help="把每条文稿按文件名顺序合并成一个 txt")
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args()

    # 依赖在函数内导入：没装的人不该连 --help 都看不到
    try:
        from funasr import AutoModel
    except ImportError as e:
        print(f"❌ 需要 funasr：pip install funasr modelscope torch\n   ({e})", file=sys.stderr)
        return 1

    out = Path(a.out).resolve()
    out.mkdir(parents=True, exist_ok=True)
    wd = work_dir(out) / "_asr"
    wd.mkdir(parents=True, exist_ok=True)
    ffmpeg = str(find_ffmpeg())

    files = collect(a.inputs)
    if not files:
        print("❌ 没有找到待转写的素材", file=sys.stderr)
        return 1

    log(f"模型   : {a.model}  + {a.vad}  + {a.punc}")
    log(f"设备   : {a.device}")
    log(f"输出   : {out}")
    log(f"待转写 : {len(files)} 条\n")

    t_load = time.time()
    with contextlib.redirect_stderr(io.StringIO()):      # funasr 日志太吵
        model = AutoModel(model=a.model, vad_model=a.vad, punc_model=a.punc,
                          device=a.device, disable_update=True,
                          disable_log=True, log_level="ERROR")
    log(f"模型就绪，用时 {time.time()-t_load:.1f}s\n")

    results = []
    t_all = time.time()
    for i, src in enumerate(files, 1):
        tag = src.stem
        txt_path = out / f"{tag}.txt"
        srt_path = out / f"{tag}.srt"
        if srt_path.exists() and (not a.txt or txt_path.exists()):
            log(f"[{i}/{len(files)}] {tag}  已有产物，跳过")
            results.append({"file": str(src), "ok": True, "skipped": True})
            continue

        wav = wd / f"{tag}.wav"
        if not wav.exists() and not extract_audio(ffmpeg, src, wav):
            log(f"[{i}/{len(files)}] {tag}  抽音轨失败")
            results.append({"file": str(src), "ok": False, "reason": "抽音轨失败"})
            continue

        log(f"[{i}/{len(files)}] {tag}  ({wav.stat().st_size/1024/1024:.1f} MB) 转写中…")
        t0 = time.time()
        try:
            with contextlib.redirect_stderr(io.StringIO()):
                r = model.generate(input=str(wav), language="zh", use_itn=True,
                                   batch_size_s=60, merge_vad=True,
                                   merge_length_s=15, sentence_timestamp=True)
        except Exception as e:                                  # noqa: BLE001
            log(f"      ✗ {type(e).__name__}: {e}")
            results.append({"file": str(src), "ok": False, "reason": str(e)})
            continue

        el = time.time() - t0
        item = r[0] if r else {}
        full = clean_text(item.get("text", ""))
        chunks = item.get("sentence_info") or []
        write_srt(chunks, srt_path)

        n_lines = n_drop = 0
        if a.txt:
            sents = to_sentences(full)
            if a.clean:
                from analyze_transcript import _HALL_RE
                kept = []
                for s in sents:
                    if any(rx.search(s) for rx in _HALL_RE):
                        n_drop += 1
                    else:
                        kept.append(s)
                sents = kept
            txt_path.write_text("\n".join(sents) + ("\n" if sents else ""), encoding="utf-8")
            n_lines = len(sents)

        rate = (len(chunks) and el) and (60 / el) or 0
        log(f"      ✓  {el:.0f}s · 文稿 {n_lines} 句 · {len(chunks)} 段"
            + (f"（滤掉幻觉 {n_drop} 条）" if n_drop else "")
            + f"（累计 {(time.time()-t_all)/60:.1f} 分）")
        results.append({"file": str(src), "srt": str(srt_path),
                        "txt": str(txt_path) if a.txt else None,
                        "ok": True, "seconds": round(el, 1)})

    if a.merge_txt:
        parts = []
        for r in results:
            if not r.get("ok"):
                continue
            t = out / f"{Path(r['file']).stem}.txt"
            if not t.exists():
                continue
            body = t.read_text(encoding="utf-8").strip()
            if body:
                parts.append(f"===== {Path(r['file']).stem} =====\n{body}")
        merged = out / f"{a.merge_txt}.txt"
        merged.write_text("\n\n".join(parts) + ("\n" if parts else ""), encoding="utf-8")
        log(f"\n合并文稿 → {merged}（{len(parts)} 条）")

    good = sum(1 for r in results if r.get("ok"))
    log(f"\n完成 {good}/{len(results)}，共 {(time.time()-t_all)/60:.1f} 分钟")
    if a.json:
        print(json.dumps({"out": str(out), "results": results}, ensure_ascii=False, indent=2))
    return 0 if good == len(results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
