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
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from capabilities import find_ffmpeg, model_dir, probe                    # noqa: E402

VIDEO_EXT = {".mp4", ".mov", ".mkv", ".avi", ".m4v", ".lrf", ".ts", ".webm"}
DEFAULT_MODEL = "ggml-small.bin"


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
                   model: str, lang: str, out: Path) -> Path | None:
    """跑 whisper 滤镜。cwd 固定为模型目录，输入绝对、输出相对。"""
    dest_abs = out / f"{tag}.srt"
    if dest_abs.exists():
        return dest_abs
    dest = f"{tag}.srt"
    cmd = [ffmpeg, "-hide_banner", "-nostdin", "-y",
           "-i", str(wav.resolve()),                       # ★ 绝对化（cwd 会变）
           "-af", (f"whisper=model={model}:language={lang}"
                   f":format=srt:destination={dest}:use_gpu=false"),
           "-f", "null", "-"]
    r = subprocess.run(cmd, capture_output=True, text=True,
                       encoding="utf-8", errors="replace", cwd=str(mdir))
    produced = mdir / dest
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
        srt = transcribe_one(ffmpeg, wav, tag, mdir, a.model, a.lang, out)
        el = time.time() - t0
        wav.unlink(missing_ok=True)          # 中间 wav 不留
        ok = srt is not None
        print(f"      {'✓' if ok else '✗'}  {el:.0f}s"
              f"（累计 {(time.time()-t_all)/60:.1f} 分）", flush=True)
        results.append({"file": str(src), "srt": str(srt) if ok else None,
                        "ok": ok, "seconds": round(el, 1)})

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