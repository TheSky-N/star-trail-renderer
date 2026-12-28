#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""tests/test_engine.py — engine 核心功能自检（无 GUI，无 ffmpeg）。"""
import os
import sys
import time

import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
APP = os.path.dirname(HERE)
sys.path.insert(0, APP)

from engine import RenderSettings, Renderer  # noqa: E402

SAMPLE = os.path.join(HERE, "sample")
OUT = os.path.join(HERE, "_engine_out")
os.makedirs(OUT, exist_ok=True)


def make(mode="direct", cloud=0.0, lp=0.0, aspect="16:9", folder=SAMPLE,
         w=960, h=540, start=0, end=-1, hold=0, halflife=6.0):
    return RenderSettings(folder=folder, start=start, end=end, width=w, height=h,
                          aspect=aspect, fps=30.0, trail_mode=mode,
                          trail_halflife=halflife, trail_gain=1.6, trail_floor=4.0,
                          cloud_remove=cloud, lp_remove=lp, hold_frames=hold,
                          sky_samples=8,
                          log=lambda m: print("   [engine]", m))


def check(name, cond, extra=""):
    print(("PASS  " if cond else "FAIL  ") + name + ("  " + extra if extra else ""))
    return bool(cond)


def main():
    ok = True
    # 1. 基础构建
    t0 = time.time()
    r = Renderer(make("direct"))
    r.build()
    info = r.source_info()
    ok &= check("build: 素材数量=40", info["count"] == 40, str(info))
    ok &= check("build: 输出尺寸 960x540", (r.W, r.H) == (960, 540), "%dx%d" % (r.W, r.H))
    ok &= check("build: 帧数=40", r.n_frames() == 40, str(r.n_frames()))
    ok &= check("build: 时间跨度可解析", info["seconds_span"] and info["seconds_span"] > 0,
                str(info["seconds_span"]))
    print("   build 耗时 %.2fs" % (time.time() - t0))

    # 2. 三种模式的完整帧流
    for mode in ("none", "direct", "gradient"):
        t0 = time.time()
        rr = Renderer(make(mode))
        rr.build()
        frames = list(rr.frames())
        ok &= check("frames(%s): 帧数正确" % mode, len(frames) == 40, str(len(frames)))
        ok &= check("frames(%s): dtype/shape" % mode,
                    frames[0].dtype.name == "uint8" and frames[0].shape == (540, 960, 3),
                    str((frames[0].dtype, frames[0].shape)))
        # 直接拉丝应单调变亮（累积），片尾更亮
        m0, m1 = float(frames[0].mean()), float(frames[-1].mean())
        if mode == "direct":
            ok &= check("frames(direct): 片尾比首帧更亮(累积)", m1 > m0 + 1.0, "%.2f -> %.2f" % (m0, m1))
        if mode == "none":
            ok &= check("frames(none): 首尾亮度接近（不累积）", abs(m1 - m0) < 30.0, "%.2f -> %.2f" % (m0, m1))
        from PIL import Image
        Image.fromarray(frames[-1]).save(os.path.join(OUT, "mode_%s.jpg" % mode), quality=92)
        print("   %s 40 帧耗时 %.2fs" % (mode, time.time() - t0))

    # 3. 渐变拉丝：衰减参数生效（半衰期越短，片尾越暗）
    r_short = Renderer(make("gradient", halflife=0.5)); r_short.build()
    r_long = Renderer(make("gradient", halflife=60.0)); r_long.build()
    short_last = list(r_short.frames())[-1].mean()
    long_last = list(r_long.frames())[-1].mean()
    ok &= check("gradient: 短半衰期片尾更暗", short_last < long_last,
                "%.2f vs %.2f" % (short_last, long_last))

    # 4. 去云 / 去光污染
    means = {}
    for cr in (0.0, 1.0):
        rr = Renderer(make("none", cloud=cr)); rr.build()
        f = list(rr.frames())
        means[cr] = f[0].mean()
        Image.fromarray(f[-1]).save(os.path.join(OUT, "none_cloud%d.jpg" % int(cr * 100)), quality=92)
        print("   none cloud=%.1f 首帧均值 %.2f" % (cr, means[cr]))
    ok &= check("去云: 云帧亮度显著下降", means[1.0] < means[0.0] - 3.0,
                "%.2f -> %.2f" % (means[0.0], means[1.0]))

    rr0 = Renderer(make("none", lp=0.0)); rr0.build()
    rr1 = Renderer(make("none", lp=0.85)); rr1.build()
    fr0 = list(rr0.frames())[-1].astype(np.float32)
    fr1 = list(rr1.frames())[-1].astype(np.float32)
    h = fr0.shape[0]
    grad0 = abs(fr0[:h // 5].mean() - fr0[-h // 5:].mean())
    grad1 = abs(fr1[:h // 5].mean() - fr1[-h // 5:].mean())
    ok &= check("去光污染: 上下亮度差减小", grad1 < grad0 * 0.85, "%.2f -> %.2f" % (grad0, grad1))

    # 5. 预览
    rr = Renderer(make("direct")); rr.build()
    t0 = time.time()
    im = rr.preview(0.5, max_width=640)
    ok &= check("preview: 尺寸 640 宽", im.size[0] == 640, str(im.size))
    ok &= check("preview: 耗时 < 60s", time.time() - t0 < 60, "%.1fs" % (time.time() - t0))
    im.save(os.path.join(OUT, "preview_direct50.jpg"), quality=90)
    rr2 = Renderer(make("none", cloud=1.0, lp=0.6)); rr2.build()
    rr2.preview(1.0, max_width=640).save(os.path.join(OUT, "preview_none_remove.jpg"), quality=90)

    # 6. 源比例
    rr = Renderer(make("direct", aspect="source", w=800))
    rr.build()
    exp_h = int(round(800 * 639 / 960.0))
    exp_h -= exp_h % 2
    ok &= check("source 比例: 800x%d" % exp_h, (rr.W, rr.H) == (800, exp_h), "%dx%d" % (rr.W, rr.H))

    # 7. 片尾定格
    rr = Renderer(make("direct", hold=5)); rr.build()
    n = len(list(rr.frames()))
    ok &= check("hold: 帧数 = 40+5", n == 45, str(n))

    print("\n%s" % ("=== ENGINE ALL PASS ===" if ok else "=== ENGINE HAS FAILURES ==="))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
