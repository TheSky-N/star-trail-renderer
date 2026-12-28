#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""tests/test_gui.py — gui.py 自动冒烟测试（无人工交互）。

覆盖：
  1. App() 构造 / update / destroy，界面控件联动（拉丝方式 → 半衰期滑杆）；
  2. 用 40 张 960px 样本真实渲染两段视频（直接拉丝 / 不拉丝 + 去云去光污染）；
  3. ffprobe 校验输出：宽高、帧数、pix_fmt；
  4. 完成日志、成片静帧；
  5. 生成预览（工作线程 + Canvas）；
  6. 取消：渲染中途点取消，几秒内停止、半成品视频被删除；
  7. settings.json 写入。

用法（在应用目录执行）：
    python tests\\test_gui.py
成功打印 PASS 并退出码 0；失败打印 FAIL 明细并退出码 1。
"""

import json
import os
import shutil
import subprocess
import sys
import time
import tkinter as tk

HERE = os.path.dirname(os.path.abspath(__file__))
APP_DIR = os.path.dirname(HERE)
SAMPLE = os.path.join(HERE, "sample")
OUT_DIR = os.path.join(HERE, "_out")
CONFIG = os.path.join(OUT_DIR, "gui_test_settings.json")
SAMPLE_COUNT = 40
RENDER_TIMEOUT = 180.0

sys.path.insert(0, APP_DIR)
os.chdir(APP_DIR)

import encode  # noqa: E402
import gui      # noqa: E402

FAILS = []
CHECKS = [0]


def check(cond, msg):
    CHECKS[0] += 1
    if cond:
        print("  ok   %s" % msg)
    else:
        print("  FAIL %s" % msg)
        FAILS.append(msg)
    return bool(cond)


def _ffprobe_path() -> str:
    try:
        caps = encode.probe(encode.resolve_ffmpeg("") or "ffmpeg")
        ffmpeg = str(caps.get("ffmpeg") or "")
        if ffmpeg:
            cand = os.path.join(os.path.dirname(ffmpeg), "ffprobe.exe")
            if os.path.isfile(cand):
                return cand
    except Exception:  # noqa: BLE001
        pass
    return shutil.which("ffprobe") or "ffprobe"


FFPROBE = _ffprobe_path()


def probe_video(path: str) -> dict:
    cmd = [FFPROBE, "-v", "error", "-select_streams", "v:0", "-count_frames",
           "-show_entries", "stream=codec_name,width,height,pix_fmt,"
                            "nb_read_frames,nb_frames",
           "-of", "json", path]
    r = subprocess.run(cmd, capture_output=True, text=True,
                       encoding="utf-8", errors="replace", timeout=120)
    if r.returncode != 0:
        raise RuntimeError("ffprobe 失败：%s\n%s" % (r.returncode, r.stderr))
    return json.loads(r.stdout)


def check_video(path: str, width: int, height: int, frames: int,
                note: str = "") -> None:
    tag = note or os.path.basename(path)
    if not check(os.path.isfile(path), "%s 输出存在" % tag):
        return
    check(os.path.getsize(path) > 1000, "%s 文件非空（%d 字节）" % (tag, os.path.getsize(path)))
    try:
        info = probe_video(path)
    except Exception as e:  # noqa: BLE001
        check(False, "%s ffprobe 可解析：%s" % (tag, e))
        return
    streams = info.get("streams") or []
    if not check(bool(streams), "%s 含视频流" % tag):
        return
    st = streams[0]
    check(int(st.get("width", 0)) == width, "%s 宽度 %d（实际 %s）"
          % (tag, width, st.get("width")))
    check(int(st.get("height", 0)) == height, "%s 高度 %d（实际 %s）"
          % (tag, height, st.get("height")))
    n = st.get("nb_read_frames") or st.get("nb_frames")
    check(int(n or 0) == frames, "%s 帧数 %d（实际 %s）" % (tag, frames, n))
    print("       %s: codec=%s pix_fmt=%s %sx%s frames=%s"
          % (tag, st.get("codec_name"), st.get("pix_fmt"),
             st.get("width"), st.get("height"), n))


def pump(app, cond, timeout: float, desc: str) -> bool:
    """反复 update()，直到条件成立或超时（测试里代替 mainloop）。"""
    t0 = time.time()
    last_note = t0
    while time.time() - t0 < timeout:
        try:
            app.update()
        except tk.TclError:
            return False
        if cond():
            return True
        if time.time() - last_note > 15:
            last_note = time.time()
            print("       … 等待 %s（已 %.0f 秒）" % (desc, time.time() - t0))
        time.sleep(0.01)
    try:
        app.update()
    except tk.TclError:
        pass
    return cond()


def reset_outputs() -> None:
    os.makedirs(OUT_DIR, exist_ok=True)
    for name in ("gui_direct.mp4", "gui_none.mp4", "gui_cancel.mp4",
                 "gui_direct_成片.jpg", "gui_test_settings.json",
                 "gui_none_ffmpeg.json"):
        p = os.path.join(OUT_DIR, name)
        if os.path.exists(p):
            try:
                os.remove(p)
            except OSError:
                pass


def main() -> int:
    print("gui.py 冒烟测试（ffprobe = %s）" % FFPROBE)
    reset_outputs()

    if not os.path.isdir(SAMPLE):
        print("FAIL 缺少测试样本目录：%s" % SAMPLE)
        return 1
    jpgs = [n for n in os.listdir(SAMPLE) if n.lower().endswith((".jpg", ".jpeg"))]
    if not check(len(jpgs) >= SAMPLE_COUNT,
                 "测试样本 %d 张（实际 %d）" % (SAMPLE_COUNT, len(jpgs))):
        return 1

    app = gui.App(show_dialogs=False, config_path=CONFIG)
    app.withdraw()                      # 测试时不抢焦点
    try:
        app.update()
        check(app.render_state == "idle", "App() 构造成功（render_state=idle）")

        # ---------------- 素材 / 参数 ---------------- #
        app.set_source_folder(SAMPLE)
        app.update()
        info = app.v_info.get()
        check("40" in info, "素材信息显示 40 张：%s" % info)
        check("960" in info, "素材信息显示源尺寸 960：%s" % info)

        app.set_resolution("custom", 960, 540)
        app.update()
        check(not app.ent_custom_w.instate(["disabled"]),
              "自定义分辨率输入框已启用")
        app.set_codec("h264")
        app.set_bit_depth(8)
        app.set_chroma("420")
        app.set_fps(30)
        app.set_quality(18)
        app.set_preset("medium")
        app.set_hold_seconds(0)
        app.set_frame_range(0, -1)
        app.v_save_still.set(True)
        app.update()
        check(app.v_depth_label.get() == "8 bit", "色深显示 8 bit：%s"
              % app.v_depth_label.get())
        check(app.v_chroma_label.get() == "4:2:0", "色度显示 4:2:0：%s"
              % app.v_chroma_label.get())
        check("H.264" in str(app.cmb_codec["values"]), "编码器列表包含 H.264")

        # ---------------- 分辨率档位 ---------------- #
        for key, want_w in (("1080p", 1920), ("1440p", 2560), ("4k", 3840)):
            app.set_resolution(key)
            app.update()
            rs = app._build_render_settings()
            check(rs.width == want_w and rs.height == want_w * 9 // 16,
                  "分辨率 %s → %dx%d（实际 %dx%d）"
                  % (key, want_w, want_w * 9 // 16, rs.width, rs.height))
        app.set_resolution("source")
        app.update()
        rs = app._build_render_settings()
        check(rs.aspect == "source" and rs.width == 960,
              "源尺寸模式：按素材宽 960（实际 %d, aspect=%s）" % (rs.width, rs.aspect))
        app.set_resolution("custom", 960, 540)
        app.update()

        # ---------------- 编码能力联动（ProRes 只支持 10bit 4:2:2 / mov|mkv） ------ #
        app.set_codec("prores422hq")
        app.update()
        check(tuple(app.cmb_depth["values"]) == ("10 bit",),
              "ProRes 422 HQ 色深只有 10 bit：%s" % (app.cmb_depth["values"],))
        check(tuple(app.cmb_chroma["values"]) == ("4:2:2",),
              "ProRes 422 HQ 色度只有 4:2:2：%s" % (app.cmb_chroma["values"],))
        check("mp4" not in tuple(app.cmb_container["values"]),
              "ProRes 容器不含 mp4：%s" % (app.cmb_container["values"],))
        check(app.scale_quality.instate(["disabled"]),
              "ProRes 质量滑杆禁用（无 CRF）")
        app.set_codec("h264")
        app.v_container.set("mp4")
        app.set_bit_depth(8)
        app.set_chroma("420")
        app.update()
        check(tuple(app.cmb_container["values"]) == ("mp4", "mov", "mkv"),
              "H.264 容器 mp4/mov/mkv")
        check(not app.scale_quality.instate(["disabled"]), "H.264 质量滑杆启用")
        app.set_resolution("custom", 960, 540)
        app.update()

        # ---------------- 拉丝方式联动 ---------------- #
        for mode in ("none", "direct", "gradient"):
            app.set_trail_mode(mode)
            app.update()
            disabled = app.scale_halflife.instate(["disabled"])
            check(bool(disabled) == (mode != "gradient"),
                  "拉丝方式 %s → 半衰期滑杆%s" % (mode, "禁用" if disabled else "启用"))
        app.set_trail_mode("direct")
        app.update()

        # ---------------- 渲染 1：直接拉丝 ---------------- #
        out1 = os.path.join(OUT_DIR, "gui_direct.mp4")
        app.set_output_path(out1)
        app.start_render()
        check(app.render_state == "running", "直接拉丝：渲染已启动")
        check(app.btn_preview.instate(["disabled"]), "渲染中「生成预览」被禁用")
        check(app.btn_cancel.instate(["!disabled"]), "渲染中「取消」可用")
        ok = pump(app, lambda: app.render_state != "running",
                  RENDER_TIMEOUT, "直接拉丝渲染")
        if not check(ok, "直接拉丝：渲染在 %.0f 秒内结束" % RENDER_TIMEOUT):
            return report(app)
        check(app.render_state == "done",
              "直接拉丝：render_state=done（实际 %s）" % app.render_state)
        check_video(out1, 960, 540, 40, "直接拉丝")
        still1 = os.path.join(OUT_DIR, "gui_direct_成片.jpg")
        if check(os.path.isfile(still1),
                 "成片静帧已保存：%s" % os.path.basename(still1)):
            try:
                from PIL import Image
                with Image.open(still1) as _im:
                    check(_im.size == (960, 540), "成片静帧尺寸 960×540（实际 %s）"
                          % (_im.size,))
            except Exception as e:  # noqa: BLE001
                check(False, "成片静帧可被 PIL 打开：%s" % e)
        check("渲染完成" in app.log_text(), "日志包含「渲染完成」")
        check(not app.btn_preview.instate(["disabled"]), "渲染结束后预览按钮恢复")

        # ---------------- 渲染 2：不拉丝 + 去云 / 去光污染 ---------------- #
        app.set_trail_mode("none")
        app.set_cloud(50)
        app.set_lp(20)
        app.update()
        check(app.v_cloud_text.get() == "50%", "去云强度显示 50%%：%s"
              % app.v_cloud_text.get())
        out2 = os.path.join(OUT_DIR, "gui_none.mp4")
        app.set_output_path(out2)
        app.start_render()
        check(app.render_state == "running", "不拉丝：渲染已启动")
        ok = pump(app, lambda: app.render_state != "running",
                  RENDER_TIMEOUT, "不拉丝渲染")
        if not check(ok, "不拉丝：渲染在 %.0f 秒内结束" % RENDER_TIMEOUT):
            return report(app)
        check(app.render_state == "done",
              "不拉丝：render_state=done（实际 %s）" % app.render_state)
        check_video(out2, 960, 540, 40, "不拉丝")

        # ---------------- 预览 ---------------- #
        app.set_trail_mode("direct")
        app.set_cloud(0)
        app.set_lp(0)
        app.set_preview_progress(100)
        app.start_preview()
        check(app.preview_state == "running", "预览已启动")
        ok = pump(app, lambda: app.preview_state != "running", 120, "生成预览")
        if not check(ok, "预览在 120 秒内结束"):
            return report(app)
        check("预览完成" in app.log_text(), "日志包含「预览完成」")
        items = app.canvas_preview.find_all()
        check(bool(items) and str(app.canvas_preview.type(items[-1])) == "image",
              "预览画布显示真实图像（而非占位文字）")
        check("预览耗时" in app.v_preview_elapsed.get(),
              "预览耗时标签已更新：%s" % app.v_preview_elapsed.get())

        # ---------------- 取消 ---------------- #
        app.set_resolution("custom", 1920, 1080)
        app.set_trail_mode("gradient")
        app.set_trail_params(halflife=20)
        app.set_hold_seconds(1.0)
        app.update()
        out3 = os.path.join(OUT_DIR, "gui_cancel.mp4")
        app.set_output_path(out3)
        app.start_render()
        started = pump(app, lambda: app.frames_done >= 2 or app.render_state != "running",
                       120, "取消测试：等待编码开始")
        if not check(started and app.render_state == "running",
                     "取消测试：渲染已进入编码阶段"):
            return report(app)
        t_cancel = time.time()
        app.cancel_render()
        stopped = pump(app, lambda: app.render_state != "running", 20, "取消渲染")
        elapsed = time.time() - t_cancel
        check(stopped, "取消后渲染线程在 20 秒内停止")
        check(app.render_state == "cancelled",
              "取消后 render_state=cancelled（实际 %s）" % app.render_state)
        check(elapsed < 10.0, "取消响应耗时 %.1f 秒（要求 <10 秒）" % elapsed)
        check(not os.path.exists(out3), "半成品视频已删除：%s" % os.path.basename(out3))
        check("已取消" in app.log_text(), "日志包含「已取消」")
        check(not app.btn_preview.instate(["disabled"]), "取消后预览按钮恢复")
    finally:
        app.destroy()

    # ---------------- 配置恢复 ----------------
    app2 = None
    try:
        app2 = gui.App(show_dialogs=False, config_path=CONFIG)
        app2.withdraw()
        app2.update()
        check(str(app2.v_folder.get()).endswith("sample"),
              "配置恢复：素材路径 = %s" % app2.v_folder.get())
        check(app2.v_custom_w.get() == "1920", "配置恢复：自定义宽度 1920（实际 %s）"
              % app2.v_custom_w.get())
        check(app2.v_mode.get() == "gradient", "配置恢复：拉丝方式 gradient（实际 %s）"
              % app2.v_mode.get())
        check(app2._current_depth() == 8, "配置恢复：色深 8 bit")
    except Exception as e:  # noqa: BLE001
        check(False, "配置恢复：重新构造 App 失败：%s" % e)
    finally:
        if app2 is not None:
            app2.destroy()

    # ---------------- 缺少 ffmpeg 时的引导 ----------------
    orig_resolve = encode.resolve_ffmpeg
    app3 = None
    try:
        encode.resolve_ffmpeg = lambda user_path="": ""
        app3 = gui.App(show_dialogs=False,
                       config_path=os.path.join(OUT_DIR, "gui_none_ffmpeg.json"))
        app3.withdraw()
        app3.update()
        check("未找到 ffmpeg" in app3.v_ffmpeg_status.get(),
              "缺少 ffmpeg：状态栏给出中文提示（%s）" % app3.v_ffmpeg_status.get())
        check(app3.btn_render.instate(["disabled"]), "缺少 ffmpeg：渲染按钮禁用")
        check(app3.btn_ffmpeg.winfo_exists() == 1,
              "缺少 ffmpeg：提供「选择 ffmpeg.exe」按钮")
        check(app3.ffmpeg_path == "", "缺少 ffmpeg：ffmpeg 路径为空")
    except Exception as e:  # noqa: BLE001
        check(False, "缺少 ffmpeg 场景构造失败：%s" % e)
    finally:
        encode.resolve_ffmpeg = orig_resolve
        if app3 is not None:
            app3.destroy()

    # ---------------- 配置持久化 ---------------- #
    check(os.path.isfile(CONFIG), "settings.json 已写入：%s" % CONFIG)
    if os.path.isfile(CONFIG):
        try:
            with open(CONFIG, "r", encoding="utf-8") as f:
                cfg = json.load(f)
            check(bool(cfg.get("folder")) and str(cfg.get("folder")).endswith("sample"),
                  "settings.json 记住了素材路径")
            check(cfg.get("codec") == "h264", "settings.json 记住了编码器")
            check("resolution" in cfg, "settings.json 含界面参数")
        except Exception as e:  # noqa: BLE001
            check(False, "settings.json 可解析：%s" % e)

    return report(None)


def report(app) -> int:
    print("-" * 60)
    total = CHECKS[0]
    if FAILS:
        print("FAIL：%d/%d 项未通过" % (len(FAILS), total))
        for m in FAILS:
            print("  - %s" % m)
        if app is not None:
            print("\n最近的界面日志：")
            for line in app.log_lines[-40:]:
                print("  | " + line)
        return 1
    print("PASS：%d/%d 项全部通过" % (total, total))
    return 0


if __name__ == "__main__":
    sys.exit(main())
