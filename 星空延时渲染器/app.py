#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""app.py — 星空延时渲染器启动入口。"""
import os
import sys
import traceback


def _fatal(err_text: str) -> None:
    here = os.path.dirname(os.path.abspath(__file__))
    log = os.path.join(here, "启动错误.log")
    try:
        with open(log, "a", encoding="utf-8") as f:
            f.write(err_text + "\n")
    except Exception:
        pass
    try:
        import tkinter as tk
        from tkinter import messagebox
        r = tk.Tk()
        r.withdraw()
        messagebox.showerror("星空延时渲染器 启动失败",
                             err_text[:1500] + "\n\n详细信息已写入：\n" + log)
        r.destroy()
    except Exception:
        pass


def main() -> None:
    try:
        from gui import main as gui_main
        gui_main()
    except Exception:
        _fatal(traceback.format_exc())
        raise


if __name__ == "__main__":
    main()
