#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""RANGEDL — 多线程分段下载器（tkinter 界面）。

下载引擎见同目录 engine.py（HTTP Range 动态分段 / 连接复用 / 断点续传）。
"""
from __future__ import annotations

import ctypes
import json
import os
import sys
import time
import queue
import tkinter as tk
import tkinter.font as tkfont
from dataclasses import dataclass, field
from pathlib import Path
from tkinter import filedialog

if getattr(sys, "frozen", False):
    APP_DIR = Path(sys.executable).resolve().parent      # 可写目录：exe 所在目录
    RES_DIR = Path(getattr(sys, "_MEIPASS", APP_DIR))    # 只读资源目录（打包进 exe）
else:
    APP_DIR = Path(__file__).resolve().parent
    RES_DIR = APP_DIR
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

STATUS_QUEUED = "queued"
STATUS_DOWNLOADING = "downloading"
STATUS_PAUSED = "paused"
STATUS_DONE = "done"
STATUS_ERROR = "error"


try:
    from bridge import BridgeServer, DEFAULT_PORT as BRIDGE_PORT  # type: ignore
except Exception:  # 桥接模块缺失时界面仍可用，只是不能接管浏览器下载
    BridgeServer = None  # type: ignore
    BRIDGE_PORT = 53996
try:
    from engine import DownloadManager, Segment, TaskInfo  # type: ignore
except Exception:  # 引擎尚未就绪时也能预览界面
    DownloadManager = None  # type: ignore

    @dataclass
    class Segment:  # type: ignore
        start: int
        end: int
        pos: int

        @property
        def remaining(self) -> int:
            return max(0, self.end - self.pos + 1)

        @property
        def size(self) -> int:
            return self.end - self.start + 1

    @dataclass
    class TaskInfo:  # type: ignore
        id: str
        url: str
        save_dir: str
        filename: str
        total: int = 0
        downloaded: int = 0
        status: str = STATUS_QUEUED
        speed: float = 0.0
        eta: float | None = None
        error: str = ""
        segments: list = field(default_factory=list)

# ---------------------------------------------------------------- 调色板 ----
BG0 = "#0d0f1a"      # 窗口底
BG1 = "#181b2e"      # 面板
BG2 = "#232846"      # 卡片/输入框
BG3 = "#31385f"      # 高亮
LINE_L = "#4a5a9c"   # 亮描边
LINE_D = "#05060c"   # 暗描边
TEXT = "#f4f4f4"
DIM = "#8b96bd"
DIM2 = "#5a6590"
YEL = "#ffcd75"
ORG = "#ef7d57"
RED = "#e43b44"
GRN = "#a7f070"
CYN = "#41a6f6"
PNK = "#ff77a8"
PRP = "#9b7bff"
MINT = "#73eff7"

SEG_COLORS = [CYN, YEL, GRN, ORG, PNK, PRP, MINT, "#f6757a", "#a7f070", "#5ad6ff"]
SEG_COLORS = [CYN, YEL, GRN, ORG, PNK, PRP, MINT, "#f6757a"]

STATUS_META = {
    STATUS_QUEUED: ("排队中", CYN),
    STATUS_DOWNLOADING: ("下载中", GRN),
    STATUS_PAUSED: ("已暂停", YEL),
    STATUS_DONE: ("已完成", MINT),
    STATUS_ERROR: ("出错", RED),
}
STATUS_ORDER = [STATUS_DOWNLOADING, STATUS_QUEUED, STATUS_PAUSED, STATUS_ERROR, STATUS_DONE]

# ---------------------------------------------------------------- 字体 ----
F_TITLE: tkfont.Font | None = None   # 拉丁大标题 Press Start 2P
F_BODY: tkfont.Font | None = None    # 中文正文 12px 像素
F_BOLD: tkfont.Font | None = None    # 小标题
F_SMALL: tkfont.Font | None = None

def set_dpi_aware() -> None:
    """让 Tk 按物理像素工作，避免 125%/150% 缩放下窗口超出屏幕、像素字体发虚。"""
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)  # PROCESS_PER_MONITOR_DPI_AWARE
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass

def set_app_user_model_id() -> None:
    """给进程一个显式的 AppUserModelID，让任务栏不再显示 pythonw/IDLE 的图标和名字。"""
    try:
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("RangeDL.Desktop.App")
    except Exception:
        pass


def apply_window_icon(root: tk.Tk) -> None:
    """设置窗口与任务栏图标（big + small）。需要在窗口创建后调用。"""
    icon = RES_DIR / "assets" / "icon.ico"
    if not icon.exists():
        return
    try:
        root.iconbitmap(str(icon))
    except Exception:
        pass
    try:
        root.update_idletasks()
        frame = root.wm_frame()
        hwnd = int(frame, 16) if frame.lower().startswith("0x") else int(frame)
        if not hwnd:
            return
        user32 = ctypes.windll.user32
        user32.LoadImageW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p, ctypes.c_uint,
                                      ctypes.c_int, ctypes.c_int, ctypes.c_uint]
        user32.LoadImageW.restype = ctypes.c_void_p
        user32.SendMessageW.argtypes = [ctypes.c_void_p, ctypes.c_uint, ctypes.c_size_t,
                                        ctypes.c_ssize_t]
        user32.SendMessageW.restype = ctypes.c_ssize_t
        WM_SETICON = 0x0080
        IMAGE_ICON = 1
        LR_LOADFROMFILE = 0x10
        for size, which in ((16, 0), (32, 1)):
            hicon = user32.LoadImageW(None, str(icon), IMAGE_ICON, size, size, LR_LOADFROMFILE)
            if hicon:
                user32.SendMessageW(hwnd, WM_SETICON, which, hicon)
    except Exception:
        pass


def register_fonts() -> tuple[str, str]:
    """把 assets/fonts 下的 ttf 注册到当前进程（无需安装到系统）。"""
    fams = set(tkfont.families())
    pixel_name = "Fusion Pixel 12px Prop zh-Hans"
    latin_name = "Press Start 2P"
    font_dir = RES_DIR / "assets" / "fonts"
    files = {
        "fusion-pixel-12px-proportional-zh_hans.ttf": pixel_name,
        "PressStart2P-Regular.ttf": latin_name,
    }
    for fn, fam in files.items():
        p = font_dir / fn
        if p.exists() and fam not in fams:
            try:
                ctypes.windll.gdi32.AddFontResourceExW(str(p), 0x10, 0)  # FR_PRIVATE
            except Exception:
                pass
    return pixel_name, latin_name


def init_fonts(root: tk.Tk) -> None:
    global F_TITLE, F_BODY, F_BOLD, F_SMALL
    pixel_name, latin_name = register_fonts()
    fams = set(tkfont.families(root))
    cn = pixel_name if pixel_name in fams else "SimSun"
    en = latin_name if latin_name in fams else "Consolas"
    F_TITLE = tkfont.Font(root=root, family=en, size=-16)
    F_BODY = tkfont.Font(root=root, family=cn, size=-12)
    F_BOLD = tkfont.Font(root=root, family=cn, size=-16)
    F_SMALL = tkfont.Font(root=root, family=cn, size=-12)


# ---------------------------------------------------------------- 颜色工具 ----
def _clamp255(v: float) -> int:
    return max(0, min(255, int(round(v))))


def hex2rgb(h: str) -> tuple[int, int, int]:
    h = h.lstrip("#")
    return int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16)


def rgb2hex(r: float, g: float, b: float) -> str:
    return f"#{_clamp255(r):02x}{_clamp255(g):02x}{_clamp255(b):02x}"


def blend(c1: str, c2: str, t: float) -> str:
    r1, g1, b1 = hex2rgb(c1)
    r2, g2, b2 = hex2rgb(c2)
    return rgb2hex(r1 + (r2 - r1) * t, g1 + (g2 - g1) * t, b1 + (b2 - b1) * t)


def shade(c: str, k: float) -> str:
    """k<1 变暗，k>1 变亮（被压得太暗时保底）"""
    r, g, b = hex2rgb(c)
    if k <= 1:
        return rgb2hex(r * k, g * k, b * k)
    t = min(1.0, k - 1)
    return rgb2hex(r + (255 - r) * t, g + (255 - g) * t, b + (255 - b) * t)


# ---------------------------------------------------------------- 文本格式 ----
def fmt_size(n: float) -> str:
    if n is None or n < 0:
        return "-"
    v = float(n)
    for u in ("B", "KB", "MB", "GB", "TB"):
        if v < 1024 or u == "TB":
            return f"{int(v)} B" if u == "B" else f"{v:.1f} {u}"
        v /= 1024.0
    return "-"


def fmt_speed(n: float) -> str:
    return fmt_size(n) + "/s"


def fmt_eta(sec: float | None) -> str:
    if sec is None or sec < 0:
        return "--:--"
    s = int(sec)
    if s >= 3600:
        return f"{s // 3600}:{s % 3600 // 60:02d}:{s % 60:02d}"
    return f"{s // 60:02d}:{s % 60:02d}"


def ellipsize(text: str, font: tkfont.Font, max_px: int) -> str:
    if max_px <= 0:
        return ""
    if font.measure(text) <= max_px:
        return text
    t = text
    while t and font.measure(t + "…") > max_px:
        t = t[:-1]
    return (t + "…") if t else "…"


# ---------------------------------------------------------------- 绘制原语 ----
def draw_pixel_button(cv: tk.Canvas, x: float, y: float, w: float, h: float, text: str, *,
                      base: str, fg: str, font: tkfont.Font, tags: tuple = (),
                      hover: bool = False, disabled: bool = False,
                      text_pad: int = 0) -> None:
    """经典 8-bit 斜角按钮：黑外框 + 亮上左/暗下右 2px 边。"""
    outer = LINE_D
    cv.create_rectangle(x, y, x + w, y + h, fill=outer, outline="", tags=tags)
    if disabled:
        cv.create_rectangle(x + 1, y + 1, x + w - 1, y + h - 1, fill=shade(base, 0.35),
                            outline="", tags=tags)
        cv.create_text(x + w / 2, y + h / 2 + text_pad, text=text, fill=DIM2, font=font,
                       anchor="center", tags=tags)
        return
    body = shade(base, 1.18) if hover else base
    lite = shade(base, 1.55 if hover else 1.35)
    dark = shade(base, 0.45)
    cv.create_rectangle(x + 1, y + 1, x + w - 1, y + h - 1, fill=body, outline="", tags=tags)
    cv.create_rectangle(x + 1, y + 1, x + w - 1, y + 3, fill=lite, outline="", tags=tags)       # 上亮边
    cv.create_rectangle(x + 1, y + 1, x + 3, y + h - 1, fill=lite, outline="", tags=tags)       # 左亮边
    cv.create_rectangle(x + 1, y + h - 3, x + w - 1, y + h - 1, fill=dark, outline="", tags=tags)  # 下暗边
    cv.create_rectangle(x + w - 3, y + 1, x + w - 1, y + h - 1, fill=dark, outline="", tags=tags)  # 右暗边
    cv.create_text(x + w / 2, y + h / 2 + text_pad, text=text, fill=fg, font=font,
                   anchor="center", tags=tags)


def draw_panel(cv: tk.Canvas, x: float, y: float, w: float, h: float, *,
               fill: str = BG1, tags: tuple = ()) -> None:
    cv.create_rectangle(x, y, x + w, y + h, fill=LINE_D, outline="", tags=tags)
    cv.create_rectangle(x + 1, y + 1, x + w - 1, y + h - 1, fill=fill, outline="", tags=tags)
    cv.create_line(x + 2, y + 1, x + w - 2, y + 1, fill=LINE_L, tags=tags)
    cv.create_line(x + 1, y + 2, x + 1, y + h - 2, fill=LINE_L, tags=tags)


class PixelButton(tk.Canvas):
    """独立可点击的像素按钮（用于工具条）。"""
    def __init__(self, master, text: str, command=None, *, width: int = 92, height: int = 34,
                 base: str = CYN, fg: str = BG0, font: tkfont.Font | None = None, bg: str = BG0):
        super().__init__(master, width=width, height=height, bg=bg, highlightthickness=0,
                         bd=0, cursor="hand2")
        self._text = text
        self._cmd = command
        self._base = base
        self._fg = fg
        self._font = font or F_BODY
        self._bw = width
        self._bh = height
        self._hover = False
        self._down = False
        self._enabled = True
        self.bind("<Enter>", self._on_enter)
        self.bind("<Leave>", self._on_leave)
        self.bind("<ButtonPress-1>", self._on_press)
        self.bind("<ButtonRelease-1>", self._on_release)
        self._draw()

    def set_enabled(self, flag: bool) -> None:
        self._enabled = flag
        self.configure(cursor="hand2" if flag else "arrow")
        self._draw()

    def _draw(self) -> None:
        self.delete("all")
        draw_pixel_button(self, 0, 0, self._bw, self._bh, self._text, base=self._base,
                          fg=self._fg, font=self._font, hover=self._hover,
                          disabled=not self._enabled, text_pad=1 if self._down else 0)

    def _on_enter(self, _e):
        self._hover = True
        self._draw()

    def _on_leave(self, _e):
        self._hover = False
        self._down = False
        self._draw()

    def _on_press(self, _e):
        if not self._enabled:
            return
        self._down = True
        self._draw()

    def _on_release(self, e):
        was_down = self._down
        self._down = False
        self._draw()
        if was_down and self._enabled and 0 <= e.x <= self._bw and 0 <= e.y <= self._bh:
            if self._cmd:
                self._cmd()

# ---------------------------------------------------------------- 演示引擎 ----
class DemoManager:
    """RANGEDL_DEMO=1 或引擎缺失时用来预览界面的假引擎。"""

    def __init__(self, connections: int = 8):
        self.connections = connections
        self._t0 = time.time()
        self._last = self._t0
        self._tasks: list[TaskInfo] = []
        self._build()

    def _build(self) -> None:
        def segs(total: int, parts: list[float]) -> list[Segment]:
            out, n = [], len(parts)
            step = total // n
            for i, p in enumerate(parts):
                s = i * step
                e = total - 1 if i == n - 1 else (i + 1) * step - 1
                out.append(Segment(s, e, s + int((e - s + 1) * p)))
            return out

        total1 = 5_400_000_000
        self._tasks.append(TaskInfo(
            id="demo1", url="https://releases.ubuntu.com/24.04/ubuntu-24.04.1-desktop-amd64.iso",
            save_dir=str(Path.home() / "Downloads"), filename="ubuntu-24.04.1-desktop-amd64.iso",
            total=total1, downloaded=int(total1 * 0.36),
            status=STATUS_DOWNLOADING, speed=48_200_000.0, eta=70.2, error="",
            segments=segs(total1, [0.72, 0.55, 0.40, 0.28, 0.18, 0.09, 0.02, 0.0])))
        total2 = 1_480_000_000
        self._tasks.append(TaskInfo(
            id="demo2", url="https://example.com/episode-07-1080p.mp4",
            save_dir=str(Path.home() / "Downloads"), filename="episode-07-1080p.mp4",
            total=total2, downloaded=int(total2 * 0.42),
            status=STATUS_PAUSED, speed=0.0, eta=None, error="",
            segments=segs(total2, [0.93, 0.71, 0.40, 0.12])))
        total3 = 366_000_000
        self._tasks.append(TaskInfo(
            id="demo3", url="https://example.com/blender-4.2.3-windows-x64.zip",
            save_dir=str(Path.home() / "Downloads"), filename="blender-4.2.3-windows-x64.zip",
            total=total3, downloaded=total3, status=STATUS_DONE, speed=0.0, eta=None, error="",
            segments=segs(total3, [1.0])))
        total4 = 28_000_000
        self._tasks.append(TaskInfo(
            id="demo4", url="https://example.com/broken-link.zip",
            save_dir=str(Path.home() / "Downloads"), filename="broken-link.zip",
            total=total4, downloaded=3_100_000, status=STATUS_ERROR, speed=0.0, eta=None,
            error="连接超时：服务器没有响应 (重试 3 次后放弃)",
            segments=segs(total4, [0.11])))

    def set_connections(self, n: int) -> None:
        self.connections = max(1, min(32, int(n)))

    def add(self, url: str, save_dir: str, filename: str | None = None) -> str:
        tid = f"demo{len(self._tasks) + 1}"
        name = filename or (url.rstrip("/").split("/")[-1] or "download.bin")
        total = 96_000_000
        segs = [Segment(0, total - 1, 0)]
        self._tasks.insert(0, TaskInfo(
            id=tid, url=url, save_dir=save_dir, filename=name, total=total, downloaded=0,
            status=STATUS_DOWNLOADING, speed=0.0, eta=None, error="", segments=segs))
        return tid

    def pause(self, tid: str) -> None:
        for t in self._tasks:
            if t.id == tid and t.status in (STATUS_DOWNLOADING, STATUS_QUEUED):
                t.status = STATUS_PAUSED
                t.speed = 0.0

    def resume(self, tid: str) -> None:
        for t in self._tasks:
            if t.id == tid and t.status in (STATUS_PAUSED, STATUS_ERROR):
                t.status = STATUS_DOWNLOADING
                t.error = ""

    def remove(self, tid: str, delete_file: bool = False) -> None:
        self._tasks = [t for t in self._tasks if t.id != tid]

    def get_tasks(self) -> list[TaskInfo]:
        now = time.time()
        dt = max(0.0, now - self._last)
        self._last = now
        for t in self._tasks:
            if t.status == STATUS_DOWNLOADING and t.total:
                if t.speed <= 0:
                    t.speed = 32_000_000.0
                gain = int(t.speed * dt)
                t.downloaded = min(t.total, t.downloaded + gain)
                # 演示：把增量摊到主要未完成段
                rem = t.total - t.downloaded
                if rem <= 0:
                    t.status = STATUS_DONE
                    for s in t.segments:
                        s.pos = s.end + 1
                    t.speed = 0.0
                else:
                    active = [s for s in t.segments if s.pos <= s.end]
                    for i, s in enumerate(active):
                        share = gain // max(1, len(active)) + (gain % max(1, len(active)) if i == 0 else 0)
                        s.pos = min(s.end + 1, s.pos + share)
                t.eta = (t.total - t.downloaded) / t.speed if t.speed > 0 else None
        return [TaskInfo(**{f: (list(getattr(t, f)) if f == "segments" else getattr(t, f))
                            for f in t.__dataclass_fields__}) for t in self._tasks]

    def shutdown(self) -> None:
        pass


# ---------------------------------------------------------------- 主界面 ----
ROW_H = 96
CARD_H = 86


class App:
    def __init__(self, root: tk.Tk, demo: bool = False):
        self.root = root
        self.demo = demo or DownloadManager is None
        self.tasks: list[TaskInfo] = []
        self.hover: tuple[str, str] | None = None  # (act, task_id)
        self._threads_hover: str | None = None
        self._tick_id: str | None = None
        self._cfg = self._load_cfg()
        self._connections = max(1, min(32, int(self._cfg.get("connections", 8))))
        self._save_dir = self._cfg.get("save_dir") or str(Path.home() / "Downloads")

        if self.demo:
            self.manager = DemoManager(self._connections)
        else:
            self.manager = DownloadManager(connections=self._connections)  # type: ignore

        self._build_ui()
        self._bind_events()
        self._incoming: "queue.Queue[str]" = queue.Queue()
        self.bridge = None
        if BridgeServer is not None and not self.demo:
            try:
                b = BridgeServer(self._incoming.put)
                if b.start():
                    self.bridge = b
            except Exception:
                self.bridge = None
        self._tick()

    # ---------------------------------------------- 配置
    def _load_cfg(self) -> dict:
        try:
            return json.loads((APP_DIR / "config.json").read_text(encoding="utf-8"))
        except Exception:
            return {}

    def _save_cfg(self) -> None:
        try:
            (APP_DIR / "config.json").write_text(
                json.dumps({"connections": self._connections, "save_dir": self._save_dir},
                           ensure_ascii=False, indent=2), encoding="utf-8")
        except Exception:
            pass

    # ---------------------------------------------- UI 构建
    def _build_ui(self) -> None:
        r = self.root
        r.title("RANGEDL · 多线程分段下载器")
        r.configure(bg=BG0)
        r.geometry("1180x760+40+20")
        r.minsize(960, 600)

        # 顶部横幅
        self.banner = tk.Canvas(r, height=78, bg=BG0, highlightthickness=0, bd=0)
        self.banner.pack(fill="x", side="top")

        # 工具条
        tb = tk.Frame(r, bg=BG0)
        tb.pack(fill="x", side="top", padx=12, pady=(2, 8))
        tb.columnconfigure(1, weight=1)

        lbl_style = dict(bg=BG0, fg=DIM, font=F_BODY, anchor="w")
        tk.Label(tb, text="URL", **lbl_style).grid(row=0, column=0, sticky="w", padx=(2, 10), pady=6)
        self.url_var = tk.StringVar()
        self.url_entry = tk.Entry(tb, textvariable=self.url_var, bg=BG1, fg=TEXT,
                                  insertbackground=YEL, relief="flat", bd=0,
                                  highlightthickness=2, highlightbackground=LINE_L,
                                  highlightcolor=YEL, font=F_BODY)
        self.url_entry.grid(row=0, column=1, sticky="ew", ipady=8, pady=6)
        self.add_btn = PixelButton(tb, "开始下载", self._on_add, width=104, height=36,
                                   base=YEL, fg=BG0, font=F_BODY)
        self.add_btn.grid(row=0, column=2, sticky="e", padx=(10, 0), pady=6)

        tk.Label(tb, text="DIR", **lbl_style).grid(row=1, column=0, sticky="w", padx=(2, 10), pady=6)
        self.dir_var = tk.StringVar(value=self._save_dir)
        self.dir_entry = tk.Entry(tb, textvariable=self.dir_var, bg=BG1, fg=TEXT,
                                  insertbackground=YEL, relief="flat", bd=0,
                                  highlightthickness=2, highlightbackground=LINE_L,
                                  highlightcolor=YEL, font=F_BODY)
        self.dir_entry.grid(row=1, column=1, sticky="ew", ipady=8, pady=6)
        self.browse_btn = PixelButton(tb, "选择目录", self._on_browse, width=104, height=36,
                                      base=BG3, fg=TEXT, font=F_BODY)
        self.browse_btn.grid(row=1, column=2, sticky="e", padx=(10, 0), pady=6)

        # 任务列表
        list_wrap = tk.Frame(r, bg=BG0)
        list_wrap.pack(fill="both", expand=True, padx=12)
        self.list_cv = tk.Canvas(list_wrap, bg=BG0, highlightthickness=0, bd=0,
                                 yscrollincrement=28)
        self.list_cv.pack(fill="both", expand=True)

        # 底部状态栏
        foot_line = tk.Frame(r, bg=LINE_D, height=2)
        foot_line.pack(fill="x", side="bottom")
        self.footer = tk.Frame(r, bg=BG1, height=30)
        self.footer.pack(fill="x", side="bottom")
        self.foot_left = tk.Label(self.footer, text="", bg=BG1, fg=DIM, font=F_BODY)
        self.foot_left.pack(side="left", padx=14, pady=4)
        self.foot_right = tk.Label(self.footer, text="RANGEDL v1.0 · HTTP Range 动态分段引擎",
                                   bg=BG1, fg=DIM2, font=F_BODY)
        self.foot_right.pack(side="right", padx=14, pady=4)

        self.banner.bind("<Configure>", lambda e: self._draw_banner())
        self.banner.bind("<Button-1>", self._on_banner_click)
        self.banner.bind("<Motion>", self._on_banner_motion)
        self.list_cv.bind("<Button-1>", self._on_list_click)
        self.list_cv.bind("<Motion>", self._on_list_motion)
        self.list_cv.bind("<MouseWheel>", self._on_wheel)
        self.list_cv.bind("<Configure>", lambda e: self._draw_list())
        self.root.bind("<Return>", lambda e: self._on_add())

    def _bind_events(self) -> None:
        pass

    # ---------------------------------------------- 动作
    def _on_browse(self) -> None:
        d = filedialog.askdirectory(initialdir=self.dir_var.get() or str(Path.home()), title="选择保存目录")
        if d:
            self.dir_var.set(str(Path(d)))
            self._save_dir = str(Path(d))
            self._save_cfg()

    def _on_add(self) -> None:
        url = self.url_var.get().strip()
        if not url:
            self._flash_status("请先输入下载链接 URL")
            return
        if not (url.startswith("http://") or url.startswith("https://")):
            self._flash_status("仅支持 http:// 或 https:// 开头的链接")
            return
        save_dir = self.dir_var.get().strip() or str(Path.home() / "Downloads")
        try:
            Path(save_dir).mkdir(parents=True, exist_ok=True)
        except Exception as exc:
            self._flash_status(f"无法创建目录：{exc}")
            return
        self._save_dir = save_dir
        self._save_cfg()
        try:
            self.manager.add(url, save_dir)
        except Exception as exc:
            self._flash_status(f"添加失败：{exc}")
            return
        self.url_var.set("")
        self._refresh()

    def _flash_status(self, msg: str) -> None:
        self.foot_right.configure(text="▲ " + msg, fg=YEL)
        self.root.after(3500, lambda: self.foot_right.configure(
            text="RANGEDL v1.0 · HTTP Range 动态分段引擎", fg=DIM2))

    def _change_threads(self, delta: int) -> None:
        n = max(1, min(32, self._connections + delta))
        if n == self._connections:
            return
        self._connections = n
        self._save_cfg()
        try:
            self.manager.set_connections(n)
        except Exception:
            pass
        self._draw_banner()

    def _task_action(self, act: str, tid: str) -> None:
        task = next((t for t in self.tasks if t.id == tid), None)
        if task is None:
            return
        try:
            if act == "pause":
                self.manager.pause(tid)
            elif act == "resume":
                self.manager.resume(tid)
            elif act == "delete":
                delete_file = task.status != STATUS_DONE
                self.manager.remove(tid, delete_file=delete_file)
        except Exception as exc:
            self._flash_status(f"操作失败：{exc}")
        self._refresh()

    # ---------------------------------------------- 事件
    def _hit_action(self, cv: tk.Canvas) -> tuple[str, str] | None:
        item = cv.find_withtag("current")
        if not item:
            return None
        tags = cv.gettags(item[0])
        act = tid = None
        for t in tags:
            if t.startswith("act:"):
                act = t[4:]
            elif t.startswith("id:"):
                tid = t[3:]
        if act and tid:
            return act, tid
        return None

    def _on_list_click(self, _e) -> None:
        hit = self._hit_action(self.list_cv)
        if hit:
            self._task_action(*hit)

    def _on_list_motion(self, _e) -> None:
        hit = self._hit_action(self.list_cv)
        if hit != self.hover:
            self.hover = hit
            self._draw_list()

    def _on_wheel(self, e) -> None:
        self.list_cv.yview_scroll(int(-e.delta / 120) * 3, "units")

    def _on_banner_click(self, e) -> None:
        item = self.banner.find_withtag("current")
        tags = self.banner.gettags(item[0]) if item else ()
        if "act:conn-" in tags:
            self._change_threads(-1)
        elif "act:conn+" in tags:
            self._change_threads(+1)

    def _on_banner_motion(self, _e) -> None:
        item = self.banner.find_withtag("current")
        tags = self.banner.gettags(item[0]) if item else ()
        h = None
        for t in tags:
            if t.startswith("act:conn"):
                h = t
        if h != self._threads_hover:
            self._threads_hover = h
            self._draw_banner()

    # ---------------------------------------------- 绘制：横幅
    def _draw_banner(self) -> None:
        cv = self.banner
        w = cv.winfo_width() or 1180
        cv.delete("all")
        cv.create_rectangle(0, 0, w, 74, fill=BG1, outline="")
        cv.create_rectangle(0, 0, w, 2, fill=BG3, outline="")
        cv.create_rectangle(0, 72, w, 74, fill=LINE_D, outline="")
        # 像素 logo：下载箭头（16x16 网格，每格 2px）
        self._draw_logo(cv, 18, 20)
        # 标题 + 阴影
        cv.create_text(62 + 2, 24 + 2, text="RANGEDL", font=F_TITLE, fill=LINE_D, anchor="w")
        cv.create_text(62, 24, text="RANGEDL", font=F_TITLE, fill=YEL, anchor="w")
        cv.create_text(62, 50, text="多线程分段下载器 · HTTP Range 动态分段", font=F_BODY,
                       fill=DIM, anchor="w")
        # 线程数控件
        cx = w - 336
        cv.create_text(cx, 20, text="线程数", font=F_BODY, fill=DIM, anchor="w")
        tags_m = ("act:conn-",)
        tags_p = ("act:conn+",)
        draw_pixel_button(cv, cx, 34, 28, 28, "−", base=BG3, fg=TEXT, font=F_BOLD,
                          tags=tags_m, hover=self._threads_hover == "act:conn-")
        cv.create_rectangle(cx + 32, 34, cx + 82, 62, fill=BG2, outline=LINE_D)
        cv.create_line(cx + 34, 62, cx + 80, 62, fill=LINE_L)
        cv.create_text(cx + 57, 47, text=f"{self._connections:02d}", font=F_BODY, fill=CYN, anchor="center")
        draw_pixel_button(cv, cx + 86, 34, 28, 28, "+", base=BG3, fg=TEXT, font=F_BOLD,
                          tags=tags_p, hover=self._threads_hover == "act:conn+")
        # 总速度
        total_speed = sum(t.speed for t in self.tasks if t.status == STATUS_DOWNLOADING)
        cv.create_text(w - 20, 20, text="总速度", font=F_BODY, fill=DIM, anchor="e")
        cv.create_text(w - 20, 44, text="▼ " + fmt_speed(total_speed), font=F_BOLD,
                       fill=GRN, anchor="e")

    def _draw_logo(self, cv: tk.Canvas, x: int, y: int) -> None:
        u = 2  # 每格像素大小
        art = [
            ".....##.....",
            ".....##.....",
            ".....##.....",
            ".....##.....",
            "..#..##..#..",
            "..##.##.##..",
            "...#####....",
            "....###.....",
            ".....#......",
            ".....#......",
            "............",
            "##........##",
            ".##########.",
        ]
        cols = {"#": YEL}
        # 底座单独用青色
        for j, row in enumerate(art):
            for i, ch in enumerate(row):
                if ch != "#":
                    continue
                col = CYN if j >= 10 else cols[ch]
                cv.create_rectangle(x + i * u, y + j * u, x + i * u + u - 1, y + j * u + u - 1,
                                    fill=col, outline="")

    # ---------------------------------------------- 绘制：列表
    def _draw_list(self) -> None:
        cv = self.list_cv
        w = cv.winfo_width() or 1150
        h = cv.winfo_height() or 500
        cv.delete("all")
        tasks = self.tasks
        # 顶部小标题
        cv.create_text(16, 18, text="任务列表", font=F_BOLD, fill=LINE_L, anchor="w")
        cv.create_text(w - 16, 18, text=f"{len(tasks)} 个任务", font=F_BODY, fill=DIM2, anchor="e")

        if not tasks:
            self._draw_empty(cv, w, h)
            cv.configure(scrollregion=(0, 0, w, h))
            return

        y = 36
        for t in tasks:
            self._draw_task_row(cv, 10, y, w - 20, t)
            y += ROW_H
        total_h = y + 8
        cv.configure(scrollregion=(0, 0, w, max(total_h, h)))
        # 滚动条（内容超出时）
        if total_h > h:
            top, bottom = cv.yview()
            sb_x = w - 9
            cv.create_rectangle(sb_x, 34, sb_x + 6, h - 6, fill=BG1, outline=LINE_D)
            cv.create_rectangle(sb_x + 1, 35 + (h - 44) * top, sb_x + 5,
                                35 + (h - 44) * bottom, fill=LINE_L, outline="")

    def _draw_empty(self, cv: tk.Canvas, w: int, h: int) -> None:
        cx, cy = w // 2, max(140, h // 2 - 20)
        # 像素箱子图标
        u = 3
        box = [
            "....########....",
            "...##########...",
            "..############..",
            ".##############.",
            "################",
            "#..............#",
            "#..########....#",
            "#..#......#....#",
            "#..#......#....#",
            "#..............#",
            "################",
        ]
        for j, row in enumerate(box):
            for i, ch in enumerate(row):
                if ch == "#":
                    cv.create_rectangle(cx - 8 * u + i * u, cy - 44 + j * u,
                                        cx - 8 * u + i * u + u - 1, cy - 44 + j * u + u - 1,
                                        fill=BG2, outline="")
        # 向下箭头塞进箱子
        for i, ch in enumerate("....##...."):
            pass
        cv.create_rectangle(cx - 3, cy - 12, cx + 3, cy + 4, fill=YEL, outline="")
        cv.create_rectangle(cx - 9, cy + 4, cx + 9, cy + 7, fill=YEL, outline="")
        cv.create_rectangle(cx - 6, cy + 7, cx + 6, cy + 10, fill=YEL, outline="")
        cv.create_text(cx, cy + 40, text="还没有任务，输入一个 URL 开始下载吧", font=F_BOLD,
                       fill=DIM, anchor="center")
        cv.create_text(cx, cy + 62, text="IDM 同款原理：多线程 Range 动态分段 · 断点续传", font=F_BODY,
                       fill=DIM2, anchor="center")

    def _draw_task_row(self, cv: tk.Canvas, x: float, y: float, w: float, t: TaskInfo) -> None:
        label, col = STATUS_META.get(t.status, (t.status, DIM))
        # 卡片底
        draw_panel(cv, x, y, w, CARD_H, fill=BG1)
        # 左侧状态色条
        cv.create_rectangle(x + 2, y + 2, x + 6, y + CARD_H - 2, fill=col, outline="")
        cv.create_rectangle(x + 2, y + 2, x + 6, y + CARD_H - 2, fill="", outline=LINE_D)

        # 第一行：文件名 + 大小
        name = ellipsize(t.filename or "（未知文件）", F_BOLD, int(w - 340))
        cv.create_text(x + 18, y + 14, text=name, font=F_BOLD, fill=TEXT, anchor="w")
        if t.total > 0:
            size_txt = f"{fmt_size(t.downloaded)} / {fmt_size(t.total)}  ({t.downloaded * 100 // max(1, t.total)}%)"
        else:
            size_txt = fmt_size(t.downloaded)
        cv.create_text(x + w - 16, y + 16, text=size_txt, font=F_BODY, fill=DIM, anchor="e")

        # 状态徽章
        bw, bh = 78, 22
        bx1 = x + 18
        by1 = y + 32
        cv.create_rectangle(bx1, by1, bx1 + bw, by1 + bh, fill=shade(col, 0.25), outline=LINE_D)
        cv.create_rectangle(bx1 + 1, by1 + 1, bx1 + bw - 1, by1 + 1, fill=shade(col, 0.55), outline="")
        cv.create_text(bx1 + bw / 2, by1 + bh / 2 + 1, text=label, font=F_BODY, fill=col, anchor="center")

        # 第二行：分段进度条 + ETA
        bar_x = x + 104
        bar_y = y + 33
        bar_w = max(80, int(w - 104 - 220))
        bar_h = 20
        self._draw_progress(cv, bar_x, bar_y, bar_w, bar_h, t)
        eta_x = x + w - 16
        eta_txt = ""
        if t.status == STATUS_DOWNLOADING:
            eta_txt = "剩余 " + fmt_eta(t.eta)
        elif t.status == STATUS_DONE:
            eta_txt = "完成"
        elif t.status == STATUS_PAUSED:
            eta_txt = "已暂停"
        elif t.status == STATUS_ERROR:
            eta_txt = "失败"
        if eta_txt:
            cv.create_text(eta_x, bar_y + bar_h / 2, text=eta_txt, font=F_BODY,
                           fill=col if t.status != STATUS_DOWNLOADING else DIM, anchor="e")

        # 第三行：速度 / 目录 / 错误信息
        if t.status == STATUS_ERROR and t.error:
            msg = ellipsize("! " + t.error, F_BODY, int(w - 260))
            cv.create_text(x + 18, y + 72, text=msg, font=F_BODY, fill=RED, anchor="w")
        else:
            if t.status == STATUS_DOWNLOADING and t.speed > 0:
                sp_txt = "▼ " + fmt_speed(t.speed)
                sp_col = GRN
            else:
                sp_txt = "· 0 B/s"
                sp_col = DIM2
            cv.create_text(x + 18, y + 74, text=sp_txt, font=F_BODY, fill=sp_col, anchor="w")
            dir_txt = ellipsize(t.save_dir + "/" + t.filename, F_BODY, int(w - 18 - 150 - 190))
            cv.create_text(x + 142, y + 74, text=dir_txt, font=F_BODY, fill=DIM2, anchor="w")

        # 操作按钮（右下角）
        btn_y = y + CARD_H - 30
        bw2, bh2 = 78, 26
        act1, txt1, base1, fg1 = "", "", "", ""
        if t.status in (STATUS_DOWNLOADING, STATUS_QUEUED):
            act1, txt1, base1, fg1 = "pause", "暂停", ORG, BG0
        elif t.status in (STATUS_PAUSED, STATUS_ERROR):
            act1, txt1, base1, fg1 = "resume", "开始", GRN, BG0
        elif t.status == STATUS_DONE:
            act1, txt1, base1, fg1 = "", "", "", ""
        px = x + w - 16 - bw2
        if act1:
            tags = (f"act:{act1}", f"id:{t.id}")
            hover = self.hover == (act1, t.id)
            draw_pixel_button(cv, px, btn_y, bw2, bh2, txt1, base=base1, fg=fg1,
                              font=F_BODY, tags=tags, hover=hover)
            px -= 34
        # 删除按钮（26x26 的 X）
        del_tags = ("act:delete", f"id:{t.id}")
        draw_pixel_button(cv, px - (0 if act1 else 0), btn_y, 26, bh2, "✕", base=RED, fg=TEXT,
                          font=F_BODY, tags=del_tags, hover=self.hover == ("delete", t.id))

    def _draw_progress(self, cv: tk.Canvas, x: float, y: float, w: float, h: float, t: TaskInfo) -> None:
        # 外框 + 底
        cv.create_rectangle(x - 2, y - 2, x + w + 2, y + h + 2, fill=LINE_D, outline="")
        cv.create_rectangle(x, y, x + w, y + h, fill="#0c0e1c", outline="")
        if t.status == STATUS_DONE or (t.total > 0 and t.downloaded >= t.total):
            cv.create_rectangle(x, y, x + w, y + h, fill=GRN, outline="")
            # 斜条纹高光
            for k in range(0, int(w), 12):
                cv.create_line(x + k, y + h, x + k + 6, y, fill=shade(GRN, 1.4))
            cv.create_rectangle(x, y, x + w, y + h, outline=LINE_L)
            return
        if t.total <= 0:
            phase = int(time.time() * 10) % 28
            for k in range(-28, int(w) + 28, 28):
                xx = x + k + phase
                x1, x2 = max(x, xx), min(x + w, xx + 10)
                if x1 < x2:
                    cv.create_rectangle(x1, y, x2, y + h, fill=shade(CYN, 0.55), outline="")
            cv.create_rectangle(x, y, x + w, y + h, outline=LINE_L)
            return

        segs = t.segments or [Segment(0, t.total - 1, 0)]
        total = float(t.total)
        for i, s in enumerate(segs):
            c = SEG_COLORS[i % len(SEG_COLORS)]
            sx1 = x + int(s.start / total * w)
            sx2 = x + int((s.end + 1) / total * w)
            if sx2 <= sx1:
                sx2 = sx1 + 1
            sx2 = min(sx2, x + w)
            # 未下载（暗色）
            cv.create_rectangle(sx1, y, sx2, y + h, fill=shade(c, 0.28), outline="")
            # 已下载（亮色）
            px2 = x + int(s.pos / total * w)
            if px2 > sx1:
                cv.create_rectangle(sx1, y, min(px2, sx2), y + h, fill=c, outline="")
            # 段边界
            if i > 0:
                cv.create_line(sx1, y, sx1, y + h, fill=LINE_D)
        cv.create_rectangle(x, y, x + w, y + h, outline=LINE_L)

    # ---------------------------------------------- 刷新循环
    def _refresh(self) -> None:
        try:
            self.tasks = self.manager.get_tasks()
        except Exception:
            self.tasks = []
        self._draw_banner()
        self._draw_list()
        self._draw_footer()

    def _draw_footer(self) -> None:
        total = len(self.tasks)
        n_done = sum(1 for t in self.tasks if t.status == STATUS_DONE)
        n_err = sum(1 for t in self.tasks if t.status == STATUS_ERROR)
        n_run = sum(1 for t in self.tasks if t.status in (STATUS_DOWNLOADING, STATUS_QUEUED))
        self.foot_left.configure(
            text=f"任务 {total}  ·  进行中 {n_run}  ·  已完成 {n_done}  ·  失败 {n_err}  ·  浏览器接管: " + ('在线' if (self.bridge and self.bridge.running) else '未开启'))

    def _tick(self) -> None:
        self._drain_incoming()
        self._refresh()
        self._tick_id = self.root.after(150, self._tick)

    def _drain_incoming(self) -> None:
        """在主线程处理浏览器扩展经本地桥接发来的下载请求。"""
        while True:
            try:
                url = self._incoming.get_nowait()
            except queue.Empty:
                break
            save_dir = self.dir_var.get().strip() or str(Path.home() / "Downloads")
            try:
                Path(save_dir).mkdir(parents=True, exist_ok=True)
                self.manager.add(url, save_dir)
                self._flash_status("已接管浏览器下载：" + ellipsize(url, F_BODY, 600))
            except Exception as exc:
                self._flash_status(f"接管下载失败：{exc}")

    def on_close(self) -> None:
        try:
            if self._tick_id:
                self.root.after_cancel(self._tick_id)
        except Exception:
            pass
        try:
            if getattr(self, "bridge", None) is not None:
                self.bridge.stop()
        except Exception:
            pass
        try:
            self.manager.shutdown()
        except Exception:
            pass
        self.root.destroy()


def main() -> None:
    set_dpi_aware()
    demo = os.environ.get("RANGEDL_DEMO") == "1" or os.environ.get("PIXELDL_DEMO") == "1"
    root = tk.Tk()
    root.withdraw()
    init_fonts(root)
    app = App(root, demo=demo)
    root.protocol("WM_DELETE_WINDOW", app.on_close)
    root.deiconify()
    apply_window_icon(root)
    root.mainloop()


if __name__ == "__main__":
    main()
