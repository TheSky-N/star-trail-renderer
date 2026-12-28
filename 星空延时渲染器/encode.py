# -*- coding: utf-8 -*-
"""星空延时渲染器 · ffmpeg 编码模块

职责：
  * 探测本机 ffmpeg 的能力（编码器、像素格式、容器、硬件加速）并缓存到 caps.json；
  * 把界面上的「编码器 / 容器 / 色深 / 色度」等设置修正为合法组合（normalize）；
  * 构建完整的 ffmpeg 参数（build_args）；
  * 以管道方式把 numpy RGB 帧连续喂给 ffmpeg（EncoderPipe）。

依赖：仅标准库 + numpy（numpy 只用于帧类型检查，未安装时仍可构建参数）。
所有 ffmpeg 调用都使用参数列表（不经 shell），因此中文/空格路径安全。
"""

from __future__ import annotations

import copy
import json
import os
import re
import shutil
import subprocess
import tempfile
import time
from dataclasses import dataclass, replace

try:  # numpy 是运行期必需依赖；导入失败时仍允许构建参数
    import numpy as _np
except Exception:  # pragma: no cover - 仅在缺依赖时发生
    _np = None


# ---------------------------------------------------------------------------
# 常量
# ---------------------------------------------------------------------------

CAPS_VERSION = 1
_MODULE_DIR = os.path.dirname(os.path.abspath(__file__))
CAPS_PATH = os.path.join(_MODULE_DIR, "caps.json")

# Windows 下隐藏 ffmpeg 控制台窗口（GUI 用 pythonw 启动时尤其重要）
_CREATE_NO_WINDOW = 0x08000000 if os.name == "nt" else 0

#: 各编码器的静态能力描述（契约 v1 第 1 节）。
#: 注意：NVIDIA 硬件编码器在探测到可用后才追加进本字典（见 probe）。
VIDEO_CODECS = {
    "h264": dict(
        label="H.264 / AVC（通用）",
        encoder="libx264",
        family="h264",
        containers=("mp4", "mov", "mkv"),
        crf=(0, 51, 18),
        presets={"快速": "fast", "平衡": "medium", "高质量": "slow", "最高质量": "veryslow"},
        combos=[(8, "420"), (8, "422"), (8, "444"), (10, "420"), (10, "422"), (10, "444")],
        depth_default=8,
        chroma_default="420",
    ),
    "h265": dict(
        label="H.265 / HEVC（体积小）",
        encoder="libx265",
        family="hevc",
        containers=("mp4", "mov", "mkv"),
        crf=(0, 51, 20),
        presets={"快速": "fast", "平衡": "medium", "高质量": "slow", "最高质量": "veryslow"},
        combos=[
            (8, "420"), (8, "422"), (8, "444"),
            (10, "420"), (10, "422"), (10, "444"),
            (12, "420"), (12, "422"), (12, "444"),
        ],
        depth_default=10,
        chroma_default="420",
    ),
    "prores422hq": dict(
        label="ProRes 422 HQ（10bit 4:2:2，剪辑）",
        encoder="prores_ks",
        family="prores",
        containers=("mov", "mkv"),
        crf=None,
        presets={},
        combos=[(10, "422")],
        depth_default=10,
        chroma_default="422",
    ),
    "prores4444": dict(
        label="ProRes 4444（10bit 4:4:4，剪辑）",
        encoder="prores_ks",
        family="prores",
        containers=("mov", "mkv"),
        crf=None,
        presets={},
        combos=[(10, "444")],
        depth_default=10,
        chroma_default="444",
    ),
}

#: NVIDIA 硬件编码器候选（仅在 probe 实测可用时追加到 VIDEO_CODECS）
_NVENC_CODECS = {
    "h264_nvenc": dict(
        label="H.264 / AVC（NVIDIA 硬件加速）",
        encoder="h264_nvenc",
        family="h264",
        containers=("mp4", "mov", "mkv"),
        crf=(0, 51, 20),
        presets={"最快": "p1", "快速": "p3", "平衡": "p4", "高质量": "p6", "最高质量": "p7"},
        combos=[(8, "420"), (10, "420"), (8, "444")],
        depth_default=8,
        chroma_default="420",
        hardware=True,
    ),
    "hevc_nvenc": dict(
        label="H.265 / HEVC（NVIDIA 硬件加速）",
        encoder="hevc_nvenc",
        family="hevc",
        containers=("mp4", "mov", "mkv"),
        crf=(0, 51, 20),
        presets={"最快": "p1", "快速": "p3", "平衡": "p4", "高质量": "p6", "最高质量": "p7"},
        combos=[(8, "420"), (10, "420"), (8, "444")],
        depth_default=8,
        chroma_default="420",
        hardware=True,
    ),
}

#: 探测顺序：软件编码器在前，硬件编码器在后
_PROBE_ORDER = ("h264", "h265", "prores422hq", "prores4444", "h264_nvenc", "hevc_nvenc")

_CHROMA_LABELS = {"420": "4:2:0", "422": "4:2:2", "444": "4:4:4"}
_CONTAINER_MUXERS = {"mp4": "mp4", "mov": "mov", "mkv": "matroska"}
_CONTAINER_EXTS = {"mp4": ".mp4", "mov": ".mov", "mkv": ".mkv"}
_CHROMA_ORDER = ("420", "422", "444")
_CONTAINER_ORDER = ("mp4", "mov", "mkv")

# 探测用小视频尺寸与帧数（必须 ≥ NVENC 最小尺寸；320x180 实测可用）
_PROBE_W = 320
_PROBE_H = 180
_PROBE_FRAMES = 4


# ---------------------------------------------------------------------------
# 数据类
# ---------------------------------------------------------------------------

@dataclass
class VideoSettings:
    """一路视频的编码设置（GUI 与 engine 共用）。"""

    codec: str = "h264"          # VIDEO_CODECS 的 key
    container: str = "mp4"       # "mp4" | "mov" | "mkv"
    width: int = 3840
    height: int = 2160
    fps: float = 30.0
    quality: int = 18            # CRF（x264/x265）或 CQ（nvenc）；ProRes 忽略
    preset: str = "medium"       # x264/x265 预设名；nvenc 为 "p1".."p7"
    bit_depth: int = 8           # 8 | 10 | 12
    chroma: str = "420"          # "420" | "422" | "444"


# ---------------------------------------------------------------------------
# 小工具
# ---------------------------------------------------------------------------

def _codec_spec(codec: str) -> dict:
    """取编码器静态描述；未知编码器抛 ValueError。"""
    spec = VIDEO_CODECS.get(codec) or _NVENC_CODECS.get(codec)
    if not spec:
        raise ValueError(f"未知的视频编码器：{codec!r}")
    return spec


def _codec_label(codec: str) -> str:
    try:
        return _codec_spec(codec)["label"]
    except ValueError:
        return str(codec)


def default_preset(codec: str) -> str:
    """该编码器的默认预设值（x264/x265 为 medium，nvenc 为 p4，ProRes 为空串）。"""
    spec = _codec_spec(codec)
    presets = spec.get("presets") or {}
    if not presets:
        return ""
    if "medium" in presets.values():
        return "medium"
    if "平衡" in presets:
        return presets["平衡"]
    return next(iter(presets.values()))


def container_extension(container: str) -> str:
    """容器名对应的文件扩展名（含点号）。"""
    ext = _CONTAINER_EXTS.get(container)
    if not ext:
        raise ValueError(f"未知的容器格式：{container!r}")
    return ext


def pix_fmt_for(codec: str, bit_depth: int, chroma: str) -> str:
    """把 (色深, 色度) 映射为 ffmpeg 目标像素格式。

    例：10bit 4:2:2 → yuv422p10le；NVIDIA 10bit 4:2:0 → p010le。
    """
    spec = _codec_spec(codec)
    enc = spec["encoder"]
    depth = int(bit_depth)
    if enc == "prores_ks":
        mapping = {(10, "422"): "yuv422p10le", (10, "444"): "yuv444p10le"}
        try:
            return mapping[(depth, chroma)]
        except KeyError:
            raise ValueError(f"ProRes 不支持 {depth}bit {_CHROMA_LABELS.get(chroma, chroma)}") from None
    if enc.endswith("_nvenc"):
        mapping = {
            (8, "420"): "yuv420p",
            (10, "420"): "p010le",
            (8, "444"): "yuv444p",
        }
        try:
            return mapping[(depth, chroma)]
        except KeyError:
            raise ValueError(
                f"{enc} 不支持 {depth}bit {_CHROMA_LABELS.get(chroma, chroma)}"
            ) from None
    # libx264 / libx265：标准 yuv 像素格式
    return f"yuv{chroma}p" if depth <= 8 else f"yuv{chroma}p{depth}le"


def _h264_profile(encoder: str, bit_depth: int, chroma: str) -> str:
    """H.264 profile 名称（libx264 与 h264_nvenc 的命名略有差异）。

    h264_nvenc 的 profile 选项只有 baseline/main/high/high444p，没有 high10/high422；
    10bit H.264 在绝大多数 NVIDIA 显卡上根本不可用，因此深度 > 8 时不传 profile，
    让 ffmpeg 报出更直接的 “10 bit encode not supported”。
    """
    if encoder != "libx264" and int(bit_depth) > 8:
        return ""
    if chroma == "444":
        return "high444" if encoder == "libx264" else "high444p"
    if chroma == "422":
        return "high422"
    if int(bit_depth) > 8:
        return "high10"
    return "high"


def _fmt_number(value: float) -> str:
    """把帧率等数值格式化成简洁字符串（30.0→"30"，29.97→"29.97"）。"""
    try:
        f = float(value)
    except (TypeError, ValueError):
        raise ValueError(f"无效的数值：{value!r}") from None
    if abs(f - round(f)) < 1e-9:
        return str(int(round(f)))
    return f"{f:.6f}".rstrip("0").rstrip(".")


def _pair_key(depth: int, chroma: str) -> str:
    return f"{int(depth)}x{chroma}"


def _subprocess_kwargs() -> dict:
    kw = {}
    if _CREATE_NO_WINDOW:
        kw["creationflags"] = _CREATE_NO_WINDOW
    return kw


def _run_capture(args, timeout: float = 120.0, input_bytes: bytes | None = None):
    """执行命令并捕获输出（bytes），不抛 CalledProcessError。"""
    return subprocess.run(
        args,
        input=input_bytes,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        timeout=timeout,
        **_subprocess_kwargs(),
    )


def _decode(data: bytes) -> str:
    return (data or b"").decode("utf-8", "replace")


def _tail_lines(text: str, count: int = 30) -> list:
    lines = [ln.rstrip() for ln in text.splitlines() if ln.strip()]
    return lines[-count:]


# ---------------------------------------------------------------------------
# ffmpeg 定位
# ---------------------------------------------------------------------------

def resolve_ffmpeg(user_path: str = "") -> str:
    """返回 ffmpeg 可执行文件的绝对路径；找不到返回 ""。

    优先级：用户指定路径 > 本模块同目录的 ffmpeg.exe > 系统 PATH。
    用户显式指定了路径但无效时返回 ""（不再回退，避免悄悄用错版本）。
    """
    raw = (user_path or "").strip().strip('"')
    if raw:
        p = os.path.expandvars(os.path.expanduser(raw))
        if os.path.isdir(p):
            cand = os.path.join(p, "ffmpeg.exe" if os.name == "nt" else "ffmpeg")
            return os.path.abspath(cand) if os.path.isfile(cand) else ""
        if os.path.isfile(p):
            return os.path.abspath(p)
        # 允许直接写 "ffmpeg"（在 PATH 中查找）
        if not (os.sep in p or (os.altsep and os.altsep in p)):
            which = shutil.which(p)
            if which and os.path.isfile(which):
                return os.path.abspath(which)
        return ""

    local = os.path.join(_MODULE_DIR, "ffmpeg.exe" if os.name == "nt" else "ffmpeg")
    if os.path.isfile(local):
        return local
    which = shutil.which("ffmpeg")
    return os.path.abspath(which) if which else ""


def _resolve_ffprobe(ffmpeg_path: str) -> str:
    """优先使用与 ffmpeg 同目录的 ffprobe，否则查 PATH；找不到返回 ""。"""
    if not ffmpeg_path:
        return ""
    base = "ffprobe.exe" if os.name == "nt" else "ffprobe"
    cand = os.path.join(os.path.dirname(ffmpeg_path), base)
    if os.path.isfile(cand):
        return cand
    which = shutil.which("ffprobe")
    return os.path.abspath(which) if which else ""


# ---------------------------------------------------------------------------
# 参数构建
# ---------------------------------------------------------------------------

def _validate_for_encode(settings: VideoSettings) -> dict:
    """build_args 的前置校验，返回编码器描述。失败抛 ValueError（中文提示）。"""
    if not isinstance(settings, VideoSettings):
        raise TypeError("build_args() 需要 VideoSettings 实例")
    spec = _codec_spec(settings.codec)
    w, h = int(settings.width), int(settings.height)
    if w <= 0 or h <= 0:
        raise ValueError(f"分辨率无效：{settings.width}×{settings.height}")
    depth = int(settings.bit_depth)
    chroma = settings.chroma
    contract_combos = [tuple(x) for x in spec["combos"]]
    if (depth, chroma) not in contract_combos:
        raise ValueError(
            f"「{spec['label']}」不支持 {depth}bit {_CHROMA_LABELS.get(chroma, chroma)}；"
            f"请先调用 normalize() 修正设置。"
        )
    # 色度抽样对宽高的偶数要求（否则 x264/x265 直接报错）
    if chroma in ("420", "422") and (w % 2 or h % 2):
        raise ValueError(
            f"{_CHROMA_LABELS[chroma]} 编码要求宽高均为偶数，当前为 {w}×{h}。"
            "请把输出分辨率调整为偶数。"
        )
    if chroma == "422" and w % 2:
        raise ValueError(f"4:2:2 编码要求宽度为偶数，当前为 {w}。")
    if settings.container not in spec["containers"]:
        raise ValueError(
            f"容器 {settings.container} 不支持「{spec['label']}」，"
            f"可用容器：{'、'.join(spec['containers'])}；请先调用 normalize()。"
        )
    try:
        fps = float(settings.fps)
    except (TypeError, ValueError):
        raise ValueError(f"帧率无效：{settings.fps!r}") from None
    if not fps > 0:
        raise ValueError(f"帧率必须大于 0，当前为 {settings.fps!r}")
    return spec


def build_args(settings: VideoSettings, out_path: str, ffmpeg: str = "ffmpeg") -> list:
    """构建完整的 ffmpeg 参数列表（不含 stdin 帧数据）。

    输入约定：rawvideo / rgb24 / width×height / fps，从 stdin（pipe:0）读取。
    """
    spec = _validate_for_encode(settings)
    out_path = os.fspath(out_path)
    if not out_path:
        raise ValueError("输出路径不能为空")
    w, h = int(settings.width), int(settings.height)
    depth = int(settings.bit_depth)
    chroma = settings.chroma
    container = settings.container
    enc = spec["encoder"]
    family = spec["family"]

    # 质量与预设（合法范围内的兜底修正；越界值正常由 normalize 报告）
    crf = spec["crf"]
    quality = int(round(float(settings.quality)))
    if crf:
        lo, hi, _default = crf
        quality = min(max(quality, lo), hi)
    preset = settings.preset
    presets = spec.get("presets") or {}
    if presets and preset not in presets.values():
        preset = default_preset(settings.codec)

    args = [
        ffmpeg,
        "-hide_banner",
        "-nostdin",
        "-y",
        "-loglevel", "warning",
        "-nostats",
        # ---- 原始 RGB 帧输入 ----
        "-f", "rawvideo",
        "-pixel_format", "rgb24",
        "-video_size", f"{w}x{h}",
        "-framerate", _fmt_number(settings.fps),
        "-i", "pipe:0",
        # ---- 视频编码 ----
        "-c:v", enc,
        "-pix_fmt", pix_fmt_for(settings.codec, depth, chroma),
    ]

    if family == "prores":
        # ProRes 422 HQ = profile 3，4444 = profile 4；质量参数被忽略
        args += ["-profile:v", "3" if chroma == "422" else "4", "-vendor", "apl0"]
    elif enc.endswith("_nvenc"):
        # nvenc 的“质量”是 VBR 下的恒定质量 CQ
        args += ["-preset", preset, "-rc", "vbr", "-cq", str(quality), "-b:v", "0"]
        if family == "h264":
            profile = _h264_profile(enc, depth, chroma)
            if profile:
                args += ["-profile:v", profile]
    else:
        args += ["-crf", str(quality), "-preset", preset]
        if family == "h264":
            profile = _h264_profile(enc, depth, chroma)
            if profile:
                args += ["-profile:v", profile]
        if family == "hevc":
            # x265 默认会往 stderr 打大量统计信息，压到只留错误
            args += ["-x265-params", "log-level=error"]

    # HEVC 在 mp4/mov 中需要 hvc1 tag，否则 QuickTime/部分播放器不识别
    if family == "hevc" and container in ("mp4", "mov"):
        args += ["-tag:v", "hvc1"]

    # 统一色彩标记 + 无音频
    args += [
        "-an",
        "-colorspace", "bt709",
        "-color_primaries", "bt709",
        "-color_trc", "bt709",
        "-color_range", "tv",
    ]
    # mp4/mov 让播放器可以边下边播
    if container in ("mp4", "mov"):
        args += ["-movflags", "+faststart"]

    args += ["-f", _CONTAINER_MUXERS[container], out_path]
    return args


# ---------------------------------------------------------------------------
# 能力探测
# ---------------------------------------------------------------------------

def _probe_pix_fmts(ffmpeg: str, enc_name: str) -> list:
    """读取 `ffmpeg -h encoder=NAME` 的 Supported pixel formats 列表。"""
    try:
        proc = _run_capture([ffmpeg, "-hide_banner", "-h", f"encoder={enc_name}"], timeout=30)
    except (OSError, subprocess.TimeoutExpired):
        return []
    text = _decode(proc.stdout) + _decode(proc.stderr)
    for line in text.splitlines():
        if "Supported pixel formats:" in line:
            return line.split("Supported pixel formats:", 1)[1].split()
    return []


def _list_encoders(ffmpeg: str) -> set:
    """列出 ffmpeg 支持的编码器名称集合。"""
    try:
        proc = _run_capture([ffmpeg, "-hide_banner", "-encoders"], timeout=30)
    except (OSError, subprocess.TimeoutExpired):
        return set()
    names = set()
    for line in _decode(proc.stdout).splitlines():
        tokens = line.split()
        if len(tokens) < 2:
            continue
        flags = tokens[0]
        if len(flags) < 5 or flags[0] not in ("V", "A", "S"):
            continue
        if tokens[1] in ("=",):
            continue
        names.add(tokens[1])
    return names


def _ffmpeg_version(ffmpeg: str) -> tuple:
    """返回 (版本号, 首行全文)。"""
    try:
        proc = _run_capture([ffmpeg, "-hide_banner", "-version"], timeout=30)
        text = _decode(proc.stdout) or _decode(proc.stderr)
    except (OSError, subprocess.TimeoutExpired):
        return ("", "")
    lines = text.splitlines() or [""]
    first = lines[0].strip()
    m = re.search(r"ffmpeg version\s+(\S+)", first)
    return ((m.group(1) if m else first), first)


def _probe_muxer_available(ffmpeg: str, muxer: str) -> bool:
    """检查 ffmpeg 是否编译了指定 muxer。"""
    try:
        proc = _run_capture([ffmpeg, "-hide_banner", "-muxers"], timeout=30)
    except (OSError, subprocess.TimeoutExpired):
        return False
    for line in _decode(proc.stdout).splitlines():
        tokens = line.split()
        if len(tokens) >= 2 and tokens[0] == "E" and tokens[1] == muxer:
            return True
    return False


def _make_probe_tmpdir() -> str:
    """创建探测用的临时目录。

    优先放在本程序目录（该目录一定可写，且部分受限沙箱只允许此处的子进程写文件），
    失败时回退到系统临时目录。
    注意：这里不用 tempfile.mkdtemp —— 它创建的 0o700 目录在部分受限环境里
    连子进程甚至本进程都无法读写。
    """
    name = f".probe_tmp_{os.getpid()}_{int(time.time() * 1000) % 1000000}_{os.urandom(3).hex()}"
    for base in (_MODULE_DIR, tempfile.gettempdir()):
        path = os.path.join(base, name)
        try:
            os.makedirs(path, exist_ok=False)
            return path
        except OSError:
            continue
    raise RuntimeError("无法创建 ffmpeg 能力探测的临时目录")


def _probe_frames(count: int = _PROBE_FRAMES, width: int = _PROBE_W, height: int = _PROBE_H) -> list:
    """生成探测用的小帧（RGB 渐变，确定性，numpy 必需）。"""
    if _np is None:  # pragma: no cover
        raise RuntimeError("probe() 需要 numpy")
    ys = _np.linspace(0, 255, height, dtype=_np.float32)[:, None, None]
    xs = _np.linspace(0, 255, width, dtype=_np.float32)[None, :, None]
    base = _np.concatenate(
        [
            _np.broadcast_to(xs, (height, width, 1)),
            _np.broadcast_to(ys, (height, width, 1)),
            _np.broadcast_to((xs + ys) * 0.5, (height, width, 1)),
        ],
        axis=2,
    )
    frames = []
    for i in range(count):
        frame = _np.clip(base + i * 8, 0, 255).astype(_np.uint8)
        frames.append(_np.ascontiguousarray(frame))
    return frames


def _probe_ffprobe_stream(ffprobe: str, path: str) -> dict:
    """用 ffprobe 读取第一个视频流的关键字段；失败返回 {}。"""
    if not ffprobe or not os.path.isfile(path):
        return {}
    cmd = [
        ffprobe, "-v", "error", "-select_streams", "v:0",
        "-count_frames",
        "-show_entries", "stream=codec_name,pix_fmt,width,height,nb_read_frames",
        "-of", "json", path,
    ]
    try:
        proc = _run_capture(cmd, timeout=60)
    except (OSError, subprocess.TimeoutExpired):
        return {}
    try:
        data = json.loads(_decode(proc.stdout) or "{}")
    except ValueError:
        return {}
    streams = data.get("streams") or []
    return streams[0] if streams else {}


def _probe_one_combo(ffmpeg: str, ffprobe: str, codec: str, depth: int, chroma: str,
                     container: str, frames: list, tmpdir: str) -> tuple:
    """真实编码一个小视频并 ffprobe 校验。

    返回 (ok: bool, info: dict|None, error: str)。
    info 形如 {'codec_name': 'h264', 'pix_fmt': 'yuv420p', 'width': 320, 'height': 180}。
    """
    spec = _codec_spec(codec)
    crf = spec["crf"]
    settings = VideoSettings(
        codec=codec,
        container=container,
        width=_PROBE_W,
        height=_PROBE_H,
        fps=30.0,
        quality=int(crf[2]) if crf else 18,
        preset=default_preset(codec),
        bit_depth=int(depth),
        chroma=chroma,
    )
    ext = container_extension(container)
    out_path = os.path.join(tmpdir, f"{codec}_{depth}_{chroma}{ext}")
    args = build_args(settings, out_path, ffmpeg)
    raw = b"".join(f.tobytes() for f in frames)
    try:
        proc = _run_capture(args, timeout=120, input_bytes=raw)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return (False, None, f"启动/等待 ffmpeg 失败：{exc}")
    if proc.returncode != 0:
        err = " | ".join(_tail_lines(_decode(proc.stderr), 4))
        return (False, None, f"ffmpeg 退出码 {proc.returncode}：{err[:400]}")
    info = _probe_ffprobe_stream(ffprobe, out_path)
    try:
        os.remove(out_path)
    except OSError:
        pass
    if not info:
        return (False, None, "ffprobe 无法读取输出文件")
    got_frames = int(info.get("nb_read_frames") or 0)
    if got_frames != len(frames):
        return (False, info, f"帧数不符：期望 {len(frames)}，实际 {got_frames}")
    if int(info.get("width") or 0) != _PROBE_W or int(info.get("height") or 0) != _PROBE_H:
        return (False, info, f"分辨率不符：{info.get('width')}×{info.get('height')}")
    return (True, info, "")


def _nvenc_runtime_ok(ffmpeg: str, enc_name: str, frames: list) -> bool:
    """NVIDIA 硬件编码器是否真的能工作（仅有编码器列表不够，可能无 GPU/驱动）。"""
    cmd = [
        ffmpeg, "-hide_banner", "-nostdin", "-y", "-loglevel", "error",
        "-f", "rawvideo", "-pixel_format", "rgb24",
        "-video_size", f"{_PROBE_W}x{_PROBE_H}", "-framerate", "30", "-i", "pipe:0",
        "-c:v", enc_name, "-pix_fmt", "yuv420p", "-an", "-f", "null", "-",
    ]
    raw = b"".join(f.tobytes() for f in frames)
    try:
        proc = _run_capture(cmd, timeout=60, input_bytes=raw)
    except (OSError, subprocess.TimeoutExpired):
        return False
    return proc.returncode == 0


def _probe_impl(ffmpeg: str, tmpdir: str) -> dict:
    """完整探测（临时文件都写在 tmpdir，结束后由调用方清理）。"""
    version, version_full = _ffmpeg_version(ffmpeg)
    ffprobe = _resolve_ffprobe(ffmpeg)
    encoders_set = _list_encoders(ffmpeg)
    frames = _probe_frames()
    muxers_ok = {m: _probe_muxer_available(ffmpeg, m) for m in _CONTAINER_MUXERS.values()}

    # 候选编码器的像素格式能力
    pix_fmts = {}
    for codec in _PROBE_ORDER:
        enc_name = _codec_spec(codec)["encoder"]
        if enc_name in encoders_set:
            pix_fmts[enc_name] = _probe_pix_fmts(ffmpeg, enc_name)

    # 硬件编码：先实测能否真正工作
    nvenc = {"h264_nvenc": False, "hevc_nvenc": False}
    for key in nvenc:
        enc_name = _codec_spec(key)["encoder"]
        if enc_name in encoders_set:
            nvenc[key] = _nvenc_runtime_ok(ffmpeg, enc_name, frames)

    caps = {
        "caps_version": CAPS_VERSION,
        "probed_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "ffmpeg": ffmpeg,
        "ffprobe": ffprobe,
        "version": version,
        "version_full": version_full,
        "encoders": {},
        "pix_fmts": pix_fmts,
        "muxers": muxers_ok,
        "nvenc": nvenc,
        "available_codecs": [],
        "combos": {},
        "containers": {},
        "combo_pix_fmt": {},
        "codec_name": {},
        "probe_errors": [],
        "probe_size": [_PROBE_W, _PROBE_H],
    }

    for codec in _PROBE_ORDER:
        spec = _codec_spec(codec)
        enc_name = spec["encoder"]
        hardware = bool(spec.get("hardware"))
        caps["encoders"][enc_name] = enc_name in encoders_set
        if enc_name not in encoders_set:
            if hardware:
                nvenc[codec] = False
            continue
        if hardware and not nvenc.get(codec, False):
            continue

        supported = pix_fmts.get(enc_name, [])
        candidates = []
        for pair in spec["combos"]:
            depth, chroma = int(pair[0]), pair[1]
            try:
                target = pix_fmt_for(codec, depth, chroma)
            except ValueError:
                continue
            # nvenc 的 p010le 在支持列表里，但 10bit H.264 在多数 GPU 上运行期失败 → 仍实测
            if target in supported:
                candidates.append((depth, chroma))
        if not candidates:
            if hardware:
                nvenc[codec] = False
            continue

        # 1) 先确认容器可用（用第一个候选组合逐个容器真实烧写）
        containers_ok = []
        observed = {}
        first_depth, first_chroma = candidates[0]
        first_key = _pair_key(first_depth, first_chroma)
        for container in spec["containers"]:
            muxer = _CONTAINER_MUXERS[container]
            if not muxers_ok.get(muxer, False):
                caps["probe_errors"].append(f"{codec}: ffmpeg 缺少 {container} 封装器（{muxer}）")
                continue
            ok, info, err = _probe_one_combo(
                ffmpeg, ffprobe, codec, first_depth, first_chroma, container, frames, tmpdir
            )
            if ok:
                containers_ok.append(container)
                observed.setdefault(first_key, info)
            elif err:
                caps["probe_errors"].append(f"{codec} {first_depth}bit/{first_chroma} {container}: {err}")
        if not containers_ok:
            if hardware:
                nvenc[codec] = False
            continue
        primary = containers_ok[0]
        ok_combos = [(first_depth, first_chroma)]
        observed.setdefault(first_key, observed.get(first_key) or {})

        # 2) 其余组合用第一个可用容器实测
        for depth, chroma in candidates[1:]:
            ok, info, err = _probe_one_combo(
                ffmpeg, ffprobe, codec, depth, chroma, primary, frames, tmpdir
            )
            if ok:
                ok_combos.append((depth, chroma))
                observed[_pair_key(depth, chroma)] = info
            elif err:
                caps["probe_errors"].append(f"{codec} {depth}bit/{chroma} {primary}: {err}")
        if not ok_combos:
            if hardware:
                nvenc[codec] = False
            continue

        caps["combos"][codec] = [[int(d), c] for d, c in ok_combos]
        caps["containers"][codec] = list(containers_ok)
        caps["combo_pix_fmt"][codec] = {
            _pair_key(d, c): (observed.get(_pair_key(d, c)) or {}).get("pix_fmt")
            or pix_fmt_for(codec, d, c)
            for d, c in ok_combos
        }
        first_info = observed.get(first_key) or {}
        caps["codec_name"][codec] = first_info.get("codec_name") or spec["family"]
        if hardware:
            nvenc[codec] = True

    caps["nvenc"] = nvenc
    caps["available_codecs"] = [c for c in _PROBE_ORDER if caps["combos"].get(c)]
    caps["probe_errors"] = caps["probe_errors"][:30]
    return caps


def _caps_usable(caps: dict, ffmpeg_abs: str) -> bool:
    """缓存的 caps 是否可用于当前 ffmpeg。"""
    if not isinstance(caps, dict):
        return False
    if caps.get("caps_version") != CAPS_VERSION:
        return False
    if os.path.normcase(os.path.abspath(str(caps.get("ffmpeg") or ""))) != os.path.normcase(ffmpeg_abs):
        return False
    if not os.path.isfile(ffmpeg_abs):
        return False
    for key in ("available_codecs", "combos", "containers", "encoders", "pix_fmts", "nvenc", "version"):
        if key not in caps:
            return False
    return bool(caps.get("combos"))


def _write_caps(caps: dict) -> None:
    """原子写入 caps.json（失败不致命）。"""
    tmp = CAPS_PATH + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8", newline="\n") as fp:
            json.dump(caps, fp, ensure_ascii=False, indent=2)
        os.replace(tmp, CAPS_PATH)
    except OSError:
        try:
            os.remove(tmp)
        except OSError:
            pass


def _load_cached_caps() -> dict | None:
    """读取并校验 caps.json；不可用返回 None。"""
    try:
        with open(CAPS_PATH, "r", encoding="utf-8") as fp:
            caps = json.load(fp)
    except (OSError, ValueError):
        return None
    if not isinstance(caps, dict) or caps.get("caps_version") != CAPS_VERSION:
        return None
    ffmpeg = str(caps.get("ffmpeg") or "")
    if not ffmpeg or not os.path.isfile(ffmpeg):
        return None
    return caps


def _register_available_codecs(caps: dict) -> None:
    """按探测结果把硬件编码器条目增/删进 VIDEO_CODECS（GUI 从该字典建下拉框）。"""
    avail = set(caps.get("available_codecs") or [])
    for key, spec in _NVENC_CODECS.items():
        if key in avail:
            VIDEO_CODECS[key] = spec
        else:
            VIDEO_CODECS.pop(key, None)


_CAPS_CACHE = _load_cached_caps()
if _CAPS_CACHE:
    _register_available_codecs(_CAPS_CACHE)


def probe(ffmpeg: str = "ffmpeg", force: bool = False) -> dict:
    """探测本机 ffmpeg 能力。

    返回：{'ffmpeg': 绝对路径, 'version': str, 'encoders': {name: bool},
           'pix_fmts': {name: [像素格式]}, 'available_codecs': [codec key],
           'nvenc': {'h264_nvenc': bool, 'hevc_nvenc': bool}, ...}
    结果缓存到同目录 caps.json；force=True 时重新探测并覆盖缓存。
    ffmpeg 不存在时抛 FileNotFoundError。
    """
    global _CAPS_CACHE

    ffmpeg_abs = resolve_ffmpeg(ffmpeg)
    if not ffmpeg_abs:
        raise FileNotFoundError(
            f"未找到 ffmpeg（尝试路径：{ffmpeg!r}）。请安装 ffmpeg 并加入 PATH，"
            "或把 ffmpeg.exe 放到本程序目录，或在设置中指定 ffmpeg.exe 的完整路径。"
        )
    if not force and _CAPS_CACHE and _caps_usable(_CAPS_CACHE, ffmpeg_abs):
        _register_available_codecs(_CAPS_CACHE)
        return copy.deepcopy(_CAPS_CACHE)

    tmpdir = _make_probe_tmpdir()
    try:
        caps = _probe_impl(ffmpeg_abs, tmpdir)
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)

    _CAPS_CACHE = caps
    _register_available_codecs(caps)
    _write_caps(caps)
    return copy.deepcopy(caps)


# ---------------------------------------------------------------------------
# 设置修正
# ---------------------------------------------------------------------------

def allowed_combos(codec: str, caps: dict) -> list:
    """返回该编码器本机实测可用的 [(色深, 色度), ...]；caps 为空时返回契约默认值。"""
    _codec_spec(codec)
    caps = caps or {}
    entries = caps.get("combos") or {}
    if not entries:
        spec = _codec_spec(codec)
        return [(int(d), c) for d, c in spec["combos"]]
    return [(int(d), c) for d, c in entries.get(codec, [])]


def allowed_options(codec: str, caps: dict) -> dict:
    """返回 {'depths': [...], 'chromas': [...], 'containers': [...], 'quality': (0,51,18)|None}。

    只包含本机实际可用（已真实编码验证）的组合。
    """
    spec = _codec_spec(codec)
    caps = caps or {}
    entries = caps.get("combos") or {}
    if not entries:
        combos = [(int(d), c) for d, c in spec["combos"]]
        containers = list(spec["containers"])
    else:
        combos = [(int(d), c) for d, c in entries.get(codec, [])]
        containers = list((caps.get("containers") or {}).get(codec) or []) if combos else []
    depths = sorted({d for d, _c in combos})
    chromas = [c for c in _CHROMA_ORDER if any(cc == c for _d, cc in combos)]
    return {
        "depths": depths,
        "chromas": chromas,
        "containers": containers,
        "quality": spec["crf"],
    }


def _fix_depth_chroma(depth: int, chroma: str, combos: list, spec: dict) -> tuple:
    """在可用组合中找最接近 (depth, chroma) 的合法组合。"""
    depths = sorted({int(d) for d, _c in combos})
    if not depths:  # pragma: no cover - 由调用方保证非空
        return (int(depth), chroma)
    # 1) 保持色度，取最接近的色深（并列时优先低色深，兼容性更好）
    best_depth = min(depths, key=lambda d: (abs(d - int(depth)), d))
    if (best_depth, chroma) in combos:
        return (best_depth, chroma)
    # 2) 同色深换色度（优先 4:2:0）
    for cand in [chroma] + [c for c in _CHROMA_ORDER if c != chroma]:
        if (best_depth, cand) in combos:
            return (best_depth, cand)
    # 3) 回退到该编码器的默认组合 / 第一个可用组合
    default_pair = (int(spec.get("depth_default") or 0), spec.get("chroma_default"))
    for pair in combos:
        if pair == default_pair:
            return (int(pair[0]), pair[1])
    return (int(combos[0][0]), combos[0][1])


def normalize(settings: VideoSettings, caps: dict) -> tuple:
    """把不合法的编码设置修正为合法值，返回 (新设置, 中文修正说明列表)。

    不会修改传入的 settings 对象；说明列表供 GUI 原样显示。
    """
    s = replace(settings)
    notes = []
    caps = caps or {}
    entries = caps.get("combos") or {}
    if entries:
        avail = []
        for codec_key in caps.get("available_codecs") or []:
            try:
                _codec_spec(codec_key)
            except ValueError:
                continue
            avail.append(codec_key)
        if not avail:
            avail = [c for c in entries if entries.get(c)]
    else:
        avail = list(VIDEO_CODECS.keys())

    if avail and s.codec not in avail:
        new_codec = avail[0]
        notes.append(f"本机不支持编码器「{_codec_label(s.codec)}」，已改用「{_codec_label(new_codec)}」。")
        s.codec = new_codec

    spec = _codec_spec(s.codec)

    # 容器
    if entries:
        containers = list((caps.get("containers") or {}).get(s.codec) or [])
    else:
        containers = []
    if not containers:
        containers = list(spec["containers"])
    if s.container not in containers:
        new_container = containers[0]
        notes.append(
            f"容器 {str(s.container).upper()} 与「{spec['label']}」不兼容，已改为 {new_container.upper()}。"
        )
        s.container = new_container

    # 色深 / 色度
    combos = [(int(d), c) for d, c in entries.get(s.codec, [])] if entries else [
        (int(d), c) for d, c in spec["combos"]
    ]
    if combos:
        pair = (int(s.bit_depth), s.chroma)
        if pair not in combos:
            new_depth, new_chroma = _fix_depth_chroma(pair[0], pair[1], combos, spec)
            old_text = f"{int(s.bit_depth)}bit {_CHROMA_LABELS.get(s.chroma, s.chroma)}"
            new_text = f"{new_depth}bit {_CHROMA_LABELS.get(new_chroma, new_chroma)}"
            notes.append(f"「{spec['label']}」不支持 {old_text}，已改为 {new_text}。")
            s.bit_depth, s.chroma = new_depth, new_chroma

    # 质量（CRF / CQ）；ProRes 忽略
    if spec["crf"]:
        lo, hi, _default = spec["crf"]
        quality = int(round(float(s.quality)))
        if quality < lo or quality > hi:
            quality = min(max(quality, lo), hi)
            notes.append(f"质量值 {s.quality} 超出「{spec['label']}」的 {lo}–{hi} 范围，已调整为 {quality}。")
            s.quality = quality

    # 预设
    presets = spec.get("presets") or {}
    if presets and s.preset not in presets.values():
        new_preset = default_preset(s.codec)
        notes.append(f"编码预设「{s.preset}」不适用于「{spec['label']}」，已改为「{new_preset}」。")
        s.preset = new_preset

    return s, notes


# ---------------------------------------------------------------------------
# 编码管道
# ---------------------------------------------------------------------------

def _default_log_path() -> str:
    """默认的 ffmpeg stderr 日志路径（系统临时目录，中文目录名安全）。"""
    log_dir = os.path.join(tempfile.gettempdir(), "星空延时渲染器_logs")
    try:
        os.makedirs(log_dir, exist_ok=True)
    except OSError:
        log_dir = tempfile.gettempdir()
    stamp = time.strftime("%Y%m%d_%H%M%S")
    return os.path.join(log_dir, f"ffmpeg_{stamp}_{os.getpid()}_{int(time.time() * 1000) % 100000}.log")


def _open_log(log_path: str):
    """打开 stderr 日志文件，返回 (文件对象, 实际路径)。失败则逐级回退。"""
    candidates = []
    if log_path:
        candidates.append(os.path.abspath(os.path.expandvars(os.path.expanduser(log_path))))
    candidates.append(_default_log_path())
    # 最后兜底：程序目录下的唯一文件名（普通 open，权限正常）
    stamp = f"{os.getpid()}_{int(time.time() * 1000) % 1000000}_{os.urandom(2).hex()}"
    candidates.append(os.path.join(_MODULE_DIR, f".encode_log_{stamp}.log"))
    for path in candidates:
        try:
            parent = os.path.dirname(path)
            if parent:
                os.makedirs(parent, exist_ok=True)
            fp = open(path, "wb")
            return fp, path
        except OSError:
            continue
    # 理论上不会走到这里：内存里没有文件也能编码，只是失去 stderr 诊断
    return open(os.devnull, "wb"), ""


class EncoderPipe:
    """把 RGB 帧逐帧写入 ffmpeg stdin 的编码管道。

    典型用法::

        pipe = EncoderPipe(settings, out_path)
        pipe.start()
        try:
            for frame in frames:      # np.uint8 (H,W,3) RGB
                pipe.write(frame)
        finally:
            rc = pipe.close()         # ffmpeg 失败时抛 RuntimeError（含 stderr 末尾）
    """

    def __init__(self, settings: VideoSettings, out_path: str, ffmpeg: str = "ffmpeg",
                 log_path: str = ""):
        self.settings = settings
        self.out_path = os.fspath(out_path)
        self.ffmpeg_arg = ffmpeg
        self.requested_log_path = log_path
        self._proc = None
        self._stdin = None
        self._log_fp = None
        self._log_path = ""
        self._args = []
        self._bytes = 0
        self._frames = 0
        self._closed = False
        self._cancelled = False
        self._rc = None

    # ---- 只读属性 ----

    @property
    def output_size(self) -> int:
        """已写入 ffmpeg stdin 的原始帧字节数（用于进度/体积估算）。"""
        return self._bytes

    @property
    def frame_count(self) -> int:
        """已写入的帧数。"""
        return self._frames

    @property
    def log_path(self) -> str:
        """本次编码的 stderr 日志路径（start() 之后有效）。"""
        return self._log_path or self.requested_log_path

    @property
    def exit_code(self):
        """close() 之后的 ffmpeg 退出码，未结束时为 None。"""
        return self._rc

    # ---- 生命周期 ----

    def start(self) -> None:
        """启动 ffmpeg 进程；stderr 写入日志文件。"""
        if self._proc is not None:
            return
        if self._closed:
            raise RuntimeError("编码器已关闭，不能再次启动")
        ffmpeg = resolve_ffmpeg(self.ffmpeg_arg)
        if not ffmpeg:
            raise FileNotFoundError(
                f"未找到 ffmpeg（尝试路径：{self.ffmpeg_arg!r}）。"
                "请安装 ffmpeg 并加入 PATH，或把 ffmpeg.exe 放到本程序目录。"
            )
        self._args = build_args(self.settings, self.out_path, ffmpeg)
        log_fp, log_path = _open_log(self.requested_log_path)
        try:
            self._proc = subprocess.Popen(
                self._args,
                stdin=subprocess.PIPE,
                stdout=subprocess.DEVNULL,
                stderr=log_fp,
                bufsize=0,
                **_subprocess_kwargs(),
            )
        except OSError as exc:
            try:
                log_fp.close()
            except OSError:
                pass
            raise RuntimeError(f"无法启动 ffmpeg：{exc}") from exc
        self._stdin = self._proc.stdin
        self._log_fp = log_fp
        self._log_path = log_path

    def write(self, frame) -> None:
        """写入一帧：np.uint8 (H,W,3) RGB，直接 tobytes() 送管道，不做拷贝换算。"""
        if self._proc is None:
            raise RuntimeError("ffmpeg 尚未启动，请先调用 start()")
        if self._closed:
            raise RuntimeError("编码器已关闭，不能再写入帧")
        if _np is None or not hasattr(frame, "shape") or not hasattr(frame, "tobytes"):
            raise TypeError("write() 需要 numpy.uint8 的 (H,W,3) RGB 数组")
        if frame.dtype != _np.uint8:
            raise ValueError(f"帧数据类型必须为 uint8，实际为 {frame.dtype}")
        expected = (int(self.settings.height), int(self.settings.width), 3)
        if tuple(frame.shape) != expected:
            raise ValueError(
                f"帧尺寸不匹配：期望 {expected[0]}×{expected[1]}×3（H×W×3），"
                f"实际为 {tuple(frame.shape)}"
            )
        if not frame.flags["C_CONTIGUOUS"]:
            frame = _np.ascontiguousarray(frame)
        data = frame.tobytes()

        rc = self._proc.poll()
        if rc is not None:
            raise RuntimeError(
                self._make_error(rc, f"写入第 {self._frames + 1} 帧时发现 ffmpeg 已退出")
            )
        try:
            self._stdin.write(data)
        except (BrokenPipeError, OSError) as exc:
            rc = self._proc.poll()
            raise RuntimeError(
                self._make_error(rc, f"写入第 {self._frames + 1} 帧时管道断开：{exc}")
            ) from exc
        self._bytes += len(data)
        self._frames += 1

    def close(self) -> int:
        """关闭 stdin 并等待 ffmpeg 结束，返回退出码。

        非 0 退出且未被 cancel() 时抛 RuntimeError，消息里带最近 30 行 ffmpeg stderr。
        """
        if self._closed:
            return self._rc if self._rc is not None else -1
        self._closed = True
        proc = self._proc
        if proc is None:
            self._rc = -1
            return -1
        try:
            if self._stdin is not None:
                self._stdin.close()
        except (BrokenPipeError, OSError, ValueError):
            pass
        try:
            self._rc = proc.wait()
        except Exception:  # pragma: no cover - wait 基本不会失败
            self._rc = -1
        self._close_log()
        if self._rc not in (0, None) and not self._cancelled:
            raise RuntimeError(self._make_error(self._rc, "ffmpeg 编码失败"))
        return int(self._rc)

    def cancel(self) -> None:
        """立刻结束 ffmpeg（terminate → kill）。之后仍可调用 close() 取退出码。"""
        self._cancelled = True
        proc = self._proc
        if proc is None:
            return
        if proc.poll() is not None:
            return
        try:
            proc.terminate()
        except OSError:
            pass
        try:
            proc.wait(timeout=3)
            return
        except subprocess.TimeoutExpired:
            pass
        try:
            proc.kill()
        except OSError:
            pass
        try:
            proc.wait(timeout=3)
        except subprocess.TimeoutExpired:  # pragma: no cover
            pass

    # ---- 内部 ----

    def _stderr_tail(self, count: int = 30) -> list:
        """读取日志文件末尾若干行。"""
        try:
            if self._log_fp is not None:
                try:
                    self._log_fp.flush()
                except (OSError, ValueError):
                    pass
            with open(self._log_path, "rb") as fp:
                text = fp.read().decode("utf-8", "replace")
        except (OSError, TypeError, ValueError):
            return []
        return _tail_lines(text, count)

    def _make_error(self, rc, headline: str) -> str:
        rc_text = "未知" if rc is None else str(rc)
        lines = self._stderr_tail(30)
        parts = [
            headline,
            f"ffmpeg 退出码：{rc_text}",
            f"输出文件：{self.out_path}",
            f"stderr 日志：{self._log_path or '(未生成)'}",
            f"—— ffmpeg stderr 最近 {len(lines)} 行 ——",
        ]
        parts.extend(lines if lines else ["（日志为空）"])
        return "\n".join(parts)

    def _close_log(self) -> None:
        if self._log_fp is not None:
            try:
                self._log_fp.close()
            except OSError:
                pass
            self._log_fp = None

    # ---- 上下文管理器 / 析构兜底 ----

    def __enter__(self):
        self.start()
        return self

    def __exit__(self, exc_type, exc, tb):
        if exc_type is None:
            self.close()
        else:
            self.cancel()
            try:
                self.close()
            except Exception:
                pass
        return False

    def __del__(self):  # pragma: no cover - 仅兜底
        try:
            proc = getattr(self, "_proc", None)
            if proc is not None and proc.poll() is None:
                proc.kill()
        except Exception:
            pass
        try:
            self._close_log()
        except Exception:
            pass


__all__ = [
    "VIDEO_CODECS",
    "VideoSettings",
    "EncoderPipe",
    "probe",
    "resolve_ffmpeg",
    "allowed_options",
    "allowed_combos",
    "normalize",
    "build_args",
    "pix_fmt_for",
    "default_preset",
    "container_extension",
    "CAPS_PATH",
    "CAPS_VERSION",
]
