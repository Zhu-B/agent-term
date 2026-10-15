# -*- coding: utf-8 -*-
"""dropfiles.py — Windows 文件拖放进 tkinter 窗口(WM_DROPFILES + OLE 初始化).

路线史(2026-10-10 一晚踩平, 别走回头路):
  ① DragAcceptFiles+wndproc 子类化, 没初始化 OLE → Explorer 拖入零事件
    (DragAcceptFiles 依赖的 shell 原生 OLE 包装目标注册不上).
  ② 自实现 IDropTarget COM + RegisterDragDrop → DragEnter 真能触发, 但
    **CPython 3.13 的 ctypes COM 回调在 Tk mainloop 里重入必崩**
    (_PyThreadState_Attach: non-NULL old thread state; Store 版与普通版
    3.13 双双当场崩) —— 此路在纯 Python 里无解, 弃.
  ③ 正解 = ①+OLE 初始化: Tk 线程跑一次 OleInitialize 后 DragAcceptFiles,
    shell32 会给窗口挂**原生** OLE 包装目标(全程 C 代码, 无 Python 回调),
    把 Explorer 的 OLE 拖放翻译成 WM_DROPFILES 消息 → 我们只子类化 wndproc
    截这一条消息(实测该回调路径跑十几分钟/上万条消息零问题), 其余消息
    CallWindowProc 原样转交.

坑位备忘: Drag* 三件套在 shell32(不在 user32); WNDPROC 指针传
SetWindowLongPtrW 要 ctypes.cast 取地址; 回调引用挂窗口对象防 GC.
"""
from __future__ import annotations

import ctypes
import sys
from ctypes import wintypes

WM_DROPFILES = 0x0233
WM_KEYDOWN = 0x0100
VK_RETURN = 0x0D
GWL_WNDPROC = -4
GWL_EXSTYLE = -20
WS_EX_ACCEPTFILES = 0x10
CF_HDROP = 15

_user32 = ctypes.windll.user32
_shell32 = ctypes.windll.shell32
_ole32 = ctypes.windll.ole32
WNDPROC = ctypes.WINFUNCTYPE(ctypes.c_ssize_t, wintypes.HWND, wintypes.UINT,
                             wintypes.WPARAM, wintypes.LPARAM)
_user32.SetWindowLongPtrW.argtypes = [wintypes.HWND, ctypes.c_int, ctypes.c_ssize_t]
_user32.SetWindowLongPtrW.restype = ctypes.c_ssize_t
_user32.GetWindowLongPtrW.argtypes = [wintypes.HWND, ctypes.c_int]
_user32.GetWindowLongPtrW.restype = ctypes.c_ssize_t
_user32.CallWindowProcW.argtypes = [ctypes.c_ssize_t, wintypes.HWND, wintypes.UINT,
                                    wintypes.WPARAM, wintypes.LPARAM]
_user32.CallWindowProcW.restype = ctypes.c_ssize_t
_shell32.DragQueryFileW.argtypes = [wintypes.HANDLE, wintypes.UINT, wintypes.LPWSTR,
                                    wintypes.UINT]
_shell32.DragAcceptFiles.argtypes = [wintypes.HWND, wintypes.BOOL]

_ole_inited = False


def _ensure_ole():
    """Tk 线程跑一次 OleInitialize(STA): 没它 DragAcceptFiles 的 shell 原生
    OLE 包装目标注册不上, Explorer 拖入零事件(路线①的坑)."""
    global _ole_inited
    if not _ole_inited:
        _ole32.OleInitialize(None)      # S_FALSE(已初始化)也算成, 不做逆初始化
        _ole_inited = True


def _paths_from_hdrop(hdrop) -> list:
    """HDROP → 文件路径列表(宽字符), 读完 DragFinish 释放系统内存."""
    return _hdrop_paths(hdrop, finish=True)


_user32 = ctypes.windll.user32


def _hdrop_paths(hdrop, finish: bool) -> list:
    """HDROP → 路径列表. finish=拖放句柄要 DragFinish; 剪贴板句柄绝不能 Finish."""
    n = _shell32.DragQueryFileW(hdrop, 0xFFFFFFFF, None, 0)
    out = []
    buf = ctypes.create_unicode_buffer(1024)
    for i in range(n):
        if _shell32.DragQueryFileW(hdrop, i, buf, 1024):
            out.append(buf.value)
    if finish:
        _shell32.DragFinish(hdrop)
    return out


def clipboard_files() -> list:
    """剪贴板里被复制的文件路径(CF_HDROP); 没有返回 [].

    路线⑤(2026-10-10 定案): 拖放在 Python3.13+tkinter 上三条路全灭(见模块头),
    改走"资源管理器 Ctrl+C 复制文件 → 输入框 Ctrl+V 插路径". 剪贴板 API 是
    我们主动调用的普通函数, 零回调零重入, 崩无可崩. 剪贴板句柄属系统,
    只 DragQueryFile 绝不 DragFinish."""
    if not _user32.OpenClipboard(None):
        return []
    try:
        h = _user32.GetClipboardData(CF_HDROP)
        if not h:
            return []
        try:
            return _hdrop_paths(h, finish=False)
        except Exception:
            return []
    finally:
        _user32.CloseClipboard()


def watch_enter(window, cb):
    """OS 层回车兜底(M9.4): 用户机器上 IME+Tk Text 会把 Enter 在 Tk 内部整个
    吞掉(所有绑定零触发, 2026-10-10 真面板诊断实锤), 但窗口消息照来 —— 子类化
    wndproc 截 WM_KEYDOWN(VK_RETURN) 调 cb(). cb 必须极小(只入队), 动控件交给
    Tk 定时器上下文. 返回 disable(); 非 Windows/非顶层返回 None."""
    if sys.platform != "win32":
        return None
    try:
        hwnd = window.winfo_id()
        if not hwnd:
            return None
        old = _user32.GetWindowLongPtrW(hwnd, GWL_WNDPROC)
        if not old:
            return None
    except Exception:
        return None

    def proc(h, msg, wp, lp, _old=old):
        if msg == WM_KEYDOWN and wp == VK_RETURN:
            try:
                cb()
            except Exception:
                pass
            return _user32.CallWindowProcW(_old, h, msg, wp, lp)
        return _user32.CallWindowProcW(_old, h, msg, wp, lp)

    ref = WNDPROC(proc)
    _user32.SetWindowLongPtrW(hwnd, GWL_WNDPROC,
                              ctypes.cast(ref, ctypes.c_void_p).value)
    window._enter_proc_ref = ref       # 防 GC(与拖放子类化同理, 链式叠加互不干扰)

    def disable():
        try:
            _user32.SetWindowLongPtrW(hwnd, GWL_WNDPROC, old)
        except Exception:
            pass
    return disable


def enable_drop(window, handler):
    """让这个 Tk 顶层窗口接受文件拖放; handler(paths: list[str]) 在 UI 线程被调.

    路线③: OLE 初始化 + DragAcceptFiles(shell 原生包装做 OLE→WM_DROPFILES
    翻译) + wndproc 子类化截 WM_DROPFILES(其余消息原样转交).
    返回 disable() 关停函数; 非 Windows / 拿不到 hwnd 返回 None."""
    if sys.platform != "win32":
        return None
    try:
        hwnd = window.winfo_id()
        if not hwnd:
            return None
        old = _user32.GetWindowLongPtrW(hwnd, GWL_WNDPROC)
        if not old:
            return None
    except Exception:
        return None
    _ensure_ole()
    _shell32.DragAcceptFiles(hwnd, True)

    def proc(h, msg, wp, lp, _old=old):
        if msg == WM_DROPFILES:
            try:
                handler(_paths_from_hdrop(wp))
            except Exception:
                pass          # 拖放处理崩了不能带翻窗口过程
            return 0
        return _user32.CallWindowProcW(_old, h, msg, wp, lp)

    ref = WNDPROC(proc)
    _user32.SetWindowLongPtrW(hwnd, GWL_WNDPROC,
                              ctypes.cast(ref, ctypes.c_void_p).value)
    window._drop_proc_ref = ref      # 防 GC: 窗口对象在, 回调就在

    def disable():
        try:
            _user32.SetWindowLongPtrW(hwnd, GWL_WNDPROC, old)
            _shell32.DragAcceptFiles(hwnd, False)
        except Exception:
            pass
    return disable


def parse_dnd_paths(data):
    """M31: tkdnd <<DropFile>> 的 data(Tcl 列表串) → 路径列表.

    形如 `{C:/a b/c.txt} C:/d.txt` —— 含空格的条目被花括号包住, 其余空格分隔;
    解析失败/空串返回 [](调用方走"没拖到任何文件"分支, 不炸)."""
    out, buf, brace = [], [], False
    for ch in str(data or ""):
        if ch == "{":
            brace = True
        elif ch == "}":
            brace = False
        elif ch == " " and not brace:
            if buf:
                out.append("".join(buf))
                buf = []
        else:
            buf.append(ch)
    if buf:
        out.append("".join(buf))
    return out
