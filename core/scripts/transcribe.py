#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
批量转写 —— 用 ffmpeg 自带的 whisper 滤镜（whisper.cpp），不装任何 Python ASR 包。

**为什么这一步是「按意群剪辑」的前提**
    先有声音骨架，再往上贴画面。切点必须落在句界，不能切在词中间 ——
    要做到这一点，就必须先有带时间戳的转写文本。

**三个必须知道的坑（都在这里处理掉了）**
  1. **滤镜里的路径不能带盘符冒号。** `-i` 是普通命令行参数，绝对路径没问题；
     但 `whisper=model=...` 是**滤镜选项**，`C:` 会被解析器在冒号处断开。
     → 解法：cwd 切到模型目录，模型与输出都用相对名，输入音频走绝对路径。
     ⚠️ 这个解法有个连带陷阱：**cwd 变了，所有相对路径都会被解析到模型目录下**。
        所以输入输出路径一律 `.resolve()` 绝对化 —— 本项目在这上面栽过一次，
        11 条素材全报「No such file」。
  2. **中文可用的模型下限是 small。** base 会反复幻觉：
     同一段音频 base 输出五个「你叫了」，small 才给出「看前面 不要玩了」。
  3. **转写结果必须过幻觉过滤再用。** whisper 在带字幕视频语料上训练过，
     遇到听不清的噪声会吐 YouTube 式署名（「字幕製作:貝爾」「謝謝大家」）。
     战场素材实测幻觉率 38%，会把真实的「无语音间隔」填满 —— 见 analyze_transcript.py。

用法：
    python transcribe.py <素材目录或文件...> --out <输出目录>
    python transcribe.py D:/footage --out work --model ggml-small.bin --lang zh
    python transcribe.py D:/footage --out work --txt            # 同时出 .txt 文稿
    python transcribe.py D:/footage --out work --txt --merge-txt 全片文稿
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from capabilities import find_ffmpeg, model_dir, probe                    # noqa: E402

VIDEO_EXT = {".mp4", ".mov", ".mkv", ".avi", ".m4v", ".lrf", ".ts", ".webm"}
DEFAULT_MODEL = "ggml-small.bin"

RE_TIME = re.compile(
    r"(\d{2}):(\d{2}):(\d{2})[,.](\d{3})\s*-->\s*(\d{2}):(\d{2}):(\d{2})[,.](\d{3})")
# 纯音效/标注括号（「(鼓掌)」「(台語)」）—— 留在文稿里没有信息量
RE_PAREN_ONLY = re.compile(r"^\s*[（(].*[)）]\s*$")


def srt_to_lines(srt: Path) -> list[str]:
    """SRT → 纯文本行（不含时间码）。"""
    raw = srt.read_text(encoding="utf-8-sig", errors="replace")
    lines: list[str] = []
    for block in re.split(r"\n\s*\n", raw.replace("\r\n", "\n")):
        rows = [r for r in block.split("\n") if r.strip()]
        ti = next((i for i, r in enumerate(rows) if RE_TIME.search(r)), None)
        if ti is None:
            continue
        text = " ".join(rows[ti + 1:]).strip()
        if text and not RE_PAREN_ONLY.match(text):
            lines.append(text)
    return lines


def write_txt(srt: Path, txt: Path, clean: bool = False) -> tuple[int, int]:
    """返回 (保留行数, 滤掉行数)。clean=True 时套用幻觉过滤规则。"""
    lines = srt_to_lines(srt)
    dropped = 0
    if clean:
        from analyze_transcript import _HALL_RE
        kept = []
        for ln in lines:
            if any(rx.search(ln) for rx in _HALL_RE):
                dropped += 1
            else:
                kept.append(ln)
        lines = kept
    txt.write_text("\n".join(lines) + ("\n" if lines else ""), encoding="utf-8")
    return len(lines), dropped



def collect(inputs: list[str]) -> list[Path]:
    """把「目录或文件」的混合列表展开成待转写的文件清单。"""
    out: list[Path] = []
    for s in inputs:
        p = Path(s)
        if p.is_dir():
            out += sorted(f for f in p.iterdir()
                          if f.is_file() and f.suffix.lower() in VIDEO_EXT)
        elif p.is_file():
            out.append(p)
        else:
            print(f"  ⚠️ 跳过不存在的路径: {p}", file=sys.stderr)
    return out


def extract_audio(ffmpeg: str, src: Path, dst: Path) -> bool:
    """抽音轨：16kHz 单声道 PCM。whisper.cpp 内部就按这个处理，提前转好省一次重采样。"""
    cmd = [ffmpeg, "-hide_banner", "-nostdin", "-y",
           "-i", str(src), "-vn", "-ac", "1", "-ar", "16000",
           "-c:a", "pcm_s16le", str(dst)]
    r = subprocess.run(cmd, capture_output=True, text=True,
                       encoding="utf-8", errors="replace")
    return r.returncode == 0 and dst.exists()


def transcribe_one(ffmpeg: str, wav: Path, tag: str, mdir: Path,
                   model: str, lang: str, out: Path, use_gpu: bool = True) -> Path | None:
    """跑 whisper 滤镜。cwd 固定为模型目录，输入绝对、输出相对。

    ★ use_gpu 默认 True。实测（RTX 4060 / ggml-small / 60 秒音频）：
         use_gpu=true   →   4.2 秒（约 14 倍实时）
         use_gpu=false  → 152.5 秒（约 0.4 倍实时，比实时还慢）
       **36 倍差距**。旧版这里写死 false，导致 2:30 的素材跑了 324 秒。
       构建里没有 CUDA 时 whisper.cpp 会自己退回 CPU，加个失败回退更保险。
    """
    dest_abs = out / f"{tag}.srt"
    if dest_abs.exists():
        return dest_abs
    # ⚠️ 滤镜选项里**不能**出现中文文件名里的特殊字符：
    #      `[` `]` 是滤镜图的引号/分组符，`:` 是选项分隔符。
    #    例：素材名含「[文化阵地]」→
    #      Error parsing filterchain '...destination=【文化阵地】 P1 [文化阵地]理论…
    #    解法：滤镜里只写一个 ASCII 临时名，成功后再改名成真实 tag。
    tmp_name = f"_ftf_{hashlib.md5(tag.encode('utf-8')).hexdigest()[:10]}.srt"
    gpu_arg = "true" if use_gpu else "false"
    cmd = [ffmpeg, "-hide_banner", "-nostdin", "-y",
           "-i", str(wav.resolve()),                       # ★ 绝对化（cwd 会变）
           "-af", (f"whisper=model={model}:language={lang}"
                   f":format=srt:destination={tmp_name}:use_gpu={gpu_arg}"),
           "-f", "null", "-"]
    r = subprocess.run(cmd, capture_output=True, text=True,
                       encoding="utf-8", errors="replace", cwd=str(mdir))
    produced = mdir / tmp_name
    if produced.exists():
        dest_abs.write_bytes(produced.read_bytes())
        produced.unlink(missing_ok=True)
        return dest_abs
    print("      ✗ " + " | ".join((r.stderr or "").strip().splitlines()[-3:]),
          file=sys.stderr)
    return None


def main() -> int:
    ap = argparse.ArgumentParser(description="批量转写为 SRT（ffmpeg whisper 滤镜）")
    ap.add_argument("inputs", nargs="+", help="素材目录或文件，可多个")
    ap.add_argument("--out", required=True, help="输出目录")
    ap.add_argument("--model", default=DEFAULT_MODEL,
                    help=f"ggml 模型文件名（默认 {DEFAULT_MODEL}）")
    ap.add_argument("--lang", default="zh", help="语言（默认 zh）")
    ap.add_argument("--txt", action="store_true",
                    help="同时导出纯文本文稿 <tag>.txt（不含时间码）")
    ap.add_argument("--clean", action="store_true",
                    help="导出 txt 时套用 Whisper 幻觉过滤（去掉「字幕製作:」「謝謝大家」这类）")
    ap.add_argument("--merge-txt", default=None, metavar="NAME",
                    help="把每条文稿按文件名顺序合并成一个 txt，如 全片文稿")
    ap.add_argument("--no-gpu", action="store_true",
                    help="强制 CPU 转写（默认用 GPU；实测无 GPU 时慢 36 倍）")
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args()

    out = Path(a.out).resolve()          # ★ 必须绝对化（cwd 会变）
    out.mkdir(parents=True, exist_ok=True)
    mdir = model_dir()
    ffmpeg = str(find_ffmpeg())

    # 前置检查：这个 ffmpeg 构建到底有没有 whisper 滤镜？
    # 官方发行版通常**没有** —— 不检查的话会跑出难懂的滤镜报错。
    cap = probe()
    if not cap.has_whisper_filter:
        print(f"❌ 当前 ffmpeg 没有 whisper 滤镜，无法转写。\n"
              f"   ffmpeg: {cap.ffmpeg}\n"
              f"   请换用带 --enable-whisper 的构建，或设 FOOTAGE_FFMPEG 指向它。\n"
              f"   参见 docs/部署.md。", file=sys.stderr)
        return 1

    if not (mdir / a.model).exists():
        print(f"❌ 缺少模型 {mdir / a.model}\n"
              f"   下载：见 docs/部署.md（国内请走镜像站）\n"
              f"   或设 FOOTAGE_MODEL_DIR 指向已有模型的目录。", file=sys.stderr)
        return 1

    files = collect(a.inputs)
    if not files:
        print("❌ 没有找到待转写的素材", file=sys.stderr)
        return 1

    print(f"ffmpeg : {cap.ffmpeg}")
    print(f"模型   : {mdir / a.model}")
    print(f"输出   : {out}")
    print(f"待转写 : {len(files)} 条\n")

    results = []
    t_all = time.time()
    for i, src in enumerate(files, 1):
        tag = src.stem
        wav = out / f"{tag}.wav"
        if not wav.exists():
            if not extract_audio(ffmpeg, src, wav):
                print(f"[{i}/{len(files)}] {tag} 抽音轨失败", file=sys.stderr)
                results.append({"file": str(src), "ok": False, "reason": "抽音轨失败"})
                continue
        mb = wav.stat().st_size / 1024 / 1024
        print(f"[{i}/{len(files)}] {tag}  ({mb:.1f} MB) 转写中…", flush=True)
        t0 = time.time()
        srt = transcribe_one(ffmpeg, wav, tag, mdir, a.model, a.lang, out,
                             use_gpu=not a.no_gpu)
        if srt is None and not a.no_gpu:      # GPU 不可用时退回 CPU，别让整批失败
            print("      ↻ GPU 失败，退回 CPU 重试（会慢很多）", flush=True)
            srt = transcribe_one(ffmpeg, wav, tag, mdir, a.model, a.lang, out,
                                 use_gpu=False)
        el = time.time() - t0
        wav.unlink(missing_ok=True)          # 中间 wav 不留
        ok = srt is not None
        n_lines = n_drop = 0
        if ok and a.txt:
            n_lines, n_drop = write_txt(srt, out / f"{tag}.txt", clean=a.clean)
        print(f"      {'✓' if ok else '✗'}  {el:.0f}s"
              + (f"，文稿 {n_lines} 段" if a.txt and ok else "")
              + (f"（滤掉幻觉 {n_drop} 条）" if a.clean and n_drop else "")
              + f"（累计 {(time.time()-t_all)/60:.1f} 分）", flush=True)
        results.append({"file": str(src), "srt": str(srt) if ok else None,
                        "txt": str(out / f"{tag}.txt") if (ok and a.txt) else None,
                        "ok": ok, "seconds": round(el, 1)})

    # 合并文稿：按文件名顺序，每条前面加一个分隔标题
    if a.merge_txt:
        parts: list[str] = []
        for r in results:
            if not r["ok"]:
                continue
            t = out / f"{Path(r['file']).stem}.txt"
            if not t.exists():
                continue
            body = t.read_text(encoding="utf-8").strip()
            if body:
                parts.append(f"===== {Path(r['file']).stem} =====\n{body}")
        merged = out / f"{a.merge_txt}.txt"
        merged.write_text("\n\n".join(parts) + ("\n" if parts else ""), encoding="utf-8")
        print(f"\n合并文稿 → {merged}（{len(parts)} 条）")

    good = sum(1 for r in results if r["ok"])
    print(f"\n完成 {good}/{len(results)}，共 {(time.time()-t_all)/60:.1f} 分钟")
    if a.json:
        print(json.dumps({"out": str(out), "results": results},
                         ensure_ascii=False, indent=2))
    print("\n⚠️ 下一步必须跑 analyze_transcript.py 过滤幻觉 —— "
          "直接用原始 SRT 判断「有没有交互」会得出相反结论。")
    return 0 if good == len(results) else 1


if __name__ == "__main__":
    raise SystemExit(main())