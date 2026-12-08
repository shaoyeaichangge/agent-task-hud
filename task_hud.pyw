# -*- coding: utf-8 -*-
"""
Agent Task HUD —— 置顶任务贴片

一个常驻屏幕角落的小窗，用来记"我现在手上几摊活"。
每件事打完勾就沉下去，可以给每件事标一个正在用的 agent 平台。

数据只存在本机 hud_config.json，不联网、不扫描任何其他文件。

用法:
    pythonw task_hud.pyw          正常启动
    python  task_hud.pyw --dump   在终端打印当前任务
"""

import os
import re
import sys
import json
import time
import queue
import ctypes
import struct
import threading
import math
from ctypes import wintypes

# 对勾 / 进度环用 Pillow 4 倍超采样渲染抗锯齿——Tk 画布本身没有 AA，
# 斜线和圆弧直接画全是像素阶梯。缺 Pillow 时退回画布原语（会有毛刺但能用）。
try:
    from PIL import Image as PILImage, ImageDraw as PILDraw, ImageTk, ImageFilter as PILImageFilter
    _HAS_PIL = True
except Exception:
    _HAS_PIL = False

_GLYPH_CACHE = {}   # (kind, key...) -> ImageTk.PhotoImage，防 GC；含平台图标

APP_DIR = os.path.dirname(os.path.abspath(__file__))
CONF_PATH = os.path.join(APP_DIR, "hud_config.json")

# ---------------------------------------------------------------- 外观 ----
# 浅色液态玻璃：雾白渐变、环境色、柔和高光与蓝色主操作。
# 这是 Tkinter/Pillow 拟态，不包含 WebGL2 真折射与液态弹簧。

C_BG      = "#F5F8FC"
C_BG_HOVER= "#EAF1FB"
C_SURFACE = "#FFFFFF"
C_BORDER  = "#DDE5EF"
C_HILITE  = "#E7EEF7"
C_TEXT    = "#202733"
C_DONE    = "#788494"
C_SUB     = "#596678"
C_FAINT   = "#6F7C8D"
C_TRACK   = "#D4DEE9"
C_ADD     = "#2F7CF6"
C_ADD2    = "#68A5FF"
C_MINT    = "#2FAF83"
C_DEL     = "#788595"
C_DEL_HOT = "#E25563"
C_HOVER_BG= C_BG_HOVER
C_INK_FILL= C_ADD

KEY = "#010203"          # 透明色键，抠圆角用

# 整体通透度。tkinter 只能整窗透明、做不了背景模糊，所以透过来的是清晰的
# 桌面内容——压得太低会直接糊住文字。默认完全不透明保证可读性，
# 想要玻璃感在右键菜单「通透度」里自己选。
ALPHA_DEFAULT = 1.0
ALPHA_CHOICES = [("不透明", 1.0), ("微透", 0.96), ("半透", 0.93), ("通透", 0.88)]

ROW_H = 52
HEAD_H = 92
ADD_H = 48
MAX_ROWS = 10
PANEL_W = 384
CAPSULE_W = 250
CAPSULE_H = 68
CHECK_X = 28
NUMBER_X = 50
TEXT_X = 66
TAG_W = 32
TAG_H = 32

# 全局展开/收起热键。Ctrl+Alt+L 在这台机器上被别的程序占了，实测 H 空闲。
HOTKEY_VK = 0x48
HOTKEY_LABEL = "Ctrl+Alt+H"

# 平台清单：key, 显示名, 品牌色（降级显示用）, 备用底色
PLATFORMS = [
    ("codex",     "Codex",     "#736BD4", "#2A2540"),
    ("workbuddy", "WorkBuddy", "#4E6EF2", "#1C2440"),
    ("deepseek_harness", "DeepSeek Harness", "#4D6BFE", "#20264A"),
    ("doubao",    "豆包",      "#8B5CF6", "#2B2140"),
    ("other",     "其他",      "#B8B5AC", "#2A2826"),
    ("none",      "未标记",    "#6E6B66", "#232120"),
]
PLAT_MAP = {k: (name, fg, bg) for k, name, fg, bg in PLATFORMS}
PLATFORM_ICON_FILES = {
    "codex": "codex.png",
    "workbuddy": "workbuddy.png",
    "deepseek_harness": "deepseek_harness.png",
    "doubao": "doubao.png",
    "other": "other.png",
    "none": "none.png",
}
# 图标文件缺失或没有 Pillow 时仍保持紧凑，不回退成长文字标签。
PLATFORM_FALLBACK = {
    "codex": "C", "workbuddy": "W", "deepseek_harness": "DS",
    "doubao": "豆", "other": "•••", "none": "+",
}
PLATFORM_MIGRATIONS = {
    "claude": "none",
    "cursor": "none",
    "gemini": "none",
    "ds": "deepseek_harness",
    "harness": "deepseek_harness",
}


# ---------------------------------------------------------------- 存储 ----

def load_conf():
    try:
        with open(CONF_PATH, "r", encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def save_conf(conf):
    try:
        tmp = CONF_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(conf, f, ensure_ascii=False, indent=2)
        os.replace(tmp, CONF_PATH)
    except Exception:
        pass


def _darken(hex_color, f):
    """把颜色压暗，用来模拟淡出（tkinter 没有 alpha，只能换色）。"""
    try:
        r = int(hex_color[1:3], 16)
        g = int(hex_color[3:5], 16)
        b = int(hex_color[5:7], 16)
        return "#%02x%02x%02x" % (int(r * f), int(g * f), int(b * f))
    except Exception:
        return hex_color


NUM_PREFIX_RE = re.compile(r"^\s*[(（]?\d{1,2}[.、)）]\s*(?!\d)")


def strip_number(text):
    r"""去掉手打的序号前缀（1. / 2、/ (3)），编号交给界面自动生成。

    末尾的 (?!\d) 是关键：否则「3.5 小时会议」会被吃成「5 小时会议」。
    """
    return NUM_PREFIX_RE.sub("", text or "", count=1).strip()


# ---------------------------------------------------------------- 托盘 ----

WM_APP = 0x8000
WM_TRAYICON = WM_APP + 1
WM_DESTROY = 0x0002
WM_LBUTTONUP, WM_RBUTTONUP = 0x0202, 0x0205
NIM_ADD, NIM_DELETE = 0, 2
NIF_MESSAGE, NIF_ICON, NIF_TIP, NIF_STATE = 0x1, 0x2, 0x4, 0x8
NIS_HIDDEN = 0x1
IMAGE_ICON, LR_LOADFROMFILE = 1, 0x10
WM_SETICON = 0x0080


class GUID(ctypes.Structure):
    _fields_ = [("d1", wintypes.DWORD), ("d2", wintypes.WORD),
                ("d3", wintypes.WORD), ("d4", ctypes.c_ubyte * 8)]


class NOTIFYICONDATAW(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD), ("hWnd", wintypes.HWND),
        ("uID", wintypes.UINT), ("uFlags", wintypes.UINT),
        ("uCallbackMessage", wintypes.UINT), ("hIcon", wintypes.HICON),
        ("szTip", wintypes.WCHAR * 128), ("dwState", wintypes.DWORD),
        ("dwStateMask", wintypes.DWORD), ("szInfo", wintypes.WCHAR * 256),
        ("uVersion", wintypes.UINT), ("szInfoTitle", wintypes.WCHAR * 64),
        ("dwInfoFlags", wintypes.DWORD), ("guidItem", GUID),
        ("hBalloonIcon", wintypes.HICON),
    ]


WNDPROC = ctypes.WINFUNCTYPE(ctypes.c_ssize_t, wintypes.HWND, wintypes.UINT,
                             wintypes.WPARAM, wintypes.LPARAM)


class WNDCLASSW(ctypes.Structure):
    _fields_ = [
        ("style", wintypes.UINT), ("lpfnWndProc", WNDPROC),
        ("cbClsExtra", ctypes.c_int), ("cbWndExtra", ctypes.c_int),
        ("hInstance", wintypes.HINSTANCE), ("hIcon", wintypes.HICON),
        ("hCursor", wintypes.HANDLE), ("hbrBackground", wintypes.HBRUSH),
        ("lpszMenuName", wintypes.LPCWSTR), ("lpszClassName", wintypes.LPCWSTR),
    ]


_tray_proc_ref = None      # 必须保住引用，否则回调被 GC 掉会直接崩
_tray_hwnd = None
_tray_tid = None
_tray_nid = None


def promote_tray_icon(tip):
    """Win11 会把新托盘图标塞进「^」折叠区。改 IsPromoted 让它直接显示在外面。

    必须优先按 ExecutablePath 精确匹配：python.exe 和 pythonw.exe 会各自
    生成一条 tip 相同的条目，只按 tooltip 找会改错人家。
    """
    import winreg
    base = r"Control Panel\NotifyIconSettings"
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, base, 0, winreg.KEY_READ) as k:
            n = winreg.QueryInfoKey(k)[0]
            subs = [winreg.EnumKey(k, i) for i in range(n)]
    except OSError:
        return False

    exe = os.path.normcase(os.path.abspath(sys.executable))
    fallback = None
    for sub in subs:
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, base + "\\" + sub,
                                0, winreg.KEY_ALL_ACCESS) as sk:
                t, _ = winreg.QueryValueEx(sk, "InitialTooltip")
                if t != tip:
                    continue
                try:
                    p, _ = winreg.QueryValueEx(sk, "ExecutablePath")
                except OSError:
                    p = ""
                if p and os.path.normcase(os.path.abspath(p)) == exe:
                    winreg.SetValueEx(sk, "IsPromoted", 0, winreg.REG_DWORD, 1)
                    return True
                if fallback is None:
                    fallback = sub
        except OSError:
            continue

    # 没精确命中就当它是唯一一条，兜底设置
    if fallback:
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, base + "\\" + fallback,
                                0, winreg.KEY_ALL_ACCESS) as sk:
                winreg.SetValueEx(sk, "IsPromoted", 0, winreg.REG_DWORD, 1)
                return True
        except OSError:
            pass
    return False


def start_tray(icon_path, tip, out_queue):
    """独立线程建隐藏窗口挂托盘图标；点击事件通过 queue 回主线程处理。"""
    global _tray_proc_ref, _tray_hwnd, _tray_tid, _tray_nid

    def run():
        global _tray_proc_ref, _tray_hwnd, _tray_tid, _tray_nid
        # 显式声明全部指针返回值/参数：64 位下 ctypes 默认按 32 位 int 处理，
        # 会截断 HINSTANCE、HWND 等句柄。
        u = ctypes.WinDLL("user32", use_last_error=True)
        k = ctypes.WinDLL("kernel32", use_last_error=True)
        s = ctypes.WinDLL("shell32", use_last_error=True)
        u.DefWindowProcW.restype = ctypes.c_ssize_t
        u.DefWindowProcW.argtypes = [wintypes.HWND, wintypes.UINT,
                                     wintypes.WPARAM, wintypes.LPARAM]
        u.RegisterClassW.restype = wintypes.WORD
        u.RegisterClassW.argtypes = [ctypes.POINTER(WNDCLASSW)]
        u.CreateWindowExW.restype = wintypes.HWND
        u.CreateWindowExW.argtypes = [
            wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD,
            ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
            wintypes.HWND, wintypes.HMENU, wintypes.HINSTANCE, ctypes.c_void_p,
        ]
        u.GetMessageW.restype = wintypes.BOOL
        u.GetMessageW.argtypes = [ctypes.POINTER(wintypes.MSG), wintypes.HWND,
                                  wintypes.UINT, wintypes.UINT]
        u.TranslateMessage.restype = wintypes.BOOL
        u.TranslateMessage.argtypes = [ctypes.POINTER(wintypes.MSG)]
        u.DispatchMessageW.restype = ctypes.c_ssize_t
        u.DispatchMessageW.argtypes = [ctypes.POINTER(wintypes.MSG)]
        u.LoadImageW.restype = wintypes.HANDLE
        u.LoadImageW.argtypes = [wintypes.HINSTANCE, wintypes.LPCWSTR,
                                 wintypes.UINT, ctypes.c_int, ctypes.c_int,
                                 wintypes.UINT]
        k.GetModuleHandleW.restype = wintypes.HMODULE
        k.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
        k.GetCurrentThreadId.restype = wintypes.DWORD
        s.Shell_NotifyIconW.restype = wintypes.BOOL
        s.Shell_NotifyIconW.argtypes = [wintypes.DWORD,
                                        ctypes.POINTER(NOTIFYICONDATAW)]

        def wnd_proc(hwnd, msg, wparam, lparam):
            """托盘回调既可 SendMessage 直送，也可 PostMessage 入队，必须在这里接。"""
            try:
                if msg == WM_TRAYICON:
                    ev = int(lparam) & 0xFFFF
                    log_line(f"托盘点击事件: lParam={lparam} -> {hex(ev)}")
                    if ev == WM_LBUTTONUP:
                        out_queue.put("tray_toggle")
                    elif ev == WM_RBUTTONUP:
                        out_queue.put("tray_menu")
                    return 0
            except Exception as e:
                log_line(f"托盘窗口过程异常: {e}")
                return 0
            return u.DefWindowProcW(hwnd, msg, wparam, lparam)

        # 只在这个托盘线程的窗口过程中做轻量处理：不碰 Tk，UI 操作一律 queue
        # 回主线程。全局保住回调引用，避免被 GC；正确的 64 位签名避免栈破坏。
        _tray_proc_ref = WNDPROC(wnd_proc)

        hinst = k.GetModuleHandleW(None)
        cls = "AgentTaskHudTrayWnd"
        wc = WNDCLASSW()
        wc.lpfnWndProc = _tray_proc_ref
        wc.hInstance = hinst
        wc.lpszClassName = cls
        atom = u.RegisterClassW(ctypes.byref(wc))
        if not atom and ctypes.get_last_error() != 1410:  # ERROR_CLASS_ALREADY_EXISTS
            log_line(f"托盘窗口类注册失败: {ctypes.get_last_error()}")
            return
        hwnd = u.CreateWindowExW(0, cls, "", 0, 0, 0, 0, 0,
                                 None, None, hinst, None)
        if not hwnd:
            log_line(f"托盘窗口创建失败: {ctypes.get_last_error()}")
            return

        nid = NOTIFYICONDATAW()
        nid.cbSize = ctypes.sizeof(NOTIFYICONDATAW)
        nid.hWnd = hwnd
        nid.uID = 1
        nid.uFlags = NIF_MESSAGE | NIF_ICON | NIF_TIP | NIF_STATE
        nid.uCallbackMessage = WM_TRAYICON
        nid.hIcon = u.LoadImageW(None, icon_path, IMAGE_ICON, 32, 32, LR_LOADFROMFILE)
        nid.szTip = tip
        # 清掉 NIS_HIDDEN，否则新图标会被塞进「^」折叠区，用户找不到
        nid.dwState = 0
        nid.dwStateMask = NIS_HIDDEN
        ok = s.Shell_NotifyIconW(NIM_ADD, ctypes.byref(nid))
        log_line(f"托盘图标注册: {'成功' if ok else '失败'}  hwnd={hwnd}")
        _tray_hwnd = hwnd
        _tray_tid = k.GetCurrentThreadId()
        _tray_nid = nid
        if ok:
            # shell 建条目有延迟，等它写好再改 IsPromoted
            time.sleep(0.7)
            log_line(f"托盘图标常显: {promote_tray_icon(tip)}")

        msg = wintypes.MSG()
        while True:
            r = u.GetMessageW(ctypes.byref(msg), None, 0, 0)
            if r == -1:
                log_line(f"托盘消息循环异常: {ctypes.get_last_error()}")
                break
            if r == 0:
                break
            u.TranslateMessage(ctypes.byref(msg))
            u.DispatchMessageW(ctypes.byref(msg))
        s.Shell_NotifyIconW(NIM_DELETE, ctypes.byref(nid))
        log_line("托盘线程退出")

    threading.Thread(target=run, daemon=True).start()


def virtual_screen_bounds():
    """返回虚拟桌面的 (left, top, width, height)。

    多屏下 Tk 的 winfo_screenwidth() 只给主屏尺寸；副屏如果在主屏左边，
    它的坐标是负数。拖动时必须按虚拟桌面来夹，否则窗口过不去。
    """
    u = ctypes.windll.user32
    vx = u.GetSystemMetrics(76)   # SM_XVIRTUALSCREEN
    vy = u.GetSystemMetrics(77)   # SM_YVIRTUALSCREEN
    vw = u.GetSystemMetrics(78)   # SM_CXVIRTUALSCREEN
    vh = u.GetSystemMetrics(79)   # SM_CYVIRTUALSCREEN
    if vw <= 0 or vh <= 0:
        return 0, 0, u.GetSystemMetrics(0), u.GetSystemMetrics(1)
    return vx, vy, vw, vh


def log_line(msg):
    """退出/崩溃留痕，下次窗口不见了能查出是哪种情况。"""
    try:
        with open(os.path.join(APP_DIR, "hud.log"), "a", encoding="utf-8") as f:
            f.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')}  {msg}\n")
    except Exception:
        pass


# ---------------------------------------------------------------- 热键 ----

WM_HOTKEY = 0x0312
MOD_ALT, MOD_CONTROL = 0x0001, 0x0002
user32 = ctypes.windll.user32


def start_hotkey_listener(out_queue):
    def run():
        try:
            if not user32.RegisterHotKey(None, 1, MOD_CONTROL | MOD_ALT, HOTKEY_VK):
                out_queue.put("hotkey_fail")
                return
            msg = wintypes.MSG()
            while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) != 0:
                if msg.message == WM_HOTKEY:
                    out_queue.put("toggle")
        except Exception:
            out_queue.put("hotkey_fail")

    threading.Thread(target=run, daemon=True).start()


# ---------------------------------------------------------------- 窗口 ----

def round_rect(cv, x1, y1, x2, y2, r, **kw):
    pts = [x1 + r, y1, x2 - r, y1, x2, y1, x2, y1 + r,
           x2, y2 - r, x2, y2, x2 - r, y2, x1 + r, y2,
           x1, y2, x1, y2 - r, x1, y1 + r, x1, y1]
    return cv.create_polygon(pts, smooth=True, **kw)


def densify(pts, step=1.2):
    """把折线细分到每段不超过 step 像素，供戳点用。"""
    out = []
    for (x0, y0), (x1, y1) in zip(pts, pts[1:]):
        d = ((x1 - x0) ** 2 + (y1 - y0) ** 2) ** 0.5
        n = max(1, int(d / step))
        for k in range(n):
            t = k / n
            out.append((x0 + (x1 - x0) * t, y0 + (y1 - y0) * t))
    out.append(pts[-1])
    return out


def stamp_path(cv, pts, color, r=2.2):
    """沿折线密集戳小圆点，拼出平滑实心线。

    Tk 画布没有抗锯齿，斜线/圆弧直接画全是阶梯毛刺；
    沿线戳圆点，边缘过渡成伪平滑。返回 item id 列表。
    """
    ids = []
    for x, y in pts:
        ids.append(cv.create_oval(x - r, y - r, x + r, y + r,
                                 fill=color, outline=""))
    return ids


def _hex_rgb(hexstr):
    h = hexstr.lstrip("#")
    return tuple(int(h[i:i + 2], 16) for i in (0, 2, 4))


def smooth_check(u, color="#ffffff", size=40, scale=4):
    """抗锯齿对勾：PIL 在 scale 倍画布上画线，缩回 1x。

    u∈[0,1] 控制画到哪（0.45 处第一笔画完）——落勾动画逐帧用它。
    """
    if not _HAS_PIL:
        return None
    key = ("check", round(u, 2), color)
    if key in _GLYPH_CACHE:
        return _GLYPH_CACHE[key]
    img = PILImage.new("RGBA", (size * scale, size * scale), (0, 0, 0, 0))
    d = PILDraw.Draw(img)
    cx = cy = size * scale / 2
    p0 = (cx - 4.2 * scale, cy + 0.5 * scale)
    p1 = (cx - 1.3 * scale, cy + 3.4 * scale)
    p2 = (cx + 4.4 * scale, cy - 3.0 * scale)
    if u <= 0.45:
        t = u / 0.45
        end = (p0[0] + (p1[0] - p0[0]) * t, p0[1] + (p1[1] - p0[1]) * t)
        pts = [p0, end]
    else:
        t = (u - 0.45) / 0.55
        end = (p1[0] + (p2[0] - p1[0]) * t, p1[1] + (p2[1] - p1[1]) * t)
        pts = [p0, p1, end]
    wdt = max(2, int(2.4 * scale))
    rgb = _hex_rgb(color)
    d.line(pts, fill=rgb + (255,), width=wdt, joint="curve")
    # 圆头端点
    for p in (pts[0], pts[-1]):
        d.ellipse([p[0] - wdt / 2, p[1] - wdt / 2,
                   p[0] + wdt / 2, p[1] + wdt / 2], fill=rgb + (255,))
    img = img.resize((size, size), PILImage.LANCZOS)
    photo = ImageTk.PhotoImage(img)
    _GLYPH_CACHE[key] = photo
    return photo


def smooth_ring(frac, track, color, size=40, scale=4):
    """抗锯齿进度环：轨道环 + 按 frac 画的进度弧。"""
    if not _HAS_PIL:
        return None
    key = ("ring", round(frac, 3), track, color)
    if key in _GLYPH_CACHE:
        return _GLYPH_CACHE[key]
    img = PILImage.new("RGBA", (size * scale, size * scale), (0, 0, 0, 0))
    d = PILDraw.Draw(img)
    c = size * scale / 2
    r = 15 * scale
    wdt = max(2, int(4 * scale))
    tb = [c - r, c - r, c + r, c + r]
    d.arc(tb, 0, 360, fill=_hex_rgb(track) + (255,), width=wdt)
    if frac > 0:
        # PIL 角度：0°=3 点钟、顺时针递增（90°=6 点钟）。要从 12 点钟（270°）
        # 起顺时针扫 frac 圈——之前写反成了从 6 点钟逆时针。
        bbox = [c - r + wdt / 2, c - r + wdt / 2, c + r - wdt / 2, c + r - wdt / 2]
        d.arc(bbox, 270, 270 + 360 * frac, fill=_hex_rgb(color) + (255,), width=wdt)
    if frac >= 0.999:
        # 环里画勾（mint）
        p0 = (c - 5 * scale, c)
        p1 = (c - 1 * scale, c + 4 * scale)
        p2 = (c + 6 * scale, c - 5 * scale)
        d.line([p0, p1, p2], fill=_hex_rgb(color) + (255,),
               width=max(2, int(2.4 * scale)), joint="curve")
    img = img.resize((size, size), PILImage.LANCZOS)
    photo = ImageTk.PhotoImage(img)
    _GLYPH_CACHE[key] = photo
    return photo


def _mix_rgb(a, b, t):
    return tuple(round(a[i] + (b[i] - a[i]) * t) for i in range(3))


def glass_panel(width, height, radius):
    """雾白面板：环境色 + 柔和高光/阴影。仅模拟材质，不做桌面真折射。"""
    if not _HAS_PIL:
        return None
    cache_key = ("glass_panel", width, height, radius)
    if cache_key in _GLYPH_CACHE:
        return _GLYPH_CACHE[cache_key]
    s = 3
    W, H = width * s, height * s
    rect = (3 * s, 2 * s, W - 4 * s, H - 5 * s)
    rr = max(4, radius - 2) * s

    mask = PILImage.new("L", (W, H), 0)
    PILDraw.Draw(mask).rounded_rectangle(rect, radius=rr, fill=255)
    top, bottom = (255, 255, 255), (237, 243, 250)
    base = PILImage.new("RGBA", (W, H), (0, 0, 0, 0))
    bd = PILDraw.Draw(base)
    for y in range(H):
        t = min(1.0, max(0.0, y / max(1, H - 1)))
        bd.line((0, y, W, y), fill=_mix_rgb(top, bottom, t) + (255,))

    # 清透玻璃需要背后有颜色可“承载”；淡蓝与薄荷绿只提供轻微环境反光。
    ambient = PILImage.new("RGBA", (W, H), (0, 0, 0, 0))
    ad = PILDraw.Draw(ambient)
    ad.ellipse((int(W * 0.55), -int(H * 0.22), int(W * 1.16), int(H * 0.55)),
               fill=(137, 184, 255, 80))
    ad.ellipse((-int(W * 0.25), int(H * 0.58), int(W * 0.55), int(H * 1.30)),
               fill=(158, 229, 207, 58))
    ambient = ambient.filter(PILImageFilter.GaussianBlur(28 * s))
    base = PILImage.alpha_composite(base, ambient)
    frost = PILImage.new("RGBA", (W, H), (255, 255, 255, 54))
    base = PILImage.alpha_composite(base, frost)
    base.putalpha(mask)
    img = base

    rim = PILDraw.Draw(img)
    rim.rounded_rectangle(rect, radius=rr, outline=(176, 195, 220, 96), width=s)
    inner = (rect[0] + s, rect[1] + s, rect[2] - s, rect[3] - s)
    rim.rounded_rectangle(inner, radius=max(2, rr - s), outline=(255, 255, 255, 210), width=s)
    rim.line((rect[0] + rr, rect[1] + s // 2, rect[2] - rr, rect[1] + s // 2),
             fill=(255, 255, 255, 245), width=s)

    img = img.resize((width, height), PILImage.LANCZOS)
    # Tk 的 transparentcolor 只认一种 RGB，半透明外阴影会被混成黑边。
    # 外侧改用两级浅色实体投影，圆角外严格回填 KEY，内部仍保留渐变与高光。
    final_rect = tuple(round(v / s) for v in rect)
    final_radius = max(3, radius - 2)
    final_mask = PILImage.new("L", (width, height), 0)
    PILDraw.Draw(final_mask).rounded_rectangle(final_rect, radius=final_radius, fill=255)
    opaque = PILImage.new("RGBA", (width, height), _hex_rgb(KEY) + (255,))
    od = PILDraw.Draw(opaque)
    for offset, color in ((3, (231, 237, 245, 255)), (2, (216, 227, 239, 255))):
        shadow_rect = (final_rect[0], final_rect[1] + offset,
                       final_rect[2], min(height - 1, final_rect[3] + offset))
        od.rounded_rectangle(shadow_rect, radius=final_radius, fill=color)
    opaque.paste(img.convert("RGB"), (0, 0), final_mask)
    photo = ImageTk.PhotoImage(opaque)
    _GLYPH_CACHE[cache_key] = photo
    return photo


def glass_control(width, height, radius, kind="plain"):
    """控件级玻璃：plain / quiet / action 三种材质，统一顶部高光与软阴影。"""
    if not _HAS_PIL:
        return None
    cache_key = ("glass_control", width, height, radius, kind)
    if cache_key in _GLYPH_CACHE:
        return _GLYPH_CACHE[cache_key]
    s = 4
    W, H = width * s, height * s
    rect = (2 * s, s, W - 3 * s, H - 4 * s)
    rr = max(3, radius - 1) * s
    action = kind == "action"
    top = (103, 172, 255) if action else ((247, 250, 253) if kind == "quiet" else (255, 255, 255))
    bottom = (47, 124, 246) if action else ((231, 238, 247) if kind == "quiet" else (235, 242, 250))

    shadow = PILImage.new("RGBA", (W, H), (0, 0, 0, 0))
    sd = PILDraw.Draw(shadow)
    shadow_color = (47, 124, 246, 58) if action else (65, 88, 122, 30)
    sd.rounded_rectangle((rect[0], rect[1] + 2 * s, rect[2], rect[3] + 2 * s),
                         radius=rr, fill=shadow_color)
    shadow = shadow.filter(PILImageFilter.GaussianBlur(2 * s))

    mask = PILImage.new("L", (W, H), 0)
    PILDraw.Draw(mask).rounded_rectangle(rect, radius=rr, fill=255)
    base = PILImage.new("RGBA", (W, H), (0, 0, 0, 0))
    bd = PILDraw.Draw(base)
    for y in range(H):
        t = min(1.0, max(0.0, y / max(1, H - 1)))
        bd.line((0, y, W, y), fill=_mix_rgb(top, bottom, t) + (255,))
    base.putalpha(mask)
    img = PILImage.alpha_composite(shadow, base)
    rim = PILDraw.Draw(img)
    rim.rounded_rectangle(rect, radius=rr,
                          outline=(255, 255, 255, 175 if action else 245), width=s)
    rim.line((rect[0] + rr, rect[1] + s // 2, rect[2] - rr, rect[1] + s // 2),
             fill=(255, 255, 255, 125 if action else 255), width=s)

    img = img.resize((width, height), PILImage.LANCZOS)
    photo = ImageTk.PhotoImage(img)
    _GLYPH_CACHE[cache_key] = photo
    return photo


def platform_icon(key, size=20, dim=False):
    """加载本地平台图标并缓存 Tk 图片；完成态只降低不透明度，不改变品牌色。"""
    if not _HAS_PIL:
        return None
    filename = PLATFORM_ICON_FILES.get(key)
    if not filename:
        return None
    cache_key = ("platform", key, int(size), bool(dim))
    if cache_key in _GLYPH_CACHE:
        return _GLYPH_CACHE[cache_key]
    path = os.path.join(APP_DIR, "icons", filename)
    try:
        img = PILImage.open(path).convert("RGBA")
        img = img.resize((int(size), int(size)), PILImage.LANCZOS)
        if dim:
            img.putalpha(img.getchannel("A").point(lambda a: int(a * 0.45)))
        photo = ImageTk.PhotoImage(img)
    except Exception:
        return None
    _GLYPH_CACHE[cache_key] = photo
    return photo


class TaskHUD:
    def __init__(self):
        import tkinter as tk
        from tkinter import font as tkfont
        self.tk = tk

        self.conf = load_conf()
        self.tasks = self.conf.get("tasks", [])
        self.expanded = bool(self.conf.get("expanded", True))
        self.editing = False          # True = 底部"添加任务"的输入态
        self.editing_index = None     # 不为 None = 正在改第几行
        self.moved = False
        self._drag = None
        self.pos = [0, 0]
        self.size = (CAPSULE_W, CAPSULE_H)
        self._rows = []          # [(row_top, tag_left)]
        self._row_items = []     # 每行的背景/删除 item id，供悬停时改色
        self._list_top = HEAD_H + 6
        self.hover_row = -1
        self.hover_btn = None
        self._btn_items = {"min": [], "close": []}
        self.anim_row = None       # 正在播落勾动画的行
        self._anim_items = None
        self.user_hidden = False   # 用户主动点托盘隐藏的，看门狗不要管
        self._menu_open = False    # 弹出菜单期间暂停置顶争抢，避免菜单被贴片压住

        self.root = tk.Tk()
        self.root.title("任务贴片")
        try:
            self.root.iconphoto(True, self._make_icon())
        except Exception:
            pass
        self.root.overrideredirect(True)
        self.root.attributes("-topmost", True)
        try:
            self.root.attributes("-transparentcolor", KEY)
        except Exception:
            pass
        self.alpha = float(self.conf.get("alpha", ALPHA_DEFAULT))
        try:
            self.root.attributes("-alpha", self.alpha)
        except Exception:
            pass
        self.root.configure(bg=KEY)

        self.family = self._pick_font(tkfont)
        avail = set(tkfont.families())
        # Windows 上采用 Segoe UI Variable 的屏显字体；中文正文继续用雅黑，
        # 数字用 Display 字重形成清晰层级，平台名等工具信息用 Text。
        self.latin = next((n for n in ("Segoe UI Variable Text", "Segoe UI") if n in avail), self.family)
        self.display = "Segoe UI Variable Display" if "Segoe UI Variable Display" in avail else self.latin
        self.f_big = tkfont.Font(family=self.family, size=12)
        self.f_num = tkfont.Font(family=self.display, size=30, weight="bold")
        self.f_cap = tkfont.Font(family=self.display, size=22, weight="bold")
        self.f_row = tkfont.Font(family=self.family, size=11)
        self.f_done = tkfont.Font(family=self.family, size=11)
        self.f_tiny = tkfont.Font(family=self.family, size=9)
        self.f_tag = tkfont.Font(family=self.latin, size=9)
        self.f_plus = tkfont.Font(family=self.latin, size=16)
        self._lh = self.f_row.metrics("linespace") or 18

        self.cv = tk.Canvas(self.root, bg=KEY, highlightthickness=0, bd=0)
        self.cv.pack(fill="both", expand=True)

        # 内联输入框（平时隐藏）。字号与任务行一致——编辑时不该有"字变小"的落差
        self.entry = tk.Entry(
            self.root, bg=C_BG, fg=C_TEXT, insertbackground=C_ADD,
            relief="flat", font=self.f_row, bd=0,
            highlightthickness=1, highlightbackground=C_BORDER,
            highlightcolor=C_ADD,
        )
        self.entry.bind("<Return>", self.submit_entry)
        self.entry.bind("<Escape>", lambda e: self.close_entry())

        # 落点合法性按虚拟桌面算，副屏的负坐标是合法的
        vx, vy, vw, vh = virtual_screen_bounds()
        sw = self.root.winfo_screenwidth()   # 仅用于默认落点：主屏右上角
        x, y = self.conf.get("x"), self.conf.get("y")
        if (x is None or y is None
                or not (vx <= x <= vx + vw - 120)
                or not (vy <= y <= vy + vh - 60)):
            x, y = sw - 380, 90
        self.pos = [int(x), int(y)]
        self.root.geometry(f"{self.size[0]}x{self.size[1]}+{self.pos[0]}+{self.pos[1]}")

        self.cv.bind("<Button-1>", self.on_press)
        self.cv.bind("<B1-Motion>", self.on_drag)
        self.cv.bind("<ButtonRelease-1>", self.on_release)
        self.cv.bind("<Button-3>", self.on_right)
        self.cv.bind("<Motion>", self.on_motion)
        self.cv.bind("<Leave>", lambda e: self.on_motion_reset())
        self.cv.bind("<Double-Button-1>", self.on_double)
        self.root.bind("<Escape>", lambda e: self.close_entry())
        # 屏蔽 Alt+F4 / 系统菜单的关闭请求，退出只认右上角那个 ×
        self.root.protocol("WM_DELETE_WINDOW", lambda: None)

        self.event_q = queue.Queue()
        start_hotkey_listener(self.event_q)

        # 数据迁移：清理手打序号；已下架或无法识别的平台统一回到未标记。
        migrated = False
        valid_platforms = set(PLAT_MAP)
        for t in self.tasks:
            old = t.get("text", "")
            new = strip_number(old)
            if new != old:
                t["text"] = new
                migrated = True
            platform = t.get("platform")
            if platform in PLATFORM_MIGRATIONS:
                new_platform = PLATFORM_MIGRATIONS[platform]
            elif platform not in valid_platforms:
                new_platform = "none"
            else:
                new_platform = platform
            if new_platform != platform:
                t["platform"] = new_platform
                migrated = True
        if migrated:
            self.save()

        self.build_menus()
        self.render()
        self.root.after(200, self.poll)
        self.root.after(300, self.setup_tray)
        self.root.after(1800, self._watchdog)
        watch_show_event(self.event_q)

    def _ensure_ico(self):
        """把画好的图标导出成 .ico（Vista+ 允许 ICO 里直接放 PNG）。"""
        path = os.path.join(APP_DIR, "icon.ico")
        if os.path.exists(path) and os.path.getsize(path) > 100:
            return path
        img = self._make_icon()
        png = os.path.join(APP_DIR, "_icon_tmp.png")
        img.write(png, format="png")
        with open(png, "rb") as f:
            data = f.read()
        try:
            os.remove(png)
        except OSError:
            pass
        hdr = struct.pack("<HHH", 0, 1, 1)
        entry = struct.pack("<BBBBHHII", 32, 32, 0, 0, 1, 32, len(data), 22)
        with open(path, "wb") as f:
            f.write(hdr + entry + data)
        return path

    def apply_icon(self, hwnd):
        """任务栏读的是窗口 HICON，iconphoto 管不到，必须直接 WM_SETICON。"""
        try:
            ico = self._ensure_ico()
            u = ctypes.windll.user32
            IMAGE_ICON, LR_LOADFROMFILE, WM_SETICON = 1, 0x10, 0x0080
            big = u.LoadImageW(0, ico, IMAGE_ICON, 32, 32, LR_LOADFROMFILE)
            small = u.LoadImageW(0, ico, IMAGE_ICON, 16, 16, LR_LOADFROMFILE)
            if big:
                u.SendMessageW(hwnd, WM_SETICON, 1, big)
            if small:
                u.SendMessageW(hwnd, WM_SETICON, 0, small)
        except Exception:
            pass

    def setup_tray(self):
        """从任务栏撤下来（TOOLWINDOW），改成右下角托盘图标。"""
        try:
            self.root.update_idletasks()
            hwnd = int(self.root.frame(), 16)
            u = ctypes.windll.user32
            GWL_EXSTYLE = -20
            WS_EX_APPWINDOW = 0x00040000
            WS_EX_TOOLWINDOW = 0x00000080
            style = u.GetWindowLongW(hwnd, GWL_EXSTYLE)
            new = (style & ~WS_EX_APPWINDOW) | WS_EX_TOOLWINDOW
            SWP = 0x0001 | 0x0002 | 0x0020
            # 隐藏 → 改样式 → 设图标 → 显示，shell 才会按新样式重建
            u.ShowWindow(hwnd, 0)
            u.SetWindowLongW(hwnd, GWL_EXSTYLE, new)
            self.apply_icon(hwnd)
            u.ShowWindow(hwnd, 5)
            u.SetWindowPos(hwnd, -1, 0, 0, 0, 0, SWP)
            self.root.attributes("-topmost", True)
            self.ensure_visible()
            start_tray(self._ensure_ico(), "任务贴片", self.event_q)
        except Exception:
            pass

    def toggle_visible(self):
        """托盘左键：显示 / 隐藏来回切。用 Win32 ShowWindow，不碰 Tk 的 map 状态。"""
        try:
            hwnd = int(self.root.frame(), 16)
            u = ctypes.windll.user32
            vis = u.IsWindowVisible(hwnd)
            log_line(f"托盘切换: hwnd={hwnd} IsWindowVisible={vis}")
            if vis:
                u.ShowWindow(hwnd, 0)
                self.user_hidden = True
                log_line("托盘切换: 已隐藏窗口")
            else:
                u.ShowWindow(hwnd, 5)
                u.SetWindowPos(hwnd, -1, 0, 0, 0, 0, 0x0001 | 0x0002)
                self.root.attributes("-topmost", True)
                self.user_hidden = False
                self.ensure_visible()
                log_line("托盘切换: 已显示窗口")
        except Exception as e:
            log_line(f"托盘切换异常: {e}")

    def _assert_topmost(self):
        """把窗口重新压回 Z 序最顶：只动 Z 序，不抢焦点、不动位置。"""
        if getattr(self, "_menu_open", False):
            return
        hwnd = int(self.root.frame(), 16)
        u = ctypes.windll.user32
        u.SetWindowPos(hwnd, -1, 0, 0, 0, 0, 0x0001 | 0x0002 | 0x0010)
        self.root.attributes("-topmost", True)

    def _watchdog(self):
        """兜底：不是用户主动隐藏、却看不见了，就把它拉回来。

        无边框 + 分层窗口在某些操作后会莫名不可见，这个每 1.5s 扫一次。
        另：置顶窗口之间也分上下 Z 序，别的置顶小工具可能把贴片压在下面，
        可见但被盖住时同样要拉回最前。
        """
        try:
            if not self.user_hidden and not self._menu_open:
                hwnd = int(self.root.frame(), 16)
                u = ctypes.windll.user32
                if not u.IsWindowVisible(hwnd):
                    log_line("看门狗：窗口意外不可见 → 已恢复")
                    u.ShowWindow(hwnd, 5)
                    self._assert_topmost()
                    self.ensure_visible()
                else:
                    above = u.GetWindow(hwnd, 3)  # GW_HWNDPREV：Z 序里上面的窗口
                    covered = above != 0 and bool(
                        u.GetWindowLongW(above, -20) & 0x00000008)  # WS_EX_TOPMOST
                    if covered:
                        log_line("看门狗：窗口被其他置顶窗口压住 → 已拉回最前")
                        self._assert_topmost()
        except Exception:
            pass
        try:
            self.root.after(1500, self._watchdog)
        except Exception:
            pass

    def popup_menu_at_cursor(self):
        class PT(ctypes.Structure):
            _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]
        p = PT()
        ctypes.windll.user32.GetCursorPos(ctypes.byref(p))
        self._popup_menu(self.menu, p.x, p.y)

    def show_from_taskbar(self):
        """从任务栏点回来：确保窗口可见、置顶、且在屏幕内。"""
        self.root.deiconify()
        self.root.attributes("-topmost", True)
        self.ensure_visible()
        self.root.lift()

    def _make_icon(self):
        """画一个 32×32 的图标：深色圆底 + 亮蓝对勾，替换 Tk 默认的空白文档。"""
        tk = self.tk
        size = 32
        cx = cy = 15.5
        r = 14.5
        img = tk.PhotoImage(width=size, height=size)
        for y in range(size):
            for x in range(size):
                if (x - cx) ** 2 + (y - cy) ** 2 <= r * r:
                    img.put(C_BG, (x, y))

        def dot(px, py, color):
            if 0 <= px < size and 0 <= py < size:
                img.put(color, (px, py))

        def thick_line(x0, y0, x1, y1, color, w=2):
            steps = max(abs(x1 - x0), abs(y1 - y0)) * 2 or 1
            for i in range(steps + 1):
                t = i / steps
                x = round(x0 + (x1 - x0) * t)
                y = round(y0 + (y1 - y0) * t)
                for dx in range(-w, w + 1):
                    for dy in range(-w, w + 1):
                        if abs(dx) + abs(dy) <= w + 1:
                            dot(x + dx, y + dy, color)

        thick_line(10, 17, 14, 21, C_ADD, 2)
        thick_line(14, 21, 22, 11, C_ADD, 2)
        return img

    def _pick_font(self, tkfont):
        avail = set(tkfont.families())
        for name in ("Microsoft YaHei UI", "Microsoft YaHei", "微软雅黑", "SimHei"):
            if name in avail:
                return name
        return "TkDefaultFont"

    # ------------------------------------------------------------ 菜单 --

    def _popup_menu(self, menu, x, y):
        """在顶层贴片上方可靠地弹出菜单，并在菜单关闭后恢复置顶。"""
        self._menu_open = True
        try:
            # Windows 原生弹出菜单可能被 TOPMOST 父窗口覆盖。先退出置顶层，
            # 菜单关闭前看门狗与 _assert_topmost 都不会再把它抬回来。
            self.root.attributes("-topmost", False)
            hwnd = int(self.root.frame(), 16)
            ctypes.windll.user32.SetWindowPos(
                hwnd, -2, 0, 0, 0, 0, 0x0001 | 0x0002 | 0x0010)
            menu.tk_popup(x, y)
        finally:
            try:
                menu.grab_release()
            except Exception:
                pass
            self._menu_open = False
            try:
                if self.root.winfo_exists():
                    self.root.attributes("-topmost", True)
                    self._assert_topmost()
            except Exception:
                pass

    def build_menus(self):
        tk = self.tk
        self.menu = tk.Menu(self.root, tearoff=0, bg=C_BG, fg=C_TEXT, bd=0,
                            activebackground=C_BG_HOVER, activeforeground=C_TEXT,
                            font=(self.family, 9))
        self.menu.add_command(label="添加任务", command=self.open_entry)
        self.menu.add_command(label="显示 / 隐藏", command=self.toggle_visible)
        self.menu.add_command(label="清除已完成", command=self.clear_done)
        self.menu.add_command(label="重置到右上角", command=self.reset_pos)
        self.menu.add_separator()

        amenu = tk.Menu(self.menu, tearoff=0, bg=C_BG, fg=C_TEXT, bd=0,
                        activebackground=C_BG_HOVER, activeforeground=C_TEXT,
                        font=(self.family, 9))
        for label, val in ALPHA_CHOICES:
            amenu.add_command(label=label, command=lambda v=val: self.set_alpha(v))
        self.menu.add_cascade(label="通透度", menu=amenu)

        self.menu.add_checkbutton(label="开机自启", command=self.toggle_autostart)
        self.menu.add_command(label="打开数据文件", command=lambda: os.startfile(APP_DIR))
        self.menu.add_separator()
        self.menu.add_command(label="退出", command=self.root.destroy)

        self.plat_menu = tk.Menu(self.root, tearoff=0, bg=C_BG, fg=C_TEXT, bd=0,
                                 activebackground=C_BG_HOVER, activeforeground=C_TEXT,
                                 font=(self.family, 9))
        self.plat_target = -1

    def set_alpha(self, v):
        self.alpha = v
        try:
            self.root.attributes("-alpha", v)
        except Exception:
            pass
        self.conf["alpha"] = v
        save_conf(self.conf)
        self.flash(f"通透度 {int(round(v * 100))}%")

    def toggle_autostart(self):
        import winreg
        name = "AgentTaskHUD"
        target = f'"{sys.executable}" "{os.path.join(APP_DIR, "task_hud.pyw")}"'
        msg = ""
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                                r"Software\Microsoft\Windows\CurrentVersion\Run",
                                0, winreg.KEY_ALL_ACCESS) as k:
                try:
                    winreg.QueryValueEx(k, name)
                    winreg.DeleteValue(k, name)
                    msg = "已关闭自启"
                except FileNotFoundError:
                    winreg.SetValueEx(k, name, 0, winreg.REG_SZ, target)
                    msg = "已设置自启"
        except Exception as e:
            msg = f"设置失败: {e}"
        self.flash(msg)

    toast = ""

    # ------------------------------------------------------------ 数据 --

    def save(self):
        self.conf["tasks"] = self.tasks
        self.conf["expanded"] = self.expanded
        self.conf["x"] = self.pos[0]
        self.conf["y"] = self.pos[1]
        save_conf(self.conf)

    def sorted_tasks(self):
        """未完成的在前（按创建顺序），已完成的沉到底部（按完成时间）。

        序号是"行号"不是"身份"，所以沉底之后剩下的会自动重排成 1、2、3。
        """
        undone = [t for t in self.tasks if not t.get("done")]
        done = [t for t in self.tasks if t.get("done")]
        done.sort(key=lambda t: t.get("done_at") or 0)
        return undone + done

    def pending_count(self):
        return sum(1 for t in self.tasks if not t.get("done"))

    # ------------------------------------------------------------ 交互 --

    def poll(self):
        try:
            while True:
                ev = self.event_q.get_nowait()
                if ev == "toggle":
                    self.toggle_expand()
                elif ev == "show":
                    # 第二个实例发来的"请显示"信号
                    self.show_from_taskbar()
                elif ev == "tray_toggle":
                    self.toggle_visible()
                elif ev == "tray_menu":
                    self.popup_menu_at_cursor()
                elif ev == "hotkey_fail":
                    self.flash(f"{HOTKEY_LABEL} 被其他程序占用")
        except queue.Empty:
            pass
        self.root.after(200, self.poll)

    def flash(self, msg, ms=3200):
        """临时提示，到点自动清掉（连同重复调用的竞态一起处理）。"""
        self.toast = msg
        self.render()
        self._toast_seq = getattr(self, "_toast_seq", 0) + 1
        seq = self._toast_seq

        def clear():
            if getattr(self, "_toast_seq", 0) == seq:
                self.toast = ""
                self.render()

        self.root.after(ms, clear)

    def toggle_expand(self):
        self.expanded = not self.expanded
        if not self.expanded:
            self.close_entry(quiet=True)
        self.save()
        self.render()
        # 按热键唤出时如果窗口在屏幕外，这一步能把它拽回来
        self.ensure_visible()

    def reset_pos(self):
        sw = self.root.winfo_screenwidth()
        self.pos = [sw - self.size[0] - 40, 90]
        self.render()
        self.ensure_visible()
        self.save()
        self.flash("已回到右上角")

    def on_press(self, e):
        self.moved = False
        self._drag = (e.x, e.y)
        # 原版 .u014-row:active .u014-box{transform:scale(.86)}：按下去先缩一下
        self._pressed_circle = None
        try:
            kind, arg = self.hit_test(e.x, e.y)
            if kind == "check" and arg < len(self._row_items):
                cid = self._row_items[arg].get("circle")
                if cid:
                    y = self._rows[arg][0]
                    cy = y + self._rows[arg][3] // 2
                    rr = 9 * 0.86
                    self.cv.coords(cid, CHECK_X - rr, cy - rr, CHECK_X + rr, cy + rr)
                    self._pressed_circle = (cid, arg)
        except Exception:
            pass

    def on_drag(self, e):
        if self._drag is None:
            self._drag = (e.x, e.y)
            return
        if abs(e.x - self._drag[0]) > 3 or abs(e.y - self._drag[1]) > 3:
            self.moved = True
        x = self.root.winfo_pointerx() - self._drag[0]
        y = self.root.winfo_pointery() - self._drag[1]
        # 夹在整个虚拟桌面内（含副屏的负坐标），不是只夹主屏
        vx, vy, vw, vh = virtual_screen_bounds()
        w, h = self.size
        x = max(vx, min(x, vx + vw - w))
        y = max(vy, min(y, vy + vh - h))
        self.pos = [x, y]
        self.root.geometry(f"{w}x{h}+{x}+{y}")

    def ensure_visible(self):
        """位置若跑到虚拟桌面外（换显示器、分辨率变化、旧配置），拉回可见区。

        多屏时虚拟桌面坐标可能为负，不能用 0 当下界，否则副屏上的窗口
        每次热键唤出都会被拽回主屏。
        """
        vx, vy, vw, vh = virtual_screen_bounds()
        w, h = self.size
        x, y = self.pos
        nx = max(vx, min(x, vx + vw - w))
        ny = max(vy, min(y, vy + vh - h))
        if (nx, ny) != (x, y):
            self.pos = [nx, ny]
            self.root.geometry(f"{w}x{h}+{nx}+{ny}")
            self.save()

    def _restore_pressed(self):
        """把按下时缩小的圆圈还原（原版 :active scale(.86)）。"""
        info = getattr(self, "_pressed_circle", None)
        if not info:
            return
        cid, idx = info
        self._pressed_circle = None
        try:
            if idx < len(self._rows):
                y = self._rows[idx][0]
                cy = y + self._rows[idx][3] // 2
                self.cv.coords(cid, CHECK_X - 9, cy - 9, CHECK_X + 9, cy + 9)
        except Exception:
            pass

    def on_release(self, e):
        if self.moved:
            self._restore_pressed()
            self.save()
            return
        # 编辑中点击别处：先收起编辑框（取消，不保存），再处理本次点击。
        # 点的是另一行任务 → 收起后走下面 row 分支，切换编辑到那一行。
        if self.editing_index is not None:
            k0, a0 = self.hit_test(e.x, e.y)
            if not (k0 == "row" and a0 == self.editing_index):
                self.close_entry(quiet=True)
        kind, arg = self.hit_test(e.x, e.y)
        if kind == "close":
            self.quit_app()
        elif kind == "min":
            self.toggle_expand()
        elif kind == "head":
            # 展开态点顶栏直接收成胶囊；收起态点胶囊恢复。拖动由 moved 分支拦截。
            self.toggle_expand()
        elif kind == "check":
            self.toggle_done(arg)
        elif kind == "del":
            self.remove_task(arg)
        elif kind == "tag":
            self._restore_pressed()
            self.show_plat_menu(arg, e.x_root, e.y_root)
        elif kind == "row":
            # 单击任务正文直接进编辑，光标落在点击处（拖动不算，见上面 moved 分支）
            self.open_edit(arg, click_x=e.x)
        elif kind == "add":
            self.open_entry()

    def quit_app(self):
        """只有点右上角 × 才走到这里。退出前落盘并留痕。"""
        self.save()
        log_line("用户点击关闭按钮 → 正常退出")
        # 退出时直接删图标，再给托盘线程发 WM_QUIT，避免留下死图标。
        # 点击回调由托盘窗口过程接收入队，不在退出流程里碰 Tk。
        try:
            if _tray_nid is not None:
                ctypes.windll.shell32.Shell_NotifyIconW(
                    NIM_DELETE, ctypes.byref(_tray_nid))
        except Exception:
            pass
        try:
            if _tray_tid:
                ctypes.windll.user32.PostThreadMessageW(_tray_tid, 0x0012, 0, 0)
        except Exception:
            pass
        self.root.destroy()

    def on_double(self, e):
        """双击任务正文，原地改字。"""
        kind, arg = self.hit_test(e.x, e.y)
        if kind == "row":
            self.open_edit(arg)

    def open_edit(self, idx, click_x=None):
        order = self.sorted_tasks()
        if idx >= len(order):
            return
        self.editing = False
        self.editing_index = idx
        self.render()
        self.entry.delete(0, "end")
        self.entry.insert(0, order[idx].get("text", ""))
        self.entry.focus_force()
        if click_x is not None:
            # 光标落在点击处：按 x 坐标二分折算字符下标
            try:
                text = order[idx].get("text", "")
                font = self.f_row
                rel = click_x - TEXT_X
                lo, hi = 0, len(text)
                while lo < hi:
                    mid = (lo + hi + 1) // 2
                    if font.measure(text[:mid]) <= rel:
                        lo = mid
                    else:
                        hi = mid - 1
                self.entry.icursor(lo)
            except Exception:
                self.entry.icursor("end")
        else:
            self.entry.icursor("end")

    def on_right(self, e):
        kind, arg = self.hit_test(e.x, e.y)
        if kind == "tag":
            self.show_plat_menu(arg, e.x_root, e.y_root)
            return
        self._popup_menu(self.menu, e.x_root, e.y_root)

    def row_at(self, y):
        """按每行的真实高度命中（两行的行更高）。"""
        for i, r in enumerate(self._rows):
            top, h = r[0], r[3]
            if top <= y < top + h:
                return i
        return -1

    def btn_at(self, x, y):
        """顶栏右侧两个按钮的命中区。"""
        if not self.expanded or y > 40:
            return None
        W = self.size[0]
        if x >= W - 40:
            return "close"
        if x >= W - 76:
            return "min"
        return None

    def recolor_buttons(self):
        col = {"min": C_FAINT, "close": C_FAINT}
        if self.hover_btn == "min":
            col["min"] = C_TEXT
        elif self.hover_btn == "close":
            col["close"] = C_DEL_HOT
        for k, ids in self._btn_items.items():
            for i in ids:
                try:
                    self.cv.itemconfig(i, fill=col[k])
                except Exception:
                    pass

    def on_motion(self, e):
        """悬停反馈与指针共同表达可操作性；只改已有图元，不重绘整窗。"""
        kind, _arg = self.hit_test(e.x, e.y)
        cursor = ("hand2" if kind in ("head", "min", "close", "check", "del", "tag", "add")
                  else "ibeam" if kind == "row" else "arrow")
        try:
            self.cv.configure(cursor=cursor)
        except Exception:
            pass
        if self.expanded:
            btn = self.btn_at(e.x, e.y)
            if btn != self.hover_btn:
                self.hover_btn = btn
                self.recolor_buttons()
        if not self.expanded:
            return
        idx = self.row_at(e.y)
        if idx == self.hover_row:
            return
        self.hover_row = idx
        for i, it in enumerate(self._row_items):
            active = (i == idx)
            try:
                self.cv.itemconfig(it["bg"], fill=C_BG_HOVER if active else "")
                if it["del"]:
                    self.cv.itemconfig(it["del"], fill=C_TEXT if active else C_DEL)
                if it.get("circle"):
                    # 原版 hover 时描边变强调色
                    self.cv.itemconfig(it["circle"],
                                        outline=C_ADD if active else C_BORDER)
            except Exception:
                pass

    def on_motion_reset(self):
        try:
            self.cv.configure(cursor="arrow")
        except Exception:
            pass
        self.hover_btn = None
        if self.expanded:
            self.recolor_buttons()
        if self.hover_row != -1:
            self.hover_row = -1
            for it in self._row_items:
                try:
                    self.cv.itemconfig(it["bg"], fill="")
                    if it["del"]:
                        self.cv.itemconfig(it["del"], fill=C_DEL)
                    if it.get("circle"):
                        self.                        cv.itemconfig(it["circle"], outline=C_FAINT)
                except Exception:
                    pass

    def hit_test(self, x, y):
        if not self.expanded:
            return ("head", None)          # 收起态点哪都展开
        btn = self.btn_at(x, y)
        if btn == "close":
            return ("close", None)
        if btn == "min":
            return ("min", None)
        if y < HEAD_H:
            return ("head", None)          # 点击收起为胶囊；拖动仍可移动窗口
        idx = self.row_at(y)
        if idx < 0:
            return ("add", None)
        if x <= 42:
            return ("check", idx)
        if x >= self.size[0] - 34:
            return ("del", idx)
        if x >= self._rows[idx][1] - 4:
            return ("tag", idx)
        return ("row", idx)

    def toggle_done(self, idx):
        order = self.sorted_tasks()
        if idx >= len(order):
            return
        t = order[idx]
        t["done"] = not t.get("done")
        t["done_at"] = time.time() if t["done"] else None
        self.save()
        log_line(f"打勾 idx={idx} done={t['done']}")

        # 沉底后这一行的位置变了，动画要落在新位置上。
        # 用 is 比较对象身份，避免内容相同的条目串号。
        if t["done"]:
            order2 = self.sorted_tasks()
            self.anim_row = next((i for i, x in enumerate(order2) if x is t), None)
        else:
            self.anim_row = None
        self.render()
        if t["done"] and self.anim_row is not None:
            self.play_check_anim(self.anim_row)

    def play_check_anim(self, idx):
        """落勾动效，抄 lucian-uxui-prompt 的 014-checkbox-ink：
        圆圈弹性过冲 → 勾分两笔"画"出来 → 删除线从左扫过。
        全部逐帧改已有 item，不重建画布。
        """
        info = self._anim_items
        if not info:
            return
        cv = self.cv
        cx, cy = info["cx"], info["cy"]
        circ = info["circle"]
        text_w = info.get("text_w", 0)

        p0 = (cx - 4.2, cy + 0.5)
        p1 = (cx - 1.3, cy + 3.4)
        p2 = (cx + 4.4, cy - 3.0)
        check_ids = []
        strike_ids = []

        def draw_check(u):
            """勾按 u∈[0,1] 画到哪：u≤0.45 第一笔，之后接第二笔。"""
            for i in check_ids:
                cv.delete(i)
            del check_ids[:]
            img = smooth_check(u, "#ffffff")
            if img is not None:
                check_ids.append(cv.create_image(cx, cy, image=img))
            elif u > 0:
                if u <= 0.45:
                    t = u / 0.45
                    end = (p0[0] + (p1[0] - p0[0]) * t, p0[1] + (p1[1] - p0[1]) * t)
                    pts = [p0, end]
                else:
                    t = (u - 0.45) / 0.55
                    end = (p1[0] + (p2[0] - p1[0]) * t, p1[1] + (p2[1] - p1[1]) * t)
                    pts = [p0, p1, end]
                check_ids.extend(stamp_path(cv, densify(pts), "#ffffff", r=2.4))

        def draw_strike(t):
            for i in strike_ids:
                cv.delete(i)
            del strike_ids[:]
            if text_w > 2 and t > 0:
                strike_ids.extend(stamp_path(
                    cv, densify([(TEXT_X, cy), (TEXT_X + text_w * t, cy)]),
                    C_DONE, r=1.6))

        frames = []

        # 1) 圆圈填充弹跳（原版 .45s var(--ux-spring)，过冲约 23%）
        for r in (11.0, 10.4, 8.3, 9.0):
            frames.append(lambda r=r: cv.coords(circ, cx - r, cy - r, cx + r, cy + r))

        # 原版勾有 .12s delay —— 等圆填满了再画
        for _ in range(4):
            frames.append(lambda: None)

        # 2) 勾第一笔 p0→p1
        for u in (0.157, 0.324, 0.45):
            frames.append(lambda u=u: draw_check(u))

        # 3) 勾第二笔 p1→p2
        for u in (0.697, 0.89, 1.0):
            frames.append(lambda u=u: draw_check(u))

        # 原版删除线 .18s delay —— 等勾画完再扫
        for _ in range(6):
            frames.append(lambda: None)

        # 4) 删除线从左扫到右
        for t in (0.30, 0.60, 0.85, 1.0):
            frames.append(lambda t=t: draw_strike(t))

        def run(i):
            try:
                if i >= len(frames):
                    # 收尾不重建整窗：只把该行文字换成带删除线的字体。
                    # 在事件回调里 delete("all") 重建是之前几次诡异退出的高发地带。
                    it = self._anim_items or {}
                    tid = it.get("text_item")
                    if tid:
                        try:
                            cv.itemconfig(tid, font=self.f_done)
                        except Exception:
                            pass
                    self.anim_row = None
                    log_line("落勾动画完成")
                    return
                frames[i]()
                self.root.after(30, lambda: run(i + 1))
            except Exception:
                # 出问题就地把这行补成正常的完成态，别留半截
                log_line("落勾动画异常，就地补全")
                try:
                    it = self._anim_items or {}
                    tid = it.get("text_item")
                    if tid:
                        cv.itemconfig(tid, font=self.f_done)
                    chk = smooth_check(1.0, "#ffffff")
                    if chk is not None:
                        cv.create_image(cx, cy, image=chk)
                    else:
                        stamp_path(cv, densify([(cx - 4.2, cy + 0.5),
                                                (cx - 1.3, cy + 3.4),
                                                (cx + 4.4, cy - 3.0)]),
                                    "#ffffff", r=2.4)
                except Exception:
                    pass
                self.anim_row = None

        run(0)

    def remove_task(self, idx):
        order = self.sorted_tasks()
        if idx >= len(order):
            return
        t = order[idx]
        try:
            self.tasks.remove(t)
        except ValueError:
            return
        self.save()
        self.render()

    def clear_done(self):
        self.tasks = [t for t in self.tasks if not t.get("done")]
        self.save()
        self.render()

    def show_plat_menu(self, idx, rx, ry):
        order = self.sorted_tasks()
        if idx >= len(order):
            return
        t = order[idx]
        self.plat_target = idx
        self.plat_menu.delete(0, "end")
        for key, name, _fg, _bg in PLATFORMS:
            mark = "  ✓" if t.get("platform") == key else ""
            options = {
                "label": f"{name}{mark}",
                "command": lambda k=key: self.set_platform(k),
            }
            icon = platform_icon(key, 16)
            if icon is not None:
                options.update(image=icon, compound="left")
            self.plat_menu.add_command(**options)
        self._popup_menu(self.plat_menu, rx, ry)

    def set_platform(self, key):
        order = self.sorted_tasks()
        if 0 <= self.plat_target < len(order):
            order[self.plat_target]["platform"] = key
            self.save()
            self.render()

    # ------------------------------------------------------------ 输入 --

    def open_entry(self):
        if not self.expanded:
            self.expanded = True
            self.save()
        self.editing = True
        self.render()
        self.entry.delete(0, "end")
        self.entry.focus_force()
        self.entry.icursor("end")

    def close_entry(self, quiet=False):
        self.editing = False
        self.editing_index = None
        try:
            self.entry.place_forget()
        except Exception:
            pass
        # 收起时必须重绘：编辑行在画布上让位给了输入框，不重绘那行文字就没了。
        # （quiet 只表示调用方不再重复触发重绘，但这里重绘本身不能省）
        self.render()

    def submit_entry(self, _e=None):
        text = strip_number(self.entry.get())

        # 改某一行：编辑态
        if self.editing_index is not None:
            order = self.sorted_tasks()
            if text and self.editing_index < len(order):
                order[self.editing_index]["text"] = text
                self.save()
            self.editing_index = None
            self.close_entry()
            return

        # 添加新任务
        added = None
        if text:
            self.tasks.append({
                "text": text,
                "platform": "none",
                "done": False,
                "created": time.time(),
            })
            self.save()
            # 新任务排在「未完成区」的末尾，不是整个列表末尾。
            # 用 is 比较身份，避免两条内容一样时 index() 匹配错。
            newt = self.tasks[-1]
            added = next((i for i, x in enumerate(self.sorted_tasks()) if x is newt), None)
        self.entry.delete(0, "end")
        self.render()
        if added is not None:
            self.flash_row(added)
        self.entry.focus_force()

    def flash_row(self, idx):
        """新行入场时闪一下底色，告诉用户"加在这一行了"。"""
        if not (0 <= idx < len(self._row_items)):
            return
        bg = self._row_items[idx]["bg"]
        try:
            self.cv.itemconfig(bg, fill=C_BG_HOVER)
            self.root.after(340, lambda: self._safe_fill(bg, ""))
        except Exception:
            pass

    def _safe_fill(self, item, color):
        try:
            self.cv.itemconfig(item, fill=color)
        except Exception:
            pass

    # ------------------------------------------------------------ 绘制 --

    def render(self):
        cv = self.cv
        order = self.sorted_tasks()
        rows = order[:MAX_ROWS]
        more = len(order) > MAX_ROWS
        pending = self.pending_count()
        total = len(self.tasks)
        done_n = total - pending

        W = PANEL_W if self.expanded else CAPSULE_W
        lh = self._lh

        # 先量出每行真实高度，再推导面板高度；平台入口固定宽，名称长度不再挤压正文。
        layout = []
        list_total = 0
        if self.expanded and rows:
            yy = HEAD_H + 6
            for t in rows:
                tl = W - 38 - TAG_W
                rm = tl - TEXT_X - 12
                f0 = self.f_done if t.get("done") else self.f_row
                disp, nl = self._wrap_text(t.get("text", ""), f0, rm, 2)
                hh = ROW_H if nl == 1 else ROW_H + lh * (nl - 1)
                layout.append({"y": yy, "h": hh, "disp": disp, "nl": nl,
                               "tag_left": tl, "room": rm})
                yy += hh
            list_total = yy - (HEAD_H + 6)

        if not self.expanded:
            H = CAPSULE_H
        else:
            body = (100 + ADD_H + 10 if total == 0 else
                    6 + list_total + ADD_H + (22 if more else 0) + 10)
            H = HEAD_H + body + (ADD_H if self.editing else 0)

        self.size = (W, H)
        self.root.geometry(f"{W}x{H}+{self.pos[0]}+{self.pos[1]}")

        cv.delete("all")
        self._rows = []
        self._row_items = []
        self._btn_items = {"min": [], "close": []}
        self._anim_items = None
        self.hover_row = -1
        self.hover_btn = None

        # 大圆角雾白面板，Pillow 生成柔和阴影与高光；无 Pillow 时退回平面浅色。
        radius = 26 if self.expanded else H // 2
        panel = glass_panel(W, H, radius)
        if panel is not None:
            cv.create_image(0, 0, anchor="nw", image=panel)
        else:
            round_rect(cv, 1, 1, W - 1, H - 1, radius,
                       fill=C_BG, outline=C_BORDER, width=1)

        # ---------------- 顶栏 / 胶囊 ----------------
        if self.expanded:
            cv.create_oval(20, 17, 26, 23, fill=C_ADD, outline="")
            cv.create_text(34, 20, anchor="w", text="当前任务",
                           fill=C_SUB, font=self.f_tiny)
            num_font, num_y, label_y = self.f_num, 47, 50
        else:
            num_font, num_y, label_y = self.f_cap, CAPSULE_H // 2, CAPSULE_H // 2 + 1

        num = str(pending)
        num_item = cv.create_text(22, num_y, anchor="w", text=num,
                                  fill=C_TEXT, font=num_font)
        label_item = cv.create_text(22 + num_font.measure(num) + 12, label_y, anchor="w",
                                    text="项待完成", fill=C_SUB, font=self.f_big)
        if not self.expanded:
            # 按实际墨迹边界对齐视觉中心，而不是依赖不同字体的理论行高。
            for item in (num_item, label_item):
                bb = cv.bbox(item)
                if bb:
                    cv.move(item, 0, round(CAPSULE_H / 2 - (bb[1] + bb[3]) / 2))

        # 同一个进度环贯穿卡片与胶囊，完成前使用强调蓝，全部完成转为绿色。
        if total:
            frac = done_n / total
            rc = W - (44 if self.expanded else 48)
            ry = 48 if self.expanded else CAPSULE_H // 2
            rr = 15
            ring_img = smooth_ring(frac, C_TRACK, C_MINT if frac >= 0.999 else C_ADD)
            if ring_img is not None:
                cv.create_image(rc, ry, image=ring_img)
            else:
                cv.create_oval(rc - rr, ry - rr, rc + rr, ry + rr,
                               outline=C_TRACK, width=4)
                if frac > 0:
                    steps = max(10, int(360 * frac / 3))
                    ring_pts = []
                    for k in range(steps + 1):
                        a = math.radians(90 - 360 * frac * k / steps)
                        ring_pts.append((rc + (rr - 2) * math.cos(a),
                                         ry - (rr - 2) * math.sin(a)))
                    stamp_path(cv, ring_pts,
                               C_MINT if frac >= 0.999 else C_ADD, r=2.2)
            if frac < 0.999:
                ring_text = cv.create_text(rc, ry, text=f"{done_n}/{total}",
                                           fill=C_SUB, font=self.f_tag)
                bb = cv.bbox(ring_text)
                if bb:
                    cv.move(ring_text, 0, round(ry - (bb[1] + bb[3]) / 2))

        if self.expanded:
            # 顶栏整体都可点击；右侧下箭头只是“可收起”的视觉提示。
            self._btn_items["min"] += [
                cv.create_line(W - 65, 17, W - 60, 22, fill=C_FAINT,
                               width=1.5, capstyle="round"),
                cv.create_line(W - 60, 22, W - 55, 17, fill=C_FAINT,
                               width=1.5, capstyle="round"),
            ]
            self._btn_items["close"] += [
                cv.create_line(W - 26, 16, W - 18, 24, fill=C_FAINT,
                               width=1.5, capstyle="round"),
                cv.create_line(W - 18, 16, W - 26, 24, fill=C_FAINT,
                               width=1.5, capstyle="round"),
            ]
        else:
            ax, ay = W - 20, CAPSULE_H // 2 + 1
            cv.create_line(ax - 5, ay + 2, ax, ay - 3,
                           fill=C_FAINT, width=1.4, capstyle="round")
            cv.create_line(ax, ay - 3, ax + 5, ay + 2,
                           fill=C_FAINT, width=1.4, capstyle="round")

        if self.expanded:
            if self.toast:
                sub, sub_color = self.toast, C_ADD
            elif total == 0:
                sub, sub_color = "添加第一项任务", C_FAINT
            elif pending == 0:
                sub, sub_color = f"全部 {total} 项已完成", C_MINT
            elif done_n:
                sub, sub_color = f"已完成 {done_n} 项", C_FAINT
            else:
                sub, sub_color = "点击顶栏收起", C_FAINT
            cv.create_text(22, 73, anchor="w", text=sub,
                           fill=sub_color, font=self.f_tiny)

        if not self.expanded:
            # 绘制函数里只清理编辑状态，不能反向调用会 render() 的 close_entry()。
            self.editing = False
            self.editing_index = None
            self.entry.place_forget()
            return


        # ---------------- 空状态 ----------------
        if total == 0:
            cy0 = HEAD_H + 32
            cv.create_oval(W / 2 - 15, cy0 - 15, W / 2 + 15, cy0 + 15,
                           outline=C_BORDER, width=1, dash=(2, 3))
            cv.create_text(W / 2, cy0, text="+", fill=C_ADD, font=self.f_plus)
            cv.create_text(W / 2, cy0 + 31, text="记下正在做的事", fill=C_SUB, font=self.f_row)
            cv.create_text(W / 2, cy0 + 49, text="Ctrl+Alt+H 收起 / 展开", fill=C_FAINT, font=self.f_tiny)
            add_y = HEAD_H + 100
        else:
            cv.create_line(18, HEAD_H, W - 18, HEAD_H, fill=C_BORDER)
            add_y = HEAD_H + 6 + list_total

        # ---------------- 任务行 ----------------
        list_top = HEAD_H + 6
        self._list_top = list_top

        for i, t in enumerate(rows):
            if i >= len(layout):
                break
            L = layout[i]
            y, h, disp, nl = L["y"], L["h"], L["disp"], L["nl"]
            tag_left, room = L["tag_left"], L["room"]
            cy = y + h // 2
            is_done = bool(t.get("done"))
            key = t.get("platform", "none")

            # 圆角悬停底只负责反馈，平时完全隐去，保持任务列表干净。
            bg = round_rect(cv, 10, y + 3, W - 10, y + h - 3, 10,
                            fill="", outline="")
            self._row_items.append({"bg": bg, "del": None, "circle": None})

            # 勾选圈
            cx, r = CHECK_X, 9
            animating = is_done and (i == self.anim_row) and nl == 1
            if is_done:
                circle_id = cv.create_oval(cx - r, cy - r, cx + r, cy + r,
                                           fill=C_INK_FILL, outline="")
                if not animating:
                    chk = smooth_check(1.0, "#ffffff")
                    if chk is not None:
                        cv.create_image(cx, cy, image=chk)
                    else:
                        stamp_path(cv, densify([(cx - 4.2, cy + 0.5),
                                               (cx - 1.3, cy + 3.4),
                                               (cx + 4.4, cy - 3.0)]),
                                   "#ffffff", r=2.4)
                else:
                    # 勾和删除线交给 play_check_anim 逐帧补上
                    self._anim_items = {
                        "circle": circle_id, "cx": cx, "cy": cy,
                        "text_w": self.f_row.measure(disp),
                    }
            else:
                circle_id = cv.create_oval(cx - r, cy - r, cx + r, cy + r,
                                           outline=C_FAINT, width=1.2, fill="")
                self._row_items[-1]["circle"] = circle_id

            # 每行都有固定尺寸的玻璃图标入口；未选择时显示“＋”，其他平台显示三点。
            unmarked = key == "none"
            px1, px2 = tag_left, tag_left + TAG_W
            control = glass_control(TAG_W, TAG_H, 12, "quiet" if unmarked else "plain")
            if control is not None:
                cv.create_image(px1, cy - TAG_H // 2, anchor="nw", image=control)
            else:
                round_rect(cv, px1, cy - TAG_H // 2, px2, cy + TAG_H // 2, 12,
                           fill=C_BG_HOVER if unmarked else C_SURFACE,
                           outline=C_BORDER)
            icon = platform_icon(key, 20, dim=is_done)
            if icon is not None:
                cv.create_image((px1 + px2) // 2, cy, image=icon)
            else:
                fg = PLAT_MAP[key][1]
                text_color = C_DONE if is_done else (C_FAINT if unmarked else fg)
                cv.create_text((px1 + px2) // 2, cy, text=PLATFORM_FALLBACK.get(key, "•"),
                               fill=text_color, font=self.f_tag)

            # 自动序号按当前排序生成；完成沉底或删除后，后续编号自动补齐。
            cv.create_text(NUMBER_X, cy, anchor="e", text=str(i + 1),
                           fill=C_FAINT, font=self.f_tiny)

            # 任务文字：单行居中，两行则整块垂直居中
            font = self.f_done if (is_done and not animating) else self.f_row
            if self.editing_index != i:          # 正在改的那行让位给输入框
                if nl == 1:
                    tid = cv.create_text(TEXT_X, cy, anchor="w", text=disp,
                                         fill=C_DONE if is_done else C_TEXT,
                                         font=font)
                else:
                    ttop = cy - (lh * nl) // 2
                    tid = cv.create_text(TEXT_X, ttop, anchor="nw", text=disp,
                                         justify="left",
                                         fill=C_DONE if is_done else C_TEXT,
                                         font=font)
                if animating:
                    self._anim_items["text_item"] = tid
                elif is_done:
                    # 014 原版是 2px 圆头删除线；字体自带的只有 1px，暗底上几乎看不见
                    if nl == 1:
                        tw = font.measure(disp)
                        if tw > 0:
                            cv.create_line(TEXT_X, cy + 1, TEXT_X + tw, cy + 1,
                                           fill=C_SUB, width=1.5, capstyle="round")
                    else:
                        ttop2 = cy - (lh * nl) // 2
                        for k, seg in enumerate(disp.split("\n")):
                            tw = font.measure(seg)
                            if tw > 0:
                                lyy = ttop2 + lh * k + lh // 2 + 1
                                cv.create_line(TEXT_X, lyy, TEXT_X + tw, lyy,
                                               fill=C_SUB, width=1.5, capstyle="round")

            # 删除（平时很淡，悬停才亮）
            did = cv.create_text(W - 19, cy, text="×", fill=C_DEL, font=self.f_row)
            self._row_items[-1]["del"] = did

            # 行间 inset 细线
            if i < len(rows) - 1:
                cv.create_line(TEXT_X, y + h - 1, W - 18, y + h - 1, fill=C_TRACK)

            self._rows.append((y, tag_left, room, h))

        # 添加是此屏唯一的主操作，使用一枚蓝色玻璃胶囊，不与其他控件争抢强调。
        if not self.editing:
            bcy = add_y + ADD_H // 2
            action = glass_control(W - 36, 40, 20, "action")
            if action is not None:
                cv.create_image(18, bcy - 20, anchor="nw", image=action)
            else:
                round_rect(cv, 18, bcy - 18, W - 18, bcy + 18, 18,
                           fill=C_ADD, outline="")
            cv.create_text(40, bcy, text="+", fill="#FFFFFF", font=self.f_plus)
            cv.create_text(64, bcy, anchor="w", text="添加任务",
                           fill="#FFFFFF", font=self.f_big)

        if more:
            cv.create_text(W / 2, add_y + ADD_H + 8,
                           text=f"还有 {len(order) - MAX_ROWS} 项…",
                           fill=C_FAINT, font=self.f_tiny)

        # 输入框定位
        if self.editing_index is not None and self.editing_index < len(rows):
            i = self.editing_index
            ry, _tl, rroom, rh = self._rows[i]
            rcy = ry + rh // 2
            self.entry.place(x=TEXT_X - 2, y=rcy - 14, width=max(rroom + 8, 80), height=28)
            self.entry.lift()
        elif self.editing:
            ey = add_y + 4
            self.entry.place(x=18, y=ey, width=W - 36, height=ROW_H - 8)
            self.entry.lift()
        else:
            self.entry.place_forget()

    # 不能出现在行首的标点（中文排版的避头尾规则）
    NO_LINE_START = "，。、；：！？）》」』】…·％%,.;:!?)]}\"'"

    def _wrap_text(self, text, font, max_px, limit=2):
        """手动折行，返回 (带换行的文本, 行数)。

        不用 canvas 的 width 自动折行，因为那样中文标点会跑到行首
        （「…描述」下一行以「，」开头），很难看。
        """
        if max_px <= 12 or not text:
            return self._clip(text, font, max_px), 1

        lines, cur, i, n = [], "", 0, len(text)
        while i < n:
            ch = text[i]
            # 英文/数字整词不拆
            if ch.isascii() and not ch.isspace():
                j = i
                while j < n and text[j].isascii() and not text[j].isspace():
                    j += 1
                word = text[i:j]
                if cur and font.measure(cur + word) > max_px:
                    lines.append(cur)
                    cur = word
                else:
                    cur += word
                i = j
                continue
            if cur and font.measure(cur + ch) > max_px:
                if ch in self.NO_LINE_START:
                    # 标点硬塞回本行末尾，宁可稍微超一点点
                    cur += ch
                    lines.append(cur)
                    cur = ""
                else:
                    lines.append(cur)
                    cur = ch
            else:
                cur += ch
            i += 1
        if cur:
            lines.append(cur)

        if len(lines) > limit:
            kept = lines[:limit]
            tail = kept[-1]
            while tail and font.measure(tail + "…") > max_px:
                tail = tail[:-1]
            kept[-1] = (tail or "") + "…"
            lines = kept
        # 纯中文两行排版避免“孤字成行”：末行过短时从上一行均衡移字。
        if len(lines) == 2 and not re.search(r"[A-Za-z0-9]", text):
            first, last = lines
            while (first and font.measure(last) < font.measure(first) * 0.55
                   and first[-1] not in self.NO_LINE_START):
                last = first[-1] + last
                first = first[:-1]
            lines = [first, last]
        return "\n".join(lines), len(lines)

    def _clip(self, text, font, max_px):
        if max_px <= 10:
            return "…"
        if font.measure(text) <= max_px:
            return text
        while text and font.measure(text + "…") > max_px:
            text = text[:-1]
        return text + "…" if text else "…"

    def run(self):
        self.root.mainloop()


MUTEX_NAME = "AgentTaskHUD_SingleInstance_v1"
SHOW_EVENT = "AgentTaskHUD_ShowEvent_v1"


def acquire_single_instance():
    """返回 handle 表示抢到了；返回 None 表示已有实例在跑。

    已有实例时顺手 SetEvent 通知它把窗口亮出来——否则用户重复双击
    bat 只会看到"什么都没发生"，很容易误以为程序退出了。
    """
    try:
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        h = k32.CreateMutexW(None, False, MUTEX_NAME)
        if not h:
            return True
        if ctypes.get_last_error() == 183:      # ERROR_ALREADY_EXISTS
            log_line("已有实例在运行 → 通知它显示窗口，本次启动退出")
            try:
                ev = k32.OpenEventW(0x0002, False, SHOW_EVENT)   # EVENT_MODIFY_STATE
                if ev:
                    k32.SetEvent(ev)
                    k32.CloseHandle(ev)
            except Exception:
                pass
            return None
        return h
    except Exception:
        return True


def watch_show_event(out_queue):
    """等第二个实例发来的"请显示"信号。必须跑在独立线程，否则会卡死主线程。"""
    def run():
        try:
            k32 = ctypes.WinDLL("kernel32", use_last_error=True)
            ev = k32.CreateEventW(None, False, False, SHOW_EVENT)
            if not ev:
                return
            while True:
                k32.WaitForSingleObject(ev, 0xFFFFFFFF)   # INFINITE
                out_queue.put("show")
        except Exception:
            pass

    threading.Thread(target=run, daemon=True).start()


def cli_dump():
    conf = load_conf()
    tasks = conf.get("tasks", [])
    pend = [t for t in tasks if not t.get("done")]
    done = [t for t in tasks if t.get("done")]
    print(f"待完成 {len(pend)} 项，已完成 {len(done)} 项\n")
    for t in pend + done:
        mark = "✓" if t.get("done") else "○"
        plat = PLAT_MAP.get(t.get("platform", "none"), ("?", ""))[0]
        print(f"  {mark} {t.get('text',''):<30} [{plat}]")


def install_hooks():
    """任何线程里的异常都落盘。pythonw 没有控制台，不装钩子就彻底无声。"""
    import traceback

    def _hook(etype, value, tb):
        log_line("主线程未捕获异常:\n" + "".join(
            traceback.format_exception(etype, value, tb)))

    sys.excepthook = _hook

    def _thread_hook(args):
        name = args.thread.name if args.thread else "?"
        log_line(f"线程 {name} 异常:\n" + "".join(
            traceback.format_exception(args.exc_type, args.exc_value,
                                       args.exc_traceback)))

    try:
        threading.excepthook = _thread_hook
    except Exception:
        pass


def main():
    """入口。"""
    global CONF_PATH
    install_hooks()
    # --config <path>：给调试用的独立配置，避免测试数据覆盖真实任务
    if "--config" in sys.argv:
        i = sys.argv.index("--config")
        if i + 1 < len(sys.argv):
            CONF_PATH = os.path.abspath(sys.argv[i + 1])
    if "--dump" in sys.argv:
        cli_dump()
        return
    try:
        ctypes.windll.user32.SetProcessDPIAware()
    except Exception:
        pass
    # 独立 AppID：否则任务栏会沿用 pythonw.exe 的图标缓存，自定义图标刷不出来
    try:
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(
            ctypes.c_wchar_p("AgentTaskHUD.TaskHud.1"))
    except Exception:
        pass
    if acquire_single_instance() is None:
        return
    try:
        TaskHUD().run()
        log_line("窗口关闭 → 进程正常结束")
    except Exception:
        import traceback
        log_line("异常崩溃：\n" + traceback.format_exc())
        with open(os.path.join(APP_DIR, "error.log"), "a", encoding="utf-8") as f:
            f.write(f"\n--- {time.strftime('%Y-%m-%d %H:%M:%S')} ---\n")
            f.write(traceback.format_exc())
        raise


if __name__ == "__main__":
    main()
