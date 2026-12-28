#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""tests/shot_app.py — 生成 README 用的界面截图（只抓取应用窗口本身，不抓桌面）。

优先用 Win32 PrintWindow（即使窗口被其他窗口遮挡也只抓它自己），
失败时退回 ImageGrab（窗口置顶后抓取）。
"""
import ctypes
import ctypes.wintypes as wt
import os
import sys
import time

APP = r"F:\XKHS1\星空延时渲染器"
sys.path.insert(0, APP)

from PIL import Image  # noqa: E402

from gui import App  # noqa: E402


def _print_window(hwnd: int):
    user32 = ctypes.windll.user32
    gdi32 = ctypes.windll.gdi32
    rect = wt.RECT()
    user32.GetWindowRect(hwnd, ctypes.byref(rect))
    w, h = rect.right - rect.left, rect.bottom - rect.top
    if w <= 0 or h <= 0:
        raise RuntimeError("window rect invalid")
    hwnd_dc = user32.GetWindowDC(hwnd)
    mfc_dc = gdi32.CreateCompatibleDC(hwnd_dc)
    bmp = gdi32.CreateCompatibleBitmap(hwnd_dc, w, h)
    gdi32.SelectObject(mfc_dc, bmp)
    ok = user32.PrintWindow(hwnd, mfc_dc, 2)  # PW_RENDERFULLCONTENT
    if not ok:
        gdi32.DeleteObject(bmp)
        gdi32.DeleteDC(mfc_dc)
        user32.ReleaseDC(hwnd, hwnd_dc)
        raise RuntimeError("PrintWindow failed")

    class BITMAPINFOHEADER(ctypes.Structure):
        _fields_ = [
            ("biSize", wt.DWORD), ("biWidth", wt.LONG), ("biHeight", wt.LONG),
            ("biPlanes", wt.WORD), ("biBitCount", wt.WORD),
            ("biCompression", wt.DWORD), ("biSizeImage", wt.DWORD),
            ("biXPelsPerMeter", wt.LONG), ("biYPelsPerMeter", wt.LONG),
            ("biClrUsed", wt.DWORD), ("biClrImportant", wt.DWORD),
        ]

    bi = BITMAPINFOHEADER()
    bi.biSize = ctypes.sizeof(BITMAPINFOHEADER)
    bi.biWidth = w
    bi.biHeight = -h          # top-down
    bi.biPlanes = 1
    bi.biBitCount = 32
    bi.biCompression = 0      # BI_RGB
    buf = ctypes.create_string_buffer(w * h * 4)
    gdi32.GetDIBits(mfc_dc, bmp, 0, h, buf, ctypes.byref(bi), 0)
    img = Image.frombuffer("RGB", (w, h), buf, "raw", "BGRX", 0, 1).copy()
    gdi32.DeleteObject(bmp)
    gdi32.DeleteDC(mfc_dc)
    user32.ReleaseDC(hwnd, hwnd_dc)
    return img


def main() -> int:
    cfg = os.path.join(APP, "tests", "_shot_cfg.json")
    try:
        os.remove(cfg)
    except OSError:
        pass
    a = App(show_dialogs=False, config_path=cfg)
    a.set_source_folder(r"F:\XKHS1")
    a.set_resolution("4k")
    a.set_codec("h265")
    a.set_bit_depth(10)
    a.set_chroma("420")
    a.set_preset("slow")
    a.set_trail_mode("direct")
    a.set_trail_params(gain=1.7, floor=4.0)
    a.set_cloud(60)
    a.set_lp(20)
    a.set_hold_seconds(1.5)
    a.set_preview_progress(100)
    a.deiconify()
    a.update()
    a.start_preview()
    t0 = time.time()
    while a.preview_state == "running" and time.time() - t0 < 120:
        a.update()
        time.sleep(0.05)
    for _ in range(30):
        a.update()
        time.sleep(0.02)

    hwnd = int(a.winfo_id())
    while True:
        parent = ctypes.windll.user32.GetParent(hwnd)
        if not parent:
            break
        hwnd = parent

    out = os.path.join(APP, "界面截图.png")
    try:
        img = _print_window(hwnd)
        px = img.resize((64, 48)).convert("L")
        dark_ratio = sum(1 for v in px.getdata() if v < 90) / float(64 * 48)
        print("PrintWindow ok, size=%s dark_ratio=%.2f" % (img.size, dark_ratio))
        if dark_ratio < 0.4:
            raise RuntimeError("captured image does not look like the dark GUI")
        img.save(out)
        print("saved:", out)
    except Exception as e:  # noqa: BLE001
        print("PrintWindow route failed: %s -> ImageGrab fallback" % e)
        from PIL import ImageGrab
        a.attributes("-topmost", True)
        a.lift()
        a.focus_force()
        for _ in range(40):
            a.update()
            time.sleep(0.03)
        x, y = a.winfo_rootx(), a.winfo_rooty()
        w, h = a.winfo_width(), a.winfo_height()
        img = ImageGrab.grab(bbox=(x, y, x + w, y + h))
        img.save(out)
        print("saved (grab):", out, img.size)
    a.destroy()
    try:
        os.remove(cfg)
    except OSError:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
