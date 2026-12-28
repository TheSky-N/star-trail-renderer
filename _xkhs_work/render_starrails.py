#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
Star-trail "growing streaks" renderer.

Output frame k shows the star trails accumulated from photos 0..k, so the
streaks visibly lengthen while the clip plays (a long-exposure composite that
keeps growing).

Each input photo is turned into a "star layer" by subtracting its own smooth
background (kills cloud / light-pollution structure), optionally gated where the
current frame is much brighter than the clean reference sky (thick cloud), then
the star layers are combined cumulatively with a per-pixel max.  The result is
composited on a fixed clean sky background so passing clouds cannot turn the
clip into a milky smear.

Usage:
  python render_starrails.py --w 1920 --h 1080 --out preview_1080p.mp4
  python render_starrails.py --w 3840 --h 2160 --out star_trail_4k.mp4 --hold 45
"""
import argparse
import glob
import os
import subprocess
import sys
import time

import numpy as np
from PIL import Image
from scipy.ndimage import gaussian_filter

SRC_DIR = r"F:\XKHS1"


def list_frames(src_dir):
    files = sorted(glob.glob(os.path.join(src_dir, "*.jpg")))
    if not files:
        sys.exit("no jpg frames found in %s" % src_dir)
    return files


def decode_frame(path, out_w, out_h):
    """Decode a JPEG at reduced DCT scale, centre-crop to out aspect, resize to out size."""
    im = Image.open(path)
    im.draft("RGB", (out_w, out_h))
    im = im.convert("RGB")
    w, h = im.size
    target_ar = out_w / float(out_h)
    if w / float(h) > target_ar:
        cw, ch = int(round(h * target_ar)), h
    else:
        cw, ch = w, int(round(w / target_ar))
    cw -= cw % 2
    ch -= ch % 2
    x0, y0 = (w - cw) // 2, (h - ch) // 2
    im = im.crop((x0, y0, x0 + cw, y0 + ch))
    if im.size != (out_w, out_h):
        im = im.resize((out_w, out_h), Image.LANCZOS)
    return im


def smooth_bg(im, div=8, sigma=1.2):
    """Large-scale smooth background of an RGB image, returned as float32 (no 8-bit banding)."""
    w, h = im.size
    sw, sh = max(8, w // div), max(8, h // div)
    small = np.asarray(im.resize((sw, sh), Image.BILINEAR), dtype=np.float32)
    small = gaussian_filter(small, sigma=(sigma, sigma, 0))
    out = np.empty((h, w, 3), dtype=np.float32)
    for c in range(3):
        plane = np.ascontiguousarray(small[:, :, c])
        out[:, :, c] = np.asarray(Image.fromarray(plane, mode="F").resize((w, h), Image.BILINEAR),
                                  dtype=np.float32)
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--src", default=SRC_DIR, help="输入 JPG 素材目录")
    ap.add_argument("--w", type=int, default=3840)
    ap.add_argument("--h", type=int, default=2160)
    ap.add_argument("--start", type=int, default=0)
    ap.add_argument("--end", type=int, default=-1)
    ap.add_argument("--fps", type=int, default=30)
    ap.add_argument("--gain", type=float, default=1.6)
    ap.add_argument("--clean-mul", type=float, default=1.0)
    ap.add_argument("--offset", type=float, default=0.0)
    ap.add_argument("--floor", type=float, default=5.0)
    ap.add_argument("--bg-div", type=int, default=8)
    ap.add_argument("--bg-sigma", type=float, default=3.0)
    ap.add_argument("--bg-frame", type=int, default=-1)
    ap.add_argument("--gate-lo", type=float, default=18.0,
                    help="ignore cloud gating below this brightness above the clean sky")
    ap.add_argument("--gate-span", type=float, default=45.0)
    ap.add_argument("--gate-strength", type=float, default=0.0,
                    help="0 = off, 1 = fully suppress star layers under thick cloud")
    ap.add_argument("--out", required=True)
    ap.add_argument("--hold", type=int, default=0)
    ap.add_argument("--crf", type=int, default=16)
    ap.add_argument("--preset", default="slow")
    ap.add_argument("--final-still", default="")
    ap.add_argument("--log", default="")
    args = ap.parse_args()

    files = list_frames(args.src)
    start = max(0, args.start)
    end = len(files) - 1 if args.end < 0 else min(len(files) - 1, args.end)
    frames = files[start:end + 1]
    n = len(frames)
    W, H = args.w, args.h
    print("frames %d..%d (%d) -> %dx%d @%dfps  out=%s" % (start, end, n, W, H, args.fps, args.out), flush=True)

    t0 = time.time()
    bg_idx = len(frames) - 1 if args.bg_frame < 0 else max(0, min(len(frames) - 1, args.bg_frame - start))
    clean = smooth_bg(decode_frame(frames[bg_idx], W, H), div=args.bg_div, sigma=1.2) * args.clean_mul
    clean_luma = clean.mean(axis=2)
    print("clean sky background from frame %d  (%.1fs)" % (start + bg_idx, time.time() - t0), flush=True)

    log_path = args.log or os.path.join(os.path.dirname(args.out) or ".", "ffmpeg_log.txt")
    logf = open(log_path, "wb")
    cmd = [
        "ffmpeg", "-hide_banner", "-loglevel", "warning", "-y",
        "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", "%dx%d" % (W, H), "-r", str(args.fps),
        "-i", "-",
        "-c:v", "libx264", "-preset", args.preset, "-crf", str(args.crf),
        "-pix_fmt", "yuv420p", "-profile:v", "high", "-movflags", "+faststart",
        args.out,
    ]
    print(" ".join(cmd), flush=True)
    ff = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=logf, stderr=logf)

    acc = None
    last = None
    t0 = time.time()
    for k, path in enumerate(frames):
        im = decode_frame(path, W, H)
        a = np.asarray(im, dtype=np.float32)
        bg = smooth_bg(im, div=args.bg_div, sigma=args.bg_sigma)
        s = a - bg - args.floor
        np.clip(s, 0.0, 255.0, out=s)
        if args.gate_strength > 0.0:
            gate = (bg.mean(axis=2) - clean_luma - args.gate_lo) / max(1e-3, args.gate_span)
            np.clip(gate, 0.0, 1.0, out=gate)
            s *= (1.0 - args.gate_strength * gate)[:, :, None]
        if acc is None:
            acc = s.copy()
        else:
            np.maximum(acc, s, out=acc)
        out = clean + acc * args.gain + args.offset
        np.clip(out, 0.0, 255.0, out=out)
        last = out.astype(np.uint8)
        ff.stdin.write(last.tobytes())
        if k % 25 == 0 or k == n - 1:
            el = time.time() - t0
            eta = el / (k + 1) * (n - k - 1)
            print("  frame %4d/%d  %.1fs elapsed  eta %.1fs" % (k + 1, n, el, eta), flush=True)

    if args.hold > 0 and last is not None:
        for _ in range(args.hold):
            ff.stdin.write(last.tobytes())

    ff.stdin.close()
    rc = ff.wait()
    logf.close()
    print("ffmpeg exit=%d  total %.1fs" % (rc, time.time() - t0), flush=True)

    if args.final_still and last is not None:
        Image.fromarray(last).save(args.final_still, quality=95)
        print("final still -> %s" % args.final_still, flush=True)
    if rc != 0:
        sys.exit(1)


if __name__ == "__main__":
    main()
