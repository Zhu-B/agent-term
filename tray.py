# -*- coding: utf-8 -*-
"""tray.py — M33 系统托盘(Windows, 纯标准库 ctypes): 关闭主窗 → 后台待机的唤回口.

路线史(2026-10-16 一晚踩平, 别走回头路):
  ① 子类化 Tk 窗口 wndproc 截托盘回调消息(dropfiles.py 先例) —— **投递型消息必崩**:
    PostMessage/Shell_NotifyIcon 的回调在 Tcl 事件分发的 GIL 释放相位进来,
    ctypes 回调拿不到线程状态直接 fatal(PyEval_RestoreThread: GIL released),
    update() 和 mainloop() 双双实锤; dropfiles 的 WM_KEYDOWN/WM_DROPFILES 能活
    是输入类消息走的另一条分发路 —— 同一手法对不同消息类型结论不同, 别类推.
  ② 正解 = **专用消息线程**: 自注册窗口类 + message-only 窗口 + GetMessage 循环
    全跑在一个 threading.Thread(它是 Python 线程, 永远有线程状态 → 回调不崩);
    wndproc 里只 queue.put(纯 Python, 零 Tcl); Tk 侧 root.after 轮询队列消费
    (控件操作全在主线程). 线程 daemon, 收尾 PostMessage(WM_CLOSE) 让它自然退.

交互: 左键 = on_open; 右键 = tk 菜单「打开/退出」(先 SetForegroundWindow 破前台锁
再 tk_popup, 事后 PostMessage WM_NULL —— 托盘菜单经典配方, 不破前台锁菜单会
"立着但点不动").

图标: 运行时 GDI 画 32×32 蓝◆(CreateIconIndirect; GetDC 在 user32 不在 gdi32,
实测坑), 失败回退 LoadIconW(IDI_APPLICATION) —— 仓库零图标资源, 不为此引二进制件.

安全口径: 全程 try/except, 任何失败 ok=False —— 上层(AppShell._on_root_close)
据此回退"直接关闭", 绝不因托盘坏而关不掉窗. 非 Windows ok=False.
"""
from __future__ import annotations

import ctypes
import queue
import sys
import threading
from ctypes import wintypes

_WIN = sys.platform == "win32"

WM_TRAY = 0x8001              # WM_APP+1: Shell_NotifyIcon 的 uCallbackMessage
WM_LBUTTONUP = 0x0202
WM_RBUTTONUP = 0x0205
WM_NULL = 0x0000
WM_CLOSE = 0x0010
WM_DESTROY = 0x0002
GWL_WNDPROC = -4
NIM_ADD, NIM_DELETE = 0, 2
NIF_MESSAGE, NIF_ICON, NIF_TIP = 0x01, 0x02, 0x04
IDI_APPLICATION = 32512
HWND_MESSAGE = wintypes.HWND(-3)
BI_RGB = 0
DIB_RGB_COLORS = 0
CLS_NAME = "agent_term_tray"

_user32 = _shell32 = _gdi32 = _kernel32 = WNDPROC = None
if _WIN:
    _user32 = ctypes.windll.user32
    _shell32 = ctypes.windll.shell32
    _gdi32 = ctypes.windll.gdi32
    _kernel32 = ctypes.windll.kernel32
    WNDPROC = ctypes.WINFUNCTYPE(ctypes.c_ssize_t, wintypes.HWND, wintypes.UINT,
                                 wintypes.WPARAM, wintypes.LPARAM)
    # x64 句柄尺寸坑(voice.py 同教训): 指针参数显式 argtypes
    for _fn, _ats in (
            (_user32.CreateWindowExW, [wintypes.DWORD, wintypes.LPCWSTR,
                                       wintypes.LPCWSTR, wintypes.DWORD,
                                       ctypes.c_int, ctypes.c_int, ctypes.c_int,
                                       ctypes.c_int, wintypes.HWND,
                                       wintypes.HMENU, wintypes.HINSTANCE,
                                       wintypes.LPVOID]),
            (_user32.DefWindowProcW, [wintypes.HWND, wintypes.UINT,
                                      wintypes.WPARAM, wintypes.LPARAM]),
            (_user32.SetWindowLongPtrW, [wintypes.HWND, ctypes.c_int,
                                         ctypes.c_ssize_t]),
            (_user32.GetWindowLongPtrW, [wintypes.HWND, ctypes.c_int]),
            (_user32.CallWindowProcW, [ctypes.c_ssize_t, wintypes.HWND,
                                       wintypes.UINT, wintypes.WPARAM,
                                       wintypes.LPARAM]),
            (_user32.GetMessageW, [ctypes.POINTER(wintypes.MSG), wintypes.HWND,
                                   wintypes.UINT, wintypes.UINT])):
        _fn.argtypes = _ats
        _fn.restype = ctypes.c_ssize_t
        _fn.argtypes = _ats


class _NICW(ctypes.Structure):
    """老式 NOTIFYICONDATAW(只定义到 szTip): cbSize 传本结构尺寸即版本化标记,
    Win10/11 认这个老版本(NIM_ADD 实测返 1)."""
    _fields_ = [("cbSize", wintypes.DWORD), ("hWnd", wintypes.HWND),
                ("uID", wintypes.UINT), ("uFlags", wintypes.UINT),
                ("uCallbackMessage", wintypes.UINT), ("hIcon", wintypes.HICON),
                ("szTip", wintypes.WCHAR * 128)]


class _WCXW(ctypes.Structure):
    _fields_ = [("style", wintypes.UINT), ("lpfnWndProc", WNDPROC),
                ("cbClsExtra", ctypes.c_int), ("cbWndExtra", ctypes.c_int),
                ("hInstance", wintypes.HINSTANCE), ("hIcon", wintypes.HICON),
                ("hCursor", wintypes.HANDLE), ("hbrBackground",
                                               wintypes.HBRUSH),
                ("lpszMenuName", wintypes.LPCWSTR),
                ("lpszClassName", wintypes.LPCWSTR)]


def _make_hicon(size=32):
    """32×32 ARGB: 透明底 + accent(#2563eb)实心菱形 → CreateIconIndirect.
    任何一步失败返 LoadIconW(IDI_APPLICATION)(系统默认图标, 永远拿得到)."""
    try:
        import ctypes as ct

        class _BMIH(ct.Structure):
            _fields_ = [("biSize", wintypes.DWORD), ("biWidth", wintypes.LONG),
                        ("biHeight", wintypes.LONG), ("biPlanes", wintypes.WORD),
                        ("biBitCount", wintypes.WORD),
                        ("biCompression", wintypes.DWORD),
                        ("biSizeImage", wintypes.DWORD), ("biXPelsPerMeter",
                                                          wintypes.LONG),
                        ("biYPelsPerMeter", wintypes.LONG),
                        ("biClrUsed", wintypes.DWORD),
                        ("biClrImportant", wintypes.DWORD)]

        class _BMI(ct.Structure):
            _fields_ = [("bmiHeader", _BMIH), ("bmiColors", wintypes.DWORD * 3)]

        bmi = _BMI()
        bmi.bmiHeader = _BMIH(ct.sizeof(_BMIH), size, -size, 1, 32, BI_RGB,
                              0, 0, 0, 0, 0)      # 负 biHeight = top-down
        ptr = ct.c_void_p()
        hdc = _user32.GetDC(None)                # GetDC 在 user32(不在 gdi32, 实测坑)
        color = _gdi32.CreateDIBSection(hdc, ct.byref(bmi), DIB_RGB_COLORS,
                                        ct.byref(ptr), None, 0)
        _user32.ReleaseDC(None, hdc)
        if not color or not ptr:
            raise OSError("CreateDIBSection 失败")
        bgra = (0xEB, 0x63, 0x25, 0xFF)          # accent #2563eb 的 BGRA 内存序
        half = size // 2
        arr = (ct.c_ubyte * (size * size * 4)).from_address(ptr.value)
        for y in range(size):
            for x in range(size):
                if abs(x - half + 0.5) + abs(y - half + 0.5) <= half - 1:
                    i = (y * size + x) * 4
                    arr[i], arr[i + 1], arr[i + 2], arr[i + 3] = bgra
        mask = _gdi32.CreateBitmap(size, size, 1, 1, None)   # 零掩码: alpha 说了算

        class _II(ct.Structure):
            _fields_ = [("fIcon", wintypes.BOOL), ("xHotspot", wintypes.DWORD),
                        ("yHotspot", wintypes.DWORD), ("hbmMask",
                                                       wintypes.HBITMAP),
                        ("hbmColor", wintypes.HBITMAP)]

        ii = _II(True, 0, 0, mask, color)
        hicon = _user32.CreateIconIndirect(ct.byref(ii))
        _gdi32.DeleteObject(mask)
        _gdi32.DeleteObject(color)
        if hicon:
            return hicon
    except Exception:
        pass
    return _user32.LoadIconW(None, IDI_APPLICATION)


def _base_proc(h, m, wp, lp):
    """窗口类的哑 wndproc(纯 DefWindowProc). 类注册一次进程级复用(同名二次
    Register 必失败 → 不当错误); 每只托盘建窗后**按实例子类化**(同线程自有
    窗口), 事件进各自的队列 —— 不然第二只托盘会打进第一只(已死)实例的蹦床."""
    return _user32.DefWindowProcW(h, m, wp, lp)


_BASE_PROC_REF = WNDPROC(_base_proc) if WNDPROC is not None else None


class TrayIcon:
    """托盘图标(专用消息线程版, 见模块头路线②). ok=False = 不可用(非 Windows/
    任何 ctypes 失败), 上层回退直接关闭. on_open/on_quit 由 Tk 侧 after 轮询
    队列在主线程调用 —— 回调里可以放心动控件."""

    POLL_MS = 150               # Tk 侧轮询间隔(托盘点击的感知延迟上限)

    def __init__(self, root, on_open, on_quit, tip="agent-term"):
        self.ok = False
        self._root = root
        self._on_open = on_open
        self._on_quit = on_quit
        self._events = queue.Queue()
        self._removed = False
        self._menu = None
        self._poll_id = None
        if not _WIN:
            return
        try:
            self._icon = _make_hicon()
            self._tip = tip[:127]
            self._ready = threading.Event()
            self._thread = threading.Thread(target=self._thread_main,
                                            daemon=True, name="at-tray")
            self._thread.start()
            self._ready.wait(2.0)              # 消息线程建窗+NIM_ADD 的结果
            if not self.ok:
                return
            self._poll_id = root.after(self.POLL_MS, self._poll)
        except Exception:
            pass

    # ---- 消息线程: 注册窗口类 + message-only 窗 + NIM_ADD + GetMessage 循环 ----
    def _thread_main(self):
        try:
            hinst = _kernel32.GetModuleHandleW(None)
            wc = _WCXW(0, _BASE_PROC_REF, 0, 0, hinst, 0, 0, 0, None, CLS_NAME)
            self._wc_ref = wc                  # 防 GC(结构体里藏着 wndproc 指针)
            _user32.RegisterClassW(ctypes.byref(wc))   # 同名已注册=幂等(类进程级
            # 复用; 类proc是哑的, 每实例窗口下面单独子类化)
            hwnd = _user32.CreateWindowExW(0, CLS_NAME, "agent-term tray", 0,
                                           0, 0, 0, 0, HWND_MESSAGE, None,
                                           hinst, None)
            if not hwnd:
                self._ready.set()
                return
            old = _user32.GetWindowLongPtrW(hwnd, GWL_WNDPROC)
            if not old:
                _user32.DestroyWindow(hwnd)
                self._ready.set()
                return
            self._old_proc = old
            self._proc_ref = WNDPROC(self._wndproc)   # 按实例子类化(防 GC 挂实例)
            _user32.SetWindowLongPtrW(hwnd, GWL_WNDPROC,
                                      ctypes.cast(self._proc_ref,
                                                  ctypes.c_void_p).value)
            self.hwnd = hwnd
            nid = _NICW(ctypes.sizeof(_NICW), hwnd, 1,
                        NIF_MESSAGE | NIF_ICON | NIF_TIP, WM_TRAY,
                        self._icon, self._tip)
            self._nid = nid                    # 防 GC; NIM_DELETE 还要用
            if not _shell32.Shell_NotifyIconW(NIM_ADD, ctypes.byref(nid)):
                _user32.DestroyWindow(hwnd)
                self._ready.set()
                return
            self.ok = True
            self._ready.set()
            msg = wintypes.MSG()
            while _user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
                _user32.TranslateMessage(ctypes.byref(msg))
                _user32.DispatchMessageW(ctypes.byref(msg))
        except Exception:
            try:
                self.ok = False
                self._ready.set()
            except Exception:
                pass

    def _wndproc(self, h, m, wp, lp):
        """跑在消息线程(Python 线程=有线程状态, 回调不崩). 只入队, 零 Tcl."""
        if m == WM_TRAY and not self._removed:
            try:
                self._events.put(lp)           # lp = 鼠标消息(WM_LBUTTONUP/…)
            except Exception:
                pass
            return 0
        if m == WM_DESTROY:
            _user32.PostQuitMessage(0)
            return 0
        if m == WM_CLOSE:
            _user32.DestroyWindow(h)
            return 0
        return _user32.CallWindowProcW(self._old_proc, h, m, wp, lp)

    # ---- Tk 侧: after 轮询消费队列(控件操作全在主线程) ----
    def _poll(self):
        if self._removed:
            return
        try:
            while True:
                try:
                    lp = self._events.get_nowait()
                except queue.Empty:
                    break
                if lp == WM_LBUTTONUP and self._on_open is not None:
                    self._root.after(0, self._on_open)
                elif lp == WM_RBUTTONUP:
                    self._root.after(0, self._popup)
        finally:
            if not self._removed:
                self._poll_id = self._root.after(self.POLL_MS, self._poll)

    def _popup(self):
        """右键菜单: 破前台锁 → tk_popup → WM_NULL(经典配方, 见模块头)."""
        try:
            import tkinter as tk
            hwnd = getattr(self, "hwnd", 0)
            if hwnd:
                _user32.SetForegroundWindow(hwnd)
            if self._menu is not None:           # 上一只菜单收掉(防累积, factory 同款)
                try:
                    self._menu.destroy()
                except Exception:
                    pass
            m = self._menu = tk.Menu(self._root, tearoff=0, bg="#ffffff",
                                     fg="#1f2328", activebackground="#dbe7ff",
                                     activeforeground="#1f2328", relief="flat",
                                     borderwidth=1)
            m.add_command(label="打开", command=self._on_open or (lambda: None))
            m.add_separator()
            m.add_command(label="退出", command=self._on_quit or (lambda: None))
            try:
                m.tk_popup(self._root.winfo_pointerx(),
                           self._root.winfo_pointery())
            finally:
                try:
                    m.grab_release()
                except Exception:
                    pass
            if hwnd:
                _user32.PostMessageW(hwnd, WM_NULL, 0, 0)
        except Exception:
            pass

    def remove(self):
        """退托盘(NIM_DELETE + 停轮询 + 消息线程自然退); 幂等, 失败静默(不挡退出)."""
        if self._removed:
            return
        self._removed = True
        if self._poll_id is not None:
            try:
                self._root.after_cancel(self._poll_id)
            except Exception:
                pass
        if not _WIN or not getattr(self, "hwnd", 0):
            return
        try:
            _shell32.Shell_NotifyIconW(NIM_DELETE, ctypes.byref(self._nid))
        except Exception:
            pass
        try:
            _user32.PostMessageW(self.hwnd, WM_CLOSE, 0, 0)   # 线程 GetMessage 退
        except Exception:
            pass
