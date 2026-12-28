#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
engine.py — 星空延时渲染核心。

职责：
  * 扫描素材、探测尺寸、按目标分辨率（等比中心裁切）解码；
  * 构建"干净天空模型"（去云的基础背景），支持光污染压平；
  * 三种模式：
        none     不拉丝（常规延时：背景混合 + 星点细节）
        direct   直接拉丝（累积取亮，星轨逐渐变长，片尾=完整星轨）
        gradient 渐变拉丝（拖在后面的星轨按半衰期指数淡出）
  * 逐帧产出 np.uint8 (H, W, 3) RGB，供 encode.EncoderPipe 直接写入 ffmpeg；
  * 提供低分辨率快速预览。

本模块不依赖 Tk，也不直接接触 ffmpeg。
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from typing import Callable, Iterator, List, Optional

import numpy as np
from PIL import Image
from scipy.ndimage import gaussian_filter

IMAGE_EXTS = (".jpg", ".jpeg", ".png", ".tif", ".tiff", ".bmp", ".webp")

GATE_LO = 18.0          # 云门限起始（高于干净天空的亮度）
GATE_SPAN = 45.0        # 云门限过渡宽度


# --------------------------------------------------------------------------- #
# 基础工具
# --------------------------------------------------------------------------- #
def _even(v: int) -> int:
    v = int(round(v))
    return v - (v % 2)


def _natural_key(path: str):
    name = os.path.basename(path)
    return [int(t) if t.isdigit() else t.lower() for t in re.split(r"(\d+)", name)]


def _pattern_key(name: str) -> str:
    """把文件名里的数字串替换成 #，得到"命名模式"，用于剔除混在同一目录里的非序列文件。"""
    stem = os.path.splitext(name)[0]
    return re.sub(r"\d+", "#", stem).lower()


def scan_folder(folder: str) -> List[str]:
    """返回文件夹内（不含子目录）自然排序的图片列表。

    同一目录里常会混入上一次导出的成片静帧、缩略图等非序列图片；
    这里按"命名模式"分组，若某一个模式占了 95% 以上，则只保留它，
    避免把成片 jpg 当成素材帧。
    """
    if not folder or not os.path.isdir(folder):
        return []
    files = []
    for name in os.listdir(folder):
        full = os.path.join(folder, name)
        if os.path.isfile(full) and name.lower().endswith(IMAGE_EXTS):
            files.append(full)
    files.sort(key=_natural_key)
    if len(files) >= 3:
        groups = {}
        for f in files:
            groups.setdefault(_pattern_key(os.path.basename(f)), []).append(f)
        if len(groups) > 1:
            best = max(groups.values(), key=len)
            if len(best) >= 0.95 * len(files):
                files = best
    return files


def probe_source(files: List[str]) -> dict:
    """读取第一张图的分辨率。"""
    if not files:
        raise ValueError("素材列表为空。")
    with Image.open(files[0]) as im:
        w, h = im.size
    return {"count": len(files), "width": int(w), "height": int(h)}


def _parse_span_seconds(files: List[str]) -> Optional[float]:
    """从 20261022-020000 之类的文件名猜测素材时间跨度（秒）。"""
    if len(files) < 2:
        return None
    pat = re.compile(r"(\d{8})[-_ ]?(\d{6})")

    def stamp(p):
        m = pat.search(os.path.basename(p))
        if not m:
            return None
        d, t = m.group(1), m.group(2)
        try:
            import datetime

            return datetime.datetime(
                int(d[0:4]), int(d[4:6]), int(d[6:8]),
                int(t[0:2]), int(t[2:4]), int(t[4:6]),
            )
        except Exception:
            return None

    a, b = stamp(files[0]), stamp(files[-1])
    if a is None or b is None:
        return None
    return (b - a).total_seconds()


def decode_frame(path: str, out_w: int, out_h: int) -> Image.Image:
    """按目标尺寸解码（JPEG 走 DCT 降采样），等比中心裁切后 LANCZOS 缩放。"""
    im = Image.open(path)
    im.draft("RGB", (out_w, out_h))
    im = im.convert("RGB")
    w, h = im.size
    ar = out_w / float(out_h)
    if w / float(h) > ar:
        cw, ch = int(round(h * ar)), h
    else:
        cw, ch = w, int(round(w / ar))
    cw, ch = max(2, cw - cw % 2), max(2, ch - ch % 2)
    x0, y0 = (w - cw) // 2, (h - ch) // 2
    im = im.crop((x0, y0, x0 + cw, y0 + ch))
    if im.size != (out_w, out_h):
        im = im.resize((out_w, out_h), Image.LANCZOS)
    return im


def smooth_bg(im: Image.Image, div: int = 8, sigma: float = 1.2) -> np.ndarray:
    """平滑背景（float32, 与 im 同尺寸）。去云/星光分离用。"""
    w, h = im.size
    sw, sh = max(8, w // div), max(8, h // div)
    small = np.asarray(im.resize((sw, sh), Image.BILINEAR), dtype=np.float32)
    small = gaussian_filter(small, sigma=(sigma, sigma, 0))
    out = np.empty((h, w, 3), dtype=np.float32)
    for c in range(3):
        plane = np.ascontiguousarray(small[:, :, c])
        out[:, :, c] = np.asarray(
            Image.fromarray(plane, mode="F").resize((w, h), Image.BICUBIC), dtype=np.float32
        )
    return out


def _resize_float(arr: np.ndarray, out_w: int, out_h: int, resample=Image.BICUBIC) -> np.ndarray:
    """对 float32 (H,W,3) 做浮点缩放（无 8bit 量化条纹）。"""
    h, w = arr.shape[:2]
    if (w, h) == (out_w, out_h):
        return arr.astype(np.float32, copy=False)
    out = np.empty((out_h, out_w, 3), dtype=np.float32)
    for c in range(3):
        plane = np.ascontiguousarray(arr[:, :, c], dtype=np.float32)
        out[:, :, c] = np.asarray(
            Image.fromarray(plane, mode="F").resize((out_w, out_h), resample), dtype=np.float32
        )
    return out


def _flatten_lp(arr: np.ndarray, strength: float, medians=None) -> np.ndarray:
    """按强度把天空渐变向各通道中位亮度压平（去光污染）。"""
    if strength <= 0.0:
        return arr
    s = float(min(1.0, max(0.0, strength)))
    out = arr.astype(np.float32, copy=True)
    for c in range(3):
        med = float(np.median(arr[:, :, c])) if medians is None else float(medians[c])
        out[:, :, c] -= s * (out[:, :, c] - med)
    return out


@dataclass
class RenderSettings:
    folder: str = ""
    start: int = 0
    end: int = -1                    # 含；-1 = 最后一帧
    width: int = 3840
    height: int = 2160
    aspect: str = "16:9"             # "16:9" | "source"
    fps: float = 30.0
    trail_mode: str = "direct"       # "none" | "direct" | "gradient"
    trail_halflife: float = 20.0     # 渐变拉丝半衰期（秒）
    trail_gain: float = 1.6
    trail_floor: float = 4.0
    cloud_remove: float = 0.0        # 0..1
    lp_remove: float = 0.0           # 0..1
    bg_div: int = 8
    bg_sigma: float = 1.2
    detail_gain: float = 1.0
    hold_frames: int = 45
    sky_samples: int = 16
    log: Optional[Callable[[str], None]] = field(default=None, repr=False)

    def log_msg(self, text: str) -> None:
        if callable(self.log):
            try:
                self.log(text)
            except Exception:
                pass


class Renderer:
    """星空延时/星轨渲染器。线程内顺序调用，不碰界面。"""

    def __init__(self, settings: RenderSettings):
        self.s = settings
        self.files: List[str] = []
        self.src_info: dict = {}
        self.start = 0
        self.end = -1
        self.W = 0
        self.H = 0
        self.sky_base: Optional[np.ndarray] = None     # 干净天空（含自然光害渐变）
        self.sky_luma: Optional[np.ndarray] = None     # 天空模型亮度（云门限用）
        self.clean_bg: Optional[np.ndarray] = None     # 干净天空（已按 lp_remove 压平）
        self._medians = None

    # ------------------------------------------------------------------ #
    def _log(self, msg: str) -> None:
        self.s.log_msg(msg)

    # ------------------------------------------------------------------ #
    def build(self) -> None:
        """扫描素材、确定范围与输出尺寸、构建干净天空模型。"""
        s = self.s
        self._log("扫描素材文件夹…")
        files = scan_folder(s.folder)
        if not files:
            raise ValueError("所选文件夹里没有找到图片（支持 jpg/png/tif/bmp/webp）。")
        self.files = files
        self.src_info = probe_source(files)

        n = len(files)
        self.start = max(0, min(int(s.start), n - 1))
        e = s.end if int(s.end) >= 0 else n - 1
        self.end = max(self.start, min(int(e), n - 1))

        # 输出尺寸
        src_w, src_h = self.src_info["width"], self.src_info["height"]
        if s.aspect == "source":
            W = _even(s.width)
            H = _even(W * src_h / float(src_w))
        else:
            W, H = _even(s.width), _even(s.height)
        if W < 64 or H < 64:
            raise ValueError("输出分辨率太小（至少 64×64）。")
        self.W, self.H = W, H

        self._log("素材 %d 张（%d×%d），使用第 %d~%d 张，输出 %d×%d。"
                  % (n, src_w, src_h, self.start, self.end, W, H))

        # ---- 干净天空模型 ----
        # 说明：天空模型从整段素材（而不是仅选中区间）里均匀采样，逐像素取最暗值，
        # 这样即使选中区间刚好全是云，也能拿到整段素材里真正晴朗的天空作为去云目标。
        self._log("构建干净天空模型（整段素材采样 %d 帧）…" % max(3, int(s.sky_samples)))
        k = max(3, min(int(s.sky_samples), n))
        idx = np.linspace(0, n - 1, k).round().astype(int)
        idx = np.unique(idx)

        sw = int(min(1024, max(320, W // 4)))
        sh = max(8, int(round(sw * H / float(W))))
        sw, sh = _even(sw), _even(sh)
        tiny = None
        for i in idx:
            im = decode_frame(self.files[i], sw, sh)
            bg = smooth_bg(im, div=s.bg_div, sigma=s.bg_sigma)
            # 降采样到极小再做逐像素最小值，保证云不会进入天空模型
            t = np.asarray(Image.fromarray(bg.astype(np.uint8)).resize(
                (max(8, sw // (s.bg_div * 2)), max(8, sh // (s.bg_div * 2))), Image.BILINEAR),
                dtype=np.float32)
            tiny = t.copy() if tiny is None else np.minimum(tiny, t)
        self.sky_base = _resize_float(tiny, W, H, Image.BICUBIC)

        # 光污染压平：把天空渐变向中位亮度拉平，细节（星星）不受影响
        self._medians = [float(np.median(self.sky_base[:, :, c])) for c in range(3)]
        self.clean_bg = _flatten_lp(self.sky_base, float(s.lp_remove), self._medians)
        self.sky_luma = self.sky_base.mean(axis=2)
        self._log("干净天空模型完成（去光污染 %d%%）。" % int(round(100 * min(1.0, max(0.0, s.lp_remove)))))

    # ------------------------------------------------------------------ #
    def source_info(self) -> dict:
        n = self.end - self.start + 1 if self.files else 0
        span = _parse_span_seconds(self.files[self.start:self.end + 1]) if self.files else None
        return {
            "folder": self.s.folder,
            "count": self.src_info.get("count", 0),
            "width": self.src_info.get("width", 0),
            "height": self.src_info.get("height", 0),
            "start": self.start,
            "end": self.end,
            "used": n,
            "seconds_span": span,
        }

    def n_frames(self) -> int:
        n = self.end - self.start + 1 if self.files else 0
        return max(0, n) + max(0, int(self.s.hold_frames))

    # ------------------------------------------------------------------ #
    def _decode(self, path: str, W: int, H: int) -> Image.Image:
        return decode_frame(path, W, H)

    def _layer(self, im: Image.Image):
        """返回 (star_layer float32, bg float32)。"""
        s = self.s
        a = np.asarray(im, dtype=np.float32)
        bg = smooth_bg(im, div=int(s.bg_div), sigma=float(s.bg_sigma))
        lay = a - bg - float(s.trail_floor)
        np.clip(lay, 0.0, 255.0, out=lay)
        cr = float(min(1.0, max(0.0, s.cloud_remove)))
        if cr > 0.0 and self.sky_luma is not None:
            gate = (bg.mean(axis=2) - self.sky_luma - GATE_LO) / GATE_SPAN
            np.clip(gate, 0.0, 1.0, out=gate)
            lay *= (1.0 - cr * gate)[:, :, None]
        return lay, bg

    # ------------------------------------------------------------------ #
    def frames(self) -> Iterator[np.ndarray]:
        """逐帧产出 uint8 RGB 帧（含片尾定格）。"""
        if self.clean_bg is None:
            raise RuntimeError("Renderer.build() 尚未调用。")
        s = self.s
        mode = (s.trail_mode or "none").lower()
        clean = self.clean_bg
        gain = float(s.trail_gain)
        dgain = float(s.detail_gain)
        cr = float(min(1.0, max(0.0, s.cloud_remove)))
        lp = float(min(1.0, max(0.0, s.lp_remove)))
        decay = 1.0
        if mode == "gradient":
            hl = max(1e-3, float(s.trail_halflife) * max(1e-3, float(s.fps)))
            decay = float(0.5 ** (1.0 / hl))

        acc = None
        last = None
        total_src = self.end - self.start + 1
        for k, i in enumerate(range(self.start, self.end + 1)):
            im = self._decode(self.files[i], self.W, self.H)
            if mode == "none":
                a = np.asarray(im, dtype=np.float32)
                bg0 = smooth_bg(im, div=int(s.bg_div), sigma=float(s.bg_sigma))
                bg = bg0
                if cr > 0.0:
                    bg = bg - cr * (bg - self.sky_base)
                if lp > 0.0:
                    bg = _flatten_lp(bg, lp, self._medians)
                out = bg + (a - bg0) * dgain
            else:
                lay, _ = self._layer(im)
                if acc is None:
                    acc = lay.copy()
                else:
                    if mode == "gradient":
                        acc *= decay
                    np.maximum(acc, lay, out=acc)
                out = clean + acc * gain
            np.clip(out, 0.0, 255.0, out=out)
            last = out.astype(np.uint8)
            yield last

        for _ in range(max(0, int(s.hold_frames))):
            if last is None:
                break
            yield last

    # ------------------------------------------------------------------ #
    def preview(self, progress: float = 1.0, max_width: int = 1280) -> Image.Image:
        """快速预览：抽帧近似累积，几秒内出图。"""
        if self.sky_base is None:
            self.build()
        s = self.s
        mode = (s.trail_mode or "none").lower()
        pw = int(min(max(320, max_width), self.W))
        ph = _even(pw * self.H / float(self.W))
        pw = _even(pw)
        clean = _resize_float(self.clean_bg, pw, ph, Image.BICUBIC)
        cr = float(min(1.0, max(0.0, s.cloud_remove)))
        lp = float(min(1.0, max(0.0, s.lp_remove)))
        dgain = float(s.detail_gain)
        gain = float(s.trail_gain)
        p = float(min(1.0, max(0.0, progress)))
        idx = int(round(self.start + p * (self.end - self.start)))
        idx = max(self.start, min(self.end, idx))

        if mode == "none":
            im = self._decode(self.files[idx], pw, ph)
            a = np.asarray(im, dtype=np.float32)
            bg0 = smooth_bg(im, div=int(s.bg_div), sigma=float(s.bg_sigma))
            bg = bg0
            if cr > 0.0 and self.sky_luma is not None:
                sky_small = _resize_float(self.sky_base, pw, ph, Image.BICUBIC)
                bg = bg - (bg - sky_small) * cr
            if lp > 0.0:
                bg = _flatten_lp(bg, lp, self._medians)
            out = bg + (a - bg0) * dgain
            np.clip(out, 0.0, 255.0, out=out)
            return Image.fromarray(out.astype(np.uint8))

        # 拉丝模式：最多 ~16 层抽帧近似
        n = idx - self.start + 1
        layers = max(1, min(16, n))
        step = max(1, n // layers)
        acc = None
        decay = 1.0
        if mode == "gradient":
            hl = max(1e-3, float(s.trail_halflife) * max(1e-3, float(s.fps)))
            decay = float(0.5 ** (1.0 / hl))
        for i in range(self.start, idx + 1, step):
            im = self._decode(self.files[i], pw, ph)
            lay, _ = self._layer_small(im, pw, ph)
            if acc is None:
                acc = lay.copy()
            else:
                if mode == "gradient":
                    acc *= decay ** step
                np.maximum(acc, lay, out=acc)
        if acc is None:
            acc = np.zeros((ph, pw, 3), np.float32)
        out = clean + acc * gain
        np.clip(out, 0.0, 255.0, out=out)
        return Image.fromarray(out.astype(np.uint8))

    def _layer_small(self, im: Image.Image, pw: int, ph: int):
        """预览用 star layer（天空亮度门限需缩放到预览尺寸）。"""
        s = self.s
        a = np.asarray(im, dtype=np.float32)
        bg = smooth_bg(im, div=int(s.bg_div), sigma=float(s.bg_sigma))
        lay = a - bg - float(s.trail_floor)
        np.clip(lay, 0.0, 255.0, out=lay)
        cr = float(min(1.0, max(0.0, s.cloud_remove)))
        if cr > 0.0 and self.sky_luma is not None:
            sky_small = _resize_float(self.sky_base, pw, ph, Image.BICUBIC).mean(axis=2)
            gate = (bg.mean(axis=2) - sky_small - GATE_LO) / GATE_SPAN
            np.clip(gate, 0.0, 1.0, out=gate)
            lay *= (1.0 - cr * gate)[:, :, None]
        return lay, bg
