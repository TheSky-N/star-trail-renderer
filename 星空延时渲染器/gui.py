#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""gui.py — 星空延时渲染器 · Tkinter 图形界面。

职责：
  * 界面（深色主题、全中文、ttk 控件）；
  * 参数编排：把界面参数收集成 engine.RenderSettings / encode.VideoSettings；
  * 渲染线程：Renderer + EncoderPipe 在工作线程里跑，界面用 queue.Queue + after() 刷新；
  * 预览：Renderer.preview() 在工作线程里跑，结果画到 480×270 画布；
  * 取消 / 错误提示 / ffmpeg 缺失引导 / settings.json 配置持久化。

本模块只在主线程操作 Tk 控件；工作线程只能往队列里放消息。
"""

from __future__ import annotations

import json
import os
import queue
import re
import sys
import threading
import time
import traceback

import tkinter as tk
from tkinter import filedialog, font as tkfont, messagebox, ttk

import engine

try:                                     # encode.py 可能暂时缺失；渲染前会再次尝试导入
    import encode
except Exception as _encode_err:         # noqa: BLE001
    encode = None
    _ENCODE_IMPORT_ERROR = _encode_err
else:
    _ENCODE_IMPORT_ERROR = None


APP_DIR = os.path.dirname(os.path.abspath(__file__))
SETTINGS_PATH = os.path.join(APP_DIR, "settings.json")

# --------------------------------------------------------------------------- #
# 主题
# --------------------------------------------------------------------------- #
BG = "#24262b"          # 窗口 / 面板底色
BG_ALT = "#2b2e35"      # 按钮、控件底色
FIELD = "#17181c"       # 输入框 / 日志 / 画布底色
BORDER = "#3c4048"
FG = "#e8eaed"
FG_MUT = "#9aa0a6"
ACCENT = "#4c8dff"
ACCENT_D = "#2f5fb3"
WARN = "#f2b544"
OK = "#66bb6a"

FONT_CANDIDATES = ("Microsoft YaHei UI", "Microsoft YaHei", "微软雅黑", "Segoe UI", "TkDefaultFont")

DEFAULTS = {
    "folder": "",
    "out": "",
    "start": 0,
    "end": -1,
    "fps": 30.0,
    "resolution": "1080p",       # 1080p | 1440p | 4k | source | custom
    "custom_w": 1920,
    "custom_h": 1080,
    "container": "mp4",
    "codec": "h264",
    "depth": 8,
    "chroma": "420",
    "quality": 18,
    "preset": "medium",
    "hold": 1.5,                 # 片尾定格秒数
    "save_still": True,
    "mode": "direct",            # none | direct | gradient
    "halflife": 20.0,
    "gain": 1.6,
    "floor": 4.0,
    "cloud": 0.0,                # 0..1
    "lp": 0.0,                   # 0..1
    "ffmpeg": "",
    "preview_progress": 1.0,     # 0..1
}

# (key, 显示文本, 宽, 高, aspect)
RESOLUTIONS = [
    ("1080p", "1080p（1920×1080）", 1920, 1080, "16:9"),
    ("1440p", "1440p（2560×1440）", 2560, 1440, "16:9"),
    ("4k", "4K（3840×2160）", 3840, 2160, "16:9"),
    ("source", "源尺寸（按素材比例）", 0, 0, "source"),
    ("custom", "自定义…", 0, 0, "16:9"),
]
RES_LABEL_BY_KEY = {r[0]: r[1] for r in RESOLUTIONS}
RES_KEY_BY_LABEL = {r[1]: r[0] for r in RESOLUTIONS}
RES_SIZE_BY_KEY = {r[0]: (r[2], r[3]) for r in RESOLUTIONS}

CHROMA_LABEL = {"420": "4:2:0", "422": "4:2:2", "444": "4:4:4"}
CHROMA_ORDER = ("420", "422", "444")
MODE_LABEL = {"none": "不拉丝", "direct": "直接拉丝", "gradient": "渐变拉丝"}


# --------------------------------------------------------------------------- #
# 小工具
# --------------------------------------------------------------------------- #
def _to_float(text, default) -> float:
    try:
        return float(str(text).strip())
    except Exception:  # noqa: BLE001
        return float(default)


def _to_int(text, default) -> int:
    try:
        return int(round(float(str(text).strip())))
    except Exception:  # noqa: BLE001
        return int(default)


def _even(v: int) -> int:
    v = int(round(v))
    return v - (v % 2)


def _fmt_hms(sec: float) -> str:
    """秒 -> 「m:ss」或「h:mm:ss」。"""
    try:
        sec = max(0.0, float(sec))
    except Exception:  # noqa: BLE001
        sec = 0.0
    s = int(round(sec))
    if s >= 3600:
        return "%d:%02d:%02d" % (s // 3600, (s % 3600) // 60, s % 60)
    return "%d:%02d" % (s // 60, s % 60)


def _span_seconds(files) -> float:
    """从 20261022-020000 之类的文件名猜测素材时间跨度（秒），猜不出返回 0。"""
    if not files or len(files) < 2:
        return 0.0
    pat = re.compile(r"(\d{8})[-_ ]?(\d{6})")

    def stamp(path):
        m = pat.search(os.path.basename(path))
        if not m:
            return None
        d, t = m.group(1), m.group(2)
        try:
            import datetime
            return datetime.datetime(
                int(d[0:4]), int(d[4:6]), int(d[6:8]),
                int(t[0:2]), int(t[2:4]), int(t[4:6]),
            )
        except Exception:  # noqa: BLE001
            return None

    a, b = stamp(files[0]), stamp(files[-1])
    if a is None or b is None:
        return 0.0
    return max(0.0, (b - a).total_seconds())


def _remove_file(path: str, retries: int = 25) -> None:
    """删除文件（Windows 下 ffmpeg 被结束后可能有短暂占用，重试）。"""
    if not path:
        return
    for i in range(retries):
        try:
            if os.path.exists(path):
                os.remove(path)
            return
        except OSError:
            time.sleep(0.08)


def _enable_dpi_awareness() -> float:
    """让 Windows 按物理像素渲染（高分屏不模糊），返回界面缩放比例（1.0 / 1.25 / 1.5 …）。

    必须在创建 Tk 根窗口之前调用。失败时退回系统默认（可能被系统拉伸）。
    """
    try:
        import ctypes
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(1)   # 系统级 DPI 感知
        except Exception:  # noqa: BLE001
            ctypes.windll.user32.SetProcessDPIAware()
        try:
            dpi = int(ctypes.windll.user32.GetDpiForSystem())
        except Exception:  # noqa: BLE001
            dc = ctypes.windll.user32.GetDC(0)
            dpi = int(ctypes.windll.gdi32.GetDeviceCaps(dc, 88))  # LOGPIXELSX
            ctypes.windll.user32.ReleaseDC(0, dc)
        if dpi > 0:
            return max(1.0, dpi / 96.0)
    except Exception:  # noqa: BLE001
        pass
    return 1.0


class App(tk.Tk):
    """主窗口。构造即可用（无需 mainloop），便于自动化冒烟测试。"""

    # ------------------------------------------------------------------ #
    def __init__(self, show_dialogs: bool = True, config_path: str = ""):
        # 先准备配置路径，后面 _load_config 要用
        self.config_path = config_path or SETTINGS_PATH
        self.show_dialogs = bool(show_dialogs)
        self._alive = False
        self._poll_after_id = None
        self._ui_ready = False
        self._q: "queue.Queue" = queue.Queue()
        self.log_lines = []
        self.render_state = "idle"          # idle | running | done | cancelled | error
        self.preview_state = "idle"         # idle | running
        self.frames_done = 0
        self.frames_total = 0
        self._cancel = threading.Event()
        self._worker = None
        self._preview_thread = None
        self._caps = {}
        self.ffmpeg_path = ""
        self._codec_key = "h264"
        self._codec_key_by_label = {}
        self._depth_by_label = {}
        self._chroma_by_label = {}
        self._preset_label_by_value = {}
        self._preset_value_by_label = {}
        self._containers = ["mp4"]
        self._depths = [8]
        self._chromas = ["420"]
        self._quality_range = None
        self._src_cache = None               # (folder, files)
        self._preview_photo = None
        self._preview_img_obj = None
        self._render_t0 = 0.0
        self._last_frame = None
        self._engine_log = lambda msg: self._q.put(("log", str(msg)))  # noqa: E731

        self._cfg = self._load_config(self.config_path)
        self._prefer = {
            "key": str(self._cfg.get("codec", "h264")),
            "depth": _to_int(self._cfg.get("depth", 8), 8),
            "chroma": str(self._cfg.get("chroma", "420") or "420"),
            "quality": _to_int(self._cfg.get("quality", 18), 18),
            "preset": str(self._cfg.get("preset", "medium") or "medium"),
            "container": str(self._cfg.get("container", "mp4") or "mp4"),
        }

        self.user_ffmpeg = str(self._cfg.get("ffmpeg") or "")

        # 窗口（先做 DPI 感知，再创建 Tk，避免高分屏被系统拉伸发虚）
        self.ui_scale = _enable_dpi_awareness()
        super().__init__()
        self._alive = True
        self.title("星空延时渲染器")
        self.configure(bg=BG)
        scale = self.ui_scale
        win_w = int(round(1240 * scale))
        win_h = int(round(920 * scale))
        try:
            screen_w = int(self.winfo_screenwidth())
            screen_h = int(self.winfo_screenheight())
            win_w = min(win_w, max(900, screen_w - int(round(60 * scale))))
            win_h = min(win_h, max(640, screen_h - int(round(90 * scale))))
        except Exception:  # noqa: BLE001
            pass
        self.geometry("%dx%d" % (win_w, win_h))
        self.minsize(min(win_w, int(round(1100 * scale))),
                     min(win_h, int(round(760 * scale))))
        self._setup_fonts()
        self._setup_style()
        self._create_vars()
        self._build_ui()
        self._wire_traces()

        # 恢复配置 -> 能力探测 -> 刷新控件
        self._refresh_codec_ui(prefer_key=self._prefer["key"])
        self._refresh_resolution_ui()
        self._refresh_trail_ui()
        self._refresh_source_info(force=True)
        self._init_caps()
        self._refresh_codec_ui(prefer_key=self._prefer["key"])
        self._sync_scale_labels()

        self._ui_ready = True
        self._set_busy(False)
        self.protocol("WM_DELETE_WINDOW", self._on_close)
        self._poll_after_id = self.after(100, self._poll_queue)
        self._log("界面已就绪。")

    # ------------------------------------------------------------------ #
    # 配置
    # ------------------------------------------------------------------ #
    @staticmethod
    def _load_config(path: str) -> dict:
        cfg = dict(DEFAULTS)
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                cfg.update(data)
        except Exception:  # noqa: BLE001
            pass
        return cfg

    def _collect_cfg(self) -> dict:
        cfg = dict(DEFAULTS)
        try:
            cfg.update({
                "folder": self.v_folder.get().strip(),
                "out": self.v_out.get().strip(),
                "start": _to_int(self.v_start.get(), 0),
                "end": _to_int(self.v_end.get(), -1),
                "fps": round(_to_float(self.v_fps.get(), 30.0), 3),
                "resolution": self._resolution_key(),
                "custom_w": _to_int(self.v_custom_w.get(), 1920),
                "custom_h": _to_int(self.v_custom_h.get(), 1080),
                "container": self.v_container.get() or "mp4",
                "codec": self._codec_key or "h264",
                "depth": self._current_depth(),
                "chroma": self._current_chroma(),
                "quality": int(round(self.v_quality.get())),
                "preset": self._current_preset(),
                "hold": round(max(0.0, _to_float(self.v_hold.get(), 0.0)), 2),
                "save_still": bool(self.v_save_still.get()),
                "mode": self.v_mode.get() or "none",
                "halflife": round(float(self.v_halflife.get()), 2),
                "gain": round(float(self.v_gain.get()), 3),
                "floor": round(float(self.v_floor.get()), 3),
                "cloud": round(float(self.v_cloud.get()) / 100.0, 4),
                "lp": round(float(self.v_lp.get()) / 100.0, 4),
                "ffmpeg": self.user_ffmpeg,
                "preview_progress": round(float(self.v_preview_prog.get()) / 100.0, 3),
            })
        except Exception:  # noqa: BLE001
            pass
        return cfg

    def save_settings(self) -> None:
        """把当前界面参数写入 settings.json（同目录）。"""
        try:
            cfg = self._collect_cfg()
            d = os.path.dirname(os.path.abspath(self.config_path))
            if d and not os.path.isdir(d):
                return
            tmp = self.config_path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(cfg, f, ensure_ascii=False, indent=2)
            os.replace(tmp, self.config_path)
        except Exception:  # noqa: BLE001
            pass

    # ------------------------------------------------------------------ #
    # 外观
    # ------------------------------------------------------------------ #
    def _setup_fonts(self) -> None:
        try:
            families = set(tkfont.families(self))
        except Exception:  # noqa: BLE001
            families = set()
        self.font_family = FONT_CANDIDATES[-1]
        for cand in FONT_CANDIDATES:
            if cand in families:
                self.font_family = cand
                break
        self.font = (self.font_family, 10)
        self.font_small = (self.font_family, 9)
        self.font_bold = (self.font_family, 10, "bold")
        self.font_title = (self.font_family, 14, "bold")
        self.font_mono = ("Consolas", 9)

    def _wrap(self, n: int) -> int:
        """把 96dpi 下的文字换行宽度换算成当前 DPI 的像素宽度。"""
        return int(round(n * getattr(self, "ui_scale", 1.0)))

    def _setup_style(self) -> None:
        st = ttk.Style(self)
        try:
            st.theme_use("clam")
        except Exception:  # noqa: BLE001
            pass

        st.configure(".", background=BG, foreground=FG, font=self.font,
                     fieldbackground=FIELD, bordercolor=BORDER,
                     lightcolor=BG_ALT, darkcolor=BG, troughcolor=FIELD,
                     focuscolor=ACCENT, selectbackground=ACCENT_D,
                     selectforeground="#ffffff", insertcolor=FG)
        st.configure("TFrame", background=BG)
        st.configure("Bar.TFrame", background=BG)
        st.configure("TLabel", background=BG, foreground=FG)
        st.configure("Hint.TLabel", background=BG, foreground=FG_MUT, font=self.font_small)
        st.configure("Warn.TLabel", background=BG, foreground=WARN, font=self.font_small)
        st.configure("Value.TLabel", background=BG, foreground=ACCENT, font=self.font_bold)
        st.configure("Title.TLabel", background=BG, foreground=FG, font=self.font_title)
        st.configure("TLabelframe", background=BG, bordercolor=BORDER,
                     relief="solid", borderwidth=1, padding=(8, 4))
        st.configure("TLabelframe.Label", background=BG, foreground=ACCENT,
                     font=self.font_bold)
        st.configure("TButton", background=BG_ALT, foreground=FG, bordercolor=BORDER,
                     padding=(10, 5), relief="flat", focusthickness=0)
        st.map("TButton",
               background=[("disabled", BG), ("pressed", ACCENT_D), ("active", "#3a3e47")],
               foreground=[("disabled", "#5f6368")],
               bordercolor=[("active", ACCENT), ("focus", ACCENT)])
        st.configure("Accent.TButton", background=ACCENT, foreground="#ffffff",
                     bordercolor=ACCENT, padding=(14, 6), font=self.font_bold)
        st.map("Accent.TButton",
               background=[("disabled", "#2b3a55"), ("pressed", ACCENT_D),
                           ("active", "#5b98ff")],
               foreground=[("disabled", "#7b8798")])
        st.configure("Small.TButton", background=BG_ALT, foreground=FG,
                     bordercolor=BORDER, padding=(8, 3), font=self.font_small)
        st.map("Small.TButton",
               background=[("disabled", BG), ("active", "#3a3e47")],
               foreground=[("disabled", "#5f6368")])
        st.configure("TEntry", fieldbackground=FIELD, foreground=FG,
                     bordercolor=BORDER, padding=4, insertcolor=FG)
        st.map("TEntry", fieldbackground=[("disabled", BG), ("readonly", BG_ALT)],
               foreground=[("disabled", FG_MUT)])
        st.configure("TCombobox", fieldbackground=FIELD, background=BG_ALT,
                     foreground=FG, arrowcolor=FG, bordercolor=BORDER,
                     arrowsize=14, padding=3)
        st.map("TCombobox",
               fieldbackground=[("readonly", FIELD), ("disabled", BG)],
               foreground=[("readonly", FG), ("disabled", FG_MUT)],
               selectbackground=[("readonly", FIELD)],
               selectforeground=[("readonly", FG)],
               arrowcolor=[("disabled", "#5f6368")])
        st.configure("TRadiobutton", background=BG, foreground=FG,
                     indicatorcolor=FIELD, indicatormargin=4, padding=(2, 3))
        st.map("TRadiobutton",
               background=[("active", BG)],
               indicatorcolor=[("selected", ACCENT), ("!selected", FIELD)],
               foreground=[("disabled", FG_MUT)])
        st.configure("TCheckbutton", background=BG, foreground=FG,
                     indicatorcolor=FIELD, indicatormargin=4, padding=(2, 3))
        st.map("TCheckbutton",
               background=[("active", BG)],
               indicatorcolor=[("selected", ACCENT), ("!selected", FIELD)],
               foreground=[("disabled", FG_MUT)])
        st.configure("Horizontal.TScale", background=ACCENT, troughcolor=FIELD,
                     bordercolor=BORDER, lightcolor=ACCENT, darkcolor=ACCENT_D,
                     sliderlength=18, gripcount=0, borderwidth=1)
        st.map("Horizontal.TScale",
               background=[("disabled", "#4a4e56"), ("active", "#5b98ff")],
               troughcolor=[("disabled", "#202226")])
        st.configure("TProgressbar", background=ACCENT, troughcolor=FIELD,
                     bordercolor=BORDER, lightcolor=ACCENT, darkcolor=ACCENT,
                     thickness=10)
        st.configure("TScrollbar", background=BG_ALT, troughcolor=BG,
                     arrowcolor=FG_MUT, bordercolor=BG, gripcount=0)
        st.map("TScrollbar", background=[("active", "#3a3e47")])
        st.configure("TSeparator", background=BORDER)

        # 下拉列表（popdown）走经典 tk 选项，也要压成深色
        self.option_add("*TCombobox*Listbox.background", FIELD)
        self.option_add("*TCombobox*Listbox.foreground", FG)
        self.option_add("*TCombobox*Listbox.selectBackground", ACCENT_D)
        self.option_add("*TCombobox*Listbox.selectForeground", "#ffffff")
        self.option_add("*TCombobox*Listbox.font", self.font)

    # ------------------------------------------------------------------ #
    # 变量
    # ------------------------------------------------------------------ #
    def _create_vars(self) -> None:
        cfg = self._cfg
        self.v_folder = tk.StringVar(value=str(cfg.get("folder") or ""))
        self.v_out = tk.StringVar(value=str(cfg.get("out") or ""))
        self.v_start = tk.StringVar(value=str(cfg.get("start", 0)))
        self.v_end = tk.StringVar(value=str(cfg.get("end", -1)))
        self.v_fps = tk.StringVar(value=str(cfg.get("fps", 30)))
        self.v_resolution = tk.StringVar(
            value=RES_LABEL_BY_KEY.get(str(cfg.get("resolution", "1080p")), RESOLUTIONS[0][1]))
        self.v_custom_w = tk.StringVar(value=str(cfg.get("custom_w", 1920)))
        self.v_custom_h = tk.StringVar(value=str(cfg.get("custom_h", 1080)))
        self.v_container = tk.StringVar(value=str(cfg.get("container", "mp4") or "mp4"))
        self.v_codec_label = tk.StringVar(value="")
        self.v_depth_label = tk.StringVar(value="")
        self.v_chroma_label = tk.StringVar(value="")
        self.v_preset_label = tk.StringVar(value="")
        self.v_hold = tk.StringVar(value=str(cfg.get("hold", 1.5)))
        self.v_save_still = tk.BooleanVar(value=bool(cfg.get("save_still", True)))
        self.v_mode = tk.StringVar(value=str(cfg.get("mode", "direct") or "direct"))
        self.v_halflife = tk.DoubleVar(value=float(cfg.get("halflife", 20.0)))
        self.v_gain = tk.DoubleVar(value=float(cfg.get("gain", 1.6)))
        self.v_floor = tk.DoubleVar(value=float(cfg.get("floor", 4.0)))
        self.v_cloud = tk.DoubleVar(value=float(cfg.get("cloud", 0.0)) * 100.0)
        self.v_lp = tk.DoubleVar(value=float(cfg.get("lp", 0.0)) * 100.0)
        self.v_quality = tk.DoubleVar(value=float(cfg.get("quality", 18)))
        self.v_preview_prog = tk.DoubleVar(
            value=float(cfg.get("preview_progress", 1.0)) * 100.0)
        # 纯展示
        self.v_info = tk.StringVar(value="尚未选择素材文件夹。")
        self.v_status = tk.StringVar(value="就绪")
        self.v_hint = tk.StringVar(value="")
        self.v_ffmpeg_status = tk.StringVar(value="检测 ffmpeg …")
        self.v_quality_text = tk.StringVar(value="")
        self.v_halflife_text = tk.StringVar(value="")
        self.v_gain_text = tk.StringVar(value="")
        self.v_floor_text = tk.StringVar(value="")
        self.v_cloud_text = tk.StringVar(value="")
        self.v_lp_text = tk.StringVar(value="")
        self.v_preview_pct = tk.StringVar(value="")
        self.v_preview_elapsed = tk.StringVar(value="")

    # ------------------------------------------------------------------ #
    # 界面
    # ------------------------------------------------------------------ #
    def _build_ui(self) -> None:
        self.columnconfigure(0, weight=1)
        self.rowconfigure(0, weight=0)
        self.rowconfigure(1, weight=1)
        self.rowconfigure(2, weight=0)

        self._build_topbar()
        body = ttk.Frame(self)
        body.grid(row=1, column=0, sticky="nsew", padx=12, pady=(2, 2))
        body.columnconfigure(0, weight=1, uniform="col")
        body.columnconfigure(1, weight=1, uniform="col")
        body.rowconfigure(0, weight=1)

        left = ttk.Frame(body)
        left.grid(row=0, column=0, sticky="nsew", padx=(0, 6))
        left.columnconfigure(0, weight=1)
        left.rowconfigure(2, weight=1)
        right = ttk.Frame(body)
        right.grid(row=0, column=1, sticky="nsew", padx=(6, 0))
        right.columnconfigure(0, weight=1)
        right.rowconfigure(2, weight=1)

        self._build_source_panel(left)
        self._build_output_panel(left)
        self._build_tips_panel(left)
        self._build_trail_panel(right)
        mid = ttk.Frame(right)
        mid.grid(row=1, column=0, sticky="ew", pady=(0, 8))
        mid.columnconfigure(0, weight=1, uniform="mid")
        mid.columnconfigure(1, weight=1, uniform="mid")
        self._build_trail_param_panel(mid, col=0)
        self._build_remove_panel(mid, col=1)
        self._build_preview_panel(right)
        self._build_bottom()

    # ---- 顶栏 -------------------------------------------------------- #
    def _build_topbar(self) -> None:
        top = ttk.Frame(self, padding=(14, 8, 14, 2))
        top.grid(row=0, column=0, sticky="ew")
        top.columnconfigure(1, weight=1)
        ttk.Label(top, text="星空延时渲染器", style="Title.TLabel").grid(
            row=0, column=0, sticky="w")
        ttk.Label(top, textvariable=self.v_ffmpeg_status, style="Hint.TLabel",
                  anchor="e").grid(row=0, column=1, sticky="e", padx=(8, 10))
        self.btn_ffmpeg = ttk.Button(top, text="选择 ffmpeg.exe",
                                     style="Small.TButton", command=self.choose_ffmpeg)
        self.btn_ffmpeg.grid(row=0, column=2, sticky="e")

    # ---- 左：素材 ----------------------------------------------------- #
    def _build_source_panel(self, parent) -> None:
        lf = ttk.Labelframe(parent, text=" 素材 ")
        lf.grid(row=0, column=0, sticky="ew", pady=(0, 8))
        lf.columnconfigure(1, weight=1)
        lf.columnconfigure(3, weight=1)

        ttk.Label(lf, text="素材文件夹").grid(row=0, column=0, sticky="w", padx=(6, 6), pady=(6, 2))
        self.ent_folder = ttk.Entry(lf, textvariable=self.v_folder)
        self.ent_folder.grid(row=0, column=1, columnspan=2, sticky="ew", pady=(6, 2))
        ttk.Button(lf, text="浏览…", style="Small.TButton", width=8,
                   command=self.choose_folder).grid(
            row=0, column=3, sticky="e", padx=(6, 6), pady=(6, 2))

        self.lbl_src_info = ttk.Label(lf, textvariable=self.v_info, style="Hint.TLabel",
                                      wraplength=self._wrap(520), justify="left")
        self.lbl_src_info.grid(row=1, column=0, columnspan=4, sticky="w",
                               padx=(6, 6), pady=(0, 4))

        ttk.Label(lf, text="起始帧").grid(row=2, column=0, sticky="w", padx=(6, 6), pady=3)
        self.ent_start = ttk.Entry(lf, textvariable=self.v_start, width=8)
        self.ent_start.grid(row=2, column=1, sticky="w", pady=3)
        ttk.Label(lf, text="结束帧").grid(row=2, column=2, sticky="e", padx=(10, 6), pady=3)
        self.ent_end = ttk.Entry(lf, textvariable=self.v_end, width=8)
        self.ent_end.grid(row=2, column=3, sticky="w", pady=3)

        ttk.Label(lf, text="帧率").grid(row=3, column=0, sticky="w", padx=(6, 6), pady=(3, 7))
        self.cmb_fps = ttk.Combobox(lf, textvariable=self.v_fps, width=8, state="normal",
                                    values=("24", "25", "30", "50", "60"))
        self.cmb_fps.grid(row=3, column=1, sticky="w", pady=(3, 7))
        ttk.Label(lf, text="结束帧 -1 = 最后一张；起始帧 0 = 第一张",
                  style="Hint.TLabel").grid(row=3, column=2, columnspan=2, sticky="e",
                                            padx=(0, 6), pady=(3, 7))

    # ---- 左：输出 ----------------------------------------------------- #
    def _build_output_panel(self, parent) -> None:
        lf = ttk.Labelframe(parent, text=" 输出 ")
        lf.grid(row=1, column=0, sticky="ew")
        lf.columnconfigure(1, weight=3)
        lf.columnconfigure(3, weight=2)

        ttk.Label(lf, text="输出文件").grid(row=0, column=0, sticky="w", padx=(6, 6), pady=(6, 2))
        self.ent_out = ttk.Entry(lf, textvariable=self.v_out)
        self.ent_out.grid(row=0, column=1, columnspan=2, sticky="ew", pady=(6, 2))
        ttk.Button(lf, text="另存为…", style="Small.TButton", width=8,
                   command=self.choose_output).grid(
            row=0, column=3, sticky="e", padx=(6, 6), pady=(6, 2))

        ttk.Label(lf, text="容器").grid(row=1, column=0, sticky="w", padx=(6, 6), pady=3)
        self.cmb_container = ttk.Combobox(lf, textvariable=self.v_container,
                                          state="readonly", width=9)
        self.cmb_container.grid(row=1, column=1, sticky="w", pady=3)
        ttk.Label(lf, text="编码器").grid(row=1, column=2, sticky="e", padx=(10, 6), pady=3)
        self.cmb_codec = ttk.Combobox(lf, textvariable=self.v_codec_label,
                                      state="readonly", width=22)
        self.cmb_codec.grid(row=1, column=3, sticky="ew", pady=3, padx=(0, 6))

        ttk.Label(lf, text="分辨率").grid(row=2, column=0, sticky="w", padx=(6, 6), pady=3)
        self.cmb_resolution = ttk.Combobox(lf, textvariable=self.v_resolution,
                                           state="readonly", width=20,
                                           values=[r[1] for r in RESOLUTIONS])
        self.cmb_resolution.grid(row=2, column=1, sticky="ew", pady=3)
        ttk.Label(lf, text="尺寸").grid(row=2, column=2, sticky="e", padx=(10, 6), pady=3)
        frm_custom = ttk.Frame(lf)
        frm_custom.grid(row=2, column=3, sticky="w", pady=3, padx=(0, 6))
        self.ent_custom_w = ttk.Entry(frm_custom, textvariable=self.v_custom_w, width=6)
        self.ent_custom_w.grid(row=0, column=0)
        ttk.Label(frm_custom, text="×").grid(row=0, column=1, padx=3)
        self.ent_custom_h = ttk.Entry(frm_custom, textvariable=self.v_custom_h, width=6)
        self.ent_custom_h.grid(row=0, column=2)

        ttk.Label(lf, text="色深").grid(row=3, column=0, sticky="w", padx=(6, 6), pady=3)
        self.cmb_depth = ttk.Combobox(lf, textvariable=self.v_depth_label,
                                      state="readonly", width=9)
        self.cmb_depth.grid(row=3, column=1, sticky="w", pady=3)
        ttk.Label(lf, text="色度采样").grid(row=3, column=2, sticky="e", padx=(10, 6), pady=3)
        self.cmb_chroma = ttk.Combobox(lf, textvariable=self.v_chroma_label,
                                       state="readonly", width=9)
        self.cmb_chroma.grid(row=3, column=3, sticky="w", pady=3, padx=(0, 6))

        ttk.Label(lf, text="质量").grid(row=4, column=0, sticky="w", padx=(6, 6), pady=3)
        self.scale_quality = ttk.Scale(lf, from_=0, to=51, orient="horizontal",
                                       variable=self.v_quality,
                                       command=lambda _v: self._sync_scale_labels())
        self.scale_quality.grid(row=4, column=1, columnspan=2, sticky="ew", pady=3)
        ttk.Label(lf, textvariable=self.v_quality_text, style="Value.TLabel",
                  width=10, anchor="e").grid(row=4, column=3, sticky="e",
                                             padx=(0, 6), pady=3)

        ttk.Label(lf, text="编码预设").grid(row=5, column=0, sticky="w", padx=(6, 6), pady=3)
        self.cmb_preset = ttk.Combobox(lf, textvariable=self.v_preset_label,
                                       state="readonly", width=12)
        self.cmb_preset.grid(row=5, column=1, sticky="w", pady=3)
        ttk.Label(lf, text="片尾定格").grid(row=5, column=2, sticky="e", padx=(10, 6), pady=3)
        frm_hold = ttk.Frame(lf)
        frm_hold.grid(row=5, column=3, sticky="w", pady=3, padx=(0, 6))
        self.ent_hold = ttk.Entry(frm_hold, textvariable=self.v_hold, width=6)
        self.ent_hold.grid(row=0, column=0)
        ttk.Label(frm_hold, text="秒").grid(row=0, column=1, padx=(4, 0))

        self.chk_still = ttk.Checkbutton(lf, text="保存成片静帧（最后一帧另存为 jpg）",
                                         variable=self.v_save_still)
        self.chk_still.grid(row=6, column=0, columnspan=4, sticky="w",
                            padx=(6, 6), pady=(4, 2))
        self.lbl_quality_hint = ttk.Label(lf, text="", style="Hint.TLabel",
                                          wraplength=self._wrap(500), justify="left")
        self.lbl_quality_hint.grid(row=7, column=0, columnspan=4, sticky="w",
                                   padx=(6, 6), pady=(0, 6))

    # ---- 左：使用提示 ------------------------------------------------- #
    def _build_tips_panel(self, parent) -> None:
        lf = ttk.Labelframe(parent, text=" 使用提示 ")
        lf.grid(row=2, column=0, sticky="nsew")
        lf.columnconfigure(0, weight=1)
        tips = (
            "1. 选择素材文件夹（jpg / png / tif / bmp / webp，自然排序）。",
            "2. 设定输出路径、分辨率、编码器与质量。",
            "3. 选择拉丝方式，用「生成预览」确认拉丝、去云、去光污染效果。",
            "4. 点「开始渲染」；中途「取消」会停止编码并删除半成品视频。",
            "",
            "说明：参数自动保存到程序目录的 settings.json，下次启动自动恢复；",
            "去云 / 去光污染依赖干净天空模型，建议先预览再正式渲染。",
        )
        for i, text in enumerate(tips):
            ttk.Label(lf, text=text, style="Hint.TLabel", wraplength=self._wrap(500),
                      justify="left").grid(row=i, column=0, sticky="w",
                                           padx=(8, 6), pady=(4 if i == 0 else 1, 1))

    # ---- 右：拉丝方式 ------------------------------------------------- #
    def _build_trail_panel(self, parent) -> None:
        lf = ttk.Labelframe(parent, text=" 拉丝方式 ")
        lf.grid(row=0, column=0, sticky="ew", pady=(0, 8))
        lf.columnconfigure(1, weight=1)

        frm_radios = ttk.Frame(lf)
        frm_radios.grid(row=0, column=0, columnspan=3, sticky="w", padx=(6, 6), pady=(6, 2))
        self.radios = {}
        for i, (mode, text) in enumerate((
                ("none", "不拉丝"),
                ("direct", "直接拉丝"),
                ("gradient", "渐变拉丝"))):
            rb = ttk.Radiobutton(frm_radios, text=text, value=mode, variable=self.v_mode)
            rb.grid(row=0, column=i, sticky="w", padx=(0, 22))
            self.radios[mode] = rb

        ttk.Label(lf, text="渐变半衰期").grid(row=1, column=0, sticky="w",
                                          padx=(6, 6), pady=(6, 6))
        self.scale_halflife = ttk.Scale(lf, from_=1.0, to=120.0, orient="horizontal",
                                        variable=self.v_halflife,
                                        command=lambda _v: self._sync_scale_labels())
        self.scale_halflife.grid(row=1, column=1, sticky="ew", pady=(6, 6))
        ttk.Label(lf, textvariable=self.v_halflife_text, style="Value.TLabel",
                  width=10, anchor="e").grid(row=1, column=2, sticky="e",
                                             padx=(6, 6), pady=(6, 6))
        ttk.Label(lf, text="不拉丝 = 普通延时；直接拉丝 = 星轨一路累积到最后一帧；"
                           "渐变拉丝 = 拖尾按半衰期淡出（半衰期仅渐变时生效）。",
                  style="Hint.TLabel", wraplength=self._wrap(520), justify="left").grid(
            row=2, column=0, columnspan=3, sticky="w", padx=(6, 6), pady=(0, 6))

    # ---- 右：拉丝参数 ------------------------------------------------- #
    def _build_trail_param_panel(self, parent, col: int = 0) -> None:
        lf = ttk.Labelframe(parent, text=" 拉丝参数 ")
        lf.grid(row=0, column=col, sticky="nsew",
                padx=(0, 4) if col == 0 else (4, 0))
        lf.columnconfigure(1, weight=1)

        ttk.Label(lf, text="亮度增益").grid(row=0, column=0, sticky="w",
                                        padx=(6, 6), pady=(6, 3))
        self.scale_gain = ttk.Scale(lf, from_=0.2, to=4.0, orient="horizontal",
                                    variable=self.v_gain,
                                    command=lambda _v: self._sync_scale_labels())
        self.scale_gain.grid(row=0, column=1, sticky="ew", pady=(6, 3))
        ttk.Label(lf, textvariable=self.v_gain_text, style="Value.TLabel",
                  width=6, anchor="e").grid(row=0, column=2, sticky="e",
                                            padx=(6, 6), pady=(6, 3))

        ttk.Label(lf, text="噪声门限").grid(row=1, column=0, sticky="w",
                                        padx=(6, 6), pady=(3, 6))
        self.scale_floor = ttk.Scale(lf, from_=0.0, to=30.0, orient="horizontal",
                                     variable=self.v_floor,
                                     command=lambda _v: self._sync_scale_labels())
        self.scale_floor.grid(row=1, column=1, sticky="ew", pady=(3, 6))
        ttk.Label(lf, textvariable=self.v_floor_text, style="Value.TLabel",
                  width=6, anchor="e").grid(row=1, column=2, sticky="e",
                                            padx=(6, 6), pady=(3, 6))

    # ---- 右：去云 / 去光污染 ------------------------------------------ #
    def _build_remove_panel(self, parent, col: int = 1) -> None:
        lf = ttk.Labelframe(parent, text=" 去云 / 去光污染 ")
        lf.grid(row=0, column=col, sticky="nsew",
                padx=(0, 4) if col == 0 else (4, 0))
        lf.columnconfigure(1, weight=1)

        ttk.Label(lf, text="去云强度").grid(row=0, column=0, sticky="w",
                                        padx=(6, 6), pady=(6, 3))
        self.scale_cloud = ttk.Scale(lf, from_=0.0, to=100.0, orient="horizontal",
                                     variable=self.v_cloud,
                                     command=lambda _v: self._sync_scale_labels())
        self.scale_cloud.grid(row=0, column=1, sticky="ew", pady=(6, 3))
        ttk.Label(lf, textvariable=self.v_cloud_text, style="Value.TLabel",
                  width=6, anchor="e").grid(row=0, column=2, sticky="e",
                                            padx=(6, 6), pady=(6, 3))

        ttk.Label(lf, text="去光污染").grid(row=1, column=0, sticky="w",
                                        padx=(6, 6), pady=(3, 6))
        self.scale_lp = ttk.Scale(lf, from_=0.0, to=100.0, orient="horizontal",
                                  variable=self.v_lp,
                                  command=lambda _v: self._sync_scale_labels())
        self.scale_lp.grid(row=1, column=1, sticky="ew", pady=(3, 6))
        ttk.Label(lf, textvariable=self.v_lp_text, style="Value.TLabel",
                  width=6, anchor="e").grid(row=1, column=2, sticky="e",
                                            padx=(6, 6), pady=(3, 6))

    # ---- 右：预览 ----------------------------------------------------- #
    def _build_preview_panel(self, parent) -> None:
        lf = ttk.Labelframe(parent, text=" 预览 ")
        lf.grid(row=2, column=0, sticky="nsew")
        lf.columnconfigure(1, weight=1)
        lf.rowconfigure(2, weight=1)

        ttk.Label(lf, text="预览进度").grid(row=0, column=0, sticky="w",
                                        padx=(6, 6), pady=(6, 3))
        self.scale_preview = ttk.Scale(lf, from_=0.0, to=100.0, orient="horizontal",
                                       variable=self.v_preview_prog,
                                       command=lambda _v: self._sync_scale_labels())
        self.scale_preview.grid(row=0, column=1, sticky="ew", pady=(6, 3))
        ttk.Label(lf, textvariable=self.v_preview_pct, style="Value.TLabel",
                  width=8, anchor="e").grid(row=0, column=2, sticky="e",
                                            padx=(6, 6), pady=(6, 3))

        frm_pv = ttk.Frame(lf)
        frm_pv.grid(row=1, column=0, columnspan=3, sticky="ew", padx=(6, 6), pady=(3, 4))
        self.btn_preview = ttk.Button(frm_pv, text="生成预览", style="Small.TButton",
                                      command=self.start_preview)
        self.btn_preview.grid(row=0, column=0, sticky="w")
        ttk.Label(frm_pv, textvariable=self.v_preview_elapsed, style="Hint.TLabel").grid(
            row=0, column=1, sticky="w", padx=(10, 0))

        cv_frame = ttk.Frame(lf)
        cv_frame.grid(row=2, column=0, columnspan=3, sticky="nsew",
                      padx=(6, 6), pady=(0, 6))
        self._canvas_w = max(320, int(round(480 * self.ui_scale)))
        self._canvas_h = max(180, int(round(270 * self.ui_scale)))
        self.canvas_preview = tk.Canvas(cv_frame, width=self._canvas_w,
                                        height=self._canvas_h,
                                        bg="#0b0c0e", highlightthickness=1,
                                        highlightbackground=BORDER)
        self.canvas_preview.pack(expand=True, pady=2)
        self.canvas_preview.create_text(
            self._canvas_w // 2, self._canvas_h // 2, text="点击「生成预览」查看效果",
            fill=FG_MUT, font=self.font_small, tags=("placeholder",))

    # ---- 底部 --------------------------------------------------------- #
    def _build_bottom(self) -> None:
        bottom = ttk.Frame(self, padding=(14, 6, 14, 10))
        bottom.grid(row=2, column=0, sticky="ew")
        bottom.columnconfigure(0, weight=1)

        btns = ttk.Frame(bottom)
        btns.grid(row=0, column=0, sticky="ew")
        self.btn_render = ttk.Button(btns, text="开始渲染", style="Accent.TButton",
                                     width=14, command=self.start_render)
        self.btn_render.grid(row=0, column=0, sticky="w")
        self.btn_cancel = ttk.Button(btns, text="取消", width=10,
                                     command=self.cancel_render)
        self.btn_cancel.grid(row=0, column=1, sticky="w", padx=(8, 0))
        self.btn_open = ttk.Button(btns, text="打开输出目录", width=14,
                                   command=self.open_output_dir)
        self.btn_open.grid(row=0, column=2, sticky="w", padx=(8, 0))

        self.progress = ttk.Progressbar(bottom, mode="determinate",
                                        maximum=100, value=0)
        self.progress.grid(row=1, column=0, sticky="ew", pady=(8, 3))

        status_row = ttk.Frame(bottom)
        status_row.grid(row=2, column=0, sticky="ew")
        status_row.columnconfigure(0, weight=1)
        ttk.Label(status_row, textvariable=self.v_status).grid(row=0, column=0, sticky="w")
        ttk.Label(status_row, textvariable=self.v_hint, style="Warn.TLabel").grid(
            row=0, column=1, sticky="e")

        log_frame = ttk.Frame(bottom)
        log_frame.grid(row=3, column=0, sticky="nsew", pady=(4, 0))
        log_frame.columnconfigure(0, weight=1)
        bottom.rowconfigure(3, weight=1)
        self.txt_log = tk.Text(log_frame, height=5, bg=FIELD, fg=FG,
                               insertbackground=FG, relief="flat", wrap="word",
                               font=self.font_small, padx=8, pady=6,
                               selectbackground=ACCENT_D, selectforeground="#ffffff",
                               highlightthickness=1, highlightbackground=BORDER)
        self.txt_log.grid(row=0, column=0, sticky="nsew")
        sb = ttk.Scrollbar(log_frame, orient="vertical", command=self.txt_log.yview)
        sb.grid(row=0, column=1, sticky="ns")
        self.txt_log.configure(yscrollcommand=sb.set, state="disabled")

    # ------------------------------------------------------------------ #
    # 信号连接
    # ------------------------------------------------------------------ #
    def _wire_traces(self) -> None:
        self.v_codec_label.trace_add("write", lambda *_: self._on_codec_label_changed())
        self.v_container.trace_add("write", lambda *_: self._on_container_changed())
        self.v_resolution.trace_add("write", lambda *_: self._on_resolution_changed())
        self.v_mode.trace_add("write", lambda *_: self._refresh_trail_ui())
        self.v_depth_label.trace_add("write", lambda *_: self._on_depth_changed())
        self.v_chroma_label.trace_add("write", lambda *_: self._on_chroma_changed())
        self.v_preset_label.trace_add("write", lambda *_: self._on_preset_changed())
        for var in (self.v_start, self.v_end, self.v_fps, self.v_hold):
            var.trace_add("write", lambda *_: self._on_timing_changed())

    def _on_codec_label_changed(self) -> None:
        if not self._ui_ready:
            return
        label = self.v_codec_label.get()
        key = self._codec_key_by_label.get(label)
        if key and key != self._codec_key:
            self._codec_key = key
            self._update_codec_options(key, reset_defaults=True)
            self._sync_scale_labels()

    def _on_container_changed(self) -> None:
        if not self._ui_ready:
            return
        out = self.v_out.get().strip()
        if not out:
            return
        root, ext = os.path.splitext(out)
        if ext.lower() in (".mp4", ".mov", ".mkv"):
            new_ext = "." + (self.v_container.get() or "mp4")
            if ext.lower() != new_ext.lower():
                self.v_out.set(root + new_ext)

    def _on_resolution_changed(self) -> None:
        if not self._ui_ready:
            return
        self._refresh_resolution_ui()

    def _on_depth_changed(self) -> None:
        pass

    def _on_chroma_changed(self) -> None:
        pass

    def _on_preset_changed(self) -> None:
        pass

    def _on_timing_changed(self) -> None:
        if not self._ui_ready:
            return
        self._refresh_source_info()

    # ------------------------------------------------------------------ #
    # 编码能力 / 参数联动
    # ------------------------------------------------------------------ #
    def _codec_specs(self) -> dict:
        if encode is None:
            return {}
        try:
            specs = getattr(encode, "VIDEO_CODECS", None)
            specs = dict(specs) if isinstance(specs, dict) else {}
        except Exception:  # noqa: BLE001
            return {}
        avail = (self._caps or {}).get("available_codecs") or []
        if avail:
            filtered = {k: v for k, v in specs.items() if k in avail}
            if filtered:
                return filtered
        return specs

    def _allowed(self, key: str) -> dict:
        specs = self._codec_specs().get(key, {})
        try:
            if encode is not None:
                return dict(encode.allowed_options(key, self._caps or {}))
        except Exception:  # noqa: BLE001
            pass
        # 兜底：直接从 VIDEO_CODECS 的 combos 推
        combos = list(specs.get("combos") or [])
        depths = sorted({int(d) for d, _c in combos}) or [8]
        chromas = [c for c in CHROMA_ORDER if any(c == _c for _d, _c in combos)] or ["420"]
        containers = list(specs.get("containers") or ("mp4",))
        q = specs.get("crf")
        return {"depths": depths, "chromas": chromas, "containers": containers,
                "quality": tuple(q) if q else None}

    def _quality_name(self) -> str:
        return "CQ" if self._codec_key.endswith("nvenc") else "CRF"

    def _refresh_codec_ui(self, prefer_key: str = "") -> None:
        specs = self._codec_specs()
        if not specs:
            msg = "encode.py 尚未就绪"
            if _ENCODE_IMPORT_ERROR is not None:
                msg = "encode.py 导入失败：%s" % _ENCODE_IMPORT_ERROR
            self.cmb_codec.configure(values=[], state="disabled")
            self.v_codec_label.set(msg)
            self.v_hint.set(msg)
            self.btn_render.state(["disabled"])
            return
        keys = list(specs.keys())
        key = prefer_key if prefer_key in specs else self._codec_key
        if key not in specs:
            key = "h264" if "h264" in specs else keys[0]
        labels = [specs[k].get("label", k) for k in keys]
        self._codec_key_by_label = dict(zip(labels, keys))
        self.cmb_codec.configure(values=labels, state="readonly")
        self._codec_key = key
        self.v_codec_label.set(specs[key].get("label", key))
        self._update_codec_options(key, reset_defaults=False)
        self.btn_render.state(["!disabled"] if self.ffmpeg_path else ["disabled"])

    def _update_codec_options(self, key: str, reset_defaults: bool = False) -> None:
        specs = self._codec_specs()
        spec = specs.get(key, {})
        ao = self._allowed(key)
        pref = self._prefer if self._prefer.get("key") == key else {}

        # 容器
        containers = [c for c in (ao.get("containers") or []) if c]
        if not containers:
            containers = list(spec.get("containers") or ("mp4",))
        self._containers = containers
        self.cmb_container.configure(values=containers)
        cur = self.v_container.get()
        if cur not in containers:
            cand = pref.get("container")
            cur = cand if cand in containers else containers[0]
            self.v_container.set(cur)

        # 色深
        depths = [int(d) for d in (ao.get("depths") or [])] or [8]
        self._depths = depths
        self._depth_by_label = {"%d bit" % d: d for d in depths}
        self.cmb_depth.configure(values=list(self._depth_by_label))
        cur_d = self._current_depth()
        if cur_d not in depths:
            cand = pref.get("depth")
            cur_d = cand if cand in depths else spec.get("depth_default", depths[0])
            if cur_d not in depths:
                cur_d = depths[0]
        self.v_depth_label.set("%d bit" % cur_d)

        # 色度
        chromas = [c for c in (ao.get("chromas") or []) if c]
        if not chromas:
            chromas = [c for c in CHROMA_ORDER if c in ("420", "422", "444")] or ["420"]
        chromas = [c for c in CHROMA_ORDER if c in chromas] or chromas
        self._chromas = chromas
        self._chroma_by_label = {"%s" % CHROMA_LABEL.get(c, c): c for c in chromas}
        self.cmb_chroma.configure(values=list(self._chroma_by_label))
        cur_c = self._current_chroma()
        if cur_c not in chromas:
            cand = pref.get("chroma")
            cur_c = cand if cand in chromas else spec.get("chroma_default", chromas[0])
            if cur_c not in chromas:
                cur_c = chromas[0]
        self.v_chroma_label.set(CHROMA_LABEL.get(cur_c, cur_c))

        # 质量
        q = ao.get("quality")
        if q is None:
            self._quality_range = None
            self.scale_quality.state(["disabled"])
            self._quality_base_text = "固定画质（ProRes 忽略 CRF）"
        else:
            try:
                q = tuple(int(x) for x in q)
            except Exception:  # noqa: BLE001
                q = (0, 51, 18)
            self._quality_range = q
            self.scale_quality.state(["!disabled"])
            self.scale_quality.configure(from_=q[0], to=q[1])
            cur_q = int(round(self.v_quality.get()))
            default_q = q[2] if len(q) > 2 else q[0]
            if cur_q < q[0] or cur_q > q[1] or reset_defaults:
                cand = pref.get("quality")
                if cand is None or not (q[0] <= int(cand) <= q[1]):
                    cand = default_q
                self.v_quality.set(float(cand))
            self._quality_base_text = ""
            if spec.get("family") in ("h264", "hevc") and not key.endswith("nvenc"):
                self.lbl_quality_hint.configure(
                    text="CRF 数值越小画质越高、体积越大；常用 18~23。")
            elif key.endswith("nvenc"):
                self.lbl_quality_hint.configure(
                    text="CQ 数值越小画质越高、体积越大；常用 19~25。")
            else:
                self.lbl_quality_hint.configure(text="")

        # 预设
        presets = spec.get("presets") or {}
        self._preset_value_by_label = {}
        self._preset_label_by_value = {}
        if presets:
            for lbl, val in presets.items():
                self._preset_value_by_label[str(lbl)] = str(val)
                self._preset_label_by_value[str(val)] = str(lbl)
            labels = list(self._preset_value_by_label.keys())
            self.cmb_preset.configure(values=labels, state="readonly")
            cur_val = self._current_preset()
            if cur_val not in self._preset_label_by_value or reset_defaults:
                cand = pref.get("preset")
                cur_val = cand if cand in self._preset_label_by_value else "medium"
                if cur_val not in self._preset_label_by_value:
                    cur_val = self._preset_value_by_label[labels[0]]
                self.v_preset_label.set(self._preset_label_by_value[cur_val])
            else:
                self.v_preset_label.set(self._preset_label_by_value[cur_val])
        else:
            self.cmb_preset.configure(values=["—"], state="disabled")
            self.v_preset_label.set("—")
            self.lbl_quality_hint.configure(text="ProRes 为固定画质，无 CRF / 预设。")

    def _current_depth(self) -> int:
        d = self._depth_by_label.get(self.v_depth_label.get())
        if d is not None:
            return int(d)
        m = re.search(r"(\d+)", self.v_depth_label.get())
        return int(m.group(1)) if m else _to_int(self._cfg.get("depth", 8), 8)

    def _current_chroma(self) -> str:
        c = self._chroma_by_label.get(self.v_chroma_label.get())
        if c is not None:
            return str(c)
        for code, label in CHROMA_LABEL.items():
            if label == self.v_chroma_label.get():
                return code
        return "420"

    def _current_preset(self) -> str:
        v = self._preset_value_by_label.get(self.v_preset_label.get())
        if v is not None:
            return str(v)
        return "medium" if not self._preset_value_by_label else ""

    def _resolution_key(self) -> str:
        return RES_KEY_BY_LABEL.get(self.v_resolution.get(), "1080p")

    # ------------------------------------------------------------------ #
    # 上下文联动
    # ------------------------------------------------------------------ #
    def _refresh_resolution_ui(self) -> None:
        key = self._resolution_key()
        if key == "custom":
            self.ent_custom_w.state(["!disabled"])
            self.ent_custom_h.state(["!disabled"])
            return
        self.ent_custom_w.state(["disabled"])
        self.ent_custom_h.state(["disabled"])
        # 预设/源尺寸时，让尺寸框显示当前实际输出尺寸（只读展示，避免看起来像旧的 1920×1080）
        try:
            if key == "source":
                files = self._scan_source()
                if not files:
                    return
                info = engine.probe_source(files)
                w, h = int(info.get("width") or 0), int(info.get("height") or 0)
            else:
                w, h = RES_SIZE_BY_KEY.get(key, (1920, 1080))
            if w > 0 and h > 0:
                self.v_custom_w.set(str(int(w)))
                self.v_custom_h.set(str(int(h)))
        except Exception:  # noqa: BLE001
            pass

    def _refresh_trail_ui(self) -> None:
        mode = self.v_mode.get()
        if mode not in ("none", "direct", "gradient"):
            return
        if mode == "gradient":
            self.scale_halflife.state(["!disabled"])
        else:
            self.scale_halflife.state(["disabled"])
        self._sync_scale_labels()

    def _sync_scale_labels(self) -> None:
        if not hasattr(self, "v_quality_text"):
            return
        try:
            if self._quality_range is None:
                self.v_quality_text.set("固定画质")
            else:
                self.v_quality_text.set("%s %d" % (self._quality_name(),
                                                   int(round(self.v_quality.get()))))
            self.v_halflife_text.set("%.1f 秒" % float(self.v_halflife.get()))
            self.v_gain_text.set("%.1f×" % float(self.v_gain.get()))
            self.v_floor_text.set("%.1f" % float(self.v_floor.get()))
            self.v_cloud_text.set("%d%%" % int(round(self.v_cloud.get())))
            self.v_lp_text.set("%d%%" % int(round(self.v_lp.get())))
            self.v_preview_pct.set("%d%%" % int(round(self.v_preview_prog.get())))
        except Exception:  # noqa: BLE001
            pass

    # ------------------------------------------------------------------ #
    # 素材 / 输出
    # ------------------------------------------------------------------ #
    def _scan_source(self, force: bool = False):
        folder = self.v_folder.get().strip()
        if not folder or not os.path.isdir(folder):
            self._src_cache = None
            return None
        if (not force and self._src_cache and self._src_cache[0] == folder):
            return self._src_cache[1]
        try:
            files = engine.scan_folder(folder)
        except Exception:  # noqa: BLE001
            files = []
        self._src_cache = (folder, files)
        return files

    def _refresh_source_info(self, force: bool = False) -> None:
        folder = self.v_folder.get().strip()
        if not folder:
            self.v_info.set("尚未选择素材文件夹。")
            return
        if not os.path.isdir(folder):
            self.v_info.set("文件夹不存在：%s" % folder)
            return
        files = self._scan_source(force=force)
        if not files:
            self.v_info.set("所选文件夹中没有图片（支持 jpg/jpeg/png/tif/tiff/bmp/webp）。")
            return
        count = len(files)
        try:
            info = engine.probe_source(files)
            w, h = int(info.get("width", 0)), int(info.get("height", 0))
        except Exception:  # noqa: BLE001
            w = h = 0
        start = _to_int(self.v_start.get(), 0)
        end = _to_int(self.v_end.get(), -1)
        s = max(0, min(start, count - 1))
        e = count - 1 if end < 0 else max(s, min(end, count - 1))
        used = max(0, e - s + 1)
        fps = max(1.0, _to_float(self.v_fps.get(), 30.0))
        hold = max(0.0, _to_float(self.v_hold.get(), 0.0))
        span = _span_seconds(files[s:e + 1])
        parts = ["共 %d 张" % count]
        if w and h:
            parts.append("%d×%d" % (w, h))
        parts.append("使用第 %d~%d 张（%d 帧）" % (s, e, used))
        if span > 0:
            parts.append("素材跨度 %s" % _fmt_hms(span))
        parts.append("输出 %s" % _fmt_hms(used / fps + hold))
        self.v_info.set(" · ".join(parts))

    def _suggest_output(self) -> None:
        folder = self.v_folder.get().strip().rstrip("\\/")
        if not folder:
            return
        name = os.path.basename(folder) or "成片"
        parent = os.path.dirname(folder) or APP_DIR
        ext = self.v_container.get() or "mp4"
        self.v_out.set(os.path.join(parent, "星空延时_%s.%s" % (name, ext)))

    def choose_folder(self) -> None:
        cur = self.v_folder.get().strip()
        init = cur if cur and os.path.isdir(cur) else APP_DIR
        folder = filedialog.askdirectory(title="选择星空素材文件夹", initialdir=init)
        if folder:
            self.set_source_folder(folder)

    def set_source_folder(self, folder: str) -> None:
        self.v_folder.set(os.path.abspath(folder))
        self._refresh_source_info(force=True)
        out = self.v_out.get().strip()
        if not out or os.path.dirname(os.path.abspath(out)) == os.path.abspath(folder):
            self._suggest_output()

    def choose_output(self) -> None:
        cur = self.v_out.get().strip()
        init_dir = os.path.dirname(cur) if cur else (self.v_folder.get().strip() or APP_DIR)
        if not os.path.isdir(init_dir):
            init_dir = APP_DIR
        ext = self.v_container.get() or "mp4"
        path = filedialog.asksaveasfilename(
            title="保存视频为", initialdir=init_dir,
            defaultextension="." + ext,
            initialfile=os.path.basename(cur) if cur else ("星空延时.%s" % ext),
            filetypes=[("视频文件", "*.%s" % ext), ("所有文件", "*.*")])
        if path:
            self.v_out.set(path)

    def set_output_path(self, path: str) -> None:
        self.v_out.set(os.path.abspath(path))

    # ---- 供自动化 / 程序化调用的设置接口 ------------------------------ #
    def set_codec(self, key: str) -> None:
        self._refresh_codec_ui(prefer_key=key)
        self._sync_scale_labels()

    def set_bit_depth(self, depth: int) -> None:
        label = "%d bit" % int(depth)
        if label in self._depth_by_label:
            self.v_depth_label.set(label)

    def set_chroma(self, chroma: str) -> None:
        code = str(chroma)
        if code in self._chromas:
            self.v_chroma_label.set(CHROMA_LABEL.get(code, code))

    def set_preset(self, preset: str) -> None:
        label = self._preset_label_by_value.get(str(preset))
        if label:
            self.v_preset_label.set(label)

    def set_quality(self, quality: int) -> None:
        q = self._quality_range
        value = float(quality)
        if q is not None:
            value = max(float(q[0]), min(float(q[1]), value))
        self.v_quality.set(value)
        self._sync_scale_labels()

    def set_fps(self, fps) -> None:
        self.v_fps.set(str(fps))

    def set_frame_range(self, start: int, end: int = -1) -> None:
        self.v_start.set(str(int(start)))
        self.v_end.set(str(int(end)))

    def set_resolution(self, key: str, width: int = 0, height: int = 0) -> None:
        label = RES_LABEL_BY_KEY.get(str(key))
        if label is None:
            return
        self.v_resolution.set(label)
        if int(width) > 0:
            self.v_custom_w.set(str(int(width)))
        if int(height) > 0:
            self.v_custom_h.set(str(int(height)))
        self._refresh_resolution_ui()

    def set_trail_mode(self, mode: str) -> None:
        if mode in MODE_LABEL:
            self.v_mode.set(mode)
            self._refresh_trail_ui()

    def set_trail_params(self, halflife=None, gain=None, floor=None) -> None:
        if halflife is not None:
            self.v_halflife.set(float(halflife))
        if gain is not None:
            self.v_gain.set(float(gain))
        if floor is not None:
            self.v_floor.set(float(floor))
        self._sync_scale_labels()

    def set_cloud(self, percent) -> None:
        self.v_cloud.set(max(0.0, min(100.0, float(percent))))
        self._sync_scale_labels()

    def set_lp(self, percent) -> None:
        self.v_lp.set(max(0.0, min(100.0, float(percent))))
        self._sync_scale_labels()

    def set_hold_seconds(self, seconds) -> None:
        self.v_hold.set("%.2f" % max(0.0, float(seconds)))

    def set_preview_progress(self, percent) -> None:
        self.v_preview_prog.set(max(0.0, min(100.0, float(percent))))
        self._sync_scale_labels()

    def open_output_dir(self) -> None:
        out = self.v_out.get().strip()
        folder = os.path.dirname(os.path.abspath(out)) if out else self.v_folder.get().strip()
        if not folder or not os.path.isdir(folder):
            self._info("还没有输出目录", "请先设置输出文件路径，或选择素材文件夹。")
            return
        try:
            os.startfile(folder)  # noqa: S606  (Windows)
        except Exception as e:  # noqa: BLE001
            self._info("无法打开目录", "打开 %s 失败：%s" % (folder, e))

    # ------------------------------------------------------------------ #
    # ffmpeg
    # ------------------------------------------------------------------ #
    def _resolve_ffmpeg(self) -> str:
        if encode is None:
            return ""
        try:
            return str(encode.resolve_ffmpeg(self.user_ffmpeg) or "")
        except Exception:  # noqa: BLE001
            return ""

    def _init_caps(self) -> None:
        if encode is None:
            self.v_ffmpeg_status.set("⚠ encode.py 未就绪")
            return
        path = self._resolve_ffmpeg()
        self.ffmpeg_path = path
        if not path:
            self._caps = {}
            self.v_ffmpeg_status.set("⚠ 未找到 ffmpeg，请选择 ffmpeg.exe")
            self.cmb_codec.configure(state="disabled")
            self.btn_render.state(["disabled"])
            self._log("未找到 ffmpeg：请点击右上角 [选择 ffmpeg.exe] 指定，路径会保存到配置。")
            return
        self.v_ffmpeg_status.set("ffmpeg 探测中…")
        self.update_idletasks()
        try:
            self._caps = dict(encode.probe(path, force=bool(self.user_ffmpeg)))
        except Exception as e:  # noqa: BLE001
            self._caps = {}
            self.v_ffmpeg_status.set("⚠ ffmpeg 探测失败")
            self._log("ffmpeg 探测失败：%s" % e)
            return
        ver = str(self._caps.get("version") or "")
        short_ver = ver.split("-")[0].split()[0] if ver else ""
        codecs = self._caps.get("available_codecs") or []
        if short_ver:
            self.v_ffmpeg_status.set("ffmpeg %s · %d 个编码器"
                                     % (short_ver, len(codecs)))
        else:
            self.v_ffmpeg_status.set("ffmpeg 就绪 · %d 个编码器" % len(codecs))
        self._log("ffmpeg 就绪：%s" % path)
        if codecs:
            self._log("可用编码器：%s" % " / ".join(codecs))

    def choose_ffmpeg(self) -> None:
        path = filedialog.askopenfilename(
            title="选择 ffmpeg.exe",
            filetypes=[("ffmpeg.exe", "ffmpeg.exe"), ("可执行文件", "*.exe"),
                       ("所有文件", "*.*")])
        if not path:
            return
        self.user_ffmpeg = os.path.abspath(path)
        self._init_caps()
        self._refresh_codec_ui(prefer_key=self._codec_key)
        self._sync_scale_labels()
        self.save_settings()

    # ------------------------------------------------------------------ #
    # 渲染参数收集
    # ------------------------------------------------------------------ #
    def _build_render_settings(self):
        files = self._scan_source()
        if not files:
            raise ValueError("所选素材文件夹里没有图片。")
        start = _to_int(self.v_start.get(), 0)
        end = _to_int(self.v_end.get(), -1)
        fps = _to_float(self.v_fps.get(), 30.0)
        if fps <= 0:
            raise ValueError("帧率必须大于 0。")
        fps = max(1.0, min(240.0, fps))
        hold_s = max(0.0, min(120.0, _to_float(self.v_hold.get(), 0.0)))
        hold_frames = int(round(hold_s * fps))

        res_key = self._resolution_key()
        if res_key == "source":
            info = engine.probe_source(files)
            src_w = max(2, int(info.get("width") or 0))
            src_h = max(2, int(info.get("height") or 0))
            width = max(64, min(7680, src_w))
            aspect = "source"
            height = max(64, int(round(width * src_h / float(src_w))))
        elif res_key == "custom":
            width = _to_int(self.v_custom_w.get(), 1920)
            height = _to_int(self.v_custom_h.get(), 1080)
            if width < 64 or height < 64:
                raise ValueError("自定义分辨率太小（至少 64×64）。")
            width = max(64, min(7680, width))
            height = max(64, min(4320, height))
            aspect = "16:9"
        else:
            width, height = RES_SIZE_BY_KEY.get(res_key, (1920, 1080))
            aspect = "16:9"
        width = max(64, _even(width))
        height = max(64, _even(height))

        rs = engine.RenderSettings(
            folder=self.v_folder.get().strip(),
            start=start,
            end=end,
            width=int(width),
            height=int(height),
            aspect=aspect,
            fps=float(fps),
            trail_mode=self.v_mode.get() or "none",
            trail_halflife=max(0.1, float(self.v_halflife.get())),
            trail_gain=max(0.0, float(self.v_gain.get())),
            trail_floor=max(0.0, float(self.v_floor.get())),
            cloud_remove=max(0.0, min(1.0, float(self.v_cloud.get()) / 100.0)),
            lp_remove=max(0.0, min(1.0, float(self.v_lp.get()) / 100.0)),
            hold_frames=hold_frames,
            log=self._engine_log,
        )
        return rs

    def _build_video_settings(self, rs) -> "encode.VideoSettings":
        if not self._ensure_encode():
            raise ValueError("编码模块 encode.py 无法加载，无法渲染。")
        vs = encode.VideoSettings(
            codec=self._codec_key or "h264",
            container=self.v_container.get() or "mp4",
            width=int(rs.width),
            height=int(rs.height),
            fps=float(rs.fps),
            quality=int(round(self.v_quality.get())),
            preset=self._current_preset() or "medium",
            bit_depth=int(self._current_depth()),
            chroma=str(self._current_chroma()),
        )
        return vs

    def _ensure_encode(self) -> bool:
        global encode
        if encode is not None:
            return True
        try:
            import importlib
            encode = importlib.import_module("encode")
            return True
        except Exception as e:  # noqa: BLE001
            self._log("导入 encode.py 失败：%s" % e)
            return False

    def _sync_from_settings(self, vs) -> None:
        """把 encode.normalize 修正后的值同步回界面控件。"""
        try:
            if vs.container and vs.container != self.v_container.get():
                self.v_container.set(vs.container)
            if int(vs.bit_depth) != self._current_depth():
                self.set_bit_depth(int(vs.bit_depth))
            if str(vs.chroma) != self._current_chroma():
                self.set_chroma(str(vs.chroma))
            if int(vs.quality) != int(round(self.v_quality.get())):
                self.set_quality(int(vs.quality))
            if vs.preset and vs.preset != self._current_preset():
                self.set_preset(str(vs.preset))
            self._sync_scale_labels()
        except Exception:  # noqa: BLE001
            pass

    # ------------------------------------------------------------------ #
    # 渲染
    # ------------------------------------------------------------------ #
    def start_render(self) -> None:
        if self.render_state == "running":
            return
        self.v_hint.set("")
        if not self._ensure_encode():
            self._err("无法开始渲染", "编码模块 encode.py 未就绪，请稍后重试。")
            return
        folder = self.v_folder.get().strip()
        if not folder or not os.path.isdir(folder):
            self._err("请先选择素材文件夹", "素材文件夹不存在或未选择。")
            return
        if not self._scan_source(force=True):
            self._err("没有可用的素材", "所选素材文件夹里没有找到图片。")
            return
        if not self.ffmpeg_path:
            self._init_caps()
        if not self.ffmpeg_path:
            self._err("未找到 ffmpeg", "请点击右上角 [选择 ffmpeg.exe] 指定 ffmpeg 的位置。")
            return
        if not self._caps:
            try:
                self._caps = dict(encode.probe(self.ffmpeg_path))
            except Exception as e:  # noqa: BLE001
                self._err("ffmpeg 探测失败", "无法获取 ffmpeg 能力信息：%s" % e)
                return
        out = self.v_out.get().strip()
        if not out:
            self._suggest_output()
            out = self.v_out.get().strip()
        if not out:
            self._err("请设置输出文件", "还没有填写输出视频的文件路径。")
            return
        out = os.path.abspath(out)
        root, ext = os.path.splitext(out)
        container = self.v_container.get() or "mp4"
        if not ext:
            out = out + "." + container
        elif ext.lower() not in (".mp4", ".mov", ".mkv"):
            out = out + "." + container
        dirn = os.path.dirname(out)
        if not os.path.isdir(dirn):
            self._err("输出目录不存在", "输出目录不存在：\n%s" % dirn)
            return
        self.v_out.set(out)
        if os.path.exists(out):
            if self.show_dialogs and not messagebox.askyesno(
                    "文件已存在", "输出文件已存在，是否覆盖？\n\n%s" % out):
                return

        try:
            rs = self._build_render_settings()
            vs = self._build_video_settings(rs)
            vs, notes = encode.normalize(vs, self._caps or {})
        except ValueError as e:
            self._err("参数有误", str(e))
            return
        except Exception as e:  # noqa: BLE001
            self._err("参数有误", "无法开始渲染：%s" % e)
            return
        notes = [str(n) for n in (notes or [])]
        if notes:
            self.v_hint.set("参数已自动修正：" + "；".join(notes))
            for n in notes:
                self._log("参数修正：%s" % n)
        self._sync_from_settings(vs)

        self.save_settings()
        self._cancel.clear()
        self.render_state = "running"
        self.frames_done = 0
        self.frames_total = 0
        self._render_t0 = time.time()
        self._last_frame = None
        self.progress.configure(maximum=100, value=0)
        self.v_status.set("准备渲染…")
        self.v_preview_elapsed.set("")
        self._set_busy(True)
        self._log("—" * 46)
        self._log("开始渲染：%s → %s" % (folder, out))
        self._log("编码参数：%s / %s / %s / %d bit / %s / fps %.2f" % (
            vs.codec, vs.container, "%dx%d" % (vs.width, vs.height),
            vs.bit_depth, vs.chroma, vs.fps))
        self._worker = threading.Thread(
            target=self._render_worker,
            args=(rs, vs, out, bool(self.v_save_still.get())),
            name="render", daemon=True)
        self._worker.start()

    def cancel_render(self) -> None:
        if self.render_state != "running":
            return
        if self._cancel.is_set():
            return
        self._cancel.set()
        self.btn_cancel.state(["disabled"])
        self.v_status.set("正在取消…")
        self._log("收到取消请求，正在停止渲染…")

    def _render_worker(self, rs, vs, out: str, save_still: bool) -> None:
        """工作线程：只通过队列和主线程通信；不读取任何 Tk 变量。"""
        q = self._q
        log = lambda m: q.put(("log", str(m)))  # noqa: E731
        log_path = os.path.splitext(out)[0] + ".ffmpeg.log"
        enc = None
        started = False
        last_frame = None
        t0 = time.time()
        try:
            renderer = engine.Renderer(rs)
            renderer.build()
            if self._cancel.is_set():
                q.put(("cancelled", None))
                return
            # 用 build() 后的真实输出尺寸覆盖（源尺寸模式需要）
            try:
                vs.width = int(renderer.W)
                vs.height = int(renderer.H)
                vs.fps = float(rs.fps)
                vs, notes2 = encode.normalize(vs, self._caps or {})
                for n in (notes2 or []):
                    log("参数修正：%s" % n)
            except Exception:  # noqa: BLE001
                pass
            total = int(renderer.n_frames())
            q.put(("total", total))
            log("输出 %d×%d，共 %d 帧（含片尾定格 %d 帧）" % (
                renderer.W, renderer.H, total, int(rs.hold_frames)))
            enc = encode.EncoderPipe(vs, out, ffmpeg=self.ffmpeg_path or "ffmpeg",
                                     log_path=log_path)
            enc.start()
            started = True
            t1 = time.time()
            for i, frame in enumerate(renderer.frames()):
                if self._cancel.is_set():
                    break
                enc.write(frame)
                last_frame = frame
                q.put(("progress", i + 1, total, time.time() - t1))
            if self._cancel.is_set():
                try:
                    enc.cancel()
                except Exception:  # noqa: BLE001
                    pass
                try:
                    enc.close()
                except Exception:  # noqa: BLE001
                    pass
                _remove_file(out)
                _remove_file(log_path)
                q.put(("cancelled", None))
                return
            rc = enc.close()
            enc = None
            if rc != 0:
                _remove_file(out)
                raise RuntimeError(
                    "ffmpeg 编码失败（返回码 %s）。\n请查看日志：%s" % (rc, log_path))
            _remove_file(log_path)
            # 保存成片静帧
            if save_still and last_frame is not None:
                try:
                    from PIL import Image
                    still = os.path.splitext(out)[0] + "_成片.jpg"
                    Image.fromarray(last_frame).save(still, quality=95)
                    log("成片静帧：%s" % still)
                except Exception as e:  # noqa: BLE001
                    log("保存成片静帧失败：%s" % e)
            q.put(("done", out, time.time() - t0))
        except Exception as e:  # noqa: BLE001
            if enc is not None:
                try:
                    enc.cancel()
                except Exception:  # noqa: BLE001
                    pass
                try:
                    enc.close()
                except Exception:  # noqa: BLE001
                    pass
            if started:
                _remove_file(out)
            msg = str(e).strip() or e.__class__.__name__
            q.put(("log", "渲染异常：%s" % traceback.format_exc(limit=3)))
            q.put(("error", msg))

    # 最近写入的一帧（工作线程本地保存，仅供成片静帧使用）
    # ------------------------------------------------------------------ #
    # 预览
    # ------------------------------------------------------------------ #
    def start_preview(self) -> None:
        if self.render_state == "running" or self.preview_state == "running":
            return
        folder = self.v_folder.get().strip()
        if not folder or not os.path.isdir(folder):
            self._err("请先选择素材文件夹", "预览需要先生成素材列表。")
            return
        try:
            rs = self._build_render_settings()
        except ValueError as e:
            self._err("参数有误", str(e))
            return
        except Exception as e:  # noqa: BLE001
            self._err("参数有误", "无法生成预览：%s" % e)
            return
        progress = max(0.0, min(1.0, float(self.v_preview_prog.get()) / 100.0))
        self.preview_state = "running"
        self.btn_preview.state(["disabled"])
        self.btn_render.state(["disabled"])
        self.v_preview_elapsed.set("预览生成中…")
        self._log("生成预览（进度 %d%%）…" % int(round(progress * 100)))
        self._preview_thread = threading.Thread(
            target=self._preview_worker, args=(rs, progress), name="preview", daemon=True)
        self._preview_thread.start()

    def _preview_worker(self, rs, progress: float) -> None:
        t0 = time.time()
        try:
            renderer = engine.Renderer(rs)
            renderer.build()
            img = renderer.preview(progress, max_width=1280)
            self._q.put(("preview_done", img, time.time() - t0))
        except Exception as e:  # noqa: BLE001
            self._q.put(("preview_error", str(e).strip() or e.__class__.__name__))

    def _show_preview_image(self, img, elapsed: float) -> None:
        try:
            from PIL import Image, ImageTk
        except Exception as e:  # noqa: BLE001
            self._log("Pillow 不可用，无法显示预览：%s" % e)
            self.preview_state = "idle"
            self.btn_preview.state(["!disabled"])
            return
        cw = int(self.canvas_preview.cget("width"))
        ch = int(self.canvas_preview.cget("height"))
        w, h = img.size
        scale = min(cw / float(w), ch / float(h), 1.0)
        nw, nh = max(1, int(round(w * scale))), max(1, int(round(h * scale)))
        thumb = img.resize((nw, nh), Image.LANCZOS)
        self._preview_photo = ImageTk.PhotoImage(thumb)
        self.canvas_preview.delete("all")
        self.canvas_preview.create_image((cw - nw) // 2, (ch - nh) // 2,
                                         anchor="nw", image=self._preview_photo)
        self.preview_state = "idle"
        self.v_preview_elapsed.set("预览耗时 %.1f 秒" % elapsed)
        self.btn_preview.state(["!disabled"])
        self.btn_render.state(["!disabled"] if self.ffmpeg_path else ["disabled"])
        self._log("预览完成（%.1f 秒）" % elapsed)

    # ------------------------------------------------------------------ #
    # 队列处理（主线程）
    # ------------------------------------------------------------------ #
    def _poll_queue(self) -> None:
        self._poll_after_id = None
        if not self._alive:
            return
        try:
            while True:
                msg = self._q.get_nowait()
                try:
                    self._dispatch(msg)
                except Exception:  # noqa: BLE001
                    self._log("界面刷新异常：%s" % traceback.format_exc(limit=2))
        except queue.Empty:
            pass
        if self._alive:
            try:
                self._poll_after_id = self.after(100, self._poll_queue)
            except Exception:  # noqa: BLE001
                self._poll_after_id = None

    def _dispatch(self, msg) -> None:
        kind = msg[0]
        if kind == "log":
            self._log(msg[1])
        elif kind == "hint":
            self.v_hint.set(str(msg[1]))
        elif kind == "total":
            self.frames_total = int(msg[1])
            self.progress.configure(maximum=max(1, self.frames_total), value=0)
        elif kind == "progress":
            cur, total, elapsed = int(msg[1]), int(msg[2]), float(msg[3])
            self.frames_done = cur
            self.frames_total = total
            self.progress.configure(maximum=max(1, total), value=min(cur, total))
            eta = 0.0
            if cur > 0:
                eta = elapsed / cur * (total - cur)
            self.v_status.set("第 %d/总 %d 帧 · 已用 %s · 剩余 %s" % (
                min(cur, total), total, _fmt_hms(elapsed), _fmt_hms(eta)))
        elif kind == "done":
            self._on_render_done(str(msg[1]), float(msg[2]))
        elif kind == "cancelled":
            self._on_render_cancelled()
        elif kind == "error":
            self._on_render_error(str(msg[1]))
        elif kind == "preview_done":
            self._show_preview_image(msg[1], float(msg[2]))
        elif kind == "preview_error":
            self._on_preview_error(str(msg[1]))
        else:
            self._log(str(msg))

    def _on_render_done(self, out: str, elapsed: float) -> None:
        self.render_state = "done"
        self.progress.configure(maximum=max(1, self.frames_total),
                                value=self.frames_total or 100)
        self.v_status.set("渲染完成 · 用时 %s · %s" % (_fmt_hms(elapsed), out))
        self._log("渲染完成：%s（用时 %.1f 秒）" % (out, elapsed))
        self._set_busy(False)
        if self.show_dialogs:
            messagebox.showinfo("渲染完成", "视频已输出：\n%s\n\n用时 %.1f 秒" % (out, elapsed))

    def _on_render_cancelled(self) -> None:
        self.render_state = "cancelled"
        self.v_status.set("已取消，未完成的视频文件已删除。")
        self._log("已取消：未完成的视频文件已删除。")
        self.progress.configure(value=0)
        self._set_busy(False)

    def _on_render_error(self, text: str) -> None:
        self.render_state = "error"
        self.v_status.set("渲染失败：%s" % text.splitlines()[0][:120])
        self._log("错误：%s" % text)
        self._set_busy(False)
        if self.show_dialogs:
            messagebox.showerror("渲染失败", text)

    def _on_preview_error(self, text: str) -> None:
        self.preview_state = "idle"
        self.v_preview_elapsed.set("预览失败")
        self.btn_preview.state(["!disabled"])
        self.btn_render.state(["!disabled"] if self.ffmpeg_path else ["disabled"])
        self._log("预览失败：%s" % text)
        if self.show_dialogs:
            messagebox.showerror("预览失败", text)

    # ------------------------------------------------------------------ #
    # 界面状态
    # ------------------------------------------------------------------ #
    def _set_busy(self, busy: bool) -> None:
        if busy:
            self.btn_render.state(["disabled"])
            self.btn_cancel.state(["!disabled"])
            self.btn_preview.state(["disabled"])
        else:
            can_render = (encode is not None) and bool(self.ffmpeg_path)
            self.btn_render.state(["!disabled"] if can_render else ["disabled"])
            self.btn_cancel.state(["disabled"])
            self.btn_preview.state(["!disabled"])

    def _log(self, text: str) -> None:
        text = str(text)
        self.log_lines.append(text)
        if len(self.log_lines) > 4000:
            del self.log_lines[:2000]
        try:
            self.txt_log.configure(state="normal")
            self.txt_log.insert("end", text + "\n")
            self.txt_log.see("end")
            self.txt_log.configure(state="disabled")
        except Exception:  # noqa: BLE001
            pass

    def log_text(self) -> str:
        return "\n".join(self.log_lines)

    def _info(self, title: str, text: str) -> None:
        self._log(text)
        if self.show_dialogs:
            messagebox.showinfo(title, text)

    def _err(self, title: str, text: str) -> None:
        self._log("错误：%s" % text)
        self.v_status.set("错误：%s" % text.splitlines()[0][:120])
        if self.show_dialogs:
            messagebox.showerror(title, text)

    # ------------------------------------------------------------------ #
    def destroy(self) -> None:
        self._alive = False
        try:
            if self._poll_after_id is not None:
                self.after_cancel(self._poll_after_id)
                self._poll_after_id = None
        except Exception:  # noqa: BLE001
            pass
        try:
            if self.render_state == "running":
                self._cancel.set()
        except Exception:  # noqa: BLE001
            pass
        try:
            self.save_settings()
        except Exception:  # noqa: BLE001
            pass
        try:
            super().destroy()
        except Exception:  # noqa: BLE001
            pass

    def _on_close(self) -> None:
        if self.render_state == "running":
            if self.show_dialogs and not messagebox.askyesno(
                    "正在渲染", "渲染尚未完成，确定退出并取消吗？"):
                return
            self._cancel.set()
            # 给工作线程一点时间取消编码、删除半成品
            try:
                if self._worker is not None and self._worker.is_alive():
                    self._worker.join(3.0)
            except Exception:  # noqa: BLE001
                pass
        self.destroy()


def main() -> None:
    App().mainloop()


if __name__ == "__main__":
    main()
