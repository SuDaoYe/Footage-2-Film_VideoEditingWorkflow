#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
运行时环境解析 + 能力探测。

这个模块是**唯一**决定「用哪个 ffmpeg / 哪个字体 / 模型在哪 / 产物写哪」的地方。
其他脚本一律从这里 import，不得自己拼路径 —— 否则换台机器就要满地改。

环境变量（全部可选，都有合理默认）：

    FOOTAGE_FFMPEG        ffmpeg 可执行文件路径；不设则查 PATH，再查常见安装位置
    FOOTAGE_FFPROBE       ffprobe 路径；不设则按 ffmpeg 同目录推导
    FOOTAGE_MODEL_DIR     whisper.cpp 模型目录；默认 ~/.cache/footage-to-film/models
    FOOTAGE_FONT          中文字体文件路径；不设则按平台常见字体名搜索
    FOOTAGE_WORK          工作目录（产物落盘处）；默认当前目录下的 .footage-work

设计要点：
  1. **能力必须运行时探测，不能写死。** 实测同一台机器上，仅换一个 ffmpeg 构建，
     h264_nvenc 的可用性就从「否」变「是」（NVENC API 版本取决于编译期头文件，
     不取决于显卡）。所以 video_encoder_args() 依赖 probe() 的结果。
  2. **路径进 ffmpeg 滤镜前必须转义。** `C:\\x` 会被滤镜解析器在冒号处断开
     （报 Unrecognized option），反斜杠会被当转义符吃掉。
     统一走 ff_filter_path()，不要在调用处各写一遍 —— 本项目已在 4 个文件里
     重复过这个函数。
  3. **跨平台。** 字体与缓存目录按平台推导，不假设 Windows。
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path

# ── winget 包目录（Windows 兜底；找不到时按顺序试，全部可被环境变量覆盖）──
_WINGET_HINT = Path(os.environ.get("LOCALAPPDATA", "")) / "Microsoft" / "WinGet" / "Packages"

# ── 中文字体候选（按平台）──────────────────────────────────────────────────
FONT_CANDIDATES = {
    "win32": ["msyh.ttc", "msyhbd.ttc", "simhei.ttf", "simkai.ttf",
              "Deng.ttf", "simsun.ttc"],
    "darwin": ["PingFang.ttc", "Hiragino Sans GB.ttc", "STHeiti Light.ttc",
               "Songti.ttc"],
    "linux": ["NotoSansCJK-Regular.ttc", "NotoSansSC-Regular.otf",
              "wqy-zenhei.ttc", "wqy-microhei.ttc", "DroidSansFallbackFull.ttf"],
}
_LINUX_FONT_DIRS = [
    Path("/usr/share/fonts"), Path("/usr/local/share/fonts"),
    Path.home() / ".fonts", Path.home() / ".local/share/fonts",
]


# ══════════════════════════════════════════════════════════════════════
#  可执行文件定位
# ══════════════════════════════════════════════════════════════════════
def _winget_candidates(name: str) -> list[Path]:
    """在 winget 包目录里找可执行文件（Windows 兜底）。"""
    if not _WINGET_HINT.exists():
        return []
    out: list[Path] = []
    for pat in ("Gyan.FFmpeg*", "BtbN.FFmpeg*"):
        for pkg in _WINGET_HINT.glob(pat):
            out.extend(sorted(pkg.rglob(f"{name}.exe")))
    return out


def find_ffmpeg() -> Path:
    """定位 ffmpeg。顺序：环境变量 → PATH → winget 包目录。"""
    env = os.environ.get("FOOTAGE_FFMPEG")
    if env and Path(env).exists():
        return Path(env)
    found = shutil.which("ffmpeg")
    if found:
        return Path(found)
    for c in _winget_candidates("ffmpeg"):
        if c.exists():
            return c
    raise FileNotFoundError(
        "找不到 ffmpeg。\n"
        "  · Windows:  winget install Gyan.FFmpeg\n"
        "  · macOS:    brew install ffmpeg\n"
        "  · Linux:    apt install ffmpeg\n"
        "  注意：转写需要**带 whisper 滤镜**的构建，官方发行版通常不含，\n"
        "  详见 docs/部署.md。也可用 FOOTAGE_FFMPEG 指定路径。"
    )


def find_ffprobe() -> Path | None:
    """定位 ffprobe。优先同目录（ffmpeg 与 ffprobe 通常一起发布）。"""
    env = os.environ.get("FOOTAGE_FFPROBE")
    if env and Path(env).exists():
        return Path(env)
    found = shutil.which("ffprobe")
    if found:
        return Path(found)
    try:
        sib = find_ffmpeg().with_name("ffprobe" + (".exe" if os.name == "nt" else ""))
        if sib.exists():
            return sib
    except FileNotFoundError:
        pass
    for c in _winget_candidates("ffprobe"):
        if c.exists():
            return c
    return None


# ══════════════════════════════════════════════════════════════════════
#  路径与目录
# ══════════════════════════════════════════════════════════════════════
def ff_filter_path(p: str | Path) -> str:
    """把路径转成能安全放进 ffmpeg **滤镜选项**的形式。

    滤镜解析器在冒号处切分选项、把反斜杠当转义符，所以：
        C:\\Windows\\Fonts\\msyh.ttc   →   C\\:/Windows/Fonts/msyh.ttc
    漏了这一步的典型报错是 `No option name near '...'`，极难懂。
    注意：普通命令行参数（如 `-i`）**不需要**这样转义。
    """
    return str(p).replace("\\", "/").replace(":", "\\:")


def find_cjk_font() -> Path:
    """定位一个可用的中文字体。drawtext/subtitles 不指定字体就画不出中文。"""
    env = os.environ.get("FOOTAGE_FONT")
    if env and Path(env).exists():
        return Path(env)

    if os.name == "nt":
        names = FONT_CANDIDATES["win32"]
        font_dir = Path(os.environ.get("WINDIR", r"C:\Windows")) / "Fonts"
        for n in names:
            p = font_dir / n
            if p.exists():
                return p
    elif sys.platform == "darwin":
        for d in (Path("/System/Library/Fonts"), Path("/Library/Fonts"),
                  Path.home() / "Library/Fonts"):
            for n in FONT_CANDIDATES["darwin"]:
                p = d / n
                if p.exists():
                    return p
    else:
        # 路径里可能带空格，需要 rglob 按文件名找
        for d in _LINUX_FONT_DIRS:
            if not d.exists():
                continue
            for n in FONT_CANDIDATES["linux"]:
                hit = next(d.rglob(n), None)
                if hit:
                    return hit
        try:
            out = subprocess.run(["fc-match", "-f", "%{file}", "sans-serif"],
                                 capture_output=True, text=True, timeout=10)
            if out.returncode == 0 and Path(out.stdout.strip()).exists():
                return Path(out.stdout.strip())
        except (FileNotFoundError, subprocess.TimeoutExpired):
            pass

    raise FileNotFoundError(
        "找不到中文字体。请用 FOOTAGE_FONT 指定一个 .ttf/.ttc/.otf 文件。\n"
        "  · Windows: C:\\Windows\\Fonts\\msyh.ttc\n"
        "  · macOS:   /System/Library/Fonts/PingFang.ttc\n"
        "  · Linux:   /usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc"
    )


def model_dir() -> Path:
    """whisper.cpp 模型目录（不存在则创建）。"""
    env = os.environ.get("FOOTAGE_MODEL_DIR")
    d = Path(env) if env else Path.home() / ".cache" / "footage-to-film" / "models"
    d.mkdir(parents=True, exist_ok=True)
    return d


def work_dir(base: str | Path | None = None) -> Path:
    """产物落盘的工作目录（不存在则创建）。"""
    env = os.environ.get("FOOTAGE_WORK")
    d = Path(base) if base else (Path(env) if env
                                 else Path.cwd() / ".footage-work")
    d.mkdir(parents=True, exist_ok=True)
    return d


# ══════════════════════════════════════════════════════════════════════
#  能力探测
# ══════════════════════════════════════════════════════════════════════
@dataclass
class Capabilities:
    ffmpeg: Path
    ffprobe: Path | None
    version: str = ""
    encoders: list[str] = field(default_factory=list)
    filters: list[str] = field(default_factory=list)
    hw_encoder: str | None = None      # 实测可用的硬件编码器；None 表示只能软编
    hw_note: str = ""                  # 不可用时的原因（必须报给用户，不能静默降级）
    has_whisper_filter: bool = False   # ★ 转写的前提

    def has_filter(self, name: str) -> bool:
        return name in self.filters

    def video_encoder_args(self, quality: str = "medium") -> list[str]:
        """推荐的视频编码参数。有硬件走硬件，否则 libx264。"""
        if self.hw_encoder:
            preset = {"fast": "p2", "medium": "p4", "slow": "p6"}.get(quality, "p4")
            return ["-c:v", self.hw_encoder, "-preset", preset, "-pix_fmt", "yuv420p"]
        preset = {"fast": "veryfast", "medium": "medium", "slow": "slow"}.get(quality, "medium")
        return ["-c:v", "libx264", "-preset", preset, "-crf", "20", "-pix_fmt", "yuv420p"]


def _run(args: list[str], timeout: int = 180) -> tuple[int, str]:
    p = subprocess.run(args, capture_output=True, text=True, encoding="utf-8",
                       errors="replace", timeout=timeout)
    return p.returncode, (p.stdout or "") + (p.stderr or "")


def _try_encoder(ffmpeg: Path, enc: str) -> tuple[bool, str]:
    """真的编一小段来验证编码器可用。

    **只读 `-encoders` 列表是不够的** —— 列表里有不代表驱动支持。
    h264_nvenc 就是这样：列表里有它，但驱动不够新时启动即失败。
    """
    code, out = _run([
        str(ffmpeg), "-hide_banner", "-nostdin", "-y",
        "-f", "lavfi", "-i", "testsrc2=size=320x240:rate=15:duration=1",
        "-c:v", enc, "-f", "null", "-",
    ], timeout=120)
    if code == 0:
        return True, "ok"
    for line in out.splitlines():
        if "Driver does not support" in line or "minimum required Nvidia driver" in line:
            return False, line.strip()
        if "Cannot load" in line or "not found" in line:
            return False, line.strip()
    return False, (out.strip().splitlines() or ["未知错误"])[-1]


def probe(verbose: bool = False) -> Capabilities:
    """探测本机 ffmpeg 能做什么。**每个任务开始时都该跑一次。**"""
    ffmpeg = find_ffmpeg()
    ffprobe = find_ffprobe()

    _, ver_out = _run([str(ffmpeg), "-hide_banner", "-version"])
    version = ver_out.splitlines()[0] if ver_out else "?"

    _, enc_out = _run([str(ffmpeg), "-hide_banner", "-encoders"])
    encoders = [ln.split()[1] for ln in enc_out.splitlines()
                if ln.startswith(" V") and len(ln.split()) > 1]

    _, flt_out = _run([str(ffmpeg), "-hide_banner", "-filters"])
    filters = [ln.split()[1] for ln in flt_out.splitlines()
               if len(ln.split()) > 2 and ln.startswith(" ")]

    cap = Capabilities(ffmpeg=ffmpeg, ffprobe=ffprobe, version=version,
                       encoders=encoders, filters=filters)
    cap.has_whisper_filter = "whisper" in filters

    notes: list[str] = []
    for enc in ("h264_nvenc", "hevc_nvenc", "h264_qsv", "h264_amf",
                "h264_videotoolbox"):
        if enc not in encoders:
            continue
        ok, why = _try_encoder(ffmpeg, enc)
        if ok:
            cap.hw_encoder = enc
            cap.hw_note = f"{enc} 实测可用"
            break
        notes.append(f"{enc}: {why}")
    if not cap.hw_encoder:
        cap.hw_note = ("无可用硬件编码器，回退 libx264。原因："
                       + ("; ".join(notes) if notes else "未发现硬件编码器"))

    if verbose:
        try:
            font = str(find_cjk_font())
        except FileNotFoundError:
            font = "未找到（中文文字会渲染失败）"
        print(json.dumps({
            "ffmpeg": str(cap.ffmpeg),
            "ffprobe": str(cap.ffprobe) if cap.ffprobe else None,
            "version": cap.version,
            "hardware_encoder": cap.hw_encoder,
            "hardware_note": cap.hw_note,
            "whisper_filter": cap.has_whisper_filter,
            "model_dir": str(model_dir()),
            "font": font,
        }, ensure_ascii=False, indent=2))
    return cap


if __name__ == "__main__":
    probe(verbose=True)