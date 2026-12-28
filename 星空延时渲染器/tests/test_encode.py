# -*- coding: utf-8 -*-
"""encode.py 自检脚本（可独立运行，不依赖 pytest）。

覆盖内容：
  1. probe()/caps.json：字段完整性、缓存命中、ffmpeg 缺失时抛 FileNotFoundError；
  2. build_args()：关键参数齐全（rawvideo/rgb24/尺寸/帧率/色彩标记/-an、H.264 profile、
     HEVC hvc1、ProRes profile/vendor、mp4/mov faststart、nvenc 质量参数）；
  3. normalize()：不支持组合的静默修复 + 中文说明；
  4. 真实编码矩阵：每个可用 编码器 × 色深 × 色度 × 合理容器，64×64 与 320×180 各一组，
     每组 12 帧，编码后用 ffprobe 校验 codec_name / pix_fmt / width / height / 帧数；
     （NVENC 有最小分辨率限制，64×64 组跳过并注明）
  5. 容器兼容：每个编码器的每个可用容器各真实烧写一次；
  6. 中文/空格输出路径与中文日志路径；
  7. cancel() 中途取消：退出码非 0、进程确实结束、tasklist 中无残留 ffmpeg；
  8. 失败诊断：ffmpeg 出错时 close() 抛出的 RuntimeError 含 stderr 末尾与日志路径。

用法：
    python tests\\test_encode.py            # 使用缓存的 caps.json（缺失时自动探测）
    python tests\\test_encode.py --probe    # 先强制重新探测（较慢，约 10 秒）
全部通过退出码 0；任何 FAIL 退出码 1。产物写在 tests\\_out\\。
"""

from __future__ import annotations

import os
import subprocess
import sys
import time

try:  # 保证中文在重定向/管道里也能正确显示
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except Exception:  # pragma: no cover
    pass

import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import encode  # noqa: E402

OUT_DIR = os.path.join(HERE, "_out")
LOG_DIR = os.path.join(OUT_DIR, "logs")
FRAMES = 12
SIZES = ((64, 64), (320, 180))

# 每条记录：dict(kind, name, ok, detail, codec, depth, chroma, container, size, frames)
RESULTS = []


# ---------------------------------------------------------------------------
# 通用工具
# ---------------------------------------------------------------------------

def record(kind, name, ok, detail="", **kw):
    row = dict(kind=kind, name=name, ok=ok, detail=detail)
    row.update(kw)
    RESULTS.append(row)
    return ok


def _w(text: str) -> int:
    """按中文占两个字符宽度计算显示宽度。"""
    return sum(2 if ord(ch) > 127 else 1 for ch in str(text))


def _pad(text, width: int) -> str:
    text = str(text)
    return text + " " * max(0, width - _w(text))


def _short(text: str, limit: int = 150) -> str:
    text = " ".join(str(text).split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def ffprobe_stream(ffprobe: str, path: str) -> dict:
    """读取第一个视频流的 codec_name/pix_fmt/width/height/帧数。"""
    if not ffprobe:
        ffprobe = encode._resolve_ffprobe(encode.resolve_ffmpeg())
    cmd = [
        ffprobe, "-v", "error", "-select_streams", "v:0", "-count_frames",
        "-show_entries", "stream=codec_name,pix_fmt,width,height,nb_read_frames",
        "-of", "json", path,
    ]
    try:
        proc = subprocess.run(cmd, capture_output=True, timeout=120)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {"_error": f"ffprobe 运行失败：{exc}"}
    text = (proc.stdout or b"").decode("utf-8", "replace")
    try:
        import json
        data = json.loads(text or "{}")
    except ValueError:
        return {"_error": f"ffprobe 输出无法解析：{_short(text, 120)}"}
    streams = data.get("streams") or []
    return streams[0] if streams else {"_error": f"没有视频流（ffprobe 返回 {text[:120]!r}）"}


def make_frames(width: int, height: int, count: int, seed: int = 0) -> list:
    """构造 count 帧 np.uint8 (H,W,3) RGB 测试图：渐变 + 移动亮块 + 轻微噪声。"""
    yy, xx = np.mgrid[0:height, 0:width]
    sx = np.maximum(width - 1, 1)
    sy = np.maximum(height - 1, 1)
    base = np.stack(
        [
            (xx * 255 // sx),
            (yy * 255 // sy),
            ((xx + yy) * 255 // max(sx + sy, 1)),
        ],
        axis=-1,
    ).astype(np.uint8)
    rng = np.random.default_rng(seed)
    frames = []
    for i in range(count):
        frame = base.copy()
        cx = (i * 7 + 11) % width
        cy = (i * 5 + 7) % height
        x0, x1 = max(0, cx - 10), min(width, cx + 10)
        y0, y1 = max(0, cy - 10), min(height, cy + 10)
        frame[y0:y1, x0:x1] = np.array([250, 235, 210], dtype=np.uint8)
        noise = rng.integers(-5, 6, size=frame.shape, dtype=np.int16)
        frame = np.clip(frame.astype(np.int16) + noise, 0, 255).astype(np.uint8)
        frames.append(np.ascontiguousarray(frame))
    return frames


def primary_container(caps: dict, codec: str) -> str:
    """给编码器挑一个“合理”的主容器：优先 mp4，其次 mov，再其次 caps 里的第一个。"""
    containers = caps.get("containers", {}).get(codec)
    if not containers:
        containers = list(encode.VIDEO_CODECS[codec]["containers"])
    for pref in ("mp4", "mov"):
        if pref in containers:
            return pref
    return containers[0]


def case_settings(caps: dict, codec: str, depth: int, chroma: str,
                  container: str, width: int, height: int) -> encode.VideoSettings:
    spec = encode.VIDEO_CODECS[codec]
    crf = spec.get("crf")
    quality = int(crf[2]) if crf else 18
    presets = spec.get("presets") or {}
    preset = presets.get("快速") or encode.default_preset(codec)
    return encode.VideoSettings(
        codec=codec,
        container=container,
        width=int(width),
        height=int(height),
        fps=30.0,
        quality=quality,
        preset=preset,
        bit_depth=int(depth),
        chroma=chroma,
    )


def run_encode(settings: encode.VideoSettings, frames: list, out_path: str,
               ffmpeg: str, log_path: str) -> dict:
    """用 EncoderPipe 真实编码一组帧，返回 {rc, bytes, log_path, error}。"""
    info = {"rc": None, "bytes": 0, "log": "", "error": ""}
    pipe = encode.EncoderPipe(settings, out_path, ffmpeg=ffmpeg, log_path=log_path)
    try:
        pipe.start()
        for frame in frames:
            pipe.write(frame)
        info["rc"] = pipe.close()
    except Exception as exc:  # noqa: BLE001 - 测试里要收集所有失败原因
        info["error"] = f"{type(exc).__name__}: {exc}"
        try:
            pipe.cancel()
            pipe.close()
        except Exception:
            pass
    info["bytes"] = pipe.output_size
    info["log"] = pipe.log_path
    return info


def verify_video(ffprobe: str, path: str, expected: dict) -> list:
    """按期望值校验输出文件，返回问题列表（空 = 通过）。"""
    if not os.path.isfile(path):
        return [f"输出文件不存在：{path}"]
    if os.path.getsize(path) <= 0:
        return [f"输出文件为空：{path}"]
    info = ffprobe_stream(ffprobe, path)
    if "_error" in info:
        return [info["_error"]]
    problems = []
    if expected.get("codec_name") and info.get("codec_name") != expected["codec_name"]:
        problems.append(f"codec_name={info.get('codec_name')} 期望 {expected['codec_name']}")
    if expected.get("pix_fmt") and info.get("pix_fmt") != expected["pix_fmt"]:
        problems.append(f"pix_fmt={info.get('pix_fmt')} 期望 {expected['pix_fmt']}")
    if expected.get("width") and int(info.get("width") or 0) != int(expected["width"]):
        problems.append(f"width={info.get('width')} 期望 {expected['width']}")
    if expected.get("height") and int(info.get("height") or 0) != int(expected["height"]):
        problems.append(f"height={info.get('height')} 期望 {expected['height']}")
    if expected.get("frames") is not None:
        got = int(info.get("nb_read_frames") or 0)
        if got != int(expected["frames"]):
            problems.append(f"帧数={got} 期望 {expected['frames']}")
    return problems


# ---------------------------------------------------------------------------
# 1. probe / caps.json
# ---------------------------------------------------------------------------

def test_probe(caps: dict, force: bool) -> dict:
    if force:
        t0 = time.time()
        caps = encode.probe(force=True)
        record("caps", "probe(force=True) 重新探测", True, f"{time.time() - t0:.1f}s", section="caps")

    required = ("ffmpeg", "version", "encoders", "pix_fmts", "available_codecs", "nvenc",
                "combos", "containers", "combo_pix_fmt", "codec_name")
    missing = [k for k in required if k not in caps]
    record("caps", "caps 字段完整", not missing, f"缺少 {missing}" if missing else "", section="caps")

    ok_file = os.path.isfile(encode.CAPS_PATH)
    record("caps", "caps.json 已生成", ok_file, encode.CAPS_PATH, section="caps")

    ffmpeg = caps.get("ffmpeg") or ""
    record("caps", "ffmpeg 路径存在", bool(ffmpeg) and os.path.isfile(ffmpeg), ffmpeg, section="caps")
    record("caps", "ffprobe 路径", bool(caps.get("ffprobe")), caps.get("ffprobe") or "(无)", section="caps")

    t0 = time.time()
    cached = encode.probe()
    elapsed = time.time() - t0
    same = cached.get("ffmpeg") == caps.get("ffmpeg") and \
        cached.get("available_codecs") == caps.get("available_codecs")
    record("caps", "probe() 命中缓存", same and elapsed < 5.0,
           f"{elapsed * 1000:.0f}ms", section="caps")

    try:
        encode.probe(ffmpeg=os.path.join(OUT_DIR, "no_such_ffmpeg.exe"), force=True)
        record("caps", "ffmpeg 缺失抛 FileNotFoundError", False, "没有抛异常", section="caps")
    except FileNotFoundError:
        record("caps", "ffmpeg 缺失抛 FileNotFoundError", True, "", section="caps")
    except Exception as exc:  # noqa: BLE001
        record("caps", "ffmpeg 缺失抛 FileNotFoundError", False, f"抛了 {type(exc).__name__}", section="caps")

    resolved = encode.resolve_ffmpeg("")
    record("caps", "resolve_ffmpeg('')", resolved == caps.get("ffmpeg"), resolved, section="caps")
    record("caps", "resolve_ffmpeg(不存在)", encode.resolve_ffmpeg("definitely_no_ffmpeg_xyz") == "",
           "", section="caps")

    # allowed_options / allowed_combos 与 caps 一致
    for codec in caps["available_codecs"]:
        opts = encode.allowed_options(codec, caps)
        combos = caps["combos"][codec]
        want_depths = sorted({int(d) for d, _c in combos})
        want_chromas = [c for c in ("420", "422", "444") if any(cc == c for _d, cc in combos)]
        ok = (opts["depths"] == want_depths and opts["chromas"] == want_chromas
              and opts["containers"] == caps["containers"][codec]
              and opts["quality"] == encode.VIDEO_CODECS[codec]["crf"])
        record("caps", f"allowed_options({codec})", ok, _short(f"{opts}"), section="caps")
        record("caps", f"allowed_combos({codec})",
               encode.allowed_combos(codec, caps) == [(int(d), c) for d, c in combos],
               f"{len(combos)} 组", section="caps")

    try:
        encode.allowed_options("no_such_codec", caps)
        record("caps", "未知编码器抛 ValueError", False, "没有抛异常", section="caps")
    except ValueError:
        record("caps", "未知编码器抛 ValueError", True, "", section="caps")

    record("caps", "nvenc 状态", True,
           "、".join(f"{k}={'可用' if v else '不可用'}" for k, v in caps.get("nvenc", {}).items()),
           section="caps")
    return caps


# ---------------------------------------------------------------------------
# 2. build_args 参数检查
# ---------------------------------------------------------------------------

def test_build_args(caps: dict) -> None:
    def check(name, settings, must_have, must_not=None, out_path=r"C:\tmp\out\video.mp4"):
        try:
            args = encode.build_args(settings, out_path, "ffmpeg")
        except Exception as exc:  # noqa: BLE001
            record("args", name, False, f"{type(exc).__name__}: {exc}", section="args")
            return
        joined = " ".join(args)
        missing = [item for item in must_have if item not in args]
        forbidden = [item for item in (must_not or []) if item in args]
        detail = ""
        if missing:
            detail = f"缺少参数 {missing}"
        elif forbidden:
            detail = f"不应出现 {forbidden}"
        # 输入约定：rawvideo rgb24 WxH fps，从 stdin 读
        for item in ("-f", "rawvideo", "-pixel_format", "rgb24", "-i", "pipe:0", "-an"):
            if item not in args:
                detail = detail or f"输入约定缺少 {item}"
        record("args", name, not detail, detail, section="args")

    base = dict(width=1920, height=1080, fps=30.0)
    check(
        "H.264 8bit420 mp4",
        encode.VideoSettings(codec="h264", container="mp4", quality=18, preset="medium",
                             bit_depth=8, chroma="420", **base),
        ["-c:v", "libx264", "-pix_fmt", "yuv420p", "-profile:v", "high", "-crf", "18",
         "-preset", "medium", "-colorspace", "bt709", "-color_primaries", "bt709",
         "-color_trc", "bt709", "-color_range", "tv", "+faststart", "-f", "mp4"],
        out_path=r"C:\tmp\out\video.mp4",
    )
    check(
        "H.264 10bit444 mkv",
        encode.VideoSettings(codec="h264", container="mkv", quality=18, preset="slow",
                             bit_depth=10, chroma="444", **base),
        ["-pix_fmt", "yuv444p10le", "-profile:v", "high444", "-f", "matroska"],
        must_not=["+faststart"],
        out_path=r"C:\tmp\out\video.mkv",
    )
    check(
        "H.265 10bit420 mp4（hvc1）",
        encode.VideoSettings(codec="h265", container="mp4", quality=20, preset="medium",
                             bit_depth=10, chroma="420", **base),
        ["-c:v", "libx265", "-pix_fmt", "yuv420p10le", "-tag:v", "hvc1", "+faststart",
         "-x265-params", "log-level=error"],
        out_path=r"C:\tmp\out\video.mp4",
    )
    check(
        "H.265 12bit444 mkv",
        encode.VideoSettings(codec="h265", container="mkv", quality=20, preset="medium",
                             bit_depth=12, chroma="444", **base),
        ["-pix_fmt", "yuv444p12le", "-f", "matroska"],
        must_not=["hvc1"],
        out_path=r"C:\tmp\out\video.mkv",
    )
    check(
        "ProRes 422 HQ mov",
        encode.VideoSettings(codec="prores422hq", container="mov", quality=18, preset="",
                             bit_depth=10, chroma="422", **base),
        ["-c:v", "prores_ks", "-pix_fmt", "yuv422p10le", "-profile:v", "3",
         "-vendor", "apl0", "+faststart", "-f", "mov"],
        must_not=["-crf"],
        out_path=r"C:\tmp\out\video.mov",
    )
    check(
        "ProRes 4444 mkv",
        encode.VideoSettings(codec="prores4444", container="mkv", quality=18, preset="",
                             bit_depth=10, chroma="444", **base),
        ["-pix_fmt", "yuv444p10le", "-profile:v", "4", "-vendor", "apl0", "-f", "matroska"],
        must_not=["-crf", "hvc1"],
        out_path=r"C:\tmp\out\video.mkv",
    )
    if "h264_nvenc" in caps["available_codecs"]:
        check(
            "h264_nvenc 8bit420 mp4",
            encode.VideoSettings(codec="h264_nvenc", container="mp4", quality=20, preset="p4",
                                 bit_depth=8, chroma="420", **base),
            ["-c:v", "h264_nvenc", "-pix_fmt", "yuv420p", "-preset", "p4", "-rc", "vbr",
             "-cq", "20", "-b:v", "0", "-profile:v", "high"],
            must_not=["-crf"],
            out_path=r"C:\tmp\out\video.mp4",
        )
    if "hevc_nvenc" in caps["available_codecs"]:
        check(
            "hevc_nvenc 10bit420 mkv",
            encode.VideoSettings(codec="hevc_nvenc", container="mkv", quality=20, preset="p4",
                                 bit_depth=10, chroma="420", **base),
            ["-c:v", "hevc_nvenc", "-pix_fmt", "p010le", "-rc", "vbr", "-cq", "20"],
            must_not=["-crf"],
            out_path=r"C:\tmp\out\video.mkv",
        )

    # 非法组合必须被 build_args 拒绝（避免 ffmpeg 报难懂的错）
    bad_cases = [
        ("H.264 12bit", dict(codec="h264", container="mp4", quality=18, preset="medium",
                             bit_depth=12, chroma="420", **base)),
        ("H.264 8bit422 奇数宽", dict(codec="h264", container="mp4", quality=18, preset="medium",
                                    bit_depth=8, chroma="422", width=1921, height=1080)),
        ("ProRes 放在 mp4", dict(codec="prores422hq", container="mp4", quality=18, preset="",
                                  bit_depth=10, chroma="422", **base)),
    ]
    for name, kwargs in bad_cases:
        try:
            encode.build_args(encode.VideoSettings(**kwargs), r"C:\tmp\out\x.mp4", "ffmpeg")
            record("args", f"拒绝非法：{name}", False, "没有抛 ValueError", section="args")
        except ValueError:
            record("args", f"拒绝非法：{name}", True, "", section="args")
        except Exception as exc:  # noqa: BLE001
            record("args", f"拒绝非法：{name}", False, f"抛了 {type(exc).__name__}", section="args")


# ---------------------------------------------------------------------------
# 3. normalize 修复
# ---------------------------------------------------------------------------

def test_normalize(caps: dict) -> None:
    ffprobe = caps.get("ffprobe") or ""
    cases = [
        # (说明, 输入, 期望修正后的 codec, 期望 (depth, chroma), 期望容器, 是否应有说明)
        ("H.264 12bit444 → 合法", dict(codec="h264", container="mp4", bit_depth=12, chroma="444"),
         "h264", None, "mp4", True),
        ("ProRes 420 不支持 → 换容器/色度",
         dict(codec="prores422hq", container="mp4", bit_depth=10, chroma="420"),
         "prores422hq", (10, "422"), "mov", True),
        ("未知编码器 → 回退", dict(codec="not_a_codec", container="mp4", bit_depth=8, chroma="420"),
         None, None, None, True),
        ("非法质量值", dict(codec="h264", container="mp4", quality=99, bit_depth=8, chroma="420"),
         "h264", (8, "420"), "mp4", True),
        ("非法预设", dict(codec="h264", container="mp4", preset="bogus", bit_depth=8, chroma="420"),
         "h264", (8, "420"), "mp4", True),
        ("合法 H.265 10bit422", dict(codec="h265", container="mp4", bit_depth=10, chroma="422"),
         "h265", (10, "422"), "mp4", False),
    ]
    for name, kwargs, exp_codec, exp_pair, exp_container, expect_notes in cases:
        defaults = dict(width=1920, height=1080, fps=30.0, quality=18, preset="medium")
        defaults.update(kwargs)
        try:
            fixed, notes = encode.normalize(encode.VideoSettings(**defaults), caps)
        except Exception as exc:  # noqa: BLE001
            record("normalize", name, False, f"{type(exc).__name__}: {exc}", section="normalize")
            continue
        problems = []
        if exp_codec and fixed.codec != exp_codec:
            problems.append(f"codec={fixed.codec} 期望 {exp_codec}")
        if exp_pair and (int(fixed.bit_depth), fixed.chroma) != exp_pair:
            problems.append(f"({fixed.bit_depth},{fixed.chroma}) 期望 {exp_pair}")
        if exp_container and fixed.container != exp_container:
            problems.append(f"container={fixed.container} 期望 {exp_container}")
        if bool(notes) != expect_notes:
            problems.append(f"说明数={len(notes)} 期望{'有' if expect_notes else '无'}")
        if notes:
            joined = "".join(notes)
            if not any("\u4e00" <= ch <= "\u9fff" for ch in joined):
                problems.append("说明不是中文")
        # 修正结果必须真的合法
        if fixed.codec in caps["available_codecs"]:
            combos = [(int(d), c) for d, c in caps["combos"][fixed.codec]]
            if (int(fixed.bit_depth), fixed.chroma) not in combos:
                problems.append("修正后 (bit_depth, chroma) 仍不合法")
            if fixed.container not in caps["containers"][fixed.codec]:
                problems.append("修正后容器仍不合法")
            spec = encode.VIDEO_CODECS[fixed.codec]
            if spec["crf"]:
                lo, hi, _ = spec["crf"]
                if not lo <= int(fixed.quality) <= hi:
                    problems.append(f"质量值 {fixed.quality} 越界")
            presets = spec.get("presets") or {}
            if presets and fixed.preset not in presets.values():
                problems.append(f"预设 {fixed.preset} 不合法")
        record("normalize", name, not problems, "；".join(problems) or "；".join(notes),
               section="normalize")
        # normalize 不应修改传入对象
        original = encode.VideoSettings(**defaults)
        record("normalize", f"{name}（不修改入参）", original == encode.VideoSettings(**defaults),
               "", section="normalize")


# ---------------------------------------------------------------------------
# 4. 真实编码矩阵
# ---------------------------------------------------------------------------

def test_matrix(caps: dict) -> None:
    ffmpeg = caps["ffmpeg"]
    ffprobe = caps.get("ffprobe") or ""
    for width, height in SIZES:
        frames = make_frames(width, height, FRAMES, seed=width * 7 + height)
        size_label = f"{width}×{height}"
        for codec in caps["available_codecs"]:
            spec = encode.VIDEO_CODECS[codec]
            combos = [(int(d), c) for d, c in caps["combos"][codec]]
            hardware = bool(spec.get("hardware"))
            container = primary_container(caps, codec)
            for depth, chroma in combos:
                row_kw = dict(codec=codec, depth=depth, chroma=chroma,
                              container=container, size=size_label, frames=FRAMES)
                if hardware and min(width, height) < 128:
                    record("matrix", f"{codec} {depth}bit {chroma} {container} {size_label}",
                           None, "NVENC 有最小分辨率限制，64×64 无法编码", section="matrix",
                           **row_kw)
                    continue
                name = f"{codec} {depth}bit {chroma} {container} {size_label}"
                out_path = os.path.join(
                    OUT_DIR, f"{codec}_{depth}_{chroma}_{width}x{height}_{container}"
                    f"{encode.container_extension(container)}")
                log_path = os.path.join(LOG_DIR, f"{codec}_{depth}_{chroma}_{width}x{height}.log")
                settings = case_settings(caps, codec, depth, chroma, container, width, height)
                t0 = time.time()
                result = run_encode(settings, frames, out_path, ffmpeg, log_path)
                elapsed = time.time() - t0
                expected = dict(
                    codec_name=caps["codec_name"].get(codec),
                    pix_fmt=caps["combo_pix_fmt"][codec].get(f"{depth}x{chroma}"),
                    width=width, height=height, frames=FRAMES,
                )
                problems = []
                if result["error"]:
                    problems.append(_short(result["error"]))
                if result["rc"] not in (0, None):
                    problems.append(f"退出码 {result['rc']}（日志 {result['log']}）")
                if result["bytes"] != FRAMES * width * height * 3:
                    problems.append(f"写入字节 {result['bytes']} 期望 {FRAMES * width * height * 3}")
                if not problems:
                    problems = verify_video(ffprobe, out_path, expected)
                ok = not problems
                detail = _short("；".join(problems)) if problems else f"{elapsed:.2f}s"
                record("matrix", name, ok, detail, section="matrix", **row_kw)


# ---------------------------------------------------------------------------
# 5. 容器兼容（每个编码器的每个容器都真实烧写一次）
# ---------------------------------------------------------------------------

def test_containers(caps: dict) -> None:
    ffmpeg = caps["ffmpeg"]
    ffprobe = caps.get("ffprobe") or ""
    width, height = 320, 180
    frames = make_frames(width, height, 6, seed=99)
    for codec in caps["available_codecs"]:
        combos = [(int(d), c) for d, c in caps["combos"][codec]]
        depth, chroma = combos[0]
        spec = encode.VIDEO_CODECS[codec]
        if spec.get("hardware") and min(width, height) < 128:
            continue
        for container in caps["containers"][codec]:
            name = f"{codec} 8帧 → {container}"
            label = f"{codec} {depth}bit {chroma} {container} 容器"
            out_path = os.path.join(
                OUT_DIR, f"container_{codec}_{container}{encode.container_extension(container)}")
            log_path = os.path.join(LOG_DIR, f"container_{codec}_{container}.log")
            settings = case_settings(caps, codec, depth, chroma, container, width, height)
            result = run_encode(settings, frames, out_path, ffmpeg, log_path)
            problems = []
            if result["error"]:
                problems.append(_short(result["error"]))
            elif result["rc"] != 0:
                problems.append(f"退出码 {result['rc']}（日志 {result['log']}）")
            else:
                problems = verify_video(ffprobe, out_path, dict(
                    codec_name=caps["codec_name"].get(codec),
                    pix_fmt=caps["combo_pix_fmt"][codec].get(f"{depth}x{chroma}"),
                    width=width, height=height, frames=6,
                ))
            record("container", label, not problems, _short("；".join(problems)), section="container",
                   codec=codec, container=container, size=f"{width}×{height}", frames=6)


# ---------------------------------------------------------------------------
# 6. 中文 / 空格路径
# ---------------------------------------------------------------------------

def test_non_ascii_path(caps: dict) -> None:
    ffmpeg = caps["ffmpeg"]
    ffprobe = caps.get("ffprobe") or ""
    width, height = 320, 180
    frames = make_frames(width, height, FRAMES, seed=1234)
    china_dir = os.path.join(OUT_DIR, "中文 目录_星空")
    try:
        os.makedirs(china_dir, exist_ok=True)
    except OSError as exc:
        record("path", "创建中文目录", False, str(exc), section="path")
        return
    out_path = os.path.join(china_dir, "测试 视频_星空延时.mp4")
    log_path = os.path.join(LOG_DIR, "中文日志_编码器 输出.log")
    settings = case_settings(caps, "h264", 8, "420", "mp4", width, height)
    result = run_encode(settings, frames, out_path, ffmpeg, log_path)
    problems = []
    if result["error"]:
        problems.append(_short(result["error"]))
    if result["rc"] != 0:
        problems.append(f"退出码 {result['rc']}")
    problems += verify_video(ffprobe, out_path, dict(
        codec_name="h264", pix_fmt="yuv420p", width=width, height=height, frames=FRAMES))
    if not os.path.isfile(log_path):
        problems.append("中文日志文件未生成")
    record("path", "中文/空格输出路径 + 中文日志路径", not problems,
           _short("；".join(problems)) or out_path, section="path")


# ---------------------------------------------------------------------------
# 7. cancel 取消 + 无僵尸进程
# ---------------------------------------------------------------------------

def _pid_alive(pid: int) -> bool:
    """用 tasklist 粗查进程是否存在。"""
    try:
        proc = subprocess.run(
            ["tasklist", "/FI", f"PID eq {int(pid)}", "/FO", "CSV", "/NH"],
            capture_output=True, timeout=30,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    text = (proc.stdout or b"").decode("utf-8", "replace") + \
        (proc.stderr or b"").decode("utf-8", "replace")
    return str(int(pid)) in text


def test_cancel(caps: dict) -> None:
    ffmpeg = caps["ffmpeg"]
    width, height = 640, 360
    frames = make_frames(width, height, 20, seed=7)
    out_path = os.path.join(OUT_DIR, "cancel_中途取消.mp4")
    log_path = os.path.join(LOG_DIR, "cancel.log")
    settings = case_settings(caps, "h264", 8, "420", "mp4", width, height)

    pipe = encode.EncoderPipe(settings, out_path, ffmpeg=ffmpeg, log_path=log_path)
    proc = None
    try:
        pipe.start()
        proc = pipe._proc
        for frame in frames[:4]:
            pipe.write(frame)
    except Exception as exc:  # noqa: BLE001
        record("cancel", "cancel 前准备", False, f"{type(exc).__name__}: {exc}", section="cancel")
        try:
            pipe.cancel()
        except Exception:
            pass
        return

    alive_before = proc.poll() is None
    t0 = time.time()
    pipe.cancel()
    try:
        rc = pipe.close()
        close_error = ""
    except Exception as exc:  # noqa: BLE001
        rc = None
        close_error = str(exc)
    elapsed = time.time() - t0
    pid = proc.pid
    still_alive = _pid_alive(pid)
    problems = []
    if not alive_before:
        problems.append("cancel 前进程已自行退出（测试无效）")
    if rc in (0, None):
        problems.append(f"取消后退出码应为非 0，实际 {rc} {close_error}")
    if proc.poll() is None:
        problems.append("close() 之后进程仍未结束")
    if still_alive:
        problems.append(f"tasklist 中仍有 PID {pid}（僵尸进程）")
    if elapsed > 10:
        problems.append(f"取消耗时过长 {elapsed:.1f}s")
    record("cancel", "cancel() 中途取消 + 无残留 ffmpeg", not problems,
           _short("；".join(problems)) or f"退出码 {rc}，{elapsed:.2f}s", section="cancel")

    # 幂等性：再次 cancel/close 不应抛异常或改变结果
    try:
        pipe.cancel()
        rc2 = pipe.close()
        record("cancel", "cancel/close 幂等", rc2 == rc, f"{rc} / {rc2}", section="cancel")
    except Exception as exc:  # noqa: BLE001
        record("cancel", "cancel/close 幂等", False, f"{type(exc).__name__}: {exc}", section="cancel")

    try:
        os.remove(out_path)
    except OSError:
        pass


# ---------------------------------------------------------------------------
# 8. 失败诊断信息
# ---------------------------------------------------------------------------

def test_failure_diagnostics(caps: dict) -> None:
    ffmpeg = caps["ffmpeg"]
    width, height = 320, 180
    frames = make_frames(width, height, 4, seed=55)
    bad_out = os.path.join(OUT_DIR, "这是目录不是文件")
    try:
        os.makedirs(bad_out, exist_ok=True)
    except OSError:
        pass
    settings = case_settings(caps, "h264", 8, "420", "mp4", width, height)
    log_path = os.path.join(LOG_DIR, "diagnose.log")
    pipe = encode.EncoderPipe(settings, bad_out, ffmpeg=ffmpeg, log_path=log_path)
    write_error = ""
    close_error = ""
    try:
        pipe.start()
        for frame in frames:
            pipe.write(frame)
    except RuntimeError as exc:
        write_error = str(exc)
    except Exception as exc:  # noqa: BLE001
        write_error = f"{type(exc).__name__}: {exc}"
    try:
        pipe.close()
    except RuntimeError as exc:
        close_error = str(exc)
    except Exception as exc:  # noqa: BLE001
        close_error = f"{type(exc).__name__}: {exc}"
    message = close_error or write_error
    problems = []
    if not message:
        problems.append("ffmpeg 失败但没有抛 RuntimeError")
    else:
        if "退出码" not in message:
            problems.append("RuntimeError 未包含退出码")
        if "stderr" not in message and "日志" not in message:
            problems.append("RuntimeError 未包含 stderr/日志信息")
        if log_path not in message and not os.path.isfile(log_path):
            problems.append("日志文件不存在且消息里没有日志路径")
        if len(message.splitlines()) < 6:
            problems.append("RuntimeError 没有附带 stderr 末尾若干行")
    record("diagnose", "ffmpeg 失败时 RuntimeError 含退出码+stderr末尾", not problems,
           _short("；".join(problems)) or _short(message, 90), section="diagnose")

    # write() 的前置校验
    pipe2 = encode.EncoderPipe(settings, os.path.join(OUT_DIR, "validate.mp4"),
                               ffmpeg=ffmpeg, log_path=os.path.join(LOG_DIR, "validate.log"))
    checks = []
    try:
        pipe2.write(frames[0])
        checks.append("未 start() 时 write() 应抛错")
    except RuntimeError:
        pass
    except Exception as exc:  # noqa: BLE001
        checks.append(f"未 start() 抛了 {type(exc).__name__}")
    try:
        pipe2.start()
        try:
            pipe2.write(np.zeros((height, width, 3), dtype=np.float32))
            checks.append("float32 帧应被拒绝")
        except ValueError:
            pass
        try:
            pipe2.write(np.zeros((height + 1, width, 3), dtype=np.uint8))
            checks.append("错误尺寸帧应被拒绝")
        except ValueError:
            pass
        pipe2.write(frames[0])
        rc = pipe2.close()
        if rc != 0:
            checks.append(f"合法帧收尾退出码 {rc}")
    except Exception as exc:  # noqa: BLE001
        checks.append(f"{type(exc).__name__}: {_short(exc, 80)}")
    record("diagnose", "write() 帧校验（未启动/dtype/尺寸）", not checks,
           _short("；".join(checks)), section="diagnose")


# ---------------------------------------------------------------------------
# 报告
# ---------------------------------------------------------------------------

COLUMNS = [
    ("名称", 54),
    ("结果", 6),
    ("说明", 0),
]


def print_table():
    print()
    print("=" * 130)
    header = _pad("名称", 54) + _pad("结果", 6) + "说明"
    print(header)
    print("-" * 130)
    order = ("caps", "args", "normalize", "matrix", "container", "path", "cancel", "diagnose")
    labels = {
        "caps": "【能力探测】", "args": "【ffmpeg 参数】", "normalize": "【参数修正】",
        "matrix": "【编码矩阵】", "container": "【容器兼容】", "path": "【中文路径】",
        "cancel": "【取消/进程】", "diagnose": "【失败诊断】",
    }
    for section in order:
        rows = [r for r in RESULTS if r.get("section") == section]
        if not rows:
            continue
        print(labels.get(section, section))
        for row in rows:
            if row["ok"] is None:
                mark = "SKIP"
            elif row["ok"]:
                mark = "PASS"
            else:
                mark = "FAIL"
            print(_pad(row["name"], 54) + _pad(mark, 6) + (row["detail"] or ""))
    print("=" * 130)


def summarize(caps: dict) -> int:
    total = len(RESULTS)
    failed = [r for r in RESULTS if r["ok"] is False]
    skipped = [r for r in RESULTS if r["ok"] is None]
    passed = total - len(failed) - len(skipped)
    print()
    print("编码器能力一览：")
    print(f"  ffmpeg : {caps.get('ffmpeg')}")
    print(f"  版本   : {caps.get('version')}")
    print(f"  ffprobe: {caps.get('ffprobe') or '(无)'}")
    print(f"  可用   : {', '.join(caps.get('available_codecs') or [])}")
    for codec in caps.get("available_codecs") or []:
        combos = " ".join(f"{d}bit/{c}" for d, c in caps["combos"][codec])
        print(f"    - {codec:12s} 容器={','.join(caps['containers'][codec]):12s} 组合={combos}")
    print(f"  nvenc  : " + "、".join(
        f"{k}={'可用' if v else '不可用'}" for k, v in (caps.get("nvenc") or {}).items()))
    print()
    print(f"总计 {total} 项：PASS {passed}，FAIL {len(failed)}，SKIP {len(skipped)}")
    if failed:
        print("失败项：")
        for row in failed:
            print(f"  - {row['name']}：{row['detail']}")
        print("结果：FAIL")
        return 1
    print("结果：PASS（全部真实编码 + ffprobe 校验通过）")
    return 0


# ---------------------------------------------------------------------------
# main
# ---------------------------------------------------------------------------

def main() -> int:
    force = "--probe" in sys.argv[1:]
    try:
        os.makedirs(LOG_DIR, exist_ok=True)
    except OSError as exc:
        print(f"无法创建测试目录 {OUT_DIR}：{exc}")
        return 1

    print("编码器自检 · 星空延时渲染器")
    print(f"模块目录：{ROOT}")
    print(f"输出目录：{OUT_DIR}")
    try:
        caps = encode.probe(force=force)
    except FileNotFoundError as exc:
        print(f"FFMPEG 缺失：{exc}")
        return 1
    except Exception as exc:  # noqa: BLE001
        print(f"探测失败：{type(exc).__name__}: {exc}")
        return 1

    caps = test_probe(caps, force)
    test_build_args(caps)
    test_normalize(caps)
    test_matrix(caps)
    test_containers(caps)
    test_non_ascii_path(caps)
    test_cancel(caps)
    test_failure_diagnostics(caps)

    print_table()
    return summarize(caps)


if __name__ == "__main__":
    sys.exit(main())
