#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
EDL（Edit Decision List）—— 剪辑决策的中间表示。

设计依据（来自调研结论）：
    - **EDL 是单一真相源**：LLM 只产出 EDL，渲染器是纯函数 render(EDL) -> mp4。
      撤销 = 改 JSON 重渲染，天然可复现、可 diff、可缓存。
    - **每段必须带 reason**：学术与工程界一致要求可回溯（UniVA 的 full traceability、
      Crayotter 的工件溯源、video-use 的 edl.json 带 reason 字段）。
    - **切点吸附逐词时间戳**：所以时间用浮点秒，不做帧对齐强制（由渲染器统一到 CFR）。

时间约定：
    - 所有时间对外一律「秒」（float）。剪映草稿那种微秒单位不适合人/LLM 读写。
    - duration 是**时间线时长**（不是素材长度）。
    - 视频片段：source_start + duration*speed 必须落在素材范围内。
    - 图片片段：只需 duration。
"""
from __future__ import annotations

import argparse
import json
import subprocess
from dataclasses import dataclass, field, asdict
from pathlib import Path
from typing import Any

# 允许的 xfade 转场（取 ffmpeg 内置且视觉上常用的子集）
TRANSITIONS = {
    "fade", "fadeblack", "fadewhite", "dissolve", "distance",
    "wipeleft", "wiperight", "wipeup", "wipedown",
    "slideleft", "slideright", "slideup", "slidedown",
    "circleopen", "circleclose", "radial", "smoothleft", "smoothright",
    "pixelize", "hlslice", "hrslice", "vuslice", "vdslice",
}

# Ken Burns 运镜模式
KENBURNS_MODES = {
    "zoom_in", "zoom_out", "pan_left", "pan_right", "pan_up", "pan_down",
    "zoom_in_pan_right", "zoom_out_pan_left", "none",
}


class EDLError(ValueError):
    """EDL 结构或语义错误。渲染前必须全部拦下，不能带着错去跑 ffmpeg。"""


@dataclass
class Transition:
    type: str = "fade"
    duration: float = 0.5


@dataclass
class KenBurns:
    mode: str = "zoom_in"
    amount: float = 0.15          # 缩放幅度（0.15 = 放大到 1.15 倍）
    pan: float = 0.30             # 平移幅度（占可移动范围的比例）


@dataclass
class Grade:
    """片段级调色。用途：把昏暗的室内素材提到可看的程度。

    取值范围与 FFmpeg `eq` 滤镜一致：
        brightness  -1~1（0 = 不变）
        contrast     0~3 （1 = 不变）
        saturation   0~3 （1 = 不变）
        gamma        0.1~10（1 = 不变）
    经验：室内暗部素材常用 brightness≈+0.06、contrast≈1.12、gamma≈1.15，
    但**必须按素材实测**，套用别人的数值通常不是过曝就是still暗。
    """
    brightness: float = 0.0
    contrast: float = 1.0
    saturation: float = 1.0
    gamma: float = 1.0
    note: str = ""

    @property
    def is_identity(self) -> bool:
        return (abs(self.brightness) < 1e-6 and abs(self.contrast - 1) < 1e-6
                and abs(self.saturation - 1) < 1e-6 and abs(self.gamma - 1) < 1e-6)


@dataclass
class Segment:
    asset: str
    duration: float
    reason: str = ""
    source_start: float = 0.0
    speed: float = 1.0
    volume: float = 1.0           # 片段自身音量（视频原声）
    source_audio: bool = True     # 是否携带素材自身的原声
    audio_fade: float = 0.03      # 切点处音频淡入淡出（秒）—— 防爆音，见调研硬规则
    grade: "Grade | None" = None  # 片段级调色
    kenburns: KenBurns | None = None
    transition_in: Transition | None = None

    # 校验后回填
    _resolved_path: str | None = None
    _asset_type: str | None = None
    _xfade_offset: float | None = None
    _index: int = -1


@dataclass
class TextItem:
    text: str
    start: float
    duration: float
    reason: str = ""
    size: int = 64
    color: str = "white"
    y: str = "0.82"               # 0=顶部 1=底部，或 "center"
    x: str = "center"
    stroke: int = 0
    stroke_color: str = "black@0.6"
    fade: float = 0.3


@dataclass
class AudioTrack:
    asset: str
    reason: str = ""
    gain_db: float = -18.0
    fade_in: float = 1.0
    fade_out: float = 2.0
    loop: bool = True
    _resolved_path: str | None = None


@dataclass
class EDL:
    title: str = "untitled"
    reason: str = ""
    canvas: tuple[int, int] = (1080, 1920)
    fps: int = 30
    # 响度目标。TP（真峰值上限）是可调的关键杠杆：
    #   实测高波峰因数素材（如节拍音乐，波峰因数约 17 LU）在 TP=-1.5 时
    #   loudnorm 会被真峰值约束卡住，最多只能推到 -17.9 LUFS，达不到 -16。
    #   放宽到 -0.1 才能到 -16.7。所以这里必须可配，不能写死。
    loudness: dict[str, float] = field(
        default_factory=lambda: {"target_i": -16.0, "target_tp": -1.5, "target_lra": 11.0})
    assets: dict[str, dict[str, Any]] = field(default_factory=dict)
    segments: list[Segment] = field(default_factory=list)
    texts: list[TextItem] = field(default_factory=list)
    audio: list[AudioTrack] = field(default_factory=list)
    base_dir: Path = field(default_factory=Path.cwd)

    def resolve(self, p: str) -> str:
        """素材路径解析：绝对路径原样用，相对路径按 EDL 文件所在目录解析。

        真实项目里工程目录要能整体搬走，所以 EDL 内写相对路径是必须的。
        """
        path = Path(p)
        if path.is_absolute():
            return str(path)
        return str((self.base_dir / path).resolve())

    # ---------------------------------------------------------------- 计算
    @property
    def video_duration(self) -> float:
        """视频轨总时长。转场会让相邻片段重叠，必须减去。"""
        total = 0.0
        for i, s in enumerate(self.segments):
            if i == 0:
                total = s.duration
            else:
                t = s.transition_in.duration if s.transition_in else 0.0
                total = total + s.duration - t
        return total

    def plan_transitions(self) -> None:
        """回填每段的 xfade offset。

        数学：设 L[i] 为拼到第 i 段为止的输出总长，
            L[0] = d[0]
            offset[i] = L[i-1] - t[i]        （xfade 的 offset 是相对已累积结果的时间点）
            L[i] = L[i-1] + d[i] - t[i]
        这是全项目最容易 off-by-one 的地方，所以单独成函数并有断言。
        """
        L = 0.0
        for i, s in enumerate(self.segments):
            s._index = i
            if i == 0:
                s._xfade_offset = 0.0
                L = s.duration
                continue
            t = s.transition_in.duration if s.transition_in else 0.0
            if t > 0:
                if t >= s.duration:
                    raise EDLError(f"段{i} 的转场时长 {t}s 不小于该段时长 {s.duration}s")
                if t >= L:
                    raise EDLError(f"段{i} 的转场时长 {t}s 超过了此前累积时长 {L}s")
                s._xfade_offset = round(L - t, 6)
            else:
                s._xfade_offset = round(L, 6)
            L = L + s.duration - t

    # ---------------------------------------------------------------- 校验
    def validate(self) -> list[str]:
        """返回错误列表（空 = 通过）。所有错误一次报全，不要挤牙膏。"""
        errs: list[str] = []

        if not self.segments:
            errs.append("segments 为空：没有任何要渲染的片段")
        if self.fps <= 0:
            errs.append(f"fps 非法: {self.fps}")
        if self.canvas[0] <= 0 or self.canvas[1] <= 0:
            errs.append(f"canvas 非法: {self.canvas}")
        if self.canvas[0] % 2 or self.canvas[1] % 2:
            errs.append(f"canvas 必须是偶数（yuv420p 要求）: {self.canvas}")

        for i, s in enumerate(self.segments):
            tag = f"段{i}({s.asset})"

            if s.asset not in self.assets:
                errs.append(f"{tag}: 引用了未声明的素材")
                continue
            a = self.assets[s.asset]
            atype = a.get("type", "?")
            s._asset_type = atype
            s._resolved_path = self.resolve(a.get("path", "")) if a.get("path") else None

            if not s._resolved_path or not Path(s._resolved_path).exists():
                errs.append(f"{tag}: 素材文件不存在: {s._resolved_path}")

            if s.duration <= 0:
                errs.append(f"{tag}: duration 必须 > 0，实为 {s.duration}")
            if s.speed <= 0:
                errs.append(f"{tag}: speed 必须 > 0，实为 {s.speed}")
            if not (0.0 <= s.volume <= 4.0):
                errs.append(f"{tag}: volume 超出合理范围 [0,4]，实为 {s.volume}")

            if s.kenburns and atype != "image":
                errs.append(f"{tag}: kenburns 只能用于 image 素材，该素材是 {atype}")
            if s.kenburns and s.kenburns.mode not in KENBURNS_MODES:
                errs.append(f"{tag}: 未知 kenburns.mode={s.kenburns.mode}")
            if atype == "image" and not s.kenburns:
                pass  # 允许静态图片，不强制运镜

            if atype == "video":
                adur = a.get("duration")
                if adur:
                    need = s.source_start + s.duration * s.speed
                    if need > adur + 0.05:      # 容忍 50ms 取整误差
                        errs.append(
                            f"{tag}: 取用范围超出素材 —— 需要到 {need:.3f}s，"
                            f"素材只有 {adur:.3f}s（source_start={s.source_start} "
                            f"+ duration={s.duration} × speed={s.speed}）")

            if s.transition_in and i == 0:
                errs.append(f"{tag}: 第一段不能有 transition_in（没有可转场的前一段）")
            if s.transition_in and s.transition_in.type not in TRANSITIONS:
                errs.append(f"{tag}: 未知转场类型 {s.transition_in.type}")

        if self.video_duration <= 0:
            errs.append(f"视频轨总时长非正: {self.video_duration}")

        for j, t in enumerate(self.texts):
            if t.start < 0:
                errs.append(f"文字{j}: start 不能为负")
            if t.duration <= 0:
                errs.append(f"文字{j}: duration 必须 > 0")
            if t.start + t.duration > self.video_duration + 0.05:
                errs.append(
                    f"文字{j}({t.text!r}): 超出视频结尾 —— "
                    f"结束于 {t.start + t.duration:.3f}s，视频只有 {self.video_duration:.3f}s")

        for k, au in enumerate(self.audio):
            tag = f"音频{k}({au.asset})"
            if au.asset not in self.assets:
                errs.append(f"{tag}: 引用了未声明的素材")
                continue
            au._resolved_path = self.resolve(self.assets[au.asset].get("path", ""))
            if not au._resolved_path or not Path(au._resolved_path).exists():
                errs.append(f"{tag}: 文件不存在: {au._resolved_path}")
            if au.fade_in < 0 or au.fade_out < 0:
                errs.append(f"{tag}: 淡入淡出不能为负")

        if not errs:
            self.plan_transitions()
        return errs

    # ---------------------------------------------------------------- 序列化
    @classmethod
    def from_dict(cls, d: dict) -> "EDL":
        meta = d.get("meta", {}) or {}
        cv = meta.get("canvas", {}) or {}
        edl = cls(
            title=meta.get("title", "untitled"),
            reason=meta.get("reason", ""),
            canvas=(int(cv.get("width", 1080)), int(cv.get("height", 1920))),
            fps=int(meta.get("fps", 30)),
            assets=d.get("assets", {}) or {},
        )
        if isinstance(meta.get("loudness"), dict):
            edl.loudness.update({k: float(v) for k, v in meta["loudness"].items()})
        for s in d.get("segments", []) or []:
            kb = s.get("kenburns")
            tr = s.get("transition_in")
            edl.segments.append(Segment(
                asset=s["asset"],
                duration=float(s["duration"]),
                reason=s.get("reason", ""),
                source_start=float(s.get("source_start", 0.0)),
                speed=float(s.get("speed", 1.0)),
                volume=float(s.get("volume", 1.0)),
                source_audio=bool(s.get("source_audio", True)),
                audio_fade=float(s.get("audio_fade", 0.03)),
                grade=Grade(**{k: v for k, v in s["grade"].items()
                               if k in ("brightness", "contrast", "saturation",
                                        "gamma", "note")}) if s.get("grade") else None,
                kenburns=KenBurns(**kb) if kb else None,
                transition_in=Transition(**tr) if tr else None,
            ))
        for t in d.get("texts", []) or []:
            edl.texts.append(TextItem(
                text=t["text"], start=float(t["start"]), duration=float(t["duration"]),
                reason=t.get("reason", ""), size=int(t.get("size", 64)),
                color=t.get("color", "white"), y=str(t.get("y", "0.82")),
                x=str(t.get("x", "center")), stroke=int(t.get("stroke", 0)),
                stroke_color=t.get("stroke_color", "black@0.6"),
                fade=float(t.get("fade", 0.3)),
            ))
        for a in d.get("audio", []) or []:
            edl.audio.append(AudioTrack(
                asset=a["asset"], reason=a.get("reason", ""),
                gain_db=float(a.get("gain_db", -18.0)),
                fade_in=float(a.get("fade_in", 1.0)),
                fade_out=float(a.get("fade_out", 2.0)),
                loop=bool(a.get("loop", True)),
            ))
        return edl

    @classmethod
    def load(cls, path: str | Path) -> "EDL":
        p = Path(path).resolve()
        raw = json.loads(p.read_text(encoding="utf-8"))
        edl = cls.from_dict(raw)
        edl.base_dir = p.parent
        return edl


# -------------------------------------------------------------------- 素材探测
def probe_media(ffprobe: str, path: str) -> dict:
    """用 ffprobe 读取素材真实属性。校验「取用范围是否超出素材」必须靠它。"""
    cmd = [ffprobe, "-v", "error", "-show_entries",
           "format=duration:stream=codec_type,width,height,r_frame_rate",
           "-of", "json", path]
    p = subprocess.run(cmd, capture_output=True, text=True,
                       encoding="utf-8", errors="replace", timeout=60)
    if p.returncode != 0:
        raise EDLError(f"ffprobe 失败: {path}\n{p.stderr}")
    info = json.loads(p.stdout or "{}")

    dur = 0.0
    try:
        dur = float(info.get("format", {}).get("duration", 0) or 0)
    except (TypeError, ValueError):
        pass

    kind = "?"
    w = h = 0
    for st in info.get("streams", []):
        ct = st.get("codec_type")
        if ct == "video" and kind != "video":
            kind = "video"
            w, h = int(st.get("width", 0)), int(st.get("height", 0))
        elif ct == "audio" and kind == "?":
            kind = "audio"
    return {"duration": round(dur, 4), "width": w, "height": h, "probed_type": kind}


def autofill_assets(edl: EDL, ffprobe: str) -> None:
    """补全 assets 里缺失的 type/duration/width/height。图片没有 duration，保持不变。"""
    for aid, a in edl.assets.items():
        p = a.get("path")
        if not p:
            continue
        a.setdefault("type", "video")
        if a["type"] == "image":
            continue
        if a.get("duration"):
            continue
        try:
            info = probe_media(ffprobe, edl.resolve(p))
            a["duration"] = info["duration"]
            if info["width"]:
                a["width"] = info["width"]
                a["height"] = info["height"]
        except Exception as e:                     # noqa: BLE001
            a["_probe_error"] = str(e)


def main() -> int:
    ap = argparse.ArgumentParser(description="EDL 校验与检视（只读，不改文件）")
    ap.add_argument("--check", required=True, metavar="EDL", help="要校验的 EDL json")
    ap.add_argument("--json", action="store_true", help="以 JSON 输出校验结果")
    a = ap.parse_args()

    e = EDL.load(a.check)
    errs = e.validate()
    if a.json:
        print(json.dumps({
            "ok": not errs,
            "errors": errs,
            "title": e.title,
            "canvas": list(e.canvas),
            "fps": e.fps,
            "segments": len(e.segments),
            "duration": round(e.video_duration, 3),
        }, ensure_ascii=False, indent=2))
    if errs:
        if not a.json:
            print(f"❌ {len(errs)} 个问题：")
            for x in errs:
                print("  -", x)
        return 1
    if not a.json:
        print(f"✅ EDL 校验通过: {e.title}")
        print(f"   画布 {e.canvas[0]}x{e.canvas[1]} @ {e.fps}fps")
        print(f"   视频轨 {len(e.segments)} 段，总时长 {e.video_duration:.3f}s")
        for s in e.segments:
            tr = f" ⟨{s.transition_in.type} {s.transition_in.duration}s @ {s._xfade_offset}s⟩" if s.transition_in else ""
            print(f"     [{s._index}] {s.asset} {s.duration}s{tr}  — {s.reason}")
        for t in e.texts:
            print(f"     文字 {t.start:.2f}~{t.start+t.duration:.2f}s: {t.text!r}")
        for au in e.audio:
            print(f"     音频 {au.asset} gain={au.gain_db}dB — {au.reason}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())