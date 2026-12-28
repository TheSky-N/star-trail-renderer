#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""cli.py — 无界面命令行渲染入口（用于自动化 / 批处理 / 快速测试）。

示例：
  python cli.py --folder F:\\XKHS1 --out F:\\XKHS1\\test.mp4 --width 1920 --height 1080 ^
                --mode direct --cloud 0.6 --lp 0.2 --limit 30
"""
from __future__ import annotations

import argparse
import os
import sys
import time

from engine import RenderSettings, Renderer
import encode


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="星空延时渲染器 — 命令行")
    p.add_argument("--folder", required=True, help="素材文件夹")
    p.add_argument("--out", required=True, help="输出视频路径")
    p.add_argument("--width", type=int, default=1920)
    p.add_argument("--height", type=int, default=1080)
    p.add_argument("--aspect", default="16:9", choices=["16:9", "source"])
    p.add_argument("--fps", type=float, default=30.0)
    p.add_argument("--start", type=int, default=0)
    p.add_argument("--end", type=int, default=-1, help="-1 = 最后一帧")
    p.add_argument("--limit", type=int, default=0, help="只取前 N 帧（测试用）")
    p.add_argument("--mode", default="direct", choices=["none", "direct", "gradient"])
    p.add_argument("--halflife", type=float, default=20.0, help="渐变拉丝半衰期（秒）")
    p.add_argument("--gain", type=float, default=1.6)
    p.add_argument("--floor", type=float, default=4.0)
    p.add_argument("--cloud", type=float, default=0.0, help="去云强度 0..1")
    p.add_argument("--lp", type=float, default=0.0, help="去光污染强度 0..1")
    p.add_argument("--hold", type=int, default=0, help="片尾定格帧数")
    p.add_argument("--codec", default="h264")
    p.add_argument("--container", default="mp4")
    p.add_argument("--crf", type=int, default=18)
    p.add_argument("--preset", default="medium")
    p.add_argument("--depth", type=int, default=8)
    p.add_argument("--chroma", default="420")
    p.add_argument("--ffmpeg", default="")
    p.add_argument("--still", default="", help="把最后一帧另存为图片")
    return p


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)

    t0 = time.time()
    caps = encode.probe(encode.resolve_ffmpeg(args.ffmpeg) or "ffmpeg")
    ffmpeg = caps.get("ffmpeg") or "ffmpeg"
    print("ffmpeg:", ffmpeg)
    print("可用编码器:", ", ".join(caps.get("available_codecs", [])))

    rs = RenderSettings(
        folder=args.folder,
        start=args.start,
        end=args.end,
        width=args.width,
        height=args.height,
        aspect=args.aspect,
        fps=args.fps,
        trail_mode=args.mode,
        trail_halflife=args.halflife,
        trail_gain=args.gain,
        trail_floor=args.floor,
        cloud_remove=args.cloud,
        lp_remove=args.lp,
        hold_frames=args.hold,
        log=lambda m: print("  [engine]", m, flush=True),
    )
    r = Renderer(rs)
    r.build()
    if args.limit > 0:
        r.end = min(r.end, r.start + args.limit - 1)
    info = r.source_info()
    total = r.n_frames()
    print("使用素材 %d 帧（%d~%d），输出 %d 帧 → %dx%d @%.3gfps"
          % (info["used"], info["start"], info["end"], total, r.W, r.H, args.fps))

    vs = encode.VideoSettings(
        codec=args.codec, container=args.container,
        width=r.W, height=r.H, fps=args.fps,
        quality=args.crf, preset=args.preset,
        bit_depth=args.depth, chroma=args.chroma,
    )
    vs, notes = encode.normalize(vs, caps)
    for n in notes:
        print("  [encode] 参数修正:", n)
    print("编码:", vs.codec, vs.container, "%dx%d" % (vs.width, vs.height),
          "depth=%d" % vs.bit_depth, "chroma=%s" % vs.chroma, "preset=%s" % vs.preset)

    enc = encode.EncoderPipe(vs, args.out, ffmpeg=ffmpeg,
                             log_path=os.path.splitext(args.out)[0] + ".ffmpeg.log")
    enc.start()
    t1 = time.time()
    last = None
    try:
        for i, frame in enumerate(r.frames()):
            enc.write(frame)
            last = frame
            if i % 10 == 0 or i == total - 1:
                el = time.time() - t1
                eta = el / (i + 1) * (total - i - 1)
                print("  frame %4d/%d  %.1fs  eta %.1fs" % (i + 1, total, el, eta), flush=True)
    except KeyboardInterrupt:
        enc.cancel()
        print("已取消")
        return 130
    rc = enc.close()
    print("ffmpeg exit=%d 总耗时 %.1fs" % (rc, time.time() - t0))

    if rc == 0 and args.still and last is not None:
        from PIL import Image
        Image.fromarray(last).save(args.still, quality=95)
        print("最后一帧 →", args.still)
    return 0 if rc == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
