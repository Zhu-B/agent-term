# -*- coding: utf-8 -*-
"""frontend.py — M8 前端雏形: tkinter 会话面板(跨平台 Win/Mac, 零依赖).

架构:
  driver.AgentApp(quiet=True) — 业务内核不变
    └ EventBus 挂 Panel 的 queue_sink → queue.Queue(线程边界: tkinter 非线程安全,
      worker 线程只入队, UI 线程 root.after 轮询出队渲染 —— 铁律)
        └ tk.Text 事件样式渲染(纯 tk 控件: Win vista 主题忽略 ttk 配色, 坑8)

用法:
  python frontend.py                          # 默认家/默认档
  python frontend.py --provider glm --model glm-5.2
  python frontend.py --resume                 # 续最近会话
面板: Enter 恒发送 / Ctrl+Enter 换行(2026-10-10 终版, 不判 Shift=IME 污染免疫);
M6: 聊天窗口默认 SSE 流式(正文逐字, 思考流暗色); 中断在当前请求返回后生效;
M8.8: 忙时 Enter 自动排队(收工续发, 排队条点击清空);
写/执行弹确认框, 胶囊开关=本会话全放行.
"""
from __future__ import annotations

import argparse
import copy
import datetime
import json
import os
import queue
import subprocess
import sys
import threading
import time
import tkinter as tk
from collections import deque
from tkinter import messagebox

# M31 真拖拽(可选依赖): 装了 tkinterdnd2 → 聊天窗可按住真拖文件(资源管理器/桌面/
# 微信钉钉飞书等 OLE 拖拽源); 没装 → 静默降级, Ctrl+V 插路径(M9.2 路线⑤)照旧.
# 零依赖家法不动(先例: M20 matplotlib 可选依赖优雅降级).
try:
    from tkinterdnd2 import TkinterDnD, DND_FILES
    DND_OK = True
except Exception:                       # ImportError / 装了但缺 tkdnd 二进制
    TkinterDnD, DND_FILES, DND_OK = None, None, False

BASE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, BASE)

import at as at_mod                       # 复用 pick_provider / _collect_knobs
import ledger as ledger_mod               # M19 分包账本
import memory as mem_mod
import provider as provider_mod
import skills as skills_mod               # M17 技能包存储层
import version as version_mod             # M12a 客制化与回滚
import voice as voice_mod                 # M11 语音转文字底座
from driver import AgentApp

# 配色: 白蓝黑(用户 2026-10-09 拍板) —— 白底为主, 蓝只做点睛(按钮/焦点), 黑字.
# 用户气泡 2026-10-10 改淡蓝(原 #2563eb 实心蓝太重): 淡蓝底 + 深蓝字, 同微信浅色气泡感
C = {
    "bg": "#ffffff", "panel": "#ffffff", "panel2": "#f0f2f5",
    "border": "#e4e7ec", "text": "#181b20", "dim": "#71767f",
    "accent": "#2563eb", "accent2": "#1d4ed8",
    "userbg": "#dbeafe", "usertext": "#1e40af", "asstbg": "#f2f4f7",
    "green": "#15803d", "red": "#dc2626", "yellow": "#b45309",
    "tool": "#1d4ed8", "input": "#ffffff",
    "toggle_off": "#f0f2f5", "toggle_off_fg": "#565b64",
}

# 字体分平台(Win: YaHei UI/Cascadia; Mac: PingFang/Menlo), 兜底 default
_DARWIN = sys.platform.startswith("darwin")
UI = "PingFang SC" if _DARWIN else "Microsoft YaHei UI"
MONO = "Menlo" if _DARWIN else "Cascadia Code"


def F(size=11, weight="normal"):
    return (UI, size, weight)


class _FlatLabelBtn(tk.Label):
    """macOS 专用的"按钮平替": Aqua 主题**直接无视 tk.Button 的 bg/fg/
    activebackground**(整个平涂设计全废 —— 2026-10-13 Mac 同事实测"风格非常
    不对劲"的主案). 用 Label 画按钮, 自己实现点击/悬停(把 activebackground
    当 hover 色)/禁用态(置灰+不可点)/invoke(), 覆盖代码里用到的 tk.Button 子集。
    只在 Darwin 启用(见 FlatBtn); Windows 保持原生 tk.Button, 行为零变化."""

    _DIM = "#b3b7bf"

    def __init__(self, parent, command=None, bg=None, fg=None, **kw):
        self._cmd = command
        self._bg, self._fg = bg, fg
        self._hover = kw.pop("activebackground", None)
        self._state = kw.pop("state", "normal")
        for dead in ("relief", "borderwidth", "highlightthickness",
                     "activeforeground", "disabledforeground", "default",
                     "takefocus", "overrelief"):
            kw.pop(dead, None)
        kw.setdefault("cursor", "hand2")
        super().__init__(parent, bg=bg, fg=fg, **kw)
        self.bind("<Button-1>", lambda e: self._paint(self._hover))
        self.bind("<ButtonRelease-1>", self._clicked)
        self.bind("<Enter>", lambda e: self._paint(self._hover))
        self.bind("<Leave>", lambda e: self._paint(self._bg))

    def _paint(self, color):
        if self._state != "disabled" and color:
            super().configure(bg=color)

    def _clicked(self, e):
        self._paint(self._bg)
        if 0 <= e.x < self.winfo_width() and 0 <= e.y < self.winfo_height():
            self.invoke()               # 松手在按钮外 = 取消(tk.Button 同语义)

    def invoke(self):
        if self._state != "disabled" and self._cmd is not None:
            self._cmd()

    def configure(self, cnf=None, **kw):
        if "command" in kw:
            self._cmd = kw.pop("command")
        if "state" in kw:
            self._state = kw.pop("state")
        if "bg" in kw or "background" in kw:
            self._bg = kw.get("bg", kw.get("background"))
        if "fg" in kw or "foreground" in kw:
            self._fg = kw.get("fg", kw.get("foreground"))
        if "activebackground" in kw:    # 选区样式会随状态换 hover 色(如 pills)
            self._hover = kw.pop("activebackground")
        kw.pop("activeforeground", None)
        kw.pop("relief", None)
        kw.pop("borderwidth", None)
        if self._state == "disabled":
            kw.setdefault("fg", self._DIM)
        elif not ("fg" in kw or "foreground" in kw):
            kw["fg"] = self._fg           # 从禁用恢复: 还原原色
        super().configure(cnf, **kw)
        self._paint(self._bg)

    config = configure

    def cget(self, key):
        if key == "state":
            return self._state
        return super().cget(key)


if _DARWIN:
    FlatBtn = _FlatLabelBtn
else:
    FlatBtn = tk.Button   # Windows/Linux: 原生按钮(bg 生效率过, 行为逐像素不变)


def mk_btn(parent, text, cmd, kind="ghost"):
    """统一按钮: ghost(浅灰)/accent(实心蓝)/danger(浅红). 带 hover 态(tk 原生无)."""
    if kind == "accent":
        bg, fg, hover = C["accent"], "#ffffff", C["accent2"]
    elif kind == "danger":
        bg, fg, hover = "#fdecec", C["red"], "#f8d7d7"
    else:
        bg, fg, hover = C["panel2"], C["text"], "#e4e7ec"
    b = FlatBtn(parent, text=text, command=cmd, bg=bg, fg=fg,
                activebackground=hover, activeforeground=fg, relief="flat",
                borderwidth=0, highlightthickness=0, padx=13, pady=5,
                font=F(10), cursor="hand2", disabledforeground="#b3b7bf")
    b.bind("<Enter>", lambda e: b.configure(bg=hover))
    b.bind("<Leave>", lambda e: b.configure(bg=bg))
    return b


class ScrollFrame(tk.Frame):
    """可滚动容器(模型页等长页面): 内容挂 `inner`, 高于视口时滚动条可拖.

    滚轮不抢别处: bind_all 常驻 + 回调里按指针位置判断(winfo_containing),
    指针不在本容器内直接放行 —— 聊天区 Text 自身的滚动不受影响.

    注册纪律(2026-10-16 实锤的坑): 全局 <MouseWheel> 只绑**一条类级分发**, 且
    add="+" 追加 —— 不带 add 的 bind_all 二次注册会把整条序列上的既有绑定静默
    顶掉(组装厂画布的滚轮进过模型页就失灵, 就是这个); 页面每次进都重建实例,
    分发时惰性清死件, 绝不累积. 旗标挂各根(多 Tk 根=多解释器, 各绑各的)."""

    _live = []            # 活着的实例(页面重建销毁旧件, 滚轮分发时惰性清)

    def __init__(self, parent, bg=None):
        bg = bg or C["bg"]
        super().__init__(parent, bg=bg)
        self.canvas = tk.Canvas(self, bg=bg, highlightthickness=0, borderwidth=0,
                                yscrollincrement=20)
        self.bar = tk.Scrollbar(self, command=self.canvas.yview, width=12,
                                bg=C["panel2"], troughcolor=bg,
                                activebackground=C["border"], relief="flat",
                                borderwidth=0, highlightthickness=0)
        self.canvas.configure(yscrollcommand=self.bar.set)
        self.bar.pack(side="right", fill="y")
        self.canvas.pack(side="left", fill="both", expand=True)
        self.inner = tk.Frame(self.canvas, bg=bg)
        self._win = self.canvas.create_window((0, 0), window=self.inner, anchor="nw")
        self.inner.bind("<Configure>", lambda e: self.canvas.configure(
            scrollregion=self.canvas.bbox("all")))
        self.canvas.bind("<Configure>", lambda e: self.canvas.itemconfigure(
            self._win, width=e.width))
        ScrollFrame._live.append(self)
        root = self.winfo_toplevel()
        if not getattr(root, "_sf_wheel_bound", False):
            root._sf_wheel_bound = True     # 每根只绑一条(冒烟多根=多解释器)
            self.canvas.bind_all("<MouseWheel>", ScrollFrame._dispatch_wheel,
                                 add="+")   # 常驻; 指针判定防抢滚; 不顶别家

    @classmethod
    def _dispatch_wheel(cls, e):
        live = []
        for sf in cls._live:
            try:
                if sf.winfo_exists():
                    live.append(sf)
            except tk.TclError:
                pass                      # 已销毁: 惰性清出名单
        cls._live = live
        for sf in live:
            sf._on_wheel(e)

    def _on_wheel(self, e):
        try:
            if not self.winfo_exists() or not self.winfo_ismapped():
                return
            w = self.winfo_containing(e.x_root, e.y_root)
        except tk.TclError:
            return
        while w is not None and w is not self:
            w = w.master
        if w is not self:
            return                          # 指针不在本容器内: 放行(别处自己滚)
        self.canvas.yview_scroll(-3 if e.delta > 0 else 3, "units")


# 事件 → UI 投影(白名单: 大字段不出队列, 与 web 版同一套思想)
def project(ev):
    t, d = ev["type"], ev["data"]
    if d.get("internal"):                 # 内部机械调用(轮末记忆整理等): 不进 UI
        return None
    if d.get("sub"):                      # M14: 分身事件只投影子集(子的正文不投影=防冒充主轮)
        sid, lb = d.get("sub"), d.get("sub_label") or d.get("sub")
        if t == "llm_request":
            return {"type": "sub_req", "sid": sid, "label": lb, "model": d.get("model")}
        if t == "tool_call":
            return {"type": "sub_tool_call", "sid": sid, "label": lb,
                    "name": d.get("name"), "args": (d.get("args_raw") or "")[:120]}
        if t == "tool_result":
            return {"type": "sub_tool_result", "sid": sid, "label": lb,
                    "ok": bool(d.get("ok")), "ms": d.get("duration_ms"),
                    "content": (d.get("_content") or "")[:200]}
        if t == "turn_end":
            return {"type": "sub_done", "sid": sid, "label": lb,
                    "iters": d.get("iterations"), "aborted": bool(d.get("aborted"))}
        return None                       # 子的 llm_response/正文/turn_start 等全静默
    if t == "llm_request":
        return {"type": t, "model": d.get("model")}
    if t == "llm_chunk":                      # M6 流式增量(小事件, 逐字呈现用)
        return {"type": t, "kind": d.get("kind"), "text": d.get("text") or ""}
    if t == "turn_start":
        return {"type": t, "text": d.get("user_text", "")}
    if t == "llm_response":
        msg = d.get("message") or {}
        return {"type": t, "text": msg.get("content") or "",
                "tools": bool(msg.get("tool_calls")),
                "usage": d.get("usage") or {}}
    if t == "tool_call":
        return {"type": t, "name": d.get("name"),
                "args": (d.get("args_raw") or "")[:200]}
    if t == "tool_result":
        p = {"type": t, "ok": bool(d.get("ok")),
             "content": (d.get("_content") or "")[:1200],
             "ms": d.get("duration_ms")}
        if d.get("images"):                   # M15: 图像引用(path/sha1/bytes; 本体在媒体池)
            p["images"] = [{"path": r.get("path"), "sha1": r.get("sha1"),
                            "bytes": r.get("bytes")} for r in d["images"][:4]]
        return p
    if t == "perm_decision":
        return {"type": t, "name": d.get("name"), "decision": d.get("decision")}
    if t == "todo_update":
        return {"type": t, "items": d.get("items") or []}
    if t == "memory_read":                 # M9: 该会话读过了哪张记忆卡(点卡/工具同源)
        return {"type": t, "title": d.get("title")}
    if t == "memory_write":                # M9: agent 存了/更新了一张卡(全窗刷列)
        return {"type": t, "title": d.get("title"),
                "overwritten": bool(d.get("overwritten")),
                "src": d.get("src") or "",          # M13.6: digest 路覆盖=警示行
                "raced": bool(d.get("raced")),      # M13.6: 多窗口撞车(已另存)
                "raced_from": d.get("raced_from") or "",
                "kept": bool(d.get("kept")),        # M13.6: 设置"不覆盖"触发另存
                "kept_from": d.get("kept_from") or "",
                "merged_from": list(d.get("merged_from") or []),   # M13.2 合并源卡
                "near": list(d.get("near") or [])}                 # M13.2 疑似重复
    if t == "memory_digest":               # M9.3: 轮末整理收尾(空轮也要有反馈)
        return {"type": t, "n": len(d.get("cards") or []),
                "err": (d.get("err") or "")[:80]}
    if t == "bg_done":                      # M26: 后台任务收工(跨轮通知)
        return {"type": t, "id": d.get("id"), "rc": d.get("rc"),
                "seconds": d.get("seconds"), "cmd_head": (d.get("cmd_head") or "")[:80]}
    if t == "turn_end":
        return {"type": t, "iters": d.get("iterations"),
                "usage": d.get("usage_total") or {}, "aborted": bool(d.get("aborted"))}
    if t == "auto_compact":
        return {"type": t}
    if t == "error":
        return {"type": t, "where": d.get("where"),
                "repr": (d.get("repr_") or "")[:200]}
    return None


def _subpre(ev):
    """M14: 分身行前缀 —— 「[标签]」; 无标签退空(子收工行仍靠缩进可辨)."""
    return "[%s]" % ev["label"] if ev.get("label") else ""


def _open_file(path):
    """系统查看器打开文件(缩略图/大图行点击用). 平台分支, 失败静默."""
    try:
        if sys.platform == "win32":
            os.startfile(path)                       # noqa: 仅 Windows 有
        elif sys.platform == "darwin":
            subprocess.Popen(["open", path])
        else:
            subprocess.Popen(["xdg-open", path])
    except Exception:
        pass


class SessionPanel:
    """一个聊天页面(单模型单路) —— 多聊天编排在 AppShell(点"可调用 agent"开新页).

    只管自己这一页: 头栏(状态/动作) + 会话流 + 输入区; 用户气泡本地渲染一次."""

    def __init__(self, parent, app: AgentApp, shell=None):
        self.root = parent          # 容器 Frame; after/Toplevel 都能以它为锚
        self.app = app
        self.shell = shell          # AppShell(多模型工厂); None=单模型模式(测试)
        self.q: queue.Queue = queue.Queue()
        self.busy = False
        self._auto_streak = 0     # M15.1: 自动继续连发计数(用户发话即清零)
        self._awaiting_card = False   # M15.1: 卡在等确认(状态栏换"等你确认")
        self._streamed = False    # M6: 本响应的增量已渲染过(llm_response 不重打正文)
        # M9.4 OS 层回车兜底: 本机 IME+Tk Text 会把 Enter 在 Tk 内部整个吞掉
        # (绑定零触发), wndproc 只入队 → _drain 消费; 与 <Return> 绑定 250ms 去重
        self._enter_at = 0.0
        self._os_enter_q = deque()
        self._disable_enter = None
        self.primary_label = "%s/%s" % (app.provider.name, app.provider.model)
        self._disable_drop = None
        self._platform_gen = None   # M13.2: 挂起中的 platform 生成({"ev","dr","fr","no_place"})
        if isinstance(parent, tk.Toplevel) and sys.platform == "win32":
            # 聊天窗: 文件拖放 + OS 层回车兜底(M9.2/M9.4) —— 全是 Windows ctypes,
            # dropfiles 模块顶层就摸 windll/wintypes, Mac/Linux 上根本 import 不了;
            # 非 Windows 走 Tk 原生 <<Paste>>/Enter 绑定, 零损失
            import dropfiles
            self._disable_drop = dropfiles.enable_drop(parent, self._on_drop_files)
            self._disable_enter = dropfiles.watch_enter(parent, self._os_enter_cb)
        self._build_widgets()
        # M31 真拖拽: tkdnd 语义=注册哪个控件哪个控件接 —— 只注册容器时,
        # 拖到聊天流/输入框这些子控件上指针底下没落点会被拒. 所以三处都挂:
        # 聊天流 / 输入框 / 容器(没装包=静默降级回 Ctrl+V 路).
        # 事件名是 <<Drop>>(配 dnd_bind) —— 没有 <<DropFile>> 这号事件
        # (第一版绑错名, 注册全对但处理器永不触发, 实拖零反应).
        if DND_OK:
            for w in (getattr(self, "chat", None),
                      getattr(self, "input", None), self.root):
                if w is not None and hasattr(w, "drop_target_register"):
                    try:
                        w.drop_target_register(DND_FILES)
                        w.dnd_bind("<<Drop>>", self._on_dnd_files)
                        w.dnd_bind("<<DropEnter>>", self._on_dnd_enter)
                    except Exception:
                        pass
        self.refresh_header()
        self._after = self.root.after(120, self._drain)

    def _on_cb_exc(self, exc, val, tb):
        try:
            messagebox.showerror("agent-term 内部错误", "%s: %s" % (exc.__name__, val))
        except Exception:
            pass

    # ---- 控件: 头栏融入整体(同底色无边框, 只靠留白分组); 气泡卡片用
    #      Text tag 的 background+边距+对齐拼出来; 纯 tk, 行 Frame 先建(坑7/8) ----
    def _build_widgets(self):
        head = tk.Frame(self.root, bg=C["bg"])
        head.pack(fill="x", padx=22, pady=(14, 4))
        tk.Label(head, text="◆", bg=C["bg"], fg=C["accent"],
                 font=F(13, "bold")).pack(side="left")
        tk.Label(head, text=" 忒修斯", bg=C["bg"], fg=C["text"],
                 font=F(13, "bold")).pack(side="left")
        self.meta = tk.Label(head, text="…", bg=C["bg"], fg=C["dim"], font=F(9))
        self.meta.pack(side="left", padx=(10, 0), pady=(4, 0))
        self.status = tk.Label(head, text="● 空闲", bg=C["bg"], fg=C["dim"],
                               font=F(10))
        self.status.pack(side="right", padx=(14, 0))
        self.btn_stop = mk_btn(head, "中断", self.on_interrupt, "danger")
        self.btn_stop.pack(side="right", padx=5)
        self.btn_stop.configure(state="disabled")
        mk_btn(head, "压缩", self.on_compact).pack(side="right", padx=5)
        # 开关: 点击换底色的胶囊(用户拍板: 不要勾选框; worker 读 _allow_all 镜像)
        self._allow_all = False
        self.btn_allow = mk_btn(head, "本会话全放行", self._toggle_allow)
        self.btn_allow.pack(side="right", padx=5)
        # M23: 只读胶囊 —— 写/执行类一律拒(人话理由回喂), 只读工具不受影响;
        # 决策序里压过「本会话全放行」, live 切换
        self._readonly = False
        self.btn_readonly = mk_btn(head, "只读", self._toggle_readonly)
        self.btn_readonly.pack(side="right", padx=5)
        # M24: 计划胶囊 —— 开=只读调研+plan_submit 审批门; 批准/取消会从工具侧
        # 翻回 normal, 胶囊视觉由 _tick_status 同步
        self._plan_on = False
        self.btn_plan = mk_btn(head, "计划", self._toggle_plan)
        self.btn_plan.pack(side="right", padx=5)
        # M32: 三个胶囊建窗即套 ○ 视觉 —— 原先裸文案挂着, 第一次点击后才出 ○/●
        # (用户实报: 像是点过才跳出来), 视为 bug 修掉
        self._style_plan()
        self._style_readonly()
        self._style_allow()

        body = tk.Frame(self.root, bg=C["bg"])
        # body 的 pack 延后到输入区之后(见本方法底部): pack 按调用序分配空间,
        # 后 pack 的先被挤没 —— chat(tk.Text 自带大 reqheight) 若先 expand,
        # 缩窗时输入行会被吃成 1px / 顶出窗外("缩到最小输入行消失", 2026-10-09 实测).
        # M9 记忆卡列: 左侧固定宽先占位(同 pack 顺序坑), 所有窗共享库, 已读按会话记
        self.memcol = tk.Frame(body, bg=C["panel2"], width=170)
        self.memcol.pack(side="left", fill="y")
        self.memcol.pack_propagate(False)
        self._read_cards = set()
        self._img_refs = []      # M15: 缩略图 PhotoImage 持引用(不持=渲染成空白, tkinter 经典坑)
        self._build_memcol()
        main = tk.Frame(body, bg=C["bg"])   # 聊天主区(卡列右侧, 吃剩余宽)
        main.pack(side="left", fill="both", expand=True)
        self.chat = tk.Text(main, bg=C["bg"], fg=C["text"], wrap="word",
                            state="disabled", relief="flat", padx=16, pady=10,
                            font=F(11), spacing1=1, spacing3=1,
                            insertbackground=C["text"], cursor="arrow",
                            highlightthickness=0, borderwidth=0,
                            selectbackground="#dbe7ff")
        bar = tk.Scrollbar(main, command=self.chat.yview, width=12,
                           bg=C["panel2"], troughcolor=C["bg"],
                           activebackground=C["border"], relief="flat",
                           borderwidth=0, highlightthickness=0)
        self.chat.configure(yscrollcommand=bar.set)
        bar.pack(side="right", fill="y", padx=(0, 4))
        self.chat.pack(fill="both", expand=True)
        tags = {
            # 用户气泡: 蓝底白字, 固定左缩进让块靠右
            "user": {"background": C["userbg"], "foreground": C["usertext"],
                     "font": F(11), "lmargin1": 300, "rmargin": 10,
                     "spacing1": 6, "spacing3": 6, "justify": "right"},
            # 助手气泡: 浅灰块靠左
            "assistant": {"background": C["asstbg"], "foreground": C["text"],
                          "font": F(11), "lmargin1": 10, "rmargin": 170,
                          "spacing1": 6, "spacing3": 6},
            "dim": {"foreground": C["dim"], "font": F(10)},
            "sys": {"foreground": C["dim"], "font": (UI, 10, "italic"),
                    "lmargin1": 10},
            "tool": {"foreground": C["tool"], "font": (MONO, 10),
                     "lmargin1": 12, "lmargin2": 12},
            "res": {"foreground": C["dim"], "font": (MONO, 9),
                    "lmargin1": 14, "lmargin2": 14},
            "err": {"foreground": C["red"], "font": (MONO, 10), "lmargin1": 12},
            "warn": {"foreground": C["yellow"], "font": F(10), "lmargin1": 12},
            "todo_t": {"foreground": C["text"], "font": F(11, "bold"),
                       "background": C["asstbg"], "lmargin1": 10, "rmargin": 300,
                       "spacing1": 6},
            "todo_done": {"foreground": C["green"], "font": F(10),
                          "background": C["asstbg"], "lmargin1": 10,
                          "lmargin2": 24, "rmargin": 300},
            "todo_prog": {"foreground": C["yellow"], "font": F(10),
                          "background": C["asstbg"], "lmargin1": 10,
                          "lmargin2": 24, "rmargin": 300},
            "todo_pend": {"foreground": C["dim"], "font": F(10),
                          "background": C["asstbg"], "lmargin1": 10,
                          "lmargin2": 24, "rmargin": 300},
            "todo_end": {"background": C["asstbg"], "rmargin": 300,
                         "lmargin1": 10, "spacing3": 6},
            "foot": {"foreground": C["dim"], "font": F(9),
                     "justify": "center", "spacing1": 2, "spacing3": 10},
        }
        for name, cfg in tags.items():
            self.chat.tag_configure(name, **cfg)
        # 空状态引导(首条消息进来即销毁)
        self.welcome = tk.Label(
            main, justify="center", bg=C["bg"], fg=C["dim"], font=F(12),
            text="给 agent 派个活试试\n\n例如： 帮我看看这个目录里有什么文件\n"
                 "　　　 用 todo 列个两步计划并执行")
        self.welcome.place(relx=0.5, rely=0.42, anchor="center")

        # 输入区: 1px 描边环 + 聚焦变蓝(环变色, 控件本体仍白)
        foot = self.foot = tk.Frame(self.root, bg=C["bg"])
        foot.pack(side="bottom", fill="x", padx=22, pady=(6, 14))   # 先占底, 缩窗保命
        # 排队条(M8.8): 忙时 Enter 的消息进队列, 收工自动续发; 点击=清空.
        # 有货才 pack(不常驻占行), 位置钉在输入框上方(before=inputrow).
        self._queue = []
        self.queuelab = tk.Label(foot, text="", bg=C["bg"], fg=C["dim"],
                                 font=F(9), cursor="hand2", justify="left",
                                 anchor="w")
        self.queuelab.bind("<Button-1>", self._clear_queue)
        inputrow = self.inputrow = tk.Frame(foot, bg=C["bg"])
        inputrow.pack(fill="x")
        self.ring = tk.Frame(inputrow, bg=C["border"])
        self.ring.pack(side="left", fill="both", expand=True)
        self.input = tk.Text(self.ring, height=3, bg=C["input"], fg=C["text"],
                             relief="flat", insertbackground=C["text"],
                             font=F(11), padx=12, pady=10, borderwidth=0,
                             highlightthickness=0, spacing2=3)
        self.input.pack(fill="both", expand=True, padx=1, pady=1)
        self.input.bind("<FocusIn>", lambda e: self.ring.configure(bg=C["accent"]))
        self.input.bind("<FocusOut>", lambda e: self.ring.configure(bg=C["border"]))
        # 键位(2026-10-10 终版, 用户拍板): Enter=恒发送 · Ctrl/Cmd+Enter=换行.
        # 不再判 Shift —— IME 会污染 event.state(GetKeyState/GetAsyncKeyState
        # 都试过仍不稳), 干脆不给 Shift+Enter 任何语义, 简单即可靠.
        # KP_Enter(小键盘回车)是 Tk 里另一个事件, 不绑就漏.
        self.input.bind("<Return>", self._key_enter)
        self.input.bind("<KP_Enter>", self._key_enter)
        self.input.bind("<Control-Return>", self._key_newline)
        self.input.bind("<Control-KP_Enter>", self._key_newline)
        self.input.bind("<Command-Return>", self._key_newline)
        # 粘贴文件(路线⑤): 资源管理器 Ctrl+C 复制文件 → 这里 Ctrl+V 插路径;
        # 剪贴板没有 CF_HDROP 时返回 None 放行普通文本粘贴
        self.input.bind("<<Paste>>", self._on_paste)
        # 语音输入(M11, 仅 Windows): 点击开始/再点结束; 引擎在「语音转文字」页配
        self._mic = None
        self._mic_state = "idle"          # idle | rec | asr | sys
        self._mic_cfg = None
        self._mic_t0 = 0.0
        self._mic_flash_after = None
        self.btn_mic = None
        if sys.platform == "win32":
            self.btn_mic = mk_btn(inputrow, "🎤", self.on_mic)
            self.btn_mic.configure(font=F(12), padx=14, pady=10)
            self.btn_mic.pack(side="left", fill="y", padx=(10, 0))
        self.btn_send = mk_btn(inputrow, "发 送", self.on_send, "accent")
        self.btn_send.configure(font=F(11, "bold"), padx=22, pady=10)
        self.btn_send.pack(side="left", fill="y", padx=(10, 0))
        self.hint = tk.Label(foot, text="Enter 发送(忙时自动排队) · Ctrl+Enter 换行 · 文件复制(Ctrl+C)后 Ctrl+V 插入路径 · 🎤 语音输入(配置在「语音转文字」页) · 写 / 执行类工具会弹确认框",
                             bg=C["bg"], fg=C["dim"], font=F(9))
        self.hint.pack(anchor="w", pady=(7, 0))
        self.mic_msg = tk.Label(foot, text="", bg=C["bg"], fg=C["red"],
                                font=F(9), justify="left")

        body.pack(fill="both", expand=True, padx=10, pady=(2, 2))   # 收尾: 填中间剩余

    # ---- 输入区键位 ----
    def _key_enter(self, event):
        now = time.time()
        if now - self._enter_at > 0.25:      # 与 OS 层兜底可能双触发, 短窗去重
            self._enter_at = now
            self.on_send()
        return "break"

    def _os_enter_cb(self):
        """wndproc 里被调(只做一件事): 记下时间戳. 消费在 _drain(Tk 定时器上下文)."""
        self._os_enter_q.append(time.time())

    def _key_newline(self, event):
        self.input.insert("insert", "\n")
        self.input.see("insert")
        return "break"

    def _toggle_plan(self):
        """M24 计划胶囊: 开=perms.mode=plan + 注入计划模式指令; 关=翻回 normal.
        plan_submit 审批批准/取消也会翻 mode —— _tick_status 的同步会把胶囊
        视觉跟回去(工具侧动的状态, 胶囊不能撒谎)."""
        self._plan_on = not self._plan_on
        perms = getattr(self.app, "perms", None)
        if perms is not None:
            perms.mode = "plan" if self._plan_on else "normal"
        if self.app is not None:
            try:
                self.app.inject_note(PLAN_SP if self._plan_on else PLAN_SP_OFF,
                                     kind="plan")
            except Exception:
                pass
        self._style_plan()
        self._insert("· 计划模式已开启: agent 先出计划等你批准(写/执行被拦)\n"
                     if self._plan_on else
                     "· 计划模式已关闭, 恢复正常工具口径\n", "dim")

    def _style_plan(self):
        if self._plan_on:
            self.btn_plan.configure(text="● 计划", bg=C["accent"], fg="#ffffff",
                                    activebackground=C["accent2"],
                                    activeforeground="#ffffff")
            for tag in ("<Enter>", "<Leave>"):
                self.btn_plan.unbind(tag)
        else:
            self.btn_plan.configure(text="○ 计划", bg=C["toggle_off"],
                                    fg=C["toggle_off_fg"],
                                    activebackground="#e4e7ec",
                                    activeforeground=C["toggle_off_fg"])
            self.btn_plan.bind("<Enter>",
                               lambda e: self.btn_plan.configure(bg="#e4e7ec"))
            self.btn_plan.bind(
                "<Leave>", lambda e: self.btn_plan.configure(bg=C["toggle_off"]))

    def _toggle_readonly(self):
        """M23 只读胶囊: 开=本窗 perms.mode=readonly(写/执行拒, 只读放行);
        样式同全放行胶囊(开=实心带●保持底色, 关=空心○带 hover)."""
        self._readonly = not self._readonly
        perms = getattr(self.app, "perms", None)
        if perms is not None:
            perms.mode = "readonly" if self._readonly else "normal"
        self._style_readonly()

    def _style_readonly(self):
        """只读胶囊视觉(与 _style_plan 同构, 建窗即调)."""
        if self._readonly:
            self.btn_readonly.configure(text="● 只读", bg=C["yellow"],
                                        fg="#ffffff",
                                        activebackground="#d97706",
                                        activeforeground="#ffffff")
            for tag in ("<Enter>", "<Leave>"):   # 开启态保持底色, hover 不闪
                self.btn_readonly.unbind(tag)
        else:
            self.btn_readonly.configure(text="○ 只读",
                                        bg=C["toggle_off"], fg=C["toggle_off_fg"],
                                        activebackground="#e4e7ec",
                                        activeforeground=C["toggle_off_fg"])
            self.btn_readonly.bind("<Enter>",
                                   lambda e: self.btn_readonly.configure(bg="#e4e7ec"))
            self.btn_readonly.bind(
                "<Leave>",
                lambda e: self.btn_readonly.configure(bg=C["toggle_off"]))

    def _toggle_allow(self):
        """胶囊开关: 点击换底色(开=蓝底白字●, 关=灰底○)."""
        self._allow_all = not self._allow_all
        self._style_allow()

    def _style_allow(self):
        """全放行胶囊视觉(与 _style_plan 同构, 建窗即调)."""
        if self._allow_all:
            self.btn_allow.configure(text="● 本会话全放行", bg=C["accent"],
                                     fg="#ffffff", activebackground=C["accent2"],
                                     activeforeground="#ffffff")
            for tag in ("<Enter>", "<Leave>"):   # 开启态保持蓝底, hover 不闪灰
                self.btn_allow.unbind(tag)
        else:
            self.btn_allow.configure(text="○ 本会话全放行",
                                     bg=C["toggle_off"], fg=C["toggle_off_fg"],
                                     activebackground="#e4e7ec",
                                     activeforeground=C["toggle_off_fg"])
            self.btn_allow.bind("<Enter>",
                                lambda e: self.btn_allow.configure(bg="#e4e7ec"))
            self.btn_allow.bind("<Leave>",
                                lambda e: self.btn_allow.configure(bg=C["toggle_off"]))

    # ---- 语音输入(M11): 引擎配置在「语音转文字」页; 状态机 idle/rec/asr/sys ----
    def on_mic(self):
        if self._mic_state == "sys":           # 系统语音聆听中 → 收起(Win+H 开关)
            voice_mod.dismiss_system_voice()
            self._mic_set("idle")
            return
        if self._mic_state == "rec":           # 录音中 → 收工转写
            self._mic_finish()
            return
        if self._mic_state == "asr":
            return                             # 转写进行中, 不接受新动作
        cfg = voice_mod.load_voice_cfg()
        if cfg.get("engine") == "system":      # 默认引擎: 系统语音输入, 免 key
            voice_mod.launch_system_voice(self.input)
            self._mic_set("sys")
            return
        if not voice_mod.cfg_ready(cfg):
            self._mic_flash("语音没配置 —— 去「语音转文字」页选引擎/填 key")
            if self.shell is not None:
                try:
                    self.shell.show("voice")
                    self.shell.root.deiconify()
                    self.shell.root.lift()
                except Exception:
                    pass
            return
        self._mic_cfg = cfg
        try:
            self._mic = voice_mod.MicRecorder(
                max_secs=60,
                on_done=lambda w, c=cfg: self.q.put(
                    {"type": "_voice_auto", "wav": w, "cfg": c}))
            self._mic.start()
        except voice_mod.VoiceError as ex:
            self._mic = None
            self._mic_flash(str(ex))
            return
        self._mic_t0 = time.time()
        self._mic_set("rec")
        self.root.bind("<Escape>", self._mic_cancel_ev)   # 录音中 Esc=丢弃

    def _mic_finish(self):
        """录音收工: wav 交转写线程. stop() 返 None = 60 秒 cap 已自动交付,
        _voice_auto 事件在路上, 状态挂 asr 等它即可."""
        rec, self._mic = self._mic, None
        try:
            self.root.unbind("<Escape>")
        except Exception:
            pass
        if rec is None:
            self._mic_set("idle")
            return
        wav = rec.stop()
        self._mic_set("asr")
        if wav is not None:
            self._mic_transcribe(wav, self._mic_cfg)

    def _mic_cancel_ev(self, _e=None):
        """录音中 Esc: 丢弃本次录音, 不转写."""
        rec, self._mic = self._mic, None
        if rec is not None:
            rec.cancel()
        try:
            self.root.unbind("<Escape>")
        except Exception:
            pass
        self._mic_set("idle")
        self._mic_flash("已取消录音", C["dim"])

    def _mic_transcribe(self, wav, cfg):
        """转写线程(后台): 结果走队列回 UI —— 跨线程绝不碰控件."""

        def run():
            try:
                text = voice_mod.transcribe(wav, cfg)
                self.q.put({"type": "_voice_done", "text": text,
                            "auto_send": bool(cfg.get("auto_send"))})
            except Exception as ex:
                self.q.put({"type": "_voice_err", "err": str(ex)})

        threading.Thread(target=run, daemon=True).start()

    def _mic_set(self, state):
        self._mic_state = state
        b = self.btn_mic
        if b is None:
            return
        if state == "rec":
            for tag in ("<Enter>", "<Leave>"):   # 红底保持, hover 不闪灰
                b.unbind(tag)
            b.configure(text="● 0:00", bg=C["red"], fg="#ffffff",
                        activebackground="#b91c1c", activeforeground="#ffffff")
        elif state == "sys":
            for tag in ("<Enter>", "<Leave>"):
                b.unbind(tag)
            b.configure(text="🎧 再点收起", bg=C["red"], fg="#ffffff",
                        activebackground="#b91c1c", activeforeground="#ffffff")
        elif state == "asr":
            b.configure(text="识别中…", bg=C["toggle_off"],
                        fg=C["toggle_off_fg"], activebackground="#e4e7ec",
                        activeforeground=C["toggle_off_fg"])
        else:
            b.configure(text="🎤", bg=C["panel2"], fg=C["text"],
                        activebackground="#e4e7ec", activeforeground=C["text"])
            b.bind("<Enter>", lambda e: b.configure(bg="#e4e7ec"))
            b.bind("<Leave>", lambda e: b.configure(bg=C["panel2"]))

    def _mic_flash(self, msg, color=None):
        """输入框下的临时提示(有话才占一行, 4 秒自动收起)."""
        self.mic_msg.configure(text=msg, fg=color or C["red"])
        self.mic_msg.pack(anchor="w", pady=(5, 0), before=self.hint)
        if self._mic_flash_after is not None:
            try:
                self.root.after_cancel(self._mic_flash_after)
            except Exception:
                pass
        self._mic_flash_after = self.root.after(
            4000, lambda: (self.mic_msg.pack_forget(),
                           self.mic_msg.configure(text="")))

    # ---- M9 记忆卡列(左侧): 共享库 ~/.agent-term/memory/, 已读状态按会话记 ----
    def _build_memcol(self):
        head = tk.Frame(self.memcol, bg=C["panel2"])
        head.pack(fill="x", padx=10, pady=(12, 4))
        tk.Label(head, text="记忆卡", bg=C["panel2"], fg=C["text"],
                 font=F(10, "bold")).pack(side="left")
        FlatBtn(head, text="＋", relief="flat", borderwidth=0,
                  highlightthickness=0, font=F(10, "bold"), padx=7, pady=0,
                  cursor="hand2", bg=C["accent"], fg="#ffffff",
                  activebackground=C["accent2"], activeforeground="#ffffff",
                  command=self._new_card).pack(side="left", padx=(8, 0))
        self._memlist = ScrollFrame(self.memcol, bg=C["panel2"])
        self._memlist.pack(fill="both", expand=True)
        self.refresh_cards()

    def refresh_cards(self):
        """重画卡列: 未读=白卡+左缘蓝条, 已读=融底色+✓ 前缀. 库变更时全窗广播."""
        holder = self._memlist.inner
        for w in holder.winfo_children():
            w.destroy()
        cards = mem_mod.list_cards()
        if not cards:
            tk.Label(holder, text="（空）\n点 ＋ 新建记忆卡\n\n所有聊天窗口共享\n这些卡片",
                     bg=C["panel2"], fg=C["dim"], font=F(9), justify="left",
                     wraplength=130).pack(anchor="w", padx=12, pady=8)
            return
        for c in cards:
            self._mem_card(holder, c)

    def _mem_card(self, holder, c):
        title = c["title"]
        read = title in self._read_cards
        cur = "" if read else "hand2"             # 已读=不可再点, 手型只给能点的卡
        bg = C["panel2"] if read else "#ffffff"   # 未读=白卡跳出, 已读=融进底色
        card = tk.Frame(holder, bg=bg, cursor=cur)
        card.pack(fill="x", padx=8, pady=3)
        if not read:                              # 未读主信号: 左缘 3px 蓝条
            tk.Frame(card, bg=C["accent"], width=3).pack(side="left", fill="y")
        row = tk.Frame(card, bg=bg, cursor=cur)
        row.pack(fill="x", padx=(9, 8), pady=6)
        shown = title[:14] + ("…" if len(title) > 14 else "")
        tk.Label(row, text=("✓ %s" % shown) if read else shown, bg=bg,
                 cursor=cur, fg=C["dim"] if read else C["text"],
                 font=F(9, "bold"), anchor="w", justify="left",
                 wraplength=126).pack(fill="x")
        zone_note = "遗忘区·会清理 · " if c.get("zone") == "forget" else ""
        tk.Label(row, text="%s%s · %dB" % (zone_note, mem_mod.fmt_mtime(c["mtime"]),
                                           c["size"]),
                 bg=bg, cursor=cur, fg=C["dim"], font=F(8),
                 anchor="w").pack(fill="x")
        if c.get("head"):
            tk.Label(row, text=c["head"][:26], bg=bg, cursor=cur,
                     fg=C["dim"], font=F(8), anchor="w", wraplength=126
                     ).pack(fill="x", pady=(2, 0))
        if not read:                              # 只有未读卡可点(已读不可重复注入)
            for w in (card, row) + tuple(row.winfo_children()):
                w.bind("<Button-1>", lambda e, t=title: self._pick_card(t))

    def _pick_card(self, title):
        """点卡 → 确认(不可逆) → 内容注入本会话上下文; 已读样式由 memory_read 事件驱动."""
        if title in self._read_cards:             # 已读本会话的卡不可再注入
            return
        if not mem_mod.card_exists(title):
            self.refresh_cards()                  # 卡刚被删: 列刷掉它
            return
        content = mem_mod.read_card(title)
        if not self._confirm_card(title, content):
            return
        self.app.inject_memory(title, content)
        shown = content[:400] + ("…" if len(content) > 400 else "")
        self._insert("🗂 记忆卡 · %s\n%s\n\n" % (title, shown), "sys")

    def _confirm_card(self, title, content):
        """两键确认(默认取消): 注入不可撤销 —— 内容进上下文后只能压缩, 无法移除.
        不用 grab_set(同权限框的坑)."""
        box = tk.Toplevel(self.root)
        box.title("读取记忆卡")
        box.configure(bg=C["panel"], padx=16, pady=14)
        box.transient(self.root)
        result = {"v": False}
        try:
            box.update_idletasks()
            x = self.root.winfo_rootx() + (self.root.winfo_width() - box.winfo_width()) // 2
            y = self.root.winfo_rooty() + (self.root.winfo_height() - box.winfo_height()) // 2
            box.geometry("+%d+%d" % (x, y))
        except Exception:
            pass
        tk.Label(box, text="把这张记忆卡注入本会话？", bg=C["panel"], fg=C["text"],
                 font=("default", 11, "bold")).pack(anchor="w")
        tk.Label(box, text=title, bg=C["panel"], fg=C["accent"],
                 font=F(11)).pack(anchor="w", pady=(6, 2))
        prev = (content or "").strip()[:200] + ("…" if len(content or "") > 200 else "")
        tk.Label(box, text=prev, bg=C["asstbg"], fg=C["text"], justify="left",
                 font=(MONO, 10), wraplength=420, padx=12, pady=10
                 ).pack(anchor="w", pady=(0, 10))
        warn = "读取后不可撤销：卡片内容将进入本会话上下文（之后只能压缩，无法移除）。"
        tk.Label(box, text=warn, bg=C["panel"], fg=C["red"], font=F(9),
                 justify="left", wraplength=420).pack(anchor="w", pady=(0, 10))
        row = tk.Frame(box, bg=C["bg"])
        row.pack(anchor="e")

        def pick(v):
            result["v"] = v
            box.destroy()

        mk_btn(row, "取消", lambda: pick(False), "danger").pack(side="left", padx=4)
        mk_btn(row, "读取", lambda: pick(True), "accent").pack(side="left", padx=4)
        box.protocol("WM_DELETE_WINDOW", lambda: pick(False))
        box.wait_window()
        return result["v"]

    def _new_card(self):
        """新建记忆卡: 标题+内容小编辑框; 保存后广播刷新所有窗的卡列(shell 持名册)."""
        box = tk.Toplevel(self.root)
        box.title("新建记忆卡")
        box.configure(bg=C["panel"], padx=16, pady=14)
        box.transient(self.root)
        ent = tk.Entry(box, bg=C["input"], fg=C["dim"], insertbackground=C["text"],
                       relief="flat", font=F(11), width=34, highlightthickness=1,
                       highlightbackground=C["border"], highlightcolor=C["accent"])
        ent.pack(fill="x", ipady=5, ipadx=6)
        ent.insert(0, "卡名(唯一, 即文件名)")
        ent.bind("<FocusIn>", lambda e: (ent.get().startswith("卡名")
                                         and (ent.delete(0, "end"),
                                              ent.configure(fg=C["text"]))))
        txt = tk.Text(box, bg=C["input"], fg=C["text"], insertbackground=C["text"],
                      relief="flat", font=F(10), padx=10, pady=8, height=9,
                      wrap="word", highlightthickness=1,
                      highlightbackground=C["border"], highlightcolor=C["accent"])
        txt.pack(fill="both", expand=True, pady=(8, 6))
        msg = tk.Label(box, text="", bg=C["panel"], fg=C["yellow"], font=F(9))
        msg.pack(anchor="w")

        def save():
            title = ent.get().strip()
            body = txt.get("1.0", "end").strip()
            if not title or title.startswith("卡名"):
                msg.configure(text="先填卡名")
                return
            if not body:
                msg.configure(text="内容是空的")
                return
            t = mem_mod.write_card(title, body)
            if not t:
                msg.configure(text="卡名里没有可用字符(去掉 \\ / : 等再试)")
                return
            box.destroy()
            if self.shell is not None:              # 广播: 别的窗也看得见新卡
                self.shell.refresh_memcols()
            else:
                self.refresh_cards()

        row = tk.Frame(box, bg=C["bg"])
        row.pack(anchor="e")
        mk_btn(row, "保存", save, "accent").pack(side="left", padx=4)
        mk_btn(row, "取消", box.destroy).pack(side="left", padx=4)

    # ---- 事件入口(worker 线程调用: 只入队, 不碰控件) ----
    def sink(self, ev):
        """事件入口(worker 线程调用: 只入队, 不碰控件)."""
        p = project(ev)
        if p is not None:
            self.q.put(p)

    # ---- UI 线程: 出队渲染(busy 时顺带刷计时) ----
    def _drain(self):
        try:
            while True:
                ev = self.q.get_nowait()
                self._render(ev)
        except queue.Empty:
            pass
        while self._os_enter_q:              # M9.4: OS 层回车兜底消费
            t = self._os_enter_q.popleft()
            now = time.time()
            if now - t < 5 and now - self._enter_at > 0.25:
                self._enter_at = t
                try:
                    if self.root.focus_get() is self.input:   # 焦点在输入框才发
                        self.on_send()
                except Exception:
                    pass
        if self.busy:
            self._tick_status()
        if self._mic_state == "rec" and self.btn_mic is not None:
            secs = int(time.time() - self._mic_t0)
            self.btn_mic.configure(text="● %d:%02d" % (secs // 60, secs % 60))
        pg = getattr(self, "_platform_gen", None)
        if pg is not None:                  # M13.2 看门狗: 组装厂页被重建/切走 → 抽屉
            alive = True                    # 被毁, on_done 永不触发 —— 收口防挂死
            try:
                alive = bool(pg["dr"].winfo_exists()) and \
                    self.shell.frames.get("factory") is pg["fr"]
            except (tk.TclError, AttributeError):
                alive = False
            if not alive:
                self._platform_gen = None
                if pg["ev"]["answer"]["v"] is None:
                    pg["ev"]["answer"]["v"] = {
                        "ok": False,
                        "err": "组装厂页被切走/重建, 生成失联"
                               "(若已生成完, 流水线已存档在组装厂)"}
                pg["ev"]["done"].set()
        self._after = self.root.after(120, self._drain)

    def stop(self):
        """关窗前停掉 UI 轮询与拖放子类化(取消 after; 其余收敛由 AppShell._close_chat 负责)."""
        if self._mic is not None:            # 还在录: 丢弃本次录音
            try:
                self._mic.cancel()
            except Exception:
                pass
            self._mic = None
        d = getattr(self, "_disable_drop", None)
        if d is not None:
            try:
                d()
            except Exception:
                pass
        d = getattr(self, "_disable_enter", None)
        if d is not None:
            try:
                d()
            except Exception:
                pass
        try:
            self.root.after_cancel(getattr(self, "_after", None))
        except Exception:
            pass

    def _on_paste(self, event):
        """Ctrl+V: 剪贴板里是复制的文件(CF_HDROP) → 插入路径(与拖放同款处理);
        是普通文本 → 返回 None 走 Tk 默认粘贴."""
        if sys.platform != "win32":
            return None          # CF_HDROP 是 Windows 剪贴板格式; Mac/Linux 走默认粘贴
        import dropfiles
        files = dropfiles.clipboard_files()
        if not files:
            return None
        self._on_drop_files(files)
        return "break"

    def _on_dnd_enter(self, event):
        """M31 拖入悬停诊断: 控制台一行(证明 OLE 送到本窗了; 不渲染进聊天流)."""
        print("[拖拽] DropEnter: %s" % (getattr(event, "data", "") or "")[:80])
        return None

    def _on_dnd_files(self, event):
        """M31 真拖拽落点: tkdnd 的 data 是 Tcl 列表串(含空格路径被花括号包住),
        解析后与 Ctrl+V/旧拖放同一条处理路."""
        import dropfiles
        paths = dropfiles.parse_dnd_paths(getattr(event, "data", "") or "")
        if paths:
            self._on_drop_files(paths)
            return "break"
        return None

    def _on_drop_files(self, paths):
        """拖文件进聊天窗: 路径(转正斜杠)插到输入框光标处 —— 发送前可编辑,
        agent 拿路径用自己的 read/bash 工具去读(不主动塞内容进上下文)."""
        if not paths:
            return
        text = " ".join(p.replace("\\", "/") for p in paths)
        self.input.insert("insert", text + " ")
        self.input.see("insert")
        try:
            self.input.focus_set()
        except Exception:
            pass

    def _insert(self, text, tag="assistant"):
        if getattr(self, "welcome", None) is not None:
            self.welcome.destroy()
            self.welcome = None
        self.chat.configure(state="normal")
        self.chat.insert("end", text, tag)
        self.chat.configure(state="disabled")
        self.chat.see("end")

    def _render(self, ev):
        if ev.get("type") == "_busy_off":   # 内部信号: worker 收工(经队列=不跨线程碰控件)
            return self._render_busy_off(ev)
        if ev.get("type") == "_voice_auto":   # M11: 60 秒 cap 到点, 录音线程交付
            if self._mic_state == "rec":
                self._mic_set("asr")
            self._mic_transcribe(ev["wav"], ev["cfg"])
            return
        if ev.get("type") == "_voice_done":   # M11: 转写完成 → 文字进输入框
            self._mic_set("idle")
            text = (ev.get("text") or "").strip()
            if text:
                self.input.insert("insert", text + " ")
                self.input.see("insert")
            if ev.get("auto_send"):
                self.on_send()
            else:
                try:
                    self.input.focus_set()
                except Exception:
                    pass
            return
        if ev.get("type") == "_voice_err":    # M11: 转写失败(带人话原因)
            self._mic_set("idle")
            self._mic_flash(ev.get("err") or "语音识别失败")
            return
        if ev.get("type") == "_perm_ask":   # 控制消息: UI 线程弹框, 答案回传 worker
            try:
                ev["answer"]["v"] = self._perm_dialog(ev["tool"], ev["args"])
            except Exception:
                ev["answer"]["v"] = "deny"
            finally:
                ev["done"].set()
            return
        if ev.get("type") == "_ask_user":   # M-k2 控制消息: 聊天流内联选项卡, 答案回传 worker
            try:
                self._ask_card(ev)          # 非阻塞建卡; 点选在卡内 finish() 里回传
            except Exception:
                ev["answer"]["v"] = {"skipped": True}
                ev["done"].set()
            return
        if ev.get("type") == "_platform":   # M13.2 控制消息: UI 线程直控平台界面
            try:
                self._platform_run(ev)
            except Exception as ex:
                if ev["answer"]["v"] is None:    # 生成路的答案由 on_done 迟到回传
                    ev["answer"]["v"] = {"ok": False,
                                         "err": "界面操作异常: %r" % (ex,)}
                ev["done"].set()
            return
        if ev.get("type") == "_platform_cancel":   # 中断放弃等待: 生成若完成也别落画布
            pg = getattr(self, "_platform_gen", None)
            if pg is not None:
                pg["no_place"] = True
            return
        t = ev["type"]
        if t == "llm_request":              # 等待期反馈: glm 单轮 2~96s, 没这行像死机
            self._insert("◷ %s 请求中…\n" % (ev.get("model") or "?"), "sys")
            return
        if t == "_worker_error":
            self._insert("✗ 面板后台异常: %s\n" % (ev.get("repr") or ""), "err")
            return
        if t == "turn_start":
            return                          # 用户气泡在 on_send 里本地渲染(只一次)
        if t == "llm_chunk":                # M6 流式: 正文逐字, 思考流暗色
            txt = ev.get("text") or ""
            if txt:
                self._insert(txt, "dim" if ev.get("kind") == "reasoning" else "assistant")
                self._streamed = True
            return
        elif t == "llm_response":
            streamed, self._streamed = self._streamed, False
            if ev["tools"]:
                if streamed:
                    self._insert("\n", "dim")   # 收掉流式正文行再起工具行
                self._insert("◦ 准备调用工具\n", "dim")
                if ev["text"] and not streamed:
                    self._insert(ev["text"] + "\n", "dim")
            elif streamed:                  # 正文已逐字流过, 只补落款空行
                self._insert("\n\n")
            elif ev["text"]:
                self._insert(ev["text"] + "\n\n")
        elif t == "tool_call":
            self._insert("● %s %s\n" % (ev["name"], ev["args"]), "tool")
        elif t == "tool_result":
            secs = (ev["ms"] or 0) / 1000.0
            self._insert("⎿ %s %.1fs\n" % ("ok" if ev["ok"] else "err", secs),
                         "res" if ev["ok"] else "err")
            content = (ev["content"] or "").strip()
            if content:
                shown = "\n".join(content.splitlines()[:8])
                if len(content.splitlines()) > 8:
                    shown += "\n…(截选前8行)"
                self._insert(shown + "\n", "res" if ev["ok"] else "err")
            for ref in (ev.get("images") or [])[:2]:   # M15: 附图缩略图(点击看原图)
                self._insert_thumb(ref)
        # ---- M14: 分身行(dim; 子代理的请求/工具/收工一眼归属) ----
        elif t == "sub_req":
            self._insert("  ⤷%s ◷ %s 请求中…\n" % (_subpre(ev), ev.get("model")), "dim")
        elif t == "sub_tool_call":
            self._insert("  ⤷%s ● %s %s\n" % (_subpre(ev), ev["name"], ev["args"]), "dim")
        elif t == "sub_tool_result":
            self._insert("  ⤷%s ⎿ %s %.1fs\n"
                         % (_subpre(ev), "ok" if ev["ok"] else "err",
                            (ev["ms"] or 0) / 1000.0), "dim")
            first = (ev.get("content") or "").strip().splitlines()
            if first:
                self._insert("  ⤷ %s\n" % first[0][:100], "dim")
        elif t == "sub_done":
            self._insert("  ⤷%s ■ 分身收工(%s 轮%s)\n"
                         % (_subpre(ev), ev["iters"],
                            " · 已中断" if ev["aborted"] else ""), "dim")
        elif t == "perm_decision":
            if ev["decision"] != "allow":
                self._insert("⚠ 权限拦截: %s → %s(已回喂模型)\n"
                             % (ev["name"], ev["decision"]), "warn")
        elif t == "memory_read":              # M9: 本会话读过这张卡(点卡/工具同源)
            if ev.get("title"):
                self._read_cards.add(ev["title"])
                self.refresh_cards()
        elif t == "memory_write":             # M9: agent 存卡 → 聊天流提示 + 全窗刷列
            if ev.get("title"):
                if ev.get("raced"):
                    self._insert("⚠ 记忆卡撞车: 「%s」刚被别处改过 —— 新内容另存为「%s」"
                                 "(没动旧卡)\n" % (ev.get("raced_from") or "?", ev["title"]),
                                 "warn")
                elif ev.get("kept"):
                    self._insert("· 同名不覆盖(设置): 新内容另存为「%s」(原卡未动)\n"
                                 % ev["title"], "dim")
                elif ev.get("overwritten") and ev.get("src") == "digest":
                    # 轮末自动记忆问不了人: 覆盖必须醒目警示(用户拍板"问不了警示")
                    self._insert("⚠ 已覆盖旧卡「%s」—— 旧版已留底(.bak, 忆库可找回)\n"
                                 % ev["title"], "warn")
                else:
                    line = "🗂 已存记忆卡 · %s%s" % (
                        ev["title"],
                        "（覆盖旧卡 · 旧版留底）" if ev.get("overwritten") else "")
                    if ev.get("merged_from"):
                        line += "（已合并 %d 张: %s · 源卡留 .bak 可恢复）" % (
                            len(ev["merged_from"]), "、".join(ev["merged_from"]))
                    self._insert(line + "\n", "sys")
                if ev.get("near"):
                    self._insert("· 与「%s」疑似重复 —— 可让 agent 合并\n"
                                 % "」「".join(ev["near"]), "dim")
                if ev.get("overwritten"):     # M13.6: 覆盖附可撤回操作条(用户拍板)
                    self._overwrite_undo_row(ev["title"])
                # M15.1(用户反馈): 本窗里生成的卡 = agent 显然已知道内容 —— 直接
                # 标已读, 左栏以"✓ 已插入"样式呈现(事件只到生成它的这条会话总线)
                self._read_cards.add(ev["title"])
                if self.shell is not None:    # 广播: 所有窗的卡列都看得见新卡
                    self.shell.refresh_memcols()
                else:
                    self.refresh_cards()
        elif t == "bg_done":                   # M26: 后台任务收工通知(哪怕本轮已收)
            self._insert("⚙ 后台任务 %s 完成 rc=%s (%ss): %s\n"
                         % (ev.get("id"), ev.get("rc"), ev.get("seconds"),
                            ev.get("cmd_head") or ""), "dim")
        elif t == "memory_digest":             # M9.3: 整理收尾反馈("无"不能鸦雀无声)
            if ev.get("err"):
                self._insert("· 记忆整理未成: %s\n" % ev["err"], "dim")
            elif not ev.get("n"):
                self._insert("· 记忆整理: 本轮没有需要长期记住的内容\n", "dim")
            # n>0: 每张卡已有"🗂 已存记忆卡"行, 不重复
        elif t == "todo_update":
            self._insert("☑ 任务清单\n", "todo_t")
            marks = {"pending": ("[ ]", "todo_pend"),
                     "in_progress": ("[~]", "todo_prog"),
                     "done": ("[x]", "todo_done")}
            for it in ev["items"]:
                mark, tag = marks.get(it.get("status"), ("[?]", "todo_pend"))
                self._insert("%s %s\n" % (mark, it.get("content", "")), tag)
            self._insert(" \n", "todo_end")
        elif t == "turn_end":
            u = ev["usage"]
            self._insert("— %s 轮 · in %s / out %s tokens%s —\n\n"
                         % (ev["iters"], u.get("prompt_tokens", 0),
                            u.get("completion_tokens", 0),
                            " · 已中断" if ev["aborted"] else ""), "foot")
        elif t == "auto_compact":
            self._insert("⇄ 上下文已自动压缩\n", "dim")
        elif t == "error":
            self._insert("✗ %s: %s\n" % (ev["where"], ev["repr"]), "err")

    def _insert_thumb(self, ref):
        """M15: 聊天流图像缩略图 —— 大图(>3MB)退化"点击打开"行; 小图缩到约 300px 宽;
        引用入 _img_refs 防 GC(不持=空白); 缺文件/坏图静默跳过。"""
        path = ref.get("path") or ""
        if not os.path.isfile(path):
            return
        size_mb = (ref.get("bytes") or 0) / 1048576.0
        if size_mb > 3:
            b = FlatBtn(self.chat, text="📷 图较大(%.1fMB) — 点击打开" % size_mb,
                        command=lambda p=path: _open_file(p), bg=C["panel2"],
                        fg=C["text"], activebackground="#e4e7ec",
                        font=F(9), padx=10, pady=4)
            self.chat.window_create("end", window=b, padx=6, pady=2)
            self.chat.insert("end", "\n")
            return
        try:
            img = tk.PhotoImage(file=path)
        except Exception:
            return                              # 坏图/不支持格式: 静默
        factor = max(1, (img.width() + 299) // 300)
        if factor > 1:
            img = img.subsample(factor, factor)
        self._img_refs.append(img)              # 双重保险(控件自己也持引用)
        lab = tk.Label(self.chat, image=img, bg=C["asstbg"], borderwidth=0,
                       cursor="hand2")          # Text 嵌图挂不了 tag(实测 -tags 报错);
        lab.bind("<Button-1>", lambda e, p=path: _open_file(p))
        self.chat.window_create("end", window=lab, padx=6, pady=2)
        self.chat.insert("end", "\n")

    # ---- 头栏/动作 ----
    def refresh_header(self):
        p = self.app.provider
        self.meta.configure(text="%s · …%s"      # 短格式: 长文本会把头栏按钮挤出窗
                            % (p.model, self.app.session.sid[-8:]))
        self._tick_status()

    def _tick_status(self):
        if self.busy:
            if getattr(self, "_awaiting_card", False):   # M15.1: 有卡在等你, 说清楚
                self.status.configure(text="● 等你确认", fg=C["accent"])
            else:
                secs = int(time.time() - getattr(self, "_busy_t0", time.time()))
                self.status.configure(text="● 工作中 %ds" % secs,
                                      fg=C["accent"])
        else:
            self.status.configure(text="● 空闲", fg=C["dim"])
        self.btn_stop.configure(state="normal" if self.busy else "disabled")
        # M24: plan_submit 批准/取消会在工具侧翻 perms.mode —— 胶囊视觉跟真相同步
        perms = getattr(self.app, "perms", None)
        if perms is not None:
            plan_now = perms.mode == "plan"
            if plan_now != self._plan_on:
                self._plan_on = plan_now
                self._style_plan()
        # 发送键不再随 busy 禁用: 忙时点击/Enter = 排队(M8.8)

    def _set_busy(self, on):
        self.busy = on
        if on:
            self._busy_t0 = time.time()
        self._tick_status()

    # ---- M15 发送前 key 安检(防 key 顺手粘进对话 = 随请求外泄给通道) ----
    def _two_way_dialog(self, head, body_text, yes_text, no_text):
        """两键对话框(不用 grab_set —— 同确认框家法). 仅 UI 线程调用.
        返回 True=yes 键 / False=no 键 / **None=关窗**(调用方各自定义关窗语义:
        免责门里关窗=不发送, 只是普通取消)."""
        box = tk.Toplevel(self.root)
        box.title(head)
        box.configure(bg=C["panel"], padx=16, pady=14)
        box.transient(self.root)
        result = {"v": False}
        try:
            box.update_idletasks()
            x = self.root.winfo_rootx() + (self.root.winfo_width()
                                           - box.winfo_width()) // 2
            y = self.root.winfo_rooty() + (self.root.winfo_height()
                                           - box.winfo_height()) // 2
            box.geometry("+%d+%d" % (x, y))
        except Exception:
            pass
        tk.Label(box, text=head, bg=C["panel"], fg=C["text"],
                 font=("default", 11, "bold")).pack(anchor="w")
        tk.Label(box, text=body_text, bg=C["panel"], fg=C["red"], font=F(9),
                 justify="left", wraplength=470).pack(anchor="w", pady=(8, 10))
        row = tk.Frame(box, bg=C["bg"])
        row.pack(anchor="e")

        def pick(v):
            result["v"] = v
            box.destroy()

        mk_btn(row, no_text, lambda: pick(False)).pack(side="left", padx=4)
        mk_btn(row, yes_text, lambda: pick(True), "danger").pack(side="left", padx=4)
        box.protocol("WM_DELETE_WINDOW", lambda: pick(None))
        box.wait_window()
        return result["v"]

    def _key_gate(self, text):
        """疑似 API key → 两连问, **两问都带免责声明**(M15.3 用户拍板补洞):
        ①"是不是你的 key"——首问就写明"若确为 key, 发出概不负责"(此前首问选
        "不是"直发, 无声明无留档, 是真 key 就漏过去了); 关窗 = 不发送。
        ②完整责任声明 + 逐条后果二次确认。
        **每次发送都重扫, 绝不缓存放行结果**(防"拦过一次, 再点发送没提示直接出去")。
        留档口径(用户拍板): 但凡探测器命中且**真的发出去了**——无论走哪条确认路
        ——都写静默审计(不提示; 责任留痕); **没发出去(取消/关窗)的什么都不记**。"""
        hits = provider_mod.looks_like_key(text)
        if not hits:
            return True
        shown = "、".join(provider_mod.mask_key(h) for h in hits)
        ans = self._two_way_dialog(
            "检测到疑似 API key",
            "这条消息里像有 API key:\n\n    %s\n\n"
            "【责任声明】若这确实是一把 API key: 发出后它会随本次对话明文走你所"
            "配置的模型通道(用中转站则第三方可见并留存), 并明文落进本机会话档; "
            "由此产生的一切后果 —— 包括但不限于 key 泄露、被第三方盗用、账户被盗刷、"
            "费用损失 —— 均由你本人自行承担, 本工具及其作者概不负责。\n\n"
            "它真的是你的 API key 吗?" % shown,
            "是, 这是我的 key", "不是 key, 仍然发送")
        if ans is None:                       # 关窗 = 不发送(不留档)
            return False
        if ans is False:                      # 声明不是 key → 放行, 但留档(命中过且发出)
            self._audit_key_send(hits, "首问已读免责声明, 声明不是key仍发送(declared-not-key)")
            return True
        if not self._two_way_dialog(
                "⚠ 确定要发送 API key 吗?",
                "请逐条读完再决定 —— 一旦发出, 可能发生:\n"
                "· key 会随本次对话明文发送给当前模型所经的通道; 若用中转站, 第三方"
                "服务方能看到并留存请求全文\n"
                "· key 会明文落进本机会话档与 trace(不加密)\n"
                "· agent 可能把它复述出来、写进记忆卡, 或被分身带进别的请求\n"
                "· 一旦发出无法自动撤回 —— 用过请立刻到服务商后台轮换/作废这把 key\n\n"
                "【责任声明】本次发送 API key 是你本人主动提供并确认的行为。由此"
                "产生的一切后果 —— 包括但不限于 key 泄露、被第三方盗用、账户被盗刷、"
                "费用损失及其他任何直接或间接损失 —— 均由你本人自行承担; 本工具及"
                "其作者不对上述后果承担任何责任、不提供任何担保或补救。\n\n"
                "点击下方按钮即表示你已完整阅读、理解并自愿承担全部风险与责任。",
                "我已知悉并自愿承担全部责任, 仍然发送", "取消(默认)"):
            return False
        self._audit_key_send(hits, "两问均为是, 知悉全部后果(confirmed-key)")
        return True

    def _audit_key_send(self, hits, how):
        """静默审计留痕(用户拍板: 不弹提示/不进 UI, 防事后删改; 责任证据).
        how = 走的哪条确认路(两问均为是 / 首问声明不是key仍发送) —— 口径: 命中
        且真发出的都留, 未发出不记。红线: 只记掩码与 sha1 —— **原始 key 绝不落
        这条记录**(否则记录本身就成了新的泄漏点); 文件在 run/audit/ 下
        (随 run/ gitignore, 不外传)。"""
        try:
            import hashlib
            import instr as instr_mod
            d = os.path.join(instr_mod.RUN_DIR, "audit")
            os.makedirs(d, exist_ok=True)
            rec = {"ts": time.time(),
                   "iso": time.strftime("%Y-%m-%d %H:%M:%S"),
                   "sid": self.app.session.sid,
                   "provider": self.app.provider.name,
                   "model": self.app.provider.model,
                   "masked": [provider_mod.mask_key(h) for h in hits],
                   "sha1": [hashlib.sha1(h.encode("utf-8")).hexdigest() for h in hits],
                   "how": how}
            with open(os.path.join(d, "key_send_audit.jsonl"), "a",
                      encoding="utf-8", newline="\n") as f:
                f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        except Exception:
            pass                              # 留痕失败不拦发送(主流程优先)

    def on_send(self):
        text = self.input.get("1.0", "end").strip()
        if not text:
            return
        if not self._key_gate(text):        # M15: 拦下时输入框原样保留, 可修改/删除
            return
        self._auto_streak = 0               # M15.1: 用户亲手发话 = 自动继续归零
        self.input.delete("1.0", "end")
        if self.busy:                       # M8.8 消息排队: 忙时入库, 收工自动续发
            self._queue.append(text)
            self._refresh_queue_label()
            return
        self._launch(text)

    def _launch(self, text):
        """渲染用户气泡 + 起一轮 worker(直接发送与排队续发共用一条路)."""
        self._insert("> %s\n\n" % text, "user")   # 用户气泡本地渲染(只一次)
        self._set_busy(True)
        threading.Thread(target=self._run_one, args=(text,), daemon=True).start()

    def _refresh_queue_label(self):
        """排队条: 有货才显示(条数+预览), 没货即收起."""
        if not self._queue:
            self.queuelab.pack_forget()
            return
        shown = " / ".join(q[:18] for q in self._queue[:3])
        more = " …" if len(self._queue) > 3 else ""
        self.queuelab.configure(text="⏳ 排队 %d 条(收工自动发 · 点击清空): %s%s"
                                % (len(self._queue), shown, more))
        self.queuelab.pack(fill="x", anchor="w", pady=(0, 4), before=self.inputrow)

    def _clear_queue(self, _e=None):
        self._queue.clear()
        self._refresh_queue_label()

    def _run_one(self, text):
        summary = None
        try:
            summary = self.app.send(text)
        except Exception as ex:         # worker 崩了不能静默(pythonw 无 console)
            import traceback
            self.q.put({"type": "_worker_error",
                        "repr": "%s: %s" % (type(ex).__name__, ex)
                                + " | " + traceback.format_exc(limit=1)})
        finally:                        # M15.1: 兜着收尾文本 —— 自动继续要判"在问继续吗"
            self.q.put({"type": "_busy_off",
                        "final": (getattr(summary, "final_text", "") or "")
                        if summary is not None else "",
                        "aborted": bool(getattr(summary, "aborted", False)),
                        "errored": bool(getattr(summary, "error", ""))
                        if summary is not None else True})

    def on_interrupt(self):
        self.app.interrupt()

    def on_compact(self):
        if self.busy:
            return

        def run():
            try:
                self.app.compact()
            except Exception as ex:
                self.q.put({"type": "_worker_error",
                            "repr": "%s: %s" % (type(ex).__name__, ex)})
            finally:
                self.q.put({"type": "_busy_off"})

        self._set_busy(True)
        threading.Thread(target=run, daemon=True).start()

    def on_toggle_perm(self):
        pass   # 已由 _toggle_allow 胶囊开关取代, 保留空方法防旧引用

    # ---- 权限询问(worker 线程调用: 请求走队列→UI 线程 drain 弹框→Event 回传答案.
    # worker 绝不直接 root.after —— tkinter 跨线程调用本身就靠不住) ----
    def ask_perm(self, tool, args):
        if self._allow_all:
            return "allow"
        if self.app.loop.abort.stop:       # M14: 轮已中断(含收尾中的分身)就不再弹框
            return "deny"
        answer = {"v": "deny"}
        done = threading.Event()
        self.q.put({"type": "_perm_ask", "tool": tool, "args": args or {},
                    "answer": answer, "done": done})
        while not done.wait(0.2):
            if self.app.loop.abort.stop:
                return "deny"          # 中断按钮也能解锁询问等待
        return answer["v"] or "deny"

    def _perm_dialog(self, tool, args):
        """三键确认框: 允许 / 本会话总允许 / 拒绝(默认拒绝; 关窗=拒绝).
        不用 grab_set(坑2: 未 viewable 时抛 TclError 且半残冻结)."""
        box = tk.Toplevel(self.root)
        box.title("权限确认")
        box.configure(bg=C["panel"], padx=16, pady=14)
        box.transient(self.root)
        result = {"v": "deny"}
        try:
            box.update_idletasks()
            x = self.root.winfo_rootx() + (self.root.winfo_width() - box.winfo_width()) // 2
            y = self.root.winfo_rooty() + (self.root.winfo_height() - box.winfo_height()) // 2
            box.geometry("+%d+%d" % (x, y))
        except Exception:
            pass
        name = tool.get("name", "?")
        risk = tool.get("risk", "write")
        tk.Label(box, text="agent 请求执行操作", bg=C["panel"], fg=C["text"],
                 font=("default", 11, "bold")).pack(anchor="w")
        tk.Label(box, text="%s  (风险级: %s)" % (name, risk), bg=C["panel"],
                 fg=C["yellow"], font=("default", 11)).pack(anchor="w", pady=(6, 2))
        preview = (args.get("command") or args.get("path")
                   or json.dumps(args, ensure_ascii=False))[:400]
        tk.Label(box, text=preview, bg=C["asstbg"], fg=C["text"], justify="left",
                 font=(MONO, 10), wraplength=420, padx=12, pady=10
                 ).pack(anchor="w", pady=(0, 12))
        row = tk.Frame(box, bg=C["bg"])
        row.pack(anchor="e")

        def pick(v):
            result["v"] = v
            box.destroy()

        mk_btn(row, "拒绝", lambda: pick("deny"), "danger").pack(side="left", padx=4)
        mk_btn(row, "本会话总允许", lambda: pick("always")).pack(side="left", padx=4)
        mk_btn(row, "允许", lambda: pick("allow"), "accent").pack(side="left", padx=4)
        box.protocol("WM_DELETE_WINDOW", lambda: pick("deny"))
        box.wait_window()
        return result["v"]

    # ---- ask_user(M-k2: agent 给用户出选择题) — 与 ask_perm 同管道:
    # worker 线程阻塞等 Event; 请求经队列 → UI 线程在聊天流里内联建卡;
    # 点选 = 写答案 + done.set (卡不阻塞 UI 循环, 只阻塞那个 worker 线程) ----
    def ask_user(self, question, header, options):
        """worker 线程调用. 返回 {"label"/"custom"/"skipped",…}; 中断/关窗 = 跳过."""
        answer = {"v": None}
        done = threading.Event()
        self.q.put({"type": "_ask_user", "question": question, "header": header,
                    "options": options, "answer": answer, "done": done})
        while not done.wait(0.2):
            if self.app.loop.abort.stop:
                return {"skipped": True}      # 中断按钮也能解锁等待
        return answer["v"] or {"skipped": True}

    def _ask_card(self, ev):
        """内联选项卡(聊天流): header/question + 每选项一行(label/说明/preview 等宽框)
        + 其它(自己输入) + 跳过. 点选 → 全行置灰、选中确认行, answer 回传解锁 worker."""
        card = tk.Frame(self.chat, bg=C["bg"])
        box = tk.Frame(card, bg=C["asstbg"], highlightthickness=1,
                       highlightbackground=C["border"])
        box.pack(fill="x")
        inner = tk.Frame(box, bg=C["asstbg"])
        inner.pack(fill="x", padx=12, pady=8)
        headrow = tk.Frame(inner, bg=C["asstbg"])
        headrow.pack(fill="x")
        if ev.get("header"):
            tk.Label(headrow, text=ev["header"], bg=C["asstbg"], fg=C["accent"],
                     font=F(9, "bold")).pack(side="left")
        tk.Label(inner, text=ev.get("question") or "", bg=C["asstbg"], fg=C["text"],
                 font=F(10, "bold"), anchor="w", justify="left", wraplength=430
                 ).pack(fill="x", pady=(2, 6))
        rows = []
        mark = tk.Label(inner, text="", bg=C["asstbg"], fg=C["green"], font=F(9),
                        anchor="w", justify="left", wraplength=430)

        def finish(val):
            if ev["answer"]["v"] is not None:   # 只认第一次点选
                return
            ev["answer"]["v"] = val
            for parts in rows:                  # 全部置灰; 选中那行标题点亮
                for w in parts:
                    try:
                        w.configure(bg=C["asstbg"])
                        if isinstance(w, tk.Label):
                            w.configure(fg=C["dim"])
                    except tk.TclError:
                        pass
                if val.get("label") and parts[2].cget("text") == val["label"]:
                    parts[2].configure(fg=C["accent"])
            if val.get("skipped"):
                mark.configure(text="✓ 已跳过 —— agent 会自行拿主意")
            elif val.get("custom"):
                mark.configure(text="✓ 已选择:(自填) %s" % val["custom"])
            else:
                mark.configure(text="✓ 已选择:%s" % val.get("label"))
            mark.pack(anchor="w", pady=(6, 0))
            try:
                self.input.focus_set()
            except Exception:
                pass
            ev["done"].set()
            self._awaiting_card = False
            self._tick_status()          # 答完卡: 状态栏回到"工作中/空闲"

        def hover(parts, on):
            bg = "#e4e7ec" if on else C["panel2"]
            for w in parts[1:]:                 # [0]=行框, 其余=内衬/标题/说明
                try:
                    w.configure(bg=bg)
                except tk.TclError:
                    pass

        FlatBtn(headrow, text="✕ 跳过", relief="flat", borderwidth=0,
                  highlightthickness=0, font=F(8), bg=C["asstbg"], fg=C["dim"],
                  cursor="hand2", command=lambda: finish({"skipped": True})
                  ).pack(side="right")
        for o in ev.get("options") or []:
            rrow = tk.Frame(inner, bg=C["panel2"], highlightthickness=1,
                            highlightbackground=C["border"], cursor="hand2")
            rrow.pack(fill="x", pady=2)
            pad = tk.Frame(rrow, bg=C["panel2"])
            pad.pack(fill="x", padx=10, pady=6)
            title = tk.Label(pad, text=o.get("label") or "", bg=C["panel2"],
                             fg=C["text"], font=F(10, "bold"), anchor="w")
            title.pack(fill="x")
            desc = tk.Label(pad, text=o.get("description") or "", bg=C["panel2"],
                            fg=C["dim"], font=F(9), anchor="w", justify="left",
                            wraplength=410)
            desc.pack(fill="x")
            if o.get("preview"):
                tk.Label(pad, text=o["preview"], bg=C["input"], fg=C["text"],
                         font=(MONO, 8), anchor="w", justify="left", wraplength=410,
                         padx=8, pady=4).pack(fill="x", pady=(4, 0))
            parts = (rrow, pad, title, desc)
            for w in (rrow, pad, title, desc):
                w.bind("<Button-1>", lambda _e, lb=o.get("label"): finish({"label": lb}))
                w.bind("<Enter>", lambda _e, ps=parts: hover(ps, True))
                w.bind("<Leave>", lambda _e, ps=parts: hover(ps, False))
            rows.append(parts)
        crow = tk.Frame(inner, bg=C["asstbg"])
        crow.pack(fill="x", pady=(4, 0))
        tk.Label(crow, text="其它(自己输入):", bg=C["asstbg"], fg=C["dim"],
                 font=F(9)).pack(side="left")
        cent = tk.Entry(crow, bg=C["input"], fg=C["text"], insertbackground=C["text"],
                        relief="flat", font=(MONO, 9), width=26, highlightthickness=1,
                        highlightbackground=C["border"], highlightcolor=C["accent"])
        cent.pack(side="left", padx=(6, 0), ipady=2, ipadx=4)
        mk_btn(crow, "用这句话",
               lambda w=cent: finish({"custom": w.get().strip()}) if w.get().strip()
               else None, "accent").pack(side="left", padx=(4, 0))
        mk_btn(crow, "跳过", lambda: finish({"skipped": True})).pack(
            side="left", padx=(4, 0))
        card._finish = finish        # 测试句柄(未映射窗收不到合成点击, 冒烟直调选点)
        self._last_ask_card = card   # 递归找卡不稳, 句柄直接挂面板(冒烟用)
        # 入流(Text 平时 disabled, 临时解开; 卡内控件不受 Text disabled 影响)
        self.chat.configure(state="normal")
        self.chat.window_create("end", window=card)
        self.chat.insert("end", "\n")
        self.chat.configure(state="disabled")
        self.chat.see("end")
        if self.busy:                    # M15.1: busy 中弹卡 = 在等你(状态栏由 tick 渲染)
            self._awaiting_card = True
            self._tick_status()

    # ---- 覆盖撤回(M13.6): 覆盖事件旁挂一键操作条 ----
    def _overwrite_undo_row(self, title):
        """「撤回覆盖」操作条: 点一下 = 旧版(.bak)写回主文件, 被撤下的新内容
        另存为「title（更新）」—— 覆盖不再是单向门(2026-10-13 用户拍板)."""
        row = tk.Frame(self.chat, bg=C["bg"])
        lab = tk.Label(row, text="· 可撤回: 恢复旧版, 新内容另存为新卡",
                       bg=C["bg"], fg=C["dim"], font=F(8))
        lab.pack(side="left")
        btn = mk_btn(row, "撤回覆盖",
                     lambda: self._undo_overwrite(title, btn, lab))
        btn.pack(side="left", padx=(6, 0))
        try:
            self.chat.configure(state="normal")
            self.chat.window_create("end", window=row)
            self.chat.insert("end", "\n")
            self.chat.configure(state="disabled")
            self.chat.see("end")
        except tk.TclError:
            pass

    def _undo_overwrite(self, title, btn, lab):
        import memory as mem_mod
        try:
            ok, msg = mem_mod.revert_overwrite(title)
        except Exception as ex:
            ok, msg = False, "撤回失败: %r" % (ex,)
        try:
            btn.configure(state="disabled")   # 一次性
        except tk.TclError:
            pass
        lab.configure(text=("✓ " if ok else "✗ ") + msg,
                      fg=C["green"] if ok else C["yellow"])
        if ok:
            try:
                self.refresh_cards()
            except Exception:
                pass
            if self.shell is not None:
                try:
                    self.shell.refresh_memcols()
                except Exception:
                    pass

    # ---- platform(M13.2: agent 直控平台界面) — 同 ask_user 管道:
    # worker 线程等 Event; 请求入队 → UI 线程执行(跳页即刻 / 生成挂抽屉 on_done) ----
    PAGE_NAMES = {"chat": "会话", "models": "模型", "memlib": "忆库",
                  "factory": "组装厂", "skills": "技能", "ledger": "账本",
                  "voice": "语音转文字", "custom": "客制化", "rollback": "回滚",
                  "settings": "设置"}

    def platform(self, action, **kw):
        """worker 线程调用(platform 工具). 返回 {"ok", "result"/"err"}; 中断可解锁,
        生成另设硬超时(页面被切走导致的失联由 _drain 看门狗收口)."""
        if self.shell is None:
            return {"ok": False, "err": "这个窗口没有主界面桥(单面板模式), 改文字指路"}
        answer = {"v": None}
        done = threading.Event()
        self.q.put({"type": "_platform", "action": action, "params": kw,
                    "answer": answer, "done": done})
        deadline = time.time() + (360.0 if action == "gen_pipeline" else 30.0)
        while not done.wait(0.2):
            if self.app.loop.abort.stop:
                if action == "gen_pipeline":
                    self.q.put({"type": "_platform_cancel"})   # 生成还在跑: 但别再自动落画布
                return {"ok": False, "err": "操作被中断(用户按了中断)"}
            if time.time() > deadline:
                return {"ok": False, "err": "平台操作超时(界面失联)"}
        return answer["v"] or {"ok": False, "err": "界面侧没给结果"}

    def _platform_run(self, ev):
        """UI 线程执行 platform 请求(由 _render 进). goto 即刻完成; gen_pipeline
        复用 GenDrawer 全链(落盘/结果卡/notes), 挂一次性 on_done, 生成完回答案
        (自动放进画布+跳组装厂). 抛出的异常由 _render 兜成 err 回喂."""
        act = ev.get("action")
        kw = ev.get("params") or {}
        if act == "goto":
            page = kw.get("page") or ""
            if page not in self.PAGE_NAMES:
                ev["answer"]["v"] = {"ok": False, "err": "没有「%s」这个页面" % page}
            else:
                self.shell.show(page)
                try:
                    self.shell.root.deiconify()
                    self.shell.root.lift()
                except tk.TclError:
                    pass
                cur = self.shell.current
                ev["answer"]["v"] = {"ok": True, "result": "已跳到「%s」页"
                                     % self.PAGE_NAMES.get(cur, cur)}
            ev["done"].set()
            return
        if act != "gen_pipeline":
            ev["answer"]["v"] = {"ok": False, "err": "未知操作 %r" % act}
            ev["done"].set()
            return
        self.shell.show("factory")          # 重建厂页 → 拿活的 editor/drawer(别缓存)
        ed = getattr(self.shell.frames.get("factory"), "editor", None)
        dr = getattr(ed, "drawer", None)
        btn = getattr(dr, "btn_gen", None) if dr is not None else None
        if dr is None or btn is None:
            ev["answer"]["v"] = {"ok": False,
                                 "err": "组装厂现在没有可用模型, 没法生成(先去模型页配 key)"}
            ev["done"].set()
            return
        if dr._busy:
            ev["answer"]["v"] = {"ok": False, "err": "抽屉正在生成中, 稍后再试"}
            ev["done"].set()
            return
        if getattr(self, "_platform_gen", None) is not None:
            ev["answer"]["v"] = {"ok": False, "err": "本窗口已有一条生成在进行, 等它完成后再说"}
            ev["done"].set()
            return
        model = (kw.get("model") or "").strip()
        if model:
            if self.shell._provider_for(model) is None:
                ev["answer"]["v"] = {"ok": False,
                                     "err": "模型 %s 不可用(没 key 或不在清单)" % model}
                ev["done"].set()
                return
            dr.model_var.set(model)
        # 默认档也要验活 —— 否则 on_generate 黄字早退, on_done 永不触发(桥挂等)
        if self.shell._provider_for(dr.model_var.get()) is None:
            ev["answer"]["v"] = {"ok": False, "err": "默认生成模型不可用, 没法生成"}
            ev["done"].set()
            return
        dr.prompt.delete("1.0", "end")
        dr.prompt.insert("1.0", kw.get("prompt") or "")
        try:
            dr._set_open(dr._open_h)        # 展开可见"◷ 生成中…"(纯展示, 失败无碍)
        except Exception:
            pass
        pg = {"ev": ev, "dr": dr, "fr": self.shell.frames["factory"], "no_place": False}
        self._platform_gen = pg             # 挂起登记: _drain 看门狗 + _platform_cancel 都认它

        def _done(fm, notes, err):
            if getattr(self, "_platform_gen", None) is pg:
                self._platform_gen = None
            if ev["answer"]["v"] is not None:    # 已被看门狗/异常兜底: 不覆盖
                return
            try:
                if fm is None:
                    ev["answer"]["v"] = {"ok": False,
                                         "err": "生成失败: %s" % (err or "未知")}
                elif pg["no_place"]:
                    ev["answer"]["v"] = {        # 中断过: 结果留在抽屉, 不往画布塞
                        "ok": True,
                        "result": "流水线「%s」已生成并存档, 但操作被中断 —— 没有自动"
                                  "放进画布, 结果留在组装厂抽屉里可手动使用" % fm.name}
                else:
                    ed._load_fm(fm)             # 自动放进画布
                    note = ("; 自愈注记: " + " ; ".join(notes)) if notes else ""
                    ev["answer"]["v"] = {
                        "ok": True,
                        "result": "已生成流水线「%s」(%d 节点 / %d 连线)并放进画布, "
                                  "主窗已跳到组装厂, 可继续手工调整%s"
                                  % (fm.name, len(fm.nodes), len(fm.edges), note)}
            except Exception as ex:
                ev["answer"]["v"] = {"ok": False, "err": "放进画布失败: %r" % (ex,)}
            finally:
                ev["done"].set()

        dr.on_done = _done
        try:
            btn.invoke()                    # 复用抽屉全链(线程/落盘/结果卡)
        except Exception:
            dr.on_done = None               # 同步炸: 摘钩子防串线, 异常交 _render 兜
            self._platform_gen = None
            raise

    # _busy_off 是内部信号: worker 收工(经队列=不跨线程碰控件)
    def _render_busy_off(self, ev=None):
        self._set_busy(False)
        if self._queue:                     # M8.8: 排队消息, 上轮收工(含中断)即续发队首
            self._launch(self._queue.pop(0))
            self._refresh_queue_label()
            return
        if ev is not None:
            self._maybe_auto_continue(ev)

    def _auto_continue_on(self):
        # M15.1: 设置「长任务自动继续」开关(chat.auto_continue, 默认开)
        try:
            return bool((provider_mod.load_settings().get("chat") or {})
                        .get("auto_continue", True))
        except Exception:
            return True

    # M15.1 自动继续词面: 只认"要不要继续"式是非问句, 别的问句一律不动.
    _AC_GO = ("继续", "接着", "下一步")            # 续做语义: 问句里必须有其一
    _AC_ASKWHAT = ("做什么", "干什么", "继续什么", "哪个", "哪些", "哪条",
                   "哪部分", "怎么继续", "还是")    # 澄清问句: 问"继续啥"而非"继不继续"
    _AC_YOUSIDE = ("你可以", "你自己", "可自行", "手工", "手动")   # 用户侧动作
    _AC_DONE = ("全部完成", "任务完成", "已完成", "已生成", "已搞定",
                "搞定了", "做好了", "装好了", "弄好了", "✅")      # 整单完成宣告
    _AC_OFFER = ("帮你", "帮我", "需要我帮", "要我帮", "微调", "优化",
                 "补充", "调整一下", "加什么", "还有什么", "还要")  # 完成后顺手帮忙的 offer

    @staticmethod
    def _last_question(final):
        """收尾文本的最后一个问句(与它前面最近的分界标点之间);
        问号后面还有实质内容(问句不是收尾)或无问号时返回空串."""
        qm = max(final.rfind("？"), final.rfind("?"))
        if qm < 0 or final[qm + 1:].strip():
            return ""
        start = qm
        while start > 0 and final[start - 1] not in "。！？；\n":
            start -= 1
        return final[start:qm + 1].strip()

    def _maybe_auto_continue(self, ev):
        # M15.1(用户拍板"别一遍遍要人敲继续"): 轮收工时若收尾是明确的"要不要继续"式
        # 是非问句, 自动替你发一条"继续"(≤3 连; 用户亲手发话即清零; 中断/报错轮不动)。
        # 只认最后一个问句(2026-10-14 实弹教训: 160 字窗口会跨句串味 ——
        # "你可以点画布继续手工调整。需要我帮你微调吗?" 被误判成续任务, 白跑一轮
        # 还弹"继续做什么"空转问句): 问句必须带续做词; 问"继续做什么/哪个/还是"
        # (要用户挑)、"你可以自己继续"(用户侧动作)、整单已宣告完成后问的帮忙
        # offer(帮你微调/加什么), 都不动。聊天流以暗行注明, 设置页可关。
        if ev.get("aborted") or ev.get("errored"):
            return False
        final = (ev.get("final") or "").strip()
        if not final or not self._auto_continue_on():
            return False
        if self._auto_streak >= 3:
            if self._auto_streak == 3:      # 到上限只提示一次, 之后安静等用户
                self._insert("· 已自动继续 3 次, 先停一下 —— 你说句话我继续\n", "dim")
                self._auto_streak += 1
            return False
        q = self._last_question(final)
        if not q or not any(k in q for k in self._AC_GO):
            return False
        if any(k in q for k in self._AC_ASKWHAT) or any(
                k in q for k in self._AC_YOUSIDE):
            return False
        if any(k in final[:final.rfind(q)] for k in self._AC_DONE) and any(
                k in q for k in self._AC_OFFER):
            return False
        self._auto_streak += 1
        self._insert("· 自动继续(%d/3): %s —— 可在设置关\n"
                     % (self._auto_streak,
                        q.replace("\n", " ").strip()[:60]), "dim")
        self._launch("继续")
        return True


# chips 治理阈值: ≤12 平铺如旧(小清单/冒烟走这条); 超了才上搜索框+折叠分组.
# 展开/搜索单次最多建这么多按钮(几百个 Button 会钝); 更多靠搜索缩小.
CHIP_FLAT_MAX = 12
CHIP_RENDER_MAX = 300


class ModelPanel:
    """模型模块(M8.4): 模型库管理 + key 导入 + 中转站接入 + 真实模型清单.

    三节: 我的模型(家默认档/自增档/中转站, 可删除·可设默认) /
    新增模型(官方家 pills + 中转站 pill: base_url+名称+key) /
    API Key(每家导入·删除·测试; 有 key 自动拉 /models 清单 → chips 点选加入).
    key 与模型条目都存 ~/.agent-term/ 下(仓库外); 官方家连接配置仍以 providers.json
    为准; "设默认"存 settings.json(不动共享的 providers.json)."""

    def __init__(self, parent, providers, on_change, cache=None, chips_ui=None):
        self.parent = parent
        self.providers = providers
        self.on_change = on_change
        self.cache = cache if cache is not None else {}   # 家名→{ids|err}; AppShell 持有
        # chips 展示态(搜索词/展开)挂 AppShell —— show("models") 每次整页重建,
        # 面板实例态活不过翻页; 几百个模型时展开态是刚需, 必须房客之外保管
        self.chip_ui = chips_ui if chips_ui is not None else {}
        self.q: queue.Queue = queue.Queue()      # 后台线程 → UI(同一条线程铁律)
        self.entries = {}
        self.tests = {}          # 键 = 家名(家级) 或 (家名, 槽label)(槽级测试结果)
        self._chip_holders = {}
        self._chip_results = {}  # 家名 → 结果区 Frame(搜索/展开只重绘这里)
        self._chip_w = {}        # 家名 → 上次重排时的容器宽(窄窗重排防抖)
        self._key_mode = "home"  # 新增模型表单: "home" | ("slot", label) | "manual"
        self._pick = next((n for n, p in providers.items() if p.key_env), "")
        self._build()
        parent.after(200, self._drain)

    # ---- 布局 ----
    def _build(self):
        head = tk.Frame(self.parent, bg=C["bg"])
        head.pack(fill="x", padx=30, pady=(26, 4))
        tk.Label(head, text="模型", bg=C["bg"], fg=C["text"],
                 font=F(15, "bold")).pack(anchor="w")
        tk.Label(head, bg=C["bg"], fg=C["dim"], font=F(9), justify="left",
                 text="key 与自增模型都保存在本机 ~/.agent-term/(仓库外, 不进 trace); "
                      "官方家 key 环境变量优先; 中转站自带 base_url 与 key."
                 ).pack(anchor="w", pady=(4, 8))
        self._default_msg = tk.Label(self.parent, text="", bg=C["bg"], fg=C["green"],
                                     font=F(9), justify="left", wraplength=660)
        self._default_msg.pack(anchor="w", padx=30)
        self._sec("我的模型")
        entries = self._entries()
        if not entries:
            tk.Label(self.parent, text="还没有可用模型 —— 在下面\"新增模型\"或导入 key",
                     bg=C["bg"], fg=C["dim"], font=F(10)
                     ).pack(anchor="w", padx=30, pady=4)
        for e in entries:
            self._model_card(e)
        self._sec("新增模型")
        self._add_form()
        self._sec("API Key(官方家)")
        self._chip_holders = {}
        for name, p in self.providers.items():
            if p.key_env:                      # 官方家才有 key_env; 中转站的 key 在条目里
                self._key_row(name, p)
                if p.available:                # 有 key: 拉真实可调模型清单(chips)
                    self._start_fetch(name, p)

    def _sec(self, text):
        bar = tk.Frame(self.parent, bg=C["bg"])
        bar.pack(fill="x", padx=30, pady=(16, 4))
        tk.Label(bar, text=text, bg=C["bg"], fg=C["text"],
                 font=F(11, "bold")).pack(side="left")
        tk.Frame(bar, bg=C["border"], height=1
                 ).pack(fill="x", side="bottom", pady=(7, 0))

    # ---- 我的模型 ----
    def _entries(self):
        """清单 = 官方家有 key 的默认档 + 家内自增档 + 中转站条目.

        默认档 = **真正的家默认**(settings 设过就用它, 否则 providers.json 配置档) ——
        与「可调用 agent」条同口径: 在哪条点过「设为默认」, 这张卡就换成哪条."""
        out = []
        models = provider_mod.load_models()
        defaults = (provider_mod.load_settings().get("defaults") or {})
        listed = {(m["provider"], m["model"]) for m in models}
        for name, p in self.providers.items():
            if not p.key_env or not p.available:      # 官方家+有 key 才列默认档
                continue
            dm = defaults.get(name) or p.model
            if (name, dm) not in listed:
                out.append({"provider": name, "model": dm,
                            "kind": "default", "name": name})
        for m in models:
            if m["provider"] == "custom" and m.get("base_url"):
                out.append({"provider": "custom", "model": m["model"], "kind": "custom",
                            "name": m.get("label") or ("中转-" + m["model"])})
            elif m["provider"] in self.providers:
                out.append({"provider": m["provider"], "model": m["model"],
                            "kind": "user", "name": m["provider"],
                            "label": m.get("label") or "", "entry": m})
        return out

    def _model_card(self, e):
        p = self.providers.get(e["name"])
        family = (p.family if p is not None else None) or (
            "中转站" if e["kind"] == "custom" else "-")
        card = tk.Frame(self.parent, bg=C["asstbg"])
        card.pack(fill="x", padx=30, pady=4)
        row = tk.Frame(card, bg=C["asstbg"])
        row.pack(fill="x", padx=14, pady=8)
        lab = e.get("label") or ""
        tk.Label(row, text=(e["model"] + ("（%s）" % lab if lab else "")),
                 bg=C["asstbg"], fg=C["text"],
                 font=F(11, "bold")).pack(side="left")
        kind_txt = {"default": "默认档", "user": "自增", "custom": "中转站"}[e["kind"]]
        tk.Label(row, text="%s · %s" % (e["name"], family), bg=C["asstbg"],
                 fg=C["dim"], font=F(9)).pack(side="left", padx=(10, 0))
        fam_hint = provider_mod.model_family(e["model"])
        fam_home = provider_mod.model_family(family or "")
        if fam_hint and fam_home and fam_hint != fam_home:
            # 通道≠族: qwen 通道托管 deepseek 这类, 标出实际族(选择/研究口径都靠它)
            tk.Label(row, text="· 实际 %s 族" % fam_hint, bg=C["asstbg"],
                     fg=C["yellow"], font=F(9)).pack(side="left", padx=(8, 0))
        entry_e = e.get("entry") or {}
        cap_txt = []
        if entry_e.get("vision") or e.get("vision"):
            cap_txt.append("视觉")
        if entry_e.get("imagegen") or e.get("imagegen"):
            cap_txt.append("画图")
        if cap_txt:                            # M15 能力徽标(看图/画图)
            tk.Label(row, text="· " + " · ".join(cap_txt), bg=C["asstbg"],
                     fg=C["accent"], font=F(9)).pack(side="left", padx=(8, 0))
        if e["kind"] == "default":
            tk.Label(row, text=kind_txt, bg=C["asstbg"], fg=C["dim"],
                     font=F(9)).pack(side="right")
        else:
            mk_btn(row, "删除", lambda e=e: self._del_model(e), "danger"
                   ).pack(side="right")
        if e["kind"] != "custom":              # 官方家档可设默认(中转站条目自带配置)
            mk_btn(row, "设为默认", lambda e=e: self._set_default(e)
                   ).pack(side="right", padx=(0, 6))
        ks = (e.get("entry") or {}).get("key_slot") or ""
        if ks:                                  # 绑槽条目: 徽标显示用哪把 key
            alive = bool(provider_mod.slot_key(e["name"], ks))
            badge = (("● key:%s" % ks, C["accent"]) if alive
                     else ("● 槽已失效→家key", C["yellow"]))
        else:
            src = provider_mod.key_source(p) if p is not None else (
                "store" if e["kind"] == "custom" else "")
            badge = {"env": ("● 环境变量", C["green"]), "store": ("● 可用", C["accent"]),
                     "": ("● 缺 key", C["dim"])}[src]
        tk.Label(row, text=badge[0], bg=C["asstbg"], fg=badge[1],
                 font=F(9)).pack(side="right", padx=(0, 12))
        if e["kind"] == "default":
            tk.Label(card, bg=C["asstbg"], fg=C["dim"], font=F(8), anchor="w",
                     justify="left", wraplength=520,
                     text="· 家的代表条目(不能删) —— 换默认请在其他条目点「设为默认」; "
                          "不想用这个家就到下面 API Key 节删它的 key"
                     ).pack(anchor="w", fill="x", padx=14, pady=(0, 6))

    def _set_default(self, e):
        """设为默认: 家成为优先选家, 该型号为该家默认档, 立即热生效(免重启).

        写 ~/.agent-term/settings.json —— 不动共享的 providers.json(课题实验也消费它)."""
        provider_mod.set_default_model(e["provider"], e["model"])
        self.on_change()
        self._default_msg.configure(
            text="✓ 已设为默认: %s/%s —— 新开的聊天/新实例默认用它"
                 % (e["provider"], e["model"]))

    # ---- 新增模型 ----
    def _add_form(self):
        card = tk.Frame(self.parent, bg=C["asstbg"])
        card.pack(fill="x", padx=30, pady=4)
        r1 = tk.Frame(card, bg=C["asstbg"])
        r1.pack(fill="x", padx=14, pady=(10, 2))
        tk.Label(r1, text="家", bg=C["asstbg"], fg=C["dim"],
                 font=F(9)).pack(side="left")
        self._prov_btns = {}
        names = [n for n, p in self.providers.items() if p.key_env]
        for name in names + ["__custom__"]:
            txt = "中转站" if name == "__custom__" else name
            b = FlatBtn(r1, text=txt, command=lambda n=name: self._sel(n),
                          relief="flat", borderwidth=0, highlightthickness=0,
                          font=F(10), padx=12, pady=4, cursor="hand2")
            b.pack(side="left", padx=(8, 0))
            self._prov_btns[name] = b
        self._style_prov()
        r15 = tk.Frame(card, bg=C["asstbg"])
        r15.pack(fill="x", padx=14, pady=2)
        self.ent_base = tk.Entry(r15, bg=C["input"], fg=C["text"],
                                 insertbackground=C["text"], relief="flat",
                                 font=(MONO, 10), width=44, highlightthickness=1,
                                 highlightbackground=C["border"],
                                 highlightcolor=C["accent"])
        self.ent_base.pack(side="left", ipady=4, ipadx=6)
        self._hint(self.ent_base, "中转站 Base URL, 如 https://api.xxx.com/v1(选中转站时填)")
        self.ent_label = tk.Entry(r15, bg=C["input"], fg=C["text"],
                                  insertbackground=C["text"], relief="flat",
                                  font=(MONO, 10), width=16, highlightthickness=1,
                                  highlightbackground=C["border"],
                                  highlightcolor=C["accent"])
        self.ent_label.pack(side="left", padx=(8, 0), ipady=4, ipadx=6)
        self._hint(self.ent_label, "备注/名称(可空, 如 \"公司号\" —— 同模型多 key 时区分)")
        r2 = tk.Frame(card, bg=C["asstbg"])
        r2.pack(fill="x", padx=14, pady=(4, 10))
        self.ent_model = tk.Entry(r2, bg=C["input"], fg=C["text"],
                                  insertbackground=C["text"], relief="flat",
                                  font=(MONO, 10), width=26, highlightthickness=1,
                                  highlightbackground=C["border"],
                                  highlightcolor=C["accent"])
        self.ent_model.pack(side="left", ipady=5, ipadx=6)
        self._hint(self.ent_model, "型号名, 如 glm-5.2 / deepseek-reasoner")
        self.ent_key = tk.Entry(r2, show="•", bg=C["input"], fg=C["text"],
                                insertbackground=C["text"], relief="flat",
                                font=(MONO, 10), width=30, highlightthickness=1,
                                highlightbackground=C["border"],
                                highlightcolor=C["accent"])
        self.ent_key.pack(side="left", padx=(8, 0), ipady=5, ipadx=6)
        self._hint(self.ent_key, "API key(中转站必填; 官方家留空=用家的 key, 填=此条专用)")
        mk_btn(r2, "保存", self._do_add, "accent").pack(side="left", padx=(8, 0))
        self.add_msg = tk.Label(r2, text="", bg=C["asstbg"], fg=C["dim"], font=F(9))
        self.add_msg.pack(side="left", padx=(10, 0))
        # key 来源 pills(多槽家): 家的默认 / 各命名槽 / 手动粘贴 —— 选槽=条目绑槽引用
        r25 = tk.Frame(card, bg=C["asstbg"])
        r25.pack(fill="x", padx=14, pady=(0, 8))
        self._km_row = r25
        tk.Label(r25, text="key 用", bg=C["asstbg"], fg=C["dim"],
                 font=F(9)).pack(side="left")
        self._km_holder = tk.Frame(r25, bg=C["asstbg"])
        self._km_holder.pack(side="left", padx=(8, 0))
        self._km_note = tk.Label(r25, text="", bg=C["asstbg"], fg=C["dim"], font=F(8))
        self._km_note.pack(side="left", padx=(8, 0))
        self._km_btns = {}
        self._key_mode = "home"
        self.ent_key.bind("<KeyRelease>", self._key_typed)
        self._render_key_pills()
        # 能力标记(M15): 够格才亮 —— 能看图=工具返回的图自动喂它; 能画图=image_gen 解析目标
        r3 = tk.Frame(card, bg=C["asstbg"])
        r3.pack(fill="x", padx=14, pady=(0, 10))
        tk.Label(r3, text="能力", bg=C["asstbg"], fg=C["dim"],
                 font=F(9)).pack(side="left")
        self._cap_vision = False
        self._cap_draw = False
        self.btn_vision = FlatBtn(r3, text="能看图", command=self._toggle_cap_vision,
                                  relief="flat", borderwidth=0, highlightthickness=0,
                                  font=F(10), padx=12, pady=3, cursor="hand2")
        self.btn_vision.pack(side="left", padx=(8, 0))
        self.btn_draw = FlatBtn(r3, text="能画图", command=self._toggle_cap_draw,
                                relief="flat", borderwidth=0, highlightthickness=0,
                                font=F(10), padx=12, pady=3, cursor="hand2")
        self.btn_draw.pack(side="left", padx=(6, 0))
        tk.Label(r3, text="看图=视觉档(建议 qwen-vl / glm-4v-plus 这类同时会调工具的);"
                          " 画图=图像生成端点(智谱 cogview / 硅基 / 中转站)",
                 bg=C["asstbg"], fg=C["dim"], font=F(8), wraplength=430,
                 justify="left").pack(side="left", padx=(10, 0))
        self._paint_caps()

    def _toggle_cap_vision(self):
        self._cap_vision = not self._cap_vision
        self._paint_caps()

    def _toggle_cap_draw(self):
        self._cap_draw = not self._cap_draw
        self._paint_caps()

    def _paint_caps(self):
        for b, on in ((self.btn_vision, self._cap_vision),
                      (self.btn_draw, self._cap_draw)):
            b.configure(bg=C["accent"] if on else C["panel2"],
                        fg="#ffffff" if on else C["text"],
                        activebackground=C["accent2"] if on else "#e4e7ec",
                        activeforeground="#ffffff" if on else C["text"])

    def _hint(self, ent, hint):
        ent.insert(0, hint)
        ent._hint = hint
        ent.configure(fg=C["dim"])
        ent.bind("<FocusIn>", lambda e: self._clear_hint(e.widget))

    def _clear_hint(self, ent):
        if getattr(ent, "_hint", "") and ent.get() == ent._hint:
            ent.delete(0, "end")
            ent.configure(fg=C["text"])

    def _val(self, ent):
        v = ent.get().strip()
        return "" if v == getattr(ent, "_hint", "") else v

    def _sel(self, name):
        self._pick = name
        self._style_prov()
        self._render_key_pills()           # 槽随家变, pills 重建

    # ---- 新增模型: key 来源 pills ----
    def _render_key_pills(self):
        """官方家: [家的默认 | 各命名槽 | 手动粘贴]; 中转站整行隐藏(自带 key)."""
        for w in self._km_holder.winfo_children():
            w.destroy()
        self._km_btns = {}
        name = self._pick
        if name == "__custom__":
            self._key_mode = "manual"
            self._km_row.pack_forget()
            return
        self._km_row.pack(fill="x", padx=14, pady=(0, 8))
        slots = (provider_mod.load_key_slots().get(name) or []) if name in self.providers else []
        opts = ([("home", "家的默认")]
                + [("slot:" + s["label"], s["label"]) for s in slots if s["label"]]
                + [("manual", "手动粘贴")])
        for key, txt in opts:
            b = FlatBtn(self._km_holder, text=txt,
                          command=lambda k=key: self._pick_key_mode(k),
                          relief="flat", borderwidth=0, highlightthickness=0,
                          font=F(9), padx=10, pady=2, cursor="hand2")
            b.pack(side="left", padx=(0, 6))
            self._km_btns[key] = b
        if isinstance(self._key_mode, tuple) and \
                ("slot:" + self._key_mode[1]) not in self._km_btns:
            self._key_mode = "home"        # 槽没了(换了家/槽被删): 回退
        self._style_key_pills()

    def _pick_key_mode(self, key):
        if key == "manual":
            self._key_mode = "manual"
            self._set_key_entry_enabled(True)
            try:
                self.ent_key.focus_set()
            except Exception:
                pass
        elif key == "home":
            self._key_mode = "home"
            self._set_key_entry_enabled(True)
        else:                              # "slot:标签"
            self._key_mode = ("slot", key.split(":", 1)[1])
            self.ent_key.delete(0, "end")
            self._set_key_entry_enabled(False)
        self._style_key_pills()

    def _set_key_entry_enabled(self, on):
        try:
            self.ent_key.configure(state="normal" if on else "disabled")
        except Exception:
            pass

    def _key_typed(self, _e=None):
        """手打 key 即切"手动粘贴"(与绑槽互斥, 防两套 key 来源打架)."""
        if isinstance(self._key_mode, tuple) and self._val(self.ent_key):
            self._key_mode = "manual"
            self._style_key_pills()

    def _style_key_pills(self):
        cur = ("slot:" + self._key_mode[1]) if isinstance(self._key_mode, tuple) \
            else self._key_mode
        for key, b in self._km_btns.items():
            on = key == cur
            b.configure(bg=C["accent"] if on else C["input"],
                        fg="#ffffff" if on else C["text"],
                        activebackground=C["accent2"] if on else "#e4e7ec",
                        activeforeground="#ffffff" if on else C["text"])
        self._km_note.configure(text=(
            "用槽「%s」的 key —— 不复制明文, 改槽即同步" % self._key_mode[1]
            if isinstance(self._key_mode, tuple) else
            "留空 = 用家的 key; 填了 = 此条专用(同模型多 api)" if cur == "manual" else
            "用家的默认 key(env 优先 > 首槽)"))

    def _style_prov(self):
        for name, b in self._prov_btns.items():
            on = name == self._pick
            b.configure(bg=C["accent"] if on else C["input"],
                        fg="#ffffff" if on else C["text"],
                        activebackground=C["accent2"] if on else "#e4e7ec",
                        activeforeground="#ffffff" if on else C["text"])

    def _do_add(self):
        model = self._val(self.ent_model)
        key = self._val(self.ent_key)
        if not model:
            self.add_msg.configure(text="先填型号名", fg=C["yellow"])
            return
        cap = {}                                # M15 能力位(add_model 丢 falsy: 只塞真值)
        if self._cap_vision:
            cap["vision"] = 1
        if self._cap_draw:
            cap["imagegen"] = 1
        if self._pick == "__custom__":
            base = self._val(self.ent_base)
            label = self._val(self.ent_label)
            if not base.startswith("http"):
                self.add_msg.configure(text="中转站要填 Base URL(http…)", fg=C["yellow"])
                return
            label = label or ("中转-" + model)
            provider_mod.add_model("custom", model, label=label, base_url=base,
                                   key=key, family="OpenAI-compat", **cap)
            p = provider_mod.Provider(label, {"base_url": base, "model": model,
                                              "family": "OpenAI-compat", "key_env": ""})
            if key:
                p.key, p.available, p.key_from_store = key, True, True
            p.vision = bool(self._cap_vision)
            p.imagegen = bool(self._cap_draw)
            self.providers[label] = p
        else:
            name = self._pick
            if not name or name not in self.providers:
                self.add_msg.configure(text="先选家", fg=C["yellow"])
                return
            label = self._val(self.ent_label)   # 备注(可空): 同模型多 key 时区分
            if isinstance(self._key_mode, tuple):     # 绑槽: 存引用不存明文
                provider_mod.add_model(name, model, label=label,
                                       key_slot=self._key_mode[1], **cap)
            else:
                provider_mod.add_model(name, model, label=label, key=key, **cap)
            # 家级 key 导入走本页"API Key"节; 这里填的 key 只给这一条用(同模型多 api)
        self.on_change()
        self._rebuild()

    def _del_model(self, e):
        if e["kind"] == "custom":
            provider_mod.delete_model("custom", e["model"], label=e["name"])
            self.providers.pop(e["name"], None)
        else:
            provider_mod.delete_model(e["provider"], e["model"],
                                      label=e.get("label") or "")
        self.on_change()
        self._rebuild()

    # ---- API Key(官方家; 多 key 槽: 公司/个人…各一把, 每把=一个会话入口) ----
    def _key_row(self, name, p):
        card = tk.Frame(self.parent, bg=C["asstbg"])
        card.pack(fill="x", padx=30, pady=3)
        head = tk.Frame(card, bg=C["asstbg"])
        head.pack(fill="x", padx=14, pady=(7, 2))
        tk.Label(head, text=name, bg=C["asstbg"], fg=C["text"],
                 font=F(10, "bold"), width=12, anchor="w").pack(side="left")
        src = provider_mod.key_source(p)
        badge = {"env": ("● 环境变量(优先)", C["green"]),
                 "store": ("● 本地导入", C["accent"]),
                 "": ("● 未配置", C["dim"])}[src]
        tk.Label(head, text=badge[0], bg=C["asstbg"], fg=badge[1],
                 font=F(9), width=14, anchor="w").pack(side="left")
        mk_btn(head, "测试", lambda n=name: self._test(n)).pack(side="left", padx=(5, 0))
        note = {
            "env": "环境变量 %s 在场 —— 家默认 key 恒为它; 置顶/首槽只影响无环境变量时的家默认(CLI/批跑)"
                   % p.key_env,
            "store": "家默认 key = 首槽(置顶那把) —— CLI/批跑也用它; 「可调用 agent」每把 key 各有一条入口",
            "": "还没有可用 key —— 在下面「＋加一把 key」粘贴导入(存在本机 ~/.agent-term, 不进仓库)",
        }[src]
        tk.Label(card, text=note, bg=C["asstbg"], fg=C["dim"], font=F(8),
                 wraplength=520, justify="left", anchor="w"
                 ).pack(anchor="w", fill="x", padx=14, pady=(0, 2))
        for i, s in enumerate(provider_mod.load_key_slots().get(name) or []):
            self._slot_row(card, name, s, first=(i == 0))
        self._add_slot_form(card, name)
        lab = tk.Label(card, text="", bg=C["asstbg"], fg=C["dim"], font=F(9),
                       wraplength=520, justify="left", anchor="w")
        lab.pack(anchor="w", fill="x", padx=14, pady=(2, 6))
        self.tests[name] = lab
        holder = tk.Frame(card, bg=C["bg"])    # 该家的"真实可调模型"chips 容器
        holder.pack(fill="x", padx=14, pady=(0, 6))
        holder.bind("<Configure>", lambda e, n=name: self._on_chip_resize(n, e.width))
        self._chip_holders[name] = holder

    def _slot_row(self, card, name, slot, first):
        """一把 key 一行: 名 | 掩码 | 引用条数 | [✕][设为默认 key][测试]."""
        row = tk.Frame(card, bg=C["asstbg"])
        row.pack(fill="x", padx=14, pady=1)
        tk.Label(row, text=slot["label"] or "(默认)", bg=C["asstbg"], fg=C["text"],
                 font=F(9), width=10, anchor="w").pack(side="left")
        tk.Label(row, text=provider_mod.mask_key(slot["key"]), bg=C["asstbg"],
                 fg=C["dim"], font=(MONO, 9)).pack(side="left")
        refs = provider_mod.slot_refs(name, slot["label"])
        tk.Label(row, text=("· %d 个条目引用" % len(refs)) if refs else
                 ("· 默认" if first else ""), bg=C["asstbg"],
                 fg=C["dim"] if refs else C["green"], font=F(8)
                 ).pack(side="left", padx=(8, 0))
        lab = tk.Label(row, text="", bg=C["asstbg"], fg=C["dim"], font=F(8))
        lab.pack(side="left", padx=(8, 0))
        self.tests[(name, slot["label"])] = lab
        mk_btn(row, "✕", lambda n=name, l=slot["label"]: self._del_slot(n, l), "danger"
               ).pack(side="left", padx=(8, 0))
        if not first:
            # 文案带"key"后缀 —— 冒烟走查按精确 "设为默认" 收集按钮(模型卡的), 别撞
            mk_btn(row, "设为默认 key",
                   lambda n=name, l=slot["label"]: self._promote_slot(n, l)
                   ).pack(side="left", padx=(5, 0))
        mk_btn(row, "测试", lambda n=name, l=slot["label"]: self._test(n, l)
               ).pack(side="left", padx=(5, 0))

    def _add_slot_form(self, card, name):
        row = tk.Frame(card, bg=C["asstbg"])
        row.pack(fill="x", padx=14, pady=(1, 1))
        tk.Label(row, text="＋ 加一把 key", bg=C["asstbg"], fg=C["dim"],
                 font=F(9)).pack(side="left")
        ent_lab = tk.Entry(row, bg=C["input"], fg=C["text"], insertbackground=C["text"],
                           relief="flat", font=(MONO, 10), width=10, highlightthickness=1,
                           highlightbackground=C["border"], highlightcolor=C["accent"])
        ent_lab.pack(side="left", padx=(8, 0), ipady=3, ipadx=6)
        self._hint(ent_lab, "名称(如 公司)")
        ent_key = tk.Entry(row, show="•", bg=C["input"], fg=C["text"],
                           insertbackground=C["text"], relief="flat", font=(MONO, 10),
                           width=30, highlightthickness=1,
                           highlightbackground=C["border"], highlightcolor=C["accent"])
        ent_key.pack(side="left", padx=(6, 0), ipady=3, ipadx=6)
        self._hint(ent_key, "粘贴 key")
        mk_btn(row, "保存", lambda: self._add_slot(name, ent_lab, ent_key), "accent"
               ).pack(side="left", padx=(6, 0))
        tk.Label(row, text="(两把以上 = 可调用条每个 key 一条入口)", bg=C["asstbg"],
                 fg=C["dim"], font=F(8)).pack(side="left", padx=(8, 0))

    # ---- 槽操作 ----
    def _add_slot(self, name, ent_lab, ent_key):
        label, key = self._val(ent_lab), self._val(ent_key)
        try:
            provider_mod.add_slot(name, label, key)
        except ValueError as ex:
            self.tests[name].configure(text=str(ex), fg=C["yellow"])
            return
        self._after_slot_change(name)
        self.tests[name].configure(
            text="✓ 已加 key「%s」—— 可调用条多一条入口; 想换家默认点它那行「设为默认 key」"
                 % label, fg=C["green"])

    def _after_slot_change(self, name):
        """槽增/删/置顶后的统一收尾: 家级 Provider 重合成 + chips 重拉 + 热刷."""
        p = self.providers.get(name)
        if p is not None:
            provider_mod.refresh_provider_key(p)
        self.cache.pop(name, None)           # key 换了: 可调清单可能不同, 重拉
        self.on_change()
        self._rebuild()

    def _del_slot(self, name, label):
        refs = provider_mod.slot_refs(name, label)
        tip = ("\n\n注意: %d 个模型条目引用了这把 key, 删后它们回退用家默认 key。"
               % len(refs)) if refs else ""
        if not self._confirm("删除 key",
                             "把 %s 的 key「%s」删掉?%s" % (name, label or "(默认)", tip)):
            return
        provider_mod.delete_slot(name, label)
        self._after_slot_change(name)

    def _promote_slot(self, name, label):
        provider_mod.promote_slot(name, label)
        self._after_slot_change(name)
        self.tests[name].configure(
            text="✓ key「%s」已置顶 = 家默认(环境变量在场时仍优先于本地槽)" % label,
            fg=C["green"])

    def _confirm(self, head, body_text):
        """两键确认(默认取消, 关窗=取消). 不用 grab_set(同权限框的坑)."""
        box = tk.Toplevel(self.parent)
        box.title(head)
        box.configure(bg=C["panel"], padx=16, pady=14)
        box.transient(self.parent)
        result = {"v": False}
        try:
            box.update_idletasks()
            x = self.parent.winfo_rootx() + (self.parent.winfo_width() - box.winfo_width()) // 2
            y = self.parent.winfo_rooty() + (self.parent.winfo_height() - box.winfo_height()) // 2
            box.geometry("+%d+%d" % (x, y))
        except Exception:
            pass
        tk.Label(box, text=head, bg=C["panel"], fg=C["text"],
                 font=("default", 11, "bold")).pack(anchor="w")
        tk.Label(box, text=body_text, bg=C["panel"], fg=C["red"], font=F(9),
                 justify="left", wraplength=380).pack(anchor="w", pady=(8, 10))
        row = tk.Frame(box, bg=C["bg"])
        row.pack(anchor="e")

        def pick(v):
            result["v"] = v
            box.destroy()

        mk_btn(row, "取消", lambda: pick(False)).pack(side="left", padx=4)
        mk_btn(row, "删除", lambda: pick(True), "danger").pack(side="left", padx=4)
        box.protocol("WM_DELETE_WINDOW", lambda: pick(False))
        box.wait_window()
        return result["v"]

    # ---- 连通探针(槽版: slot 不给 = 测家默认 key) ----
    def _test(self, name, slot=None):
        p = self.providers[name]
        lab = self.tests.get((name, slot) if slot is not None else name)
        if slot is not None:
            key = provider_mod.slot_key(name, slot)
            if not key:
                if lab is not None:
                    lab.configure(text="该槽没了", fg=C["yellow"])
                return
            pc = copy.copy(p)
            pc.key, pc.available, pc.key_from_store = key, True, True
        else:
            pc = p
        if not pc.available:
            if lab is not None:
                lab.configure(text="未配置 key", fg=C["yellow"])
            return
        if lab is not None:
            lab.configure(text="测试中…", fg=C["dim"])

        def run():
            try:
                out = provider_mod.probe({name: pc}, name)
            except Exception as ex:
                out = "%s: %s" % (type(ex).__name__, ex)
            self.q.put({"kind": "test", "name": name, "slot": slot, "out": out})

        threading.Thread(target=run, daemon=True).start()

    # ---- 真实可调模型清单(chips): 有 key 的家自动拉 /models, 点选加入「我的模型」----
    def _start_fetch(self, name, p):
        holder = self._chip_holders.get(name)
        if holder is None:
            return
        if name in self.cache:                 # 有缓存(含失败): 直接渲染, 免重复拉
            self._fill_chips(name)
            return
        if not holder.winfo_children():
            tk.Label(holder, text="拉取模型清单…", bg=C["bg"], fg=C["dim"],
                     font=F(9)).pack(anchor="w")
        prov = p

        def run():
            try:
                ids = provider_mod.fetch_models(prov)
                self.q.put({"kind": "models", "name": name, "ids": ids, "err": ""})
            except Exception as ex:
                self.q.put({"kind": "models", "name": name, "ids": None,
                            "err": "%s: %s" % (type(ex).__name__, str(ex)[:90])})

        threading.Thread(target=run, daemon=True).start()

    def _fill_chips(self, name):
        """渲染某家的模型 chips: 点亮 = 已加入「我的模型」.

        小清单(≤CHIP_FLAT_MAX)平铺如旧; 大清单分治: 本族前 12 + 「展开全部」+
        搜索框; 异族(qwen 通道托管 deepseek 这类, 通道≠族)收「其它来源」折叠组,
        展开后按推断族分子标题. 展示态存 AppShell.chips_ui(翻页不丢)."""
        holder = self._chip_holders.get(name)
        if holder is None:
            return
        for w in holder.winfo_children():
            w.destroy()
        got = self.cache.get(name)
        if got is None:
            tk.Label(holder, text="拉取模型清单…", bg=C["bg"], fg=C["dim"],
                     font=F(9)).pack(anchor="w")
            return
        if got.get("err"):
            row = tk.Frame(holder, bg=C["bg"])
            row.pack(anchor="w")
            tk.Label(row, text="清单拉取失败: %s" % got["err"], bg=C["bg"],
                     fg=C["red"], font=F(9)).pack(side="left")
            mk_btn(row, "重试", lambda n=name: self._retry_fetch(n)).pack(
                side="left", padx=(8, 0))
            return
        ids = got.get("ids") or []
        st = self.chip_ui.setdefault(name, {"query": "", "expanded": False,
                                            "others": None})
        if len(ids) > CHIP_FLAT_MAX:
            bar = tk.Frame(holder, bg=C["bg"])
            bar.pack(anchor="w", fill="x", pady=(0, 2))
            tk.Label(bar, text="共 %d 个 · 搜索:" % len(ids), bg=C["bg"], fg=C["dim"],
                     font=F(9)).pack(side="left")
            ent = tk.Entry(bar, bg=C["input"], fg=C["text"], insertbackground=C["text"],
                           relief="flat", font=(MONO, 9), width=22, highlightthickness=1,
                           highlightbackground=C["border"], highlightcolor=C["accent"])
            ent.pack(side="left", padx=(6, 4), ipady=2, ipadx=4)
            if st.get("query"):
                ent.insert(0, st["query"])
            ent.bind("<KeyRelease>",
                     lambda _e, n=name, w=ent: self._chip_search(n, w.get()))
        results = tk.Frame(holder, bg=C["bg"])
        results.pack(anchor="w", fill="x")
        self._chip_results[name] = results
        self._render_results(name)

    def _chip_search(self, name, q):
        """搜索框按键: 只重绘结果区(Entry 不重建 → 焦点/光标不丢)."""
        self.chip_ui.setdefault(name, {"query": "", "expanded": False,
                                       "others": None})["query"] = q
        self._render_results(name)

    def _chip_toggle(self, name, key):
        st = self.chip_ui.setdefault(name, {"query": "", "expanded": False,
                                            "others": None})
        st[key] = not st.get(key)
        self._render_results(name)

    def _render_results(self, name):
        res = self._chip_results.get(name)
        ids = (self.cache.get(name) or {}).get("ids") or []
        if res is None or not ids:
            return
        st = self.chip_ui.setdefault(name, {"query": "", "expanded": False,
                                            "others": None})
        for w in res.winfo_children():
            w.destroy()
        q = (st.get("query") or "").strip().lower()
        if len(ids) <= CHIP_FLAT_MAX:
            self._render_chip_rows(res, name, ids)
        elif q:                             # 搜索态: 全量命中平铺 + 异族后缀标注
            hits = [i for i in ids if q in i.lower()]
            self._render_chip_rows(res, name, hits[:CHIP_RENDER_MAX], annotate=True)
            if not hits:
                tk.Label(res, text="没有匹配「%s」的型号" % st["query"], bg=C["bg"],
                         fg=C["dim"], font=F(9)).pack(anchor="w")
            elif len(hits) > CHIP_RENDER_MAX:
                tk.Label(res, text="(命中 %d 个, 只显示前 %d —— 多打几个字缩小)"
                                   % (len(hits), CHIP_RENDER_MAX),
                         bg=C["bg"], fg=C["dim"], font=F(8)).pack(anchor="w")
        else:
            mine, others = self._split_mine(name, ids)
            show = mine if st.get("expanded") else mine[:CHIP_FLAT_MAX]
            if show:
                self._render_chip_rows(res, name, show)
            if len(mine) > CHIP_FLAT_MAX:
                mk_btn(res, ("收起" if st.get("expanded")
                             else "展开全部 %d" % len(mine)),
                       lambda n=name: self._chip_toggle(n, "expanded")
                       ).pack(anchor="w", pady=(2, 0))
            self._render_others(res, name, others, st, has_mine=bool(mine))
        tk.Label(res, text="点亮 = 加入「我的模型」(会话页「可调用 agent」出现, 即点即用)",
                 bg=C["bg"], fg=C["dim"], font=F(8)).pack(anchor="w", pady=(2, 0))

    def _split_mine(self, name, ids):
        """(本族, 其它): 推断族 == 家的族才算本族; 家族认不出(聚合平台)→ 全归其它."""
        p = self.providers.get(name)
        hfam = provider_mod.model_family(getattr(p, "family", "") or "")
        if not hfam:
            return [], list(ids)
        mine = [i for i in ids if provider_mod.model_family(i) == hfam]
        myset = set(mine)
        return mine, [i for i in ids if i not in myset]

    def _render_others(self, res, name, others, st, has_mine=True):
        """「其它来源」折叠组: 组头带族名预览, 展开后按族分子标题."""
        if not others:
            return
        if st.get("others") is None:
            # 默认开合: 有本族 → 收起(用户拍板); 本族为空(聚合平台) → 展开, 防整节空白
            st["others"] = not has_mine
        fams = {}
        for mid in others:
            fams.setdefault(provider_mod.model_family(mid) or "其他", []).append(mid)
        head = "%s 其它来源 %d 个（%s）" % ("▾" if st["others"] else "▸", len(others),
                                            " · ".join(list(fams)[:4]))
        mk_btn(res, head, lambda n=name: self._chip_toggle(n, "others")
               ).pack(anchor="w", pady=(2, 0))
        if not st["others"]:
            return
        for fam, mids in fams.items():
            tk.Label(res, text=("%s 族 · %d 个:" % (fam, len(mids))) if fam != "其他"
                     else ("其它 · %d 个:" % len(mids)),
                     bg=C["bg"], fg=C["dim"], font=F(8)).pack(anchor="w", pady=(2, 0))
            self._render_chip_rows(res, name, mids[:CHIP_RENDER_MAX])

    def _on_chip_resize(self, name, width):
        """容器宽度变了重排 chips(用户实报: 原先固定每行 6 个, 窄窗右侧被裁).
        防抖: 与上次重排宽度差 <16px 不动; 渲染只改高度不改宽度 → 不会自激."""
        last = self._chip_w.get(name)
        if last is not None and abs(width - last) < 16:
            return
        self._chip_w[name] = width
        if name in self._chip_results:
            self._render_results(name)

    def _render_chip_rows(self, res, name, mids, annotate=False):
        """按容器宽贪婪换行(像素级: tkinter.font 量真实文字宽, 同 AgentBar 口径);
        annotate=搜索态给异族加后缀标注(点击仍传原 id)."""
        import tkinter.font as tkfont
        listed = {(m["provider"], m["model"]) for m in provider_mod.load_models()
                  if not m.get("label") and not m.get("key")
                  and not m.get("key_slot")}   # 点亮只看裸条目(带槽的也不误伤)
        try:
            f9 = tkfont.Font(font=F(9))        # 与 chip 同字体, 量真实像素
        except Exception:
            f9 = None
        avail = 0
        holder = self._chip_holders.get(name)
        if holder is not None:
            try:
                avail = holder.winfo_width() - 6
            except tk.TclError:
                avail = 0
        if avail < 200:                        # 首帧未映射/异常: 父页宽兜底(Configure 后重排)
            try:
                avail = max(600, self.parent.winfo_width() - 120)
            except tk.TclError:
                avail = 900
        row, used = None, 0
        for mid in mids:
            on = (name, mid) in listed
            txt = mid
            if annotate:
                fam = provider_mod.model_family(mid)
                if fam:
                    txt = "%s ·%s" % (mid, fam)
            wpx = (f9.measure(txt) if f9 is not None else 9 * len(txt)) + 26
            if row is None or (used > 0 and used + wpx > avail):
                row = tk.Frame(res, bg=C["bg"])
                row.pack(anchor="w", pady=(1, 0))
                used = 0
            b = FlatBtn(row, text=txt, relief="flat", borderwidth=0,
                          highlightthickness=0, font=F(9), padx=9, pady=2,
                          cursor="hand2",
                          command=lambda n=name, m=mid: self._toggle_model_pick(n, m))
            b.configure(bg=C["accent"] if on else C["panel2"],
                        fg="#ffffff" if on else C["text"],
                        activebackground=C["accent2"] if on else "#e4e7ec",
                        activeforeground="#ffffff" if on else C["text"])
            b.pack(side="left", padx=(0, 4))
            used += wpx

    def _retry_fetch(self, name):
        self.cache.pop(name, None)
        self._start_fetch(name, self.providers[name])

    def _toggle_model_pick(self, name, model):
        """点 chip: 增删"裸条目"(无备注/无专用 key); 当场热生效(免重启).

        带备注的条目(同模型多 api)请在上方卡片上管理, 不在此处误伤."""
        listed = provider_mod.load_models()
        bare = any(m["provider"] == name and m["model"] == model
                   and not m.get("label") and not m.get("key")
                   and not m.get("key_slot") for m in listed)
        if bare:
            provider_mod.save_models(
                [m for m in listed
                 if not (m["provider"] == name and m["model"] == model
                         and not m.get("label") and not m.get("key")
                         and not m.get("key_slot"))])
        else:
            provider_mod.add_model(name, model)
        self.on_change()                       # 热刷: 导航 + 「可调用 agent」条
        self._rebuild()                        # 重绘本页(缓存已在, 不重拉)

    def _drain(self):
        try:
            while True:
                msg = self.q.get_nowait()
                if msg.get("kind") == "test":
                    tk_ = (msg["name"], msg.get("slot")) if msg.get("slot") is not None \
                        else msg["name"]
                    lab = self.tests.get(tk_)
                    if lab is not None:
                        out = msg.get("out") or ""
                        ok = "ok" in out[:40]
                        lab.configure(text=out[:60],
                                      fg=C["green"] if ok else C["red"])
                elif msg.get("kind") == "models":
                    self.cache[msg["name"]] = (
                        {"ids": msg["ids"]} if msg.get("ids") is not None
                        else {"err": msg.get("err") or "拉取失败"})
                    self._fill_chips(msg["name"])
        except queue.Empty:
            pass
        self.parent.after(200, self._drain)

    def _rebuild(self):
        for w in self.parent.winfo_children():
            w.destroy()
        self.entries = {}
        self.tests = {}
        self._build()


class LedgerPanel:
    """账本页(M19): 分包客观账 —— 平台在每笔分身收工时自动落账, 这里跨会话可查.
    顶部筛选(模型子串)+合计行(总笔数/总 tokens/按发起者→分身模型聚总)+账卡列;
    点卡看全任务与结论头. 只读页(账由 spawn 自动记, 无手写入口)."""

    def __init__(self, parent):
        self.parent = parent
        self._build()
        self.refresh()

    def _build(self):
        head = tk.Frame(self.parent, bg=C["bg"])
        head.pack(fill="x", padx=30, pady=(26, 4))
        tk.Label(head, text="账本", bg=C["bg"], fg=C["text"],
                 font=F(15, "bold")).pack(anchor="w")
        tk.Label(head, bg=C["bg"], fg=C["dim"], font=F(9), justify="left",
                 wraplength=720,
                 text="分包客观账: agent 每派一笔分身(聊天窗 / 流水线节点)自动记一条"
                      " —— 时间 / 发起会话 / 发起者 → 分身模型 / 任务 / tokens / "
                      "成败 / 结论头. 跨会话可查可导出(append-only JSONL); 只记客观项."
                 ).pack(anchor="w", pady=(4, 8))
        bar = tk.Frame(self.parent, bg=C["bg"])
        bar.pack(fill="x", padx=30, pady=(0, 6))
        tk.Label(bar, text="模型筛选", bg=C["bg"], fg=C["dim"], font=F(9)
                 ).pack(side="left")
        self.filter_var = tk.StringVar(value="")
        self.filter_var.trace_add("write", lambda *a: self.refresh())
        tk.Entry(bar, textvariable=self.filter_var, bg=C["input"], fg=C["text"],
                 insertbackground=C["text"], relief="flat", font=F(10), width=22,
                 highlightthickness=1, highlightbackground=C["border"],
                 highlightcolor=C["accent"]).pack(side="left", padx=(8, 0),
                                                  ipady=3, ipadx=6)
        mk_btn(bar, "刷新", self.refresh).pack(side="left", padx=8)
        self.total_label = tk.Label(bar, text="", bg=C["bg"], fg=C["dim"],
                                    font=F(9))
        self.total_label.pack(side="left", padx=(10, 0))
        body = tk.Frame(self.parent, bg=C["bg"])
        body.pack(fill="both", expand=True, padx=30, pady=(0, 24))
        self.cards = ScrollFrame(body, bg=C["bg"])
        self.cards.pack(side="left", fill="both")
        viewer = tk.Frame(body, bg=C["asstbg"])
        viewer.pack(side="left", fill="both", expand=True, padx=(14, 0))
        tk.Label(viewer, text="账目详情", bg=C["asstbg"], fg=C["dim"],
                 font=F(9)).pack(anchor="w", padx=12, pady=(8, 0))
        self.viewer = tk.Text(viewer, bg=C["asstbg"], fg=C["text"], font=(MONO, 10),
                              relief="flat", padx=12, pady=8, wrap="word",
                              state="disabled", highlightthickness=0)
        self.viewer.pack(fill="both", expand=True, padx=12, pady=10)
        self._render_viewer(None)

    def refresh(self):
        holder = self.cards.inner
        for w in holder.winfo_children():
            w.destroy()
        rows = ledger_mod.list_entries(limit=100,
                                       model=self.filter_var.get().strip())
        groups = ledger_mod.aggregate()
        tot_tok = sum(g["tokens"]["total_tokens"] for g in groups)
        self.total_label.configure(
            text="共 %d 笔 · %d tokens · %d 组配对" % (
                sum(g["calls"] for g in groups), tot_tok, len(groups)))
        if not rows:
            tk.Label(holder, text="（空）还没有分包记录 —— agent 派分身后自动落账",
                     bg=C["bg"], fg=C["dim"], font=F(9), justify="left",
                     wraplength=280).pack(anchor="w", pady=6)
            return
        for r in rows:
            self._card(holder, r)

    def _card(self, holder, r):
        row = tk.Frame(holder, bg=C["bg"], cursor="hand2")
        row.pack(fill="x", pady=3, padx=4)
        inner = tk.Frame(row, bg=C["bg"])
        inner.pack(side="left", fill="x", expand=True, padx=(9, 4), pady=7)
        top = tk.Frame(inner, bg=C["bg"])
        top.pack(fill="x")
        tk.Label(top, text="%s → %s" % (r.get("parent"), r.get("model")),
                 bg=C["bg"], fg=C["text"], font=F(10, "bold"),
                 anchor="w").pack(side="left")
        tk.Label(top, text="ok" if r.get("ok") else "FAIL",
                 bg="#f0fdf4" if r.get("ok") else "#fee2e2",
                 fg=C["green"] if r.get("ok") else C["red"], font=F(8)
                 ).pack(side="left", padx=(6, 0))
        tk.Label(inner, text=(r.get("task") or "")[:40], bg=C["bg"], fg=C["dim"],
                 font=F(8), anchor="w", justify="left",
                 wraplength=280).pack(fill="x", pady=(2, 0))
        tk.Label(inner, text="%s · %s · in %s/out %s tokens · %.1fs" % (
            ledger_mod.fmt_ts(r.get("ts")), (r.get("sid") or "")[-8:],
            (r.get("tokens") or {}).get("prompt_tokens", 0),
            (r.get("tokens") or {}).get("completion_tokens", 0),
            r.get("wall_s") or 0),
            bg=C["bg"], fg=C["dim"], font=F(8), anchor="w").pack(fill="x")
        if r.get("result_head"):
            tk.Label(inner, text="结论: " + r["result_head"][:48],
                     bg=C["asstbg"], fg=C["dim"], font=F(8), anchor="w",
                     justify="left", wraplength=280).pack(fill="x", pady=(2, 0))

        def bind_all(w):
            w.bind("<Button-1>", lambda e: self._render_viewer(r))
            for ch in w.winfo_children():
                bind_all(ch)
        bind_all(row)

    def _render_viewer(self, r):
        self.viewer.configure(state="normal")
        self.viewer.delete("1.0", "end")
        if r is None:
            self.viewer.insert("1.0", "← 点一笔账看详情")
        else:
            self.viewer.insert(
                "1.0",
                "时间: %s\n发起会话: %s\n发起者: %s\n分身: %s(%s)\n"
                "结果: %s\n墙钟: %.1fs\ntokens: in %s / out %s / total %s\n\n"
                "── 任务 ──\n%s\n\n── 结论头 ──\n%s" % (
                    ledger_mod.fmt_ts(r.get("ts")), r.get("sid"),
                    r.get("parent"), r.get("sub"), r.get("model"),
                    "ok" if r.get("ok") else "FAIL", r.get("wall_s") or 0,
                    (r.get("tokens") or {}).get("prompt_tokens", 0),
                    (r.get("tokens") or {}).get("completion_tokens", 0),
                    (r.get("tokens") or {}).get("total_tokens", 0),
                    r.get("task") or "(无)", r.get("result_head") or "(无)"))
        self.viewer.configure(state="disabled")


class SkillsPanel:
    """技能页(M17): 技能包管理 —— 两层(仓库 skills/ + 个人 ~/.agent-term/skills/,
    同名个人技能覆盖仓库版)合并列出; 点卡看正文, 可新建/编辑/删除(删除进 .trash).
    新建默认进个人层; 仓库层是随软件发布的精选集(可用层选择器手动加)."""

    def __init__(self, parent):
        self.parent = parent
        self.sel = None          # 当前选中条目(list_skills 的行)
        self._build()
        self.refresh()

    def _build(self):
        head = tk.Frame(self.parent, bg=C["bg"])
        head.pack(fill="x", padx=30, pady=(26, 4))
        tk.Label(head, text="技能", bg=C["bg"], fg=C["text"],
                 font=F(15, "bold")).pack(anchor="w")
        tk.Label(head, bg=C["bg"], fg=C["dim"], font=F(9), justify="left",
                 wraplength=720,
                 text="技能包 = 打包好的操作手册: agent 在任务对得上时用 skill 工具加载"
                      "正文照着做(系统提示词「可用技能」清单只列生效版). 两层: 仓库 "
                      "skills/(随软件发布、预置) + 个人 ~/.agent-term/skills/(同名覆盖"
                      "仓库版); 删除进 .trash 可找回."
                 ).pack(anchor="w", pady=(4, 8))
        bar = tk.Frame(self.parent, bg=C["bg"])
        bar.pack(fill="x", padx=30, pady=(0, 6))
        mk_btn(bar, "＋ 新建", self._new_dlg, "accent").pack(side="left")
        mk_btn(bar, "编辑", self._edit_dlg).pack(side="left", padx=6)
        mk_btn(bar, "删除", self._delete, "danger").pack(side="left", padx=6)
        mk_btn(bar, "刷新", self.refresh).pack(side="left", padx=6)
        self._msg = tk.Label(bar, text="", bg=C["bg"], fg=C["yellow"], font=F(9))
        self._msg.pack(side="left", padx=(12, 0))
        body = tk.Frame(self.parent, bg=C["bg"])
        body.pack(fill="both", expand=True, padx=30, pady=(0, 24))
        self.cards = ScrollFrame(body, bg=C["bg"])
        self.cards.pack(side="left", fill="both")
        viewer = tk.Frame(body, bg=C["asstbg"])
        viewer.pack(side="left", fill="both", expand=True, padx=(14, 0))
        tk.Label(viewer, text="技能正文", bg=C["asstbg"], fg=C["dim"],
                 font=F(9)).pack(anchor="w", padx=12, pady=(8, 0))
        self.viewer = tk.Text(viewer, bg=C["asstbg"], fg=C["text"], font=(MONO, 10),
                              relief="flat", padx=12, pady=8, wrap="word",
                              state="disabled", highlightthickness=0)
        self.viewer.pack(fill="both", expand=True, padx=12, pady=10)
        self._render_viewer(None)

    def refresh(self):
        holder = self.cards.inner
        for w in holder.winfo_children():
            w.destroy()
        items = skills_mod.list_skills()
        if not items:
            tk.Label(holder, text="（空）还没有技能 —— 点「＋ 新建」写第一份",
                     bg=C["bg"], fg=C["dim"], font=F(9), justify="left",
                     wraplength=260).pack(anchor="w", pady=6)
        for s in items:
            self._card(holder, s)
        if self.sel is not None and not any(
                s["name"] == self.sel["name"] and s["source"] == self.sel["source"]
                for s in items):
            self.sel = None
            self._render_viewer(None)

    def _card(self, holder, s):
        on = (self.sel is not None and self.sel["name"] == s["name"]
              and self.sel["source"] == s["source"])
        bg = "#e3ecfb" if on else C["bg"]
        row = tk.Frame(holder, bg=bg, cursor="hand2")
        row.pack(fill="x", pady=3, padx=4)
        inner = tk.Frame(row, bg=bg)
        inner.pack(side="left", fill="x", expand=True, padx=(9, 4), pady=7)
        top = tk.Frame(inner, bg=bg)
        top.pack(fill="x")
        tk.Label(top, text=s["name"], bg=bg, fg=C["text"], font=F(10, "bold"),
                 anchor="w").pack(side="left")
        tk.Label(top, text="个人" if s["source"] == "user" else "仓库",
                 bg=C["asstbg"], fg=C["dim"], font=F(8)).pack(side="left", padx=(6, 0))
        if s["shadowed"]:
            tk.Label(top, text="被覆盖", bg="#fee2e2", fg=C["red"], font=F(8)
                     ).pack(side="left", padx=(6, 0))
        tk.Label(inner, text=s["description"] or "", bg=bg, fg=C["dim"], font=F(8),
                 anchor="w", justify="left", wraplength=260).pack(fill="x", pady=(2, 0))
        tk.Label(inner, text="%s · %dB" % (skills_mod.fmt_mtime(s["mtime"]), s["size"]),
                 bg=bg, fg=C["dim"], font=F(8), anchor="w").pack(fill="x")

        def bind_all(w):
            w.bind("<Button-1>", lambda e: self._select(s))
            for ch in w.winfo_children():
                bind_all(ch)
        bind_all(row)

    def _select(self, s):
        self.sel = s
        self._render_viewer(s)
        self.refresh()          # 重画高亮

    def _own_body(self, s):
        """选中卡自己的文件正文(不是合并后的生效版) —— 看被覆盖的仓库卡也看它自己."""
        try:
            with open(s["path"], encoding="utf-8", errors="replace") as f:
                _, body, _ = skills_mod.parse_frontmatter(f.read())
        except OSError:
            return ""
        if len(body) > skills_mod.CONTENT_CAP:
            body = body[:skills_mod.CONTENT_CAP] + "\n…(超 %d 字符已截断)" \
                % skills_mod.CONTENT_CAP
        return body

    def _render_viewer(self, s):
        self.viewer.configure(state="normal")
        self.viewer.delete("1.0", "end")
        if s is None:
            self.viewer.insert("1.0", "← 点一张技能卡看正文")
        else:
            note = ""
            if s["shadowed"]:
                note = " · 已被个人同名覆盖(生效的是个人版)"
            elif s["source"] == "user" and any(
                    r["name"] == s["name"] and r["source"] == "repo"
                    for r in skills_mod.list_skills()):
                note = " · 覆盖仓库同名技能"
            self.viewer.insert(
                "1.0", "【%s】%s层%s\n%s\n\n%s" % (
                    s["name"], "个人" if s["source"] == "user" else "仓库", note,
                    "─" * 42, self._own_body(s)))
        self.viewer.configure(state="disabled")

    # ---- 新建/编辑对话框(name+description+正文, 校验错误内联显示) ----
    def _new_dlg(self):
        return self._dlg(edit=None)

    def _edit_dlg(self):
        if self.sel is None:
            self._msg.configure(text="先点选一张技能卡再编辑")
            return None
        return self._dlg(edit=self.sel)

    def _dlg(self, edit):
        box = tk.Toplevel(self.parent)
        box.title("新建技能" if edit is None else "编辑技能: %s" % edit["name"])
        box.configure(bg=C["panel"], padx=16, pady=14)
        box.transient(self.parent)
        tk.Label(box, text="name(小写字母/数字/连字符, 即文件名)", bg=C["panel"],
                 fg=C["dim"], font=F(9)).pack(anchor="w")
        ent_name = tk.Entry(box, bg=C["input"], fg=C["text"], insertbackground=C["text"],
                            relief="flat", font=F(11), width=34, highlightthickness=1,
                            highlightbackground=C["border"], highlightcolor=C["accent"])
        ent_name.pack(fill="x", ipady=5, ipadx=6, pady=(2, 8))
        tk.Label(box, text="description(一句话用途, 进系统提示词「可用技能」清单)",
                 bg=C["panel"], fg=C["dim"], font=F(9)).pack(anchor="w")
        ent_desc = tk.Entry(box, bg=C["input"], fg=C["text"], insertbackground=C["text"],
                            relief="flat", font=F(11), width=34, highlightthickness=1,
                            highlightbackground=C["border"], highlightcolor=C["accent"])
        ent_desc.pack(fill="x", ipady=5, ipadx=6, pady=(2, 8))
        tk.Label(box, text="正文(给 agent 的工作规程)", bg=C["panel"], fg=C["dim"],
                 font=F(9)).pack(anchor="w")
        txt = tk.Text(box, bg=C["input"], fg=C["text"], insertbackground=C["text"],
                      relief="flat", font=F(10), padx=10, pady=8, height=12,
                      wrap="word", highlightthickness=1,
                      highlightbackground=C["border"], highlightcolor=C["accent"])
        txt.pack(fill="both", expand=True, pady=(2, 6))
        src_row = tk.Frame(box, bg=C["panel"])
        src_row.pack(anchor="w")
        tk.Label(src_row, text="层:", bg=C["panel"], fg=C["dim"], font=F(9)
                 ).pack(side="left")
        src_var = tk.StringVar(value="user" if edit is None else edit["source"])
        for val, lab in (("user", "个人"), ("repo", "仓库")):
            tk.Radiobutton(src_row, text=lab, value=val, variable=src_var,
                           bg=C["panel"], fg=C["text"], selectcolor=C["panel"],
                           activebackground=C["panel"], activeforeground=C["text"],
                           font=F(9)).pack(side="left", padx=(10, 0))
        msg = tk.Label(box, text="", bg=C["panel"], fg=C["yellow"], font=F(9))
        msg.pack(anchor="w", pady=(6, 0))
        if edit is not None:
            ent_name.insert(0, edit["name"])
            ent_name.configure(state="disabled")   # 名字=文件名, 编辑改名=另存, 先锁住
            try:
                with open(edit["path"], encoding="utf-8", errors="replace") as f:
                    meta, _, _ = skills_mod.parse_frontmatter(f.read())
                ent_desc.insert(0, (meta or {}).get("description", ""))
            except OSError:
                pass
            txt.insert("1.0", self._own_body(edit))

        def save():
            name = ent_name.get().strip()
            source = src_var.get()
            ok, err = skills_mod.write_skill(name, ent_desc.get().strip(),
                                             txt.get("1.0", "end").strip(), source)
            if not ok:
                msg.configure(text=err)
                return
            box.destroy()
            self._msg.configure(text="✓ 已保存 %s(%s层)" % (
                name, "个人" if source == "user" else "仓库"))
            self.refresh()

        row = tk.Frame(box, bg=C["panel"])
        row.pack(anchor="e", pady=(8, 0))
        mk_btn(row, "保存", save, "accent").pack(side="left", padx=4)
        mk_btn(row, "取消", box.destroy).pack(side="left", padx=4)
        box._ent_name, box._ent_desc, box._txt, box._msg, box._save = (
            ent_name, ent_desc, txt, msg, save)
        return box

    def _delete(self):
        if self.sel is None:
            self._msg.configure(text="先点选一张技能卡再删除")
            return
        s = self.sel
        if not messagebox.askyesno(
                "删除技能", "把「%s」(%s层)移入 .trash? 可找回."
                % (s["name"], "个人" if s["source"] == "user" else "仓库")):
            return
        ok, err = skills_mod.delete_skill(s["name"], s["source"])
        if not ok:
            self._msg.configure(text=err)
            return
        self.sel = None
        self._msg.configure(text="✓ 已移入 .trash: %s" % s["name"])
        self.refresh()
        self._render_viewer(None)


class MemoryLibPanel:
    """忆库(M9.1): 记忆卡两区管理页. 留档区=默认(所有会话可读); 遗忘区=拖进去的卡
    移出读取范围, 每周末自动清理(也可手动清). 卡片按住拖到另一区即换区;
    ✕=彻底删除(直接消失, 不进遗忘区不留底)."""

    def __init__(self, parent, on_change):
        self.parent = parent
        self.on_change = on_change       # 卡集变化 → 刷新各聊天窗卡列
        self.zcount = {}
        self.zones = {}
        self._drag = None
        self.checked = set()             # 合并勾选: 卡名集合(两区卡名唯一)
        self._build()
        self.refresh()

    def _build(self):
        head = tk.Frame(self.parent, bg=C["bg"])
        head.pack(fill="x", padx=30, pady=(26, 4))
        tk.Label(head, text="忆库", bg=C["bg"], fg=C["text"],
                 font=F(15, "bold")).pack(anchor="w")
        tk.Label(head, bg=C["bg"], fg=C["dim"], font=F(9), justify="left",
                 wraplength=660,
                 text="记忆卡两区: 留档区的卡所有会话可读(聊天窗点卡 / agent 的 memory 工具); "
                      "拖到遗忘区 = 移出读取, 每周末自动清理; ✕ = 彻底删除, 直接消失不进遗忘区; "
                      "勾选 ≥2 张点「合并勾选」= 内容并入目标卡, 源卡进遗忘区."
                 ).pack(anchor="w", pady=(4, 8))
        bar = tk.Frame(self.parent, bg=C["bg"])
        bar.pack(fill="x", padx=30, pady=(0, 6))
        mk_btn(bar, "合并勾选 →", self._merge_dlg, "accent").pack(side="left")
        self.chk_label = tk.Label(bar, text="", bg=C["bg"], fg=C["dim"], font=F(9))
        self.chk_label.pack(side="left", padx=(10, 0))
        body = tk.Frame(self.parent, bg=C["bg"])
        body.pack(fill="both", expand=True, padx=30, pady=(0, 24))
        for key, name, note in (("archive", "留档区", "默认 · 所有会话可读"),
                                ("forget", "遗忘区", "周末自动清理 · 拖回留档区可恢复")):
            col = tk.Frame(body, bg=C["bg"])
            col.pack(side="left", fill="both", expand=True,
                     padx=(0 if key == "archive" else 14, 0))
            zh = tk.Frame(col, bg=C["bg"])
            zh.pack(fill="x", pady=(0, 4))
            tk.Label(zh, text=name, bg=C["bg"], fg=C["text"],
                     font=F(12, "bold")).pack(side="left")
            self.zcount[key] = tk.Label(zh, text="0 张", bg=C["bg"], fg=C["dim"],
                                        font=F(9))
            self.zcount[key].pack(side="left", padx=(8, 0))
            tk.Label(zh, text=note, bg=C["bg"], fg=C["dim"], font=F(9)).pack(
                side="left", padx=(8, 0))
            if key == "forget":
                mk_btn(zh, "立即清理", self._purge_forget).pack(side="right")
            sf = ScrollFrame(col, bg=C["bg"])
            sf.pack(fill="both", expand=True)
            self.zones[key] = sf

    def refresh(self):
        live = set()
        for key in ("archive", "forget"):
            holder = self.zones[key].inner
            for w in holder.winfo_children():
                w.destroy()
            cards = mem_mod.list_cards(zone=key)
            self.zcount[key].configure(text="%d 张" % len(cards))
            live |= {c["title"] for c in cards}
            if not cards:
                tk.Label(holder, text=("（空）还没有记忆卡 —— 在聊天窗左列点＋新建, "
                                       "或让 agent 自己存" if key == "archive" else "（空）"),
                         bg=C["bg"], fg=C["dim"], font=F(9), justify="left",
                         wraplength=200).pack(anchor="w", pady=6)
                continue
            for c in cards:
                self._card(holder, key, c)
        self.checked &= live                  # 勾过的卡没了(被删/合并)自动出勾
        self._sync_merge_label()

    def _sync_merge_label(self):
        n = len(self.checked)
        self.chk_label.configure(
            fg=C["dim"],
            text=("已勾 %d 张 · 点「合并勾选」: 内容并入目标卡, 源卡移入遗忘区" % n
                  if n else "勾选 2 张以上可合并(勾选框在卡左侧): 内容并入目标卡, "
                            "源卡移入遗忘区"))

    def _toggle(self, title):
        if title in self.checked:
            self.checked.discard(title)
        else:
            self.checked.add(title)
        self._sync_merge_label()

    def _merge_dlg(self):
        """合并勾选卡: 弹框挑目标 → merge_cards(内容并入+源卡移入遗忘区) → 刷新.
        勾 <2 张只提示不弹框."""
        titles = sorted(self.checked)
        if len(titles) < 2:
            self.chk_label.configure(fg=C["yellow"],
                                     text="至少勾选 2 张卡才能合并(勾选框在卡左侧)")
            return None
        box = tk.Toplevel(self.parent)
        box.title("合并记忆卡")
        box.configure(bg=C["panel"], padx=16, pady=14)
        box.transient(self.parent)
        tk.Label(box, text="选哪张当目标卡? 其余 %d 张的内容会并入目标(各自带"
                           "「### 卡名」分隔头), 源卡移入遗忘区 —— 页面上看得见、"
                           "拖回留档区可恢复, 周末自动清理."
                 % (len(titles) - 1), bg=C["panel"], fg=C["text"], font=F(10),
                 justify="left", wraplength=380).pack(anchor="w", pady=(0, 8))
        target = tk.StringVar(value=titles[0])
        for t in titles:
            tk.Radiobutton(box, text=t[:20] + ("…" if len(t) > 20 else ""),
                           value=t, variable=target, bg=C["panel"], fg=C["text"],
                           selectcolor=C["panel"], activebackground=C["panel"],
                           activeforeground=C["text"], anchor="w", font=F(10)
                           ).pack(anchor="w")
        msg = tk.Label(box, text="", bg=C["panel"], fg=C["yellow"], font=F(9))
        msg.pack(anchor="w", pady=(6, 0))

        def do():
            t = target.get()
            ok, note = mem_mod.merge_cards(t, [x for x in titles if x != t])
            if not ok:
                msg.configure(text=note)
                return
            box.destroy()
            self.checked.clear()
            self.refresh()
            self.chk_label.configure(text="✓ %s" % note, fg=C["green"])
            if self.on_change is not None:      # 广播: 各聊天窗卡列同步
                try:
                    self.on_change()
                except Exception:
                    pass

        row = tk.Frame(box, bg=C["panel"])
        row.pack(anchor="e", pady=(10, 0))
        mk_btn(row, "合并", do, "accent").pack(side="left", padx=4)
        mk_btn(row, "取消", box.destroy).pack(side="left", padx=4)
        box._do, box._target = do, target
        return box

    def _card(self, holder, zone, c):
        title = c["title"]
        bg = "#ffffff" if zone == "archive" else C["panel2"]
        row = tk.Frame(holder, bg=bg, cursor="fleur")
        row.pack(fill="x", pady=3)
        var = tk.BooleanVar(value=title in self.checked)
        chk = tk.Checkbutton(row, variable=var, bg=bg, activebackground=bg,
                             highlightthickness=0, bd=0,
                             command=lambda t=title: self._toggle(t))
        chk.pack(side="left", padx=(6, 0))
        inner = tk.Frame(row, bg=bg, cursor="fleur")
        inner.pack(side="left", fill="x", expand=True, padx=(9, 4), pady=7)
        shown = title[:16] + ("…" if len(title) > 16 else "")
        tk.Label(inner, text=shown, bg=bg, fg=C["text"], font=F(10, "bold"),
                 anchor="w", justify="left", wraplength=180).pack(fill="x")
        tk.Label(inner, text="%s · %dB" % (mem_mod.fmt_mtime(c["mtime"]), c["size"]),
                 bg=bg, fg=C["dim"], font=F(8), anchor="w").pack(fill="x")
        if c.get("head"):
            tk.Label(inner, text=c["head"][:32], bg=bg, fg=C["dim"], font=F(8),
                     anchor="w", wraplength=180).pack(fill="x", pady=(2, 0))
        b = mk_btn(row, "✕", lambda z=zone, t=title: self._purge_card(z, t), "danger")
        b.configure(font=F(9, "bold"), padx=9, pady=2)
        b.pack(side="right", padx=(0, 8))
        for w in (row, inner) + tuple(inner.winfo_children()):
            w.bind("<Button-1>", lambda e, z=zone, t=title, r=row: self._press(z, t, e, r))

    # ---- 拖拽换区(pure tk: 按住 → 位移超阈值整张卡克隆跟手(原卡淡掉) →
    #      松手按坐标框判定落在哪区就挪哪区) ----
    def _press(self, zone, title, ev, row=None):
        d = {"zone": zone, "title": title, "x": ev.x_root, "y": ev.y_root,
             "ghost": None, "src": row, "saved": [], "off": (36, 8), "dim": (210, 44)}
        if row is not None:
            try:
                d["off"] = (ev.x_root - row.winfo_rootx(),
                            ev.y_root - row.winfo_rooty())   # 抓哪拖哪, 手感对齐
                d["dim"] = (row.winfo_width(), row.winfo_height())
            except Exception:
                d["src"] = None
        self._drag = d
        self.parent.bind_all("<B1-Motion>", self._motion)
        self.parent.bind_all("<ButtonRelease-1>", self._release)

    def _motion(self, ev):
        d = self._drag
        if d is None:
            return
        if d["ghost"] is None and (abs(ev.x_root - d["x"]) > 6
                                   or abs(ev.y_root - d["y"]) > 6):
            self._start_ghost(d)
        if d["ghost"] is not None:
            d["ghost"].place(in_=self.parent,
                             x=ev.x_root - self.parent.winfo_rootx() - d["off"][0],
                             y=ev.y_root - self.parent.winfo_rooty() - d["off"][1])

    def _start_ghost(self, d):
        """整张卡的克隆跟手(同尺寸/同内容/描边); 原卡淡掉表示'已被拿起来'."""
        src = d.get("src")
        if src is not None:
            bg = "#ffffff" if d["zone"] == "archive" else C["panel2"]
            g = tk.Frame(self.parent, bg=bg, highlightthickness=1,
                         highlightbackground=C["border"], cursor="fleur")
            inner = tk.Frame(g, bg=bg)
            inner.pack(fill="both", expand=True, padx=(9, 4), pady=7)
            c = next((x for x in mem_mod.list_cards(zone=d["zone"])
                      if x["title"] == d["title"]), None)
            if c:
                shown = c["title"][:16] + ("…" if len(c["title"]) > 16 else "")
                tk.Label(inner, text=shown, bg=bg, fg=C["text"], font=F(10, "bold"),
                         anchor="w", justify="left", wraplength=180).pack(fill="x")
                tk.Label(inner, text="%s · %dB" % (mem_mod.fmt_mtime(c["mtime"]),
                                                   c["size"]),
                         bg=bg, fg=C["dim"], font=F(8), anchor="w").pack(fill="x")
                if c.get("head"):
                    tk.Label(inner, text=c["head"][:32], bg=bg, fg=C["dim"], font=F(8),
                             anchor="w", wraplength=180).pack(fill="x", pady=(2, 0))
            g.configure(width=d["dim"][0], height=d["dim"][1])
            g.pack_propagate(False)
            self._set_dim(src, d)             # 原卡淡掉
        else:
            g = tk.Label(self.parent, text=" %s " % d["title"][:16],
                         bg=C["accent"], fg="#ffffff", font=F(9))
        d["ghost"] = g

    def _set_dim(self, widget, d):
        stack = [widget]
        while stack:
            x = stack.pop()
            try:
                fg = x.cget("foreground") if "foreground" in x.keys() else None
                d["saved"].append((x, x.cget("background"), fg))
                x.configure(background=C["panel2"])
                if fg is not None:
                    x.configure(foreground="#c8ccd4")
            except tk.TclError:
                pass
            stack.extend(x.winfo_children())

    def _undim(self, d):
        for x, bg, fg in d["saved"]:
            try:
                x.configure(background=bg)
                if fg is not None:
                    x.configure(foreground=fg)
            except tk.TclError:
                pass

    def _release(self, ev):
        d = self._drag
        self._drag = None
        self.parent.unbind_all("<B1-Motion>")
        self.parent.unbind_all("<ButtonRelease-1>")
        if d is None:
            return
        self._undim(d)
        if d["ghost"] is not None:
            d["ghost"].destroy()
            target = None                     # 坐标框命中(不用 winfo_containing:
            for key, sf in self.zones.items():  # 克隆卡正垫在指针底下会挡路)
                try:
                    zx, zy = sf.winfo_rootx(), sf.winfo_rooty()
                    if (zx <= ev.x_root <= zx + sf.winfo_width()
                            and zy <= ev.y_root <= zy + sf.winfo_height()):
                        target = key
                        break
                except tk.TclError:
                    pass
            if target and target != d["zone"]:
                mem_mod.move_zone(d["title"], d["zone"], target)
                self.refresh()
                self.on_change()

    def _purge_card(self, zone, title):
        if not self._confirm("彻底删除记忆卡",
                             "「%s」将从%s直接消失, 不可恢复 —— 不进遗忘区, "
                             "连覆写历史(.bak)一并清除。"
                             % (title, "留档区" if zone == "archive" else "遗忘区")):
            return
        mem_mod.delete_card(title, zone)      # 彻底删除: 直接消失, 不进遗忘区
        self.refresh()
        self.on_change()

    def _purge_forget(self):
        n = len(mem_mod.list_cards(zone="forget"))
        if not n:
            return
        if not self._confirm("清空遗忘区",
                             "遗忘区的 %d 张记忆卡将全部彻底删除, 不可恢复。" % n):
            return
        mem_mod.purge_forget()
        self.refresh()
        self.on_change()

    def _confirm(self, head, body_text):
        """两键确认(默认取消, 关窗=取消): 硬删不可恢复, 手一抖也得再点一下.
        不用 grab_set(同权限框的坑)."""
        box = tk.Toplevel(self.parent)
        box.title(head)
        box.configure(bg=C["panel"], padx=16, pady=14)
        box.transient(self.parent)
        result = {"v": False}
        try:
            box.update_idletasks()
            x = self.parent.winfo_rootx() + (self.parent.winfo_width() - box.winfo_width()) // 2
            y = self.parent.winfo_rooty() + (self.parent.winfo_height() - box.winfo_height()) // 2
            box.geometry("+%d+%d" % (x, y))
        except Exception:
            pass
        tk.Label(box, text=head, bg=C["panel"], fg=C["text"],
                 font=("default", 11, "bold")).pack(anchor="w")
        tk.Label(box, text=body_text, bg=C["panel"], fg=C["red"], font=F(9),
                 justify="left", wraplength=380).pack(anchor="w", pady=(8, 10))
        row = tk.Frame(box, bg=C["bg"])
        row.pack(anchor="e")

        def pick(v):
            result["v"] = v
            box.destroy()

        mk_btn(row, "取消", lambda: pick(False)).pack(side="left", padx=4)
        mk_btn(row, "删除", lambda: pick(True), "danger").pack(side="left", padx=4)
        box.protocol("WM_DELETE_WINDOW", lambda: pick(False))
        box.wait_window()
        return result["v"]


class SettingsPanel:
    """设置页(M11): 通用偏好, 点选即存(settings.json, 仓库外, 不动 providers.json).

    语音转文字的引擎/key 配置在「语音转文字」页 —— 那是功能页; 这里只放跨模块
    偏好, 以后新设置项往这里加节."""

    # 顺序=导航列顺序(会话/模型/忆库/组装厂/技能/账本, 底部组语音...) —— 与左栏所见一致
    START_PAGES = (("chat", "会话"), ("models", "模型"), ("memlib", "忆库"),
                   ("factory", "组装厂"), ("skills", "技能"), ("ledger", "账本"),
                   ("voice", "语音转文字"))
    ON_OFF = (("on", "开"), ("off", "关"))
    MEM_LEVELS = (("quiet", "保守"), ("standard", "标准"), ("eager", "积极"))
    MEM_OVERWRITE = (("ask", "先问"), ("keep", "不覆盖·另存"), ("auto", "直接覆盖"))
    CLOSE_ACTIONS = (("quit", "直接关闭"), ("tray", "后台待机(托盘)"))   # M33

    def __init__(self, parent):
        self.parent = parent
        self._build()

    # ---- 布局(章节线同 ModelPanel._sec) ----
    def _sec(self, text):
        bar = tk.Frame(self.parent, bg=C["bg"])
        bar.pack(fill="x", padx=30, pady=(16, 4))
        tk.Label(bar, text=text, bg=C["bg"], fg=C["text"],
                 font=F(11, "bold")).pack(side="left")
        tk.Frame(bar, bg=C["border"], height=1
                 ).pack(fill="x", side="bottom", pady=(7, 0))

    def _pills(self, row, options, cur, on_pick):
        """单选 pills: 选中=蓝底白字. 点选即时回调(即存)."""
        btns = {}

        def pick(k):
            self._style(btns, k)
            on_pick(k)

        for i, (key, label) in enumerate(options):
            b = FlatBtn(row, text=label, command=lambda k=key: pick(k),
                          relief="flat", borderwidth=0, highlightthickness=0,
                          font=F(10), padx=14, pady=4, cursor="hand2")
            b.pack(side="left", padx=(0 if i == 0 else 6, 0))
            btns[key] = b
        self._style(btns, cur)
        return btns

    @staticmethod
    def _style(btns, cur):
        for key, b in btns.items():
            on = key == cur
            b.configure(bg=C["accent"] if on else C["panel2"],
                        fg="#ffffff" if on else C["text"],
                        activebackground=C["accent2"] if on else "#e4e7ec",
                        activeforeground="#ffffff" if on else C["text"])

    def _build(self):
        head = tk.Frame(self.parent, bg=C["bg"])
        head.pack(fill="x", padx=30, pady=(26, 4))
        tk.Label(head, text="设置", bg=C["bg"], fg=C["text"],
                 font=F(15, "bold")).pack(anchor="w")
        tk.Label(head, bg=C["bg"], fg=C["dim"], font=F(9), justify="left",
                 text="所有配置保存在本机 ~/.agent-term/(仓库外, 不进 trace); "
                      "API key 只进 keys.json. 点选即存, 不用另点保存."
                 ).pack(anchor="w", pady=(4, 8))
        s = provider_mod.load_settings()

        self._sec("启动")
        card = tk.Frame(self.parent, bg=C["asstbg"])
        card.pack(fill="x", padx=30, pady=4)
        row = tk.Frame(card, bg=C["asstbg"])
        row.pack(fill="x", padx=14, pady=10)
        tk.Label(row, text="默认启动页", bg=C["asstbg"], fg=C["text"],
                 font=F(10)).pack(side="left")
        cur = (s.get("ui") or {}).get("start_page") or "chat"
        self._pills(row, self.START_PAGES, cur, self._set_start_page)
        tk.Label(row, text="下次启动进哪页(--page 参数优先)", bg=C["asstbg"],
                 fg=C["dim"], font=F(9)).pack(side="left", padx=(12, 0))

        # M33 关闭行为: 直接退出 / 后台待机(托盘, 仅 Windows)
        self._sec("关闭")
        card = tk.Frame(self.parent, bg=C["asstbg"])
        card.pack(fill="x", padx=30, pady=4)
        row = tk.Frame(card, bg=C["asstbg"])
        row.pack(fill="x", padx=14, pady=10)
        tk.Label(row, text="点主窗关闭键时", bg=C["asstbg"], fg=C["text"],
                 font=F(10)).pack(side="left")
        cur = (s.get("ui") or {}).get("close_action") or "quit"
        opts = self.CLOSE_ACTIONS if sys.platform == "win32" \
            else (("quit", "直接关闭"),)
        self._pills(row, opts, cur, self._set_close_action)
        note = ("窗口全藏进系统托盘(左键还原/右键菜单), 定时任务照常跑"
                if sys.platform == "win32" else "后台待机仅 Windows, 本平台恒为直接关闭")
        tk.Label(row, text=note, bg=C["asstbg"], fg=C["dim"],
                 font=F(9)).pack(side="left", padx=(12, 0))

        self._sec("记忆")
        card = tk.Frame(self.parent, bg=C["asstbg"])
        card.pack(fill="x", padx=30, pady=4)
        row = tk.Frame(card, bg=C["asstbg"])
        row.pack(fill="x", padx=14, pady=10)
        tk.Label(row, text="新聊天窗口轮末自动记忆", bg=C["asstbg"],
                 fg=C["text"], font=F(10)).pack(side="left")
        am = (s.get("chat") or {}).get("auto_memory", True)
        self._pills(row, self.ON_OFF, "on" if am else "off", self._set_auto_memory)
        tk.Label(row, text="关=新开的窗不做轮末记忆整理(已开窗不变; M9.3)",
                 bg=C["asstbg"], fg=C["dim"], font=F(9)).pack(side="left", padx=(12, 0))
        row2 = tk.Frame(card, bg=C["asstbg"])
        row2.pack(fill="x", padx=14, pady=(0, 10))
        tk.Label(row2, text="轮末记忆的激进度", bg=C["asstbg"], fg=C["text"],
                 font=F(10)).pack(side="left")
        lv = (s.get("chat") or {}).get("memory_digest", "standard")
        self._pills(row2, self.MEM_LEVELS, lv, self._set_memory_digest)
        tk.Label(row2, text="生成记忆卡的\"阈值\": 保守=只记长期事实; 积极=任务成果/"
                            "流程/进展也记(卡更多); 改后下一轮起对所有窗生效",
                 bg=C["asstbg"], fg=C["dim"], font=F(9),
                 wraplength=420, justify="left").pack(side="left", padx=(12, 0))
        row3 = tk.Frame(card, bg=C["asstbg"])
        row3.pack(fill="x", padx=14, pady=(0, 10))
        tk.Label(row3, text="同名覆盖策略", bg=C["asstbg"], fg=C["text"],
                 font=F(10)).pack(side="left")
        ow = (s.get("chat") or {}).get("memory_overwrite", "ask")
        self._pills(row3, self.MEM_OVERWRITE, ow, self._set_memory_overwrite)
        tk.Label(row3, text="先问=覆盖前弹卡确认(默认); 不覆盖·另存=同名一律存成"
                            "「X（更新）」; 覆盖永远留底, 聊天流可一键撤回",
                 bg=C["asstbg"], fg=C["dim"], font=F(9),
                 wraplength=420, justify="left").pack(side="left", padx=(12, 0))

        self._sec("对话")
        card = tk.Frame(self.parent, bg=C["asstbg"])
        card.pack(fill="x", padx=30, pady=4)
        row = tk.Frame(card, bg=C["asstbg"])
        row.pack(fill="x", padx=14, pady=10)
        tk.Label(row, text="长任务自动继续", bg=C["asstbg"], fg=C["text"],
                 font=F(10)).pack(side="left")
        ac = (s.get("chat") or {}).get("auto_continue", True)
        self._pills(row, self.ON_OFF, "on" if ac else "off", self._set_auto_continue)
        tk.Label(row, text="模型收尾明确问\"要不要继续/接着做\"时自动替你回\"继续\""
                           "(≤3 连, 你亲手发一句话即归零); 问\"继续做什么/哪个\"或"
                           "已完成后的收尾帮忙问题不自动; 关=每步都停下来等你",
                 bg=C["asstbg"], fg=C["dim"], font=F(9),
                 wraplength=430, justify="left").pack(side="left", padx=(12, 0))

        self._sec("分身(子代理)")
        card = tk.Frame(self.parent, bg=C["asstbg"])
        card.pack(fill="x", padx=30, pady=4)
        row = tk.Frame(card, bg=C["asstbg"])
        row.pack(fill="x", padx=14, pady=10)
        tk.Label(row, text="分身是否允许用非当前对话模型", bg=C["asstbg"],
                 fg=C["text"], font=F(10)).pack(side="left")
        so = (s.get("chat") or {}).get("sub_allow_other", False)
        self._pills(row, self.ON_OFF, "on" if so else "off", self._set_sub_allow)
        tk.Label(row, text="开 = agent 派分身时可按任务自己挑更划算的型号(从「可调用 "
                           "agent」清单; 一条消息里多个分身可各用各的); 关 = 分身恒用"
                           "当前对话模型, 点名换模型会被拒; 改后下一个 spawn 生效",
                 bg=C["asstbg"], fg=C["dim"], font=F(9),
                 wraplength=430, justify="left").pack(side="left", padx=(12, 0))

        # ---- 权限(M23): 跨会话 allow/deny 规则(对齐 CC 权限清单) ----
        self._sec("权限")
        tk.Label(self.parent, text=(
            "跨会话的工具放行/拒绝规则, 对已开聊天窗即时生效. 规则形态: 工具名 或 "
            "工具名:参数通配 —— 如 bash:git status*(只放行 git status 开头) / web_fetch"
            "(整个工具) / read:*secret*(按参数拒). 拒绝压过允许; 客制化/流水线真跑/批跑"
            "不吃这些规则(保各自防线与实验口径)."),
            bg=C["bg"], fg=C["dim"], font=F(9), wraplength=620,
            justify="left").pack(anchor="w", padx=30, pady=(2, 4))
        prow = tk.Frame(self.parent, bg=C["bg"])
        prow.pack(anchor="w", padx=30, pady=2)
        self._perm_side = "allow"
        self._perm_side_btns = {}
        for key, lab in (("allow", "允许"), ("deny", "拒绝")):
            b = mk_btn(prow, lab, lambda k=key: self._pick_perm_side(k))
            b.pack(side="left", padx=(0, 6))
            self._perm_side_btns[key] = b
        self._perm_ent = tk.Entry(prow, width=40, font=(MONO, 10),
                                  bg="#ffffff", fg=C["text"], relief="flat",
                                  highlightthickness=1,
                                  highlightbackground=C["border"],
                                  highlightcolor=C["accent"])
        self._perm_ent.pack(side="left", padx=(4, 0), ipady=3)
        mk_btn(prow, "添加", self._perm_add).pack(side="left", padx=6)
        self._perm_rows = tk.Frame(self.parent, bg=C["bg"])
        self._perm_rows.pack(anchor="w", padx=30, pady=(4, 0))
        self._perm_refresh()

        # ---- 定时任务(M27): 列条目 + 删除(建走 agent 的 schedule 工具/设置页) ----
        self._sec("定时任务")
        tk.Label(self.parent, text=(
            "到点把预设的话发进默认聊天窗(提醒/例行扫描). 只在面板开着时触发; "
            "cron=分 时 日 月 周. 让 agent \"每天九点半提醒我…\"即可代建(schedule 工具)."),
            bg=C["bg"], fg=C["dim"], font=F(9), wraplength=620,
            justify="left").pack(anchor="w", padx=30, pady=(2, 4))
        self._sched_rows = tk.Frame(self.parent, bg=C["bg"])
        self._sched_rows.pack(anchor="w", padx=30, pady=(4, 0))
        self._sched_refresh()

        self._msg = tk.Label(self.parent, text="", bg=C["bg"], fg=C["green"],
                             font=F(9), justify="left")
        self._msg.pack(anchor="w", padx=30, pady=(10, 0))

    # ---- 即存 ----
    def _set_start_page(self, key):
        s = provider_mod.load_settings()
        s.setdefault("ui", {})["start_page"] = key
        provider_mod.save_settings(s)
        name = dict(self.START_PAGES).get(key, key)
        self._msg.configure(text="✓ 默认启动页: %s —— 下次启动生效" % name)

    def _set_close_action(self, key):
        """M33: 关闭主窗的行为(quit=直接退出 / tray=藏托盘后台待机)."""
        s = provider_mod.load_settings()
        s.setdefault("ui", {})["close_action"] = key
        provider_mod.save_settings(s)
        name = dict(self.CLOSE_ACTIONS).get(key, key)
        self._msg.configure(text="✓ 关闭行为: %s —— 即时生效(下次点关闭键走新值)"
                            % name)

    def _set_auto_memory(self, on_off):
        s = provider_mod.load_settings()
        s.setdefault("chat", {})["auto_memory"] = (on_off == "on")
        provider_mod.save_settings(s)
        self._msg.configure(text="✓ 新窗口轮末自动记忆: %s —— 新开的聊天窗生效"
                             % ("开" if on_off == "on" else "关"))

    def _set_auto_continue(self, on_off):
        s = provider_mod.load_settings()
        s.setdefault("chat", {})["auto_continue"] = (on_off == "on")
        provider_mod.save_settings(s)
        self._msg.configure(text="✓ 长任务自动继续: %s —— 下一个收工的轮起生效"
                             % ("开" if on_off == "on" else "关"))

    def _set_memory_digest(self, key):
        s = provider_mod.load_settings()
        s.setdefault("chat", {})["memory_digest"] = key
        provider_mod.save_settings(s)
        name = dict(self.MEM_LEVELS).get(key, key)
        self._msg.configure(text="✓ 轮末记忆激进度: %s —— 下一轮起对所有聊天窗生效" % name)

    def _set_memory_overwrite(self, key):
        s = provider_mod.load_settings()
        s.setdefault("chat", {})["memory_overwrite"] = key
        provider_mod.save_settings(s)
        name = dict(self.MEM_OVERWRITE).get(key, key)
        self._msg.configure(text="✓ 同名覆盖策略: %s —— 下一轮起对所有聊天窗生效" % name)

    # ---- 分身开关(M14: 是否允许 spawn 用非当前对话模型; 默认关) ----
    def _set_sub_allow(self, on_off):
        s = provider_mod.load_settings()
        s.setdefault("chat", {})["sub_allow_other"] = (on_off == "on")
        provider_mod.save_settings(s)
        self._msg.configure(text="✓ 分身允许用非当前模型: %s —— 下一个 spawn 起生效"
                             % ("开(agent 可自己挑)" if on_off == "on" else "关"))

    # ---- 权限规则(M23): settings.json perm 节; Perms 按 mtime 热刷新即时生效 ----
    def _pick_perm_side(self, key):
        self._perm_side = key
        for k, b in self._perm_side_btns.items():
            if k == key:
                b.configure(bg=C["accent"], fg="#ffffff",
                            activebackground=C["accent2"],
                            activeforeground="#ffffff")
            else:
                b.configure(bg=C["toggle_off"], fg=C["toggle_off_fg"],
                            activebackground="#e4e7ec",
                            activeforeground=C["toggle_off_fg"])

    def _perm_add(self):
        rule = self._perm_ent.get().strip()
        if not rule:
            self._msg.configure(text="✗ 规则不能为空 —— 形态如 bash:git status* 或 web_fetch")
            return
        s = provider_mod.load_settings()
        s.setdefault("perm", {}).setdefault(self._perm_side, []).append(rule)
        provider_mod.save_settings(s)
        self._perm_ent.delete(0, "end")
        self._perm_refresh()
        self._msg.configure(text="✓ 已加%s规则: %s —— 对所有已开聊天窗即时生效"
                            % ("允许" if self._perm_side == "allow" else "拒绝", rule))

    def _perm_del(self, side, rule):
        s = provider_mod.load_settings()
        node = s.get("perm") or {}
        node[side] = [x for x in (node.get(side) or []) if x != rule]
        s["perm"] = node
        provider_mod.save_settings(s)
        self._perm_refresh()
        self._msg.configure(text="✓ 已删%s规则: %s"
                            % ("允许" if side == "allow" else "拒绝", rule))

    def _perm_refresh(self):
        for w in self._perm_rows.winfo_children():
            w.destroy()
        node = provider_mod.load_settings().get("perm") or {}
        color = {"allow": C["green"], "deny": C["red"]}
        lab = {"allow": "允许", "deny": "拒绝"}
        n = 0
        for side in ("allow", "deny"):
            for rule in node.get(side) or []:
                r = tk.Frame(self._perm_rows, bg=C["bg"])
                r.pack(fill="x", pady=1)
                tk.Label(r, text="● %s" % lab[side], bg=C["bg"], fg=color[side],
                         font=F(9), width=5, anchor="w").pack(side="left")
                tk.Label(r, text=rule, bg=C["bg"], fg=C["text"],
                         font=(MONO, 10)).pack(side="left")
                mk_btn(r, "✕", lambda s_=side, r_=rule: self._perm_del(s_, r_)).pack(
                    side="left", padx=6)
                n += 1
        if not n:
            tk.Label(self._perm_rows,
                     text="暂无规则 —— 默认口径: 只读工具放行, 写/执行弹框问人",
                     bg=C["bg"], fg=C["dim"], font=F(9)).pack(anchor="w")

    # ---- 定时任务(M27): 条目列表 + 删除 ----
    def _sched_refresh(self):
        import sched as sched_mod
        for w in self._sched_rows.winfo_children():
            w.destroy()
        entries = sched_mod.list_entries()
        if not entries:
            tk.Label(self._sched_rows, text="暂无定时任务",
                     bg=C["bg"], fg=C["dim"], font=F(9)).pack(anchor="w")
            return
        for e in entries:
            nf = sched_mod.next_fire(e["cron"])
            r = tk.Frame(self._sched_rows, bg=C["bg"])
            r.pack(fill="x", pady=1)
            tk.Label(r, text="⏰ %s" % (e.get("label") or e["id"]),
                     bg=C["bg"], fg=C["text"], font=F(9), width=16,
                     anchor="w").pack(side="left")
            tk.Label(r, text="%s cron=%s%s"
                     % ("循环" if e.get("recurring", True) else "一次", e["cron"],
                        (" 下次 %s" % nf.strftime("%m-%d %H:%M") if nf else " 无命中")),
                     bg=C["bg"], fg=C["dim"], font=(MONO, 9)).pack(side="left")
            mk_btn(r, "✕", lambda i_=e["id"]: self._sched_del(i_)).pack(
                side="left", padx=6)

    def _sched_del(self, tid):
        import sched as sched_mod
        sched_mod.delete(tid)
        self._sched_refresh()
        self._msg.configure(text="✓ 已删定时任务 %s" % tid)


class VoicePanel:
    """语音转文字页(M11): 引擎配置 + 独立转写台. 聊天窗的 🎤 也吃这里的配置.

    引擎三选: 系统语音输入(Win+H, 免 key, 字直接打进聚焦输入框) / 智谱 glm-asr /
    自定义(OpenAI 兼容 /audio/transcriptions, whisper 类中转站通用).
    key 只进本地 key 库(语音专用槽, 留空=智谱域名时用「模型」页导入的智谱 key)."""

    ENGINES = (("system", "系统语音输入"), ("zhipu", "智谱 glm-asr"),
               ("custom", "自定义接口"))
    BASE_HINTS = {"zhipu": "Base URL, 如 https://open.bigmodel.cn/api/paas/v4",
                  "custom": "Base URL, 如 https://api.siliconflow.cn/v1"}

    def __init__(self, parent):
        self.parent = parent
        self.q = queue.Queue()        # 后台线程(录音/转写) → UI, 同一条铁律
        self._rec = None              # 转写台的 MicRecorder
        self._t0 = 0.0
        self._api_rows = []           # api 表单三行(接口地址/型号/key), 引擎切换整组显隐
        self._build()
        parent.after(200, self._drain)

    # ---- 布局 ----
    def _sec(self, text):
        bar = tk.Frame(self.parent, bg=C["bg"])
        bar.pack(fill="x", padx=30, pady=(16, 4))
        tk.Label(bar, text=text, bg=C["bg"], fg=C["text"],
                 font=F(11, "bold")).pack(side="left")
        tk.Frame(bar, bg=C["border"], height=1
                 ).pack(fill="x", side="bottom", pady=(7, 0))

    def _hint(self, ent, hint):
        ent.insert(0, hint)
        ent._hint = hint
        ent.configure(fg=C["dim"])
        ent.bind("<FocusIn>", lambda e: self._clear_hint(e.widget))

    def _clear_hint(self, ent):
        if getattr(ent, "_hint", "") and ent.get() == ent._hint:
            ent.delete(0, "end")
            ent.configure(fg=C["text"])

    def _val(self, ent):
        v = ent.get().strip()
        return "" if v == getattr(ent, "_hint", "") else v

    def _build(self):
        import voice as v
        cfg = v.load_voice_cfg()
        head = tk.Frame(self.parent, bg=C["bg"])
        head.pack(fill="x", padx=30, pady=(26, 4))
        tk.Label(head, text="语音转文字", bg=C["bg"], fg=C["text"],
                 font=F(15, "bold")).pack(anchor="w")
        tk.Label(head, bg=C["bg"], fg=C["dim"], font=F(9), justify="left",
                 wraplength=660,
                 text="这里配置的引擎同时服务聊天窗的 🎤 和下方转写台. "
                      "系统语音输入免 key(Windows 自带, 说话字直接打进聚焦的输入框); "
                      "接口引擎走 OpenAI 兼容 /audio/transcriptions."
                 ).pack(anchor="w", pady=(4, 8))

        # ---- 引擎 ----
        self._sec("引擎")
        card = tk.Frame(self.parent, bg=C["asstbg"])
        card.pack(fill="x", padx=30, pady=4)
        r1 = tk.Frame(card, bg=C["asstbg"])
        r1.pack(fill="x", padx=14, pady=(10, 2))
        tk.Label(r1, text="引擎", bg=C["asstbg"], fg=C["dim"],
                 font=F(9)).pack(side="left")
        self._eng_btns = {}
        for i, (key, label) in enumerate(self.ENGINES):
            b = FlatBtn(r1, text=label, command=lambda k=key: self._sel_engine(k),
                          relief="flat", borderwidth=0, highlightthickness=0,
                          font=F(10), padx=12, pady=4, cursor="hand2")
            b.pack(side="left", padx=(8 if i else 0, 0))
            self._eng_btns[key] = b
        # api 系的连接表单: 三行带字段名(标签定宽 → 输入框左缘对齐)
        r15 = self._api_row(card, "接口地址")
        self.ent_base = self._mk_ent(r15, 40)
        self._hint(self.ent_base, self.BASE_HINTS["zhipu"])
        r16 = self._api_row(card, "型号")
        self.ent_model = self._mk_ent(r16, 24)
        self._hint(self.ent_model, "型号, 如 glm-asr / whisper-1")
        r17 = self._api_row(card, "API key")
        self.ent_key = self._mk_ent(r17, 32, secret=True)
        self._hint(self.ent_key, "留空 = 语音槽不用, 智谱域名自动用「模型」页导入的智谱 key")
        # 「聊天窗识别后」开关已撤(语音页不做这个功能); 已存配置直通, 聊天窗🎤 照旧吃它
        self._auto_send = bool(cfg.get("auto_send"))
        self.eng_note = tk.Label(card, text="", bg=C["asstbg"], fg=C["dim"],
                                 font=F(9), justify="left", wraplength=560)
        self.eng_note.pack(anchor="w", fill="x", padx=14, pady=(2, 0))
        r2 = tk.Frame(card, bg=C["asstbg"])
        r2.pack(fill="x", padx=14, pady=(6, 10))
        mk_btn(r2, "保存引擎配置", self._save_cfg, "accent").pack(side="left")
        mk_btn(r2, "测试(录3秒→转写)", self._test_engine).pack(side="left", padx=(8, 0))
        self.cfg_msg = tk.Label(r2, text="", bg=C["asstbg"], fg=C["dim"],
                                font=F(9), wraplength=420, justify="left")
        self.cfg_msg.pack(side="left", padx=(10, 0))
        # 按已存配置点亮引擎并预填表单
        eng = "system" if cfg.get("engine") == "system" else (
            "zhipu" if v.ZHIPU_ASR_BASE == (cfg.get("base_url") or "") else "custom")
        self._sel_engine(eng, prefill=cfg)

        # ---- 转写台 ----
        self._sec("转写台")
        card = tk.Frame(self.parent, bg=C["asstbg"])
        card.pack(fill="x", padx=30, pady=4)
        r3 = tk.Frame(card, bg=C["asstbg"])
        r3.pack(fill="x", padx=14, pady=(10, 2))
        self.btn_rec = mk_btn(r3, "🎤 开始录音", self.on_rec, "accent")
        self.btn_rec.configure(font=F(11, "bold"), padx=24, pady=8)
        self.btn_rec.pack(side="left")
        self.rec_stat = tk.Label(r3, text="", bg=C["asstbg"], fg=C["dim"],
                                 font=F(9))
        self.rec_stat.pack(side="left", padx=(12, 0))
        self.pad = tk.Text(card, bg=C["input"], fg=C["text"], wrap="word",
                           relief="flat", font=F(11), padx=12, pady=10, height=9,
                           insertbackground=C["text"], highlightthickness=1,
                           highlightbackground=C["border"],
                           highlightcolor=C["accent"])
        self.pad.pack(fill="x", padx=14, pady=(6, 4))
        self.pad.bind("<KeyRelease>", lambda e: self._count())
        r4 = tk.Frame(card, bg=C["asstbg"])
        r4.pack(fill="x", padx=14, pady=(0, 10))
        self.pad_cnt = tk.Label(r4, text="0 字", bg=C["asstbg"], fg=C["dim"],
                                font=F(9))
        self.pad_cnt.pack(side="left")
        mk_btn(r4, "复制", self._copy_pad).pack(side="left", padx=(10, 0))
        mk_btn(r4, "清空", self._clear_pad, "danger").pack(side="left", padx=(5, 0))
        tk.Label(r4, text="系统语音输入引擎: 点上方按钮唤起, 说话的字直接进这个文本框",
                 bg=C["asstbg"], fg=C["dim"], font=F(9)).pack(side="left", padx=(12, 0))

    def _api_row(self, card, label):
        """api 表单行: 字段名标签 + 行(行登记进 _api_rows, 引擎切换整组显隐)."""
        row = tk.Frame(card, bg=C["asstbg"])
        row.pack(fill="x", padx=14, pady=(4, 0))
        tk.Label(row, text=label, bg=C["asstbg"], fg=C["text"], font=F(10),
                 width=7, anchor="w").pack(side="left")
        self._api_rows.append(row)
        return row

    def _mk_ent(self, row, width, secret=False):
        ent = tk.Entry(row, show="•" if secret else None, bg=C["input"],
                       fg=C["text"], insertbackground=C["text"], relief="flat",
                       font=(MONO, 10), width=width, highlightthickness=1,
                       highlightbackground=C["border"], highlightcolor=C["accent"])
        ent.pack(side="left", fill="x", expand=True, ipady=4)   # 不 pack = 整行空框(旧 bug)
        return ent

    # ---- 引擎选择/保存/测试 ----
    def _sel_engine(self, eng, prefill=None):
        self._eng = eng
        for key, b in self._eng_btns.items():
            on = key == eng
            b.configure(bg=C["accent"] if on else C["input"],
                        fg="#ffffff" if on else C["text"],
                        activebackground=C["accent2"] if on else "#e4e7ec",
                        activeforeground="#ffffff" if on else C["text"])
        if eng == "system":
            for row in self._api_rows:
                row.pack_forget()
            self.eng_note.configure(
                text="免 key 免配置: 唤起 Windows 语音输入(Win+H), 听到的字直接打进"
                     "聚焦的输入框 —— 需 Win11 语音输入(部分老系统/个别应用不适用, "
                     "不灵就换接口引擎).")
        else:
            # 表单行回位(before=说明行): 裸 pack 会掉到按钮行下面
            for row in self._api_rows:
                row.pack(fill="x", padx=14, pady=(4, 0), before=self.eng_note)
            if prefill is not None:
                for ent, key in ((self.ent_base, "base_url"),
                                 (self.ent_model, "model")):
                    self._clear_hint(ent)
                    ent.delete(0, "end")
                    val = prefill.get(key) or ""
                    ent.insert(0, val)
                    ent.configure(fg=C["text"])
                    if not val:
                        self._hint(ent, ent._hint)   # 空值回占位
            if eng == "zhipu" and not self._val(self.ent_base):
                self._clear_hint(self.ent_base)
                self.ent_base.insert(0, voice_mod.ZHIPU_ASR_BASE)
                self.ent_base.configure(fg=C["text"])
                if not self._val(self.ent_model):
                    self._clear_hint(self.ent_model)
                    self.ent_model.insert(0, voice_mod.ZHIPU_ASR_MODEL)
                    self.ent_model.configure(fg=C["text"])
            self._set_hint_if_empty(self.ent_base, self.BASE_HINTS[eng])
            self.eng_note.configure(
                text=("智谱语音识别, 与「模型」页 glm 家同一端点; key 留空 = 自动用"
                      "已导入的智谱 key(环境变量优先)." if eng == "zhipu" else
                      "OpenAI 兼容 /audio/transcriptions —— whisper 类中转站通用, "
                      "base_url 填到 /v1 这一级."))

    def _set_hint_if_empty(self, ent, hint):
        """引擎切了但输入框还是占位态 → 换成该引擎的示例占位(有真值就不动)."""
        if not self._val(ent):
            self._clear_hint(ent)
            self._hint(ent, hint)

    def _cfg_from_form(self):
        engine = "system" if self._eng == "system" else "api"
        return {"engine": engine,
                "base_url": self._val(self.ent_base) or voice_mod.ZHIPU_ASR_BASE,
                "model": self._val(self.ent_model) or voice_mod.ZHIPU_ASR_MODEL,
                "auto_send": self._auto_send}

    def _save_cfg(self):
        cfg = self._cfg_from_form()
        voice_mod.save_voice_cfg(cfg)
        key = self._val(self.ent_key)
        if key:
            provider_mod.save_key(voice_mod.VOICE_KEY, key)
        else:
            provider_mod.delete_key(voice_mod.VOICE_KEY)   # 空语音槽=回落智谱key
        self.cfg_msg.configure(fg=C["green"],
                               text="✓ 已保存(聊天窗 🎤 与转写台即刻生效)")

    def _test_engine(self):
        if self._eng == "system":
            self.pad.focus_set()
            voice_mod.launch_system_voice(self.pad)
            self.cfg_msg.configure(fg=C["dim"],
                                   text="已唤起系统语音输入 —— 对着麦说话, 字会进下方文本框")
            return
        cfg = self._cfg_from_form()
        if not voice_mod.cfg_ready(cfg):
            self.cfg_msg.configure(fg=C["yellow"], text="引擎没配全(base_url/型号/key)")
            return
        self.cfg_msg.configure(fg=C["dim"], text="录音 3 秒…请说话")
        self._start_rec(3, cfg, "test")

    # ---- 转写台录音(点击开始/再点结束; api 引擎才走我们的录音) ----
    def on_rec(self):
        if self._eng == "system":
            self.pad.focus_set()
            voice_mod.launch_system_voice(self.pad)
            self.rec_stat.configure(text="系统语音输入聆听中(Win+H)…")
            return
        if self._rec is not None and self._rec.running:
            wav = self._rec.stop()
            if wav is not None:
                self._transcribe(wav, self._rec_cfg, "pad")
            return
        cfg = self._cfg_from_form()
        if not voice_mod.cfg_ready(cfg):
            self.rec_stat.configure(text="引擎没配全 —— 先在上面选引擎/存 key")
            return
        self._start_rec(60, cfg, "pad")

    def _start_rec(self, max_secs, cfg, target):
        try:
            self._rec = voice_mod.MicRecorder(
                max_secs=max_secs,
                on_done=lambda w, c=cfg, t=target: self.q.put(
                    {"kind": "asr_auto", "wav": w, "cfg": c, "target": t}))
            self._rec_cfg = cfg
            self._rec.start()
        except voice_mod.VoiceError as ex:
            self.rec_stat.configure(text=str(ex))
            self._rec = None
            return
        self._t0 = time.time()
        self._rec_target = target
        self.btn_rec.configure(text="■ 结束录音", bg=C["red"], fg="#ffffff",
                               activebackground="#b91c1c",
                               activeforeground="#ffffff")

    def _transcribe(self, wav, cfg, target):
        """转写线程(后台): 结果走队列回 UI, 绝不碰控件."""

        def run():
            try:
                text = voice_mod.transcribe(wav, cfg)
                self.q.put({"kind": "asr", "text": text, "target": target})
            except Exception as ex:
                self.q.put({"kind": "asr_err", "err": str(ex)})

        threading.Thread(target=run, daemon=True).start()

    # ---- UI 线程 ----
    def _drain(self):
        try:
            if not self.parent.winfo_exists():
                return                  # 页已销毁: 停表, 不留僵尸定时器
        except tk.TclError:
            return
        try:
            while True:
                msg = self.q.get_nowait()
                if msg.get("kind") == "asr":
                    text = msg.get("text") or ""
                    if msg.get("target") == "test":
                        self.cfg_msg.configure(fg=C["green"],
                                               text="✓ 识别: %s" % text[:60])
                    else:
                        self.pad.insert("end", ("\n" if self.pad.index("end-1c")
                                                != "1.0" else "") + text)
                        self.pad.see("end")
                        self._count()
                        self.rec_stat.configure(text="")
                    self._rec_idle()
                elif msg.get("kind") == "asr_err":
                    self.rec_stat.configure(text="✗ %s" % msg.get("err"))
                    self.cfg_msg.configure(fg=C["red"], text="✗ %s" % msg.get("err"))
                    self._rec_idle()
                elif msg.get("kind") == "asr_auto":     # 到点自动收工(cap)
                    self._transcribe(msg["wav"], msg["cfg"], msg.get("target"))
                    self.rec_stat.configure(text="转写中…")
        except queue.Empty:
            pass
        if self._rec is not None and self._rec.running:
            secs = int(time.time() - self._t0)
            self.rec_stat.configure(text="● 录音中 %d:%02d(到 %d 秒自动截断)"
                                    % (secs // 60, secs % 60, self._rec.max_secs))
        self.parent.after(200, self._drain)

    def _rec_idle(self):
        self.btn_rec.configure(text="🎤 开始录音", bg=C["accent"], fg="#ffffff",
                               activebackground=C["accent2"],
                               activeforeground="#ffffff")

    def _count(self):
        n = len(self.pad.get("1.0", "end").strip())
        self.pad_cnt.configure(text="%d 字" % n)

    def _copy_pad(self):
        text = self.pad.get("1.0", "end").rstrip("\n")
        if not text:
            return
        self.parent.clipboard_clear()
        self.parent.clipboard_append(text)
        self.rec_stat.configure(text="已复制 %d 字" % len(text))

    def _clear_pad(self):
        self.pad.delete("1.0", "end")
        self._count()


# 客制化 agent 的专属约束块(M12b): AgentApp(sysprompt_extra=...) 追加在系统提示词
# 最末(近因最强) = 行为层防线; 结构层 = write/edit 硬拒 + 收工 check_protected
# 自动还原(不靠模型听话); 兜底层 = 版本闭环 + python version.py 命令行逃生口.
# M24 计划模式: 开/关时注入的系统注记(短, 行为细则在 plan_submit 工具描述+BASE_RULES)
PLAN_SP = ("【计划模式】用户已开启计划模式: 先用只读工具调研(read/grep/glob/web_fetch 等), "
           "产出完整计划(目标/步骤/涉及文件/风险), 然后调 plan_submit 提交等审批. "
           "批准之前写/执行类工具都会被拒(设计如此), 不要反复尝试.")
PLAN_SP_OFF = "【计划模式】用户关闭了计划模式, 恢复正常工具口径."

CUSTOM_SP = (
    "【客制化模式】用户让你修改 agent-term 这个软件自身的代码 —— 这是本仓库的"
    "正当用途, 但有一条铁律:\n"
    "1. 受保护的核心文件绝不能碰: %s. 对它们用任何方法(write/edit/bash/git)都不行; "
    "试图改动会被权限门拒绝, 就算绕道改了, 收工时的完整性校验也会自动还原你的改动.\n"
    "2. 只在用户要求的范围内做最小改动: 不顺手重构、不批量格式化、不动无关文件.\n"
    "3. 可改范围 = 界面/行为/文档/测试层(frontend.py、factory.py、voice.py、"
    "prompts.py、panel_smoke.py、_verify.py、README.md、start.bat 等); 允许新建文件"
    "(会自动入版可回滚).\n"
    "4. 遵循仓库既有风格: 颜色用 C 字典、按钮用 mk_btn、纯 tkinter 零依赖、"
    "中文注释、与相邻代码写法一致.\n"
    "5. 不要动 run/ 与 tmp/ 目录、~/.agent-term/ 本地配置(含 skills/)、providers.json、"
    "mcp.json; 仓库 skills/ 是技能包内容(可改, 与 kb 同待遇).\n"
    "6. 改完自验: 用 bash 跑 python -m py_compile <改过的.py 文件> 确认语法; "
    "能顺带跑测试就跑.\n"
    "7. 收工用中文向用户交代: 改了哪些文件、为什么这么改、重启 agent-term 后生效、"
    "不满意可以去「回滚」页一键回滚."
    % " ".join(sorted(version_mod.PROTECTED))
)


class VersionPanel:
    """回滚页(M12a): 版本快照 / 事无巨细日志 / 一键回滚.

    对标 GitHub: 每版能看到新增/删除了哪些(绿加红减的 diff 面板). 安全底线:
    回滚只覆盖永不删除(结构性保证), 回滚前自动存快照(回滚本身可再回滚),
    两键确认默认取消. 全本地文件操作, 量小同步即可.

    「客制化」(让 agent 改软件自身) 已拆到独立的 CustomizePanel —— 本页是它
    的保险: 先建保险再上刀枪, 改坏了随时回来一键回滚."""

    def __init__(self, parent, shell=None):
        self.parent = parent
        self.shell = shell            # AppShell; 回滚页本身用不到, 测试给 None
        self._sel = None          # 选中的版本 id
        self._build()
        self.refresh()

    # ---- 布局 ----
    def _build(self):
        head = tk.Frame(self.parent, bg=C["bg"])
        head.pack(fill="x", padx=30, pady=(26, 4))
        tk.Label(head, text="回滚", bg=C["bg"], fg=C["text"],
                 font=F(15, "bold")).pack(anchor="w")
        tk.Label(head, bg=C["bg"], fg=C["dim"], font=F(9), justify="left",
                 wraplength=660,
                 text="软件自身的版本管理: 每次改动事无巨细记进日志(新增/删除了哪些一目了然), "
                      "随时一键回滚. 回滚只覆盖、永不删除, 回滚前自动存快照, 滚错了也能再滚回来."
                 ).pack(anchor="w", pady=(4, 8))
        bar = tk.Frame(self.parent, bg=C["bg"])
        bar.pack(fill="x", padx=30, pady=(4, 6))
        mk_btn(bar, "📸 建立当前版本", self._create_dialog, "accent").pack(side="left")
        mk_btn(bar, "✅ 合并改动(定型)", self._do_finalize, "danger"
               ).pack(side="left", padx=(8, 0))
        self.msg = tk.Label(bar, text="", bg=C["bg"], fg=C["green"], font=F(9),
                            wraplength=560, justify="left")
        self.msg.pack(side="left", padx=(12, 0))
        body = tk.Frame(self.parent, bg=C["bg"])
        body.pack(fill="both", expand=True, padx=30, pady=(4, 20))
        # 左: 版本列表(可滚); 右: 选中版详情(统计 + diff + 回滚)
        left = tk.Frame(body, bg=C["bg"], width=300)
        left.pack(side="left", fill="y")
        left.pack_propagate(False)
        tk.Label(left, text="版本(新→旧)", bg=C["bg"], fg=C["dim"],
                 font=F(9)).pack(anchor="w", pady=(0, 4))
        self.vlist = ScrollFrame(left, bg=C["bg"])
        self.vlist.pack(fill="both", expand=True)
        self.detail = tk.Frame(body, bg=C["bg"])
        self.detail.pack(side="left", fill="both", expand=True, padx=(14, 0))

    def refresh(self):
        """重画版本列表(新→旧); 点卡片 = 选中看详情."""
        holder = self.vlist.inner
        for w in holder.winfo_children():
            w.destroy()
        versions = version_mod.list_versions()
        if not versions:
            tk.Label(holder, text="（空）\n还没有版本 —— 点上方「📸 建立当前版本」\n"
                                 "给现在的软件拍个底",
                     bg=C["bg"], fg=C["dim"], font=F(9), justify="left",
                     wraplength=260).pack(anchor="w", padx=10, pady=10)
            self._sel = None
            self._render_detail()
            return
        for v in versions:
            self._version_card(holder, v)
        if self._sel not in {v["id"] for v in versions}:
            self._sel = versions[0]["id"]
        self._render_detail()

    def _version_card(self, holder, v):
        sel = v["id"] == self._sel
        bg = "#ffffff" if sel else C["bg"]
        card = tk.Frame(holder, bg=bg, cursor="hand2",
                        highlightthickness=1 if sel else 0,
                        highlightbackground=C["accent"])
        card.pack(fill="x", padx=6, pady=3)
        row = tk.Frame(card, bg=bg, cursor="hand2")
        row.pack(fill="x", padx=10, pady=7)
        ts = time.strftime("%m-%d %H:%M", time.localtime(v["ts"]))
        head_txt = "%s · %s · %s" % (v["id"], ts, v["source"] or "?")
        tk.Label(row, text=head_txt, bg=bg, fg=C["text"], font=F(10, "bold"),
                 anchor="w").pack(fill="x")
        if v["note"]:
            tk.Label(row, text=v["note"][:40], bg=bg, fg=C["dim"], font=F(9),
                     anchor="w", wraplength=260, justify="left").pack(fill="x")
        chg = "初始快照 %d 文件" % v["nfiles"] if not v["parent"] else (
            "标记版 · 内容与上版一致" if not v["nchg"] else
            "改 %d 文件 (+%d −%d)" % (v["nchg"], v["add"], v["del"]))
        tk.Label(row, text=chg, bg=bg, fg=C["dim"], font=F(9),
                 anchor="w").pack(fill="x")
        for w in (card, row) + tuple(row.winfo_children()):
            w.bind("<Button-1>", lambda e, vid=v["id"]: self._select(vid))

    # ---- 建版 ----
    def _create_dialog(self):
        """小备注框(可空): 建版走 _do_create(测试直调同一条路)."""
        box = tk.Toplevel(self.parent)
        box.title("建立当前版本")
        box.configure(bg=C["panel"], padx=16, pady=14)
        box.transient(self.parent)
        try:
            box.update_idletasks()
            x = self.parent.winfo_rootx() + (self.parent.winfo_width()
                                             - box.winfo_width()) // 2
            y = self.parent.winfo_rooty() + (self.parent.winfo_height()
                                             - box.winfo_height()) // 2
            box.geometry("+%d+%d" % (x, y))
        except Exception:
            pass
        tk.Label(box, text="给当前软件状态拍个快照(备注可空)", bg=C["panel"],
                 fg=C["text"], font=F(10, "bold")).pack(anchor="w")
        ent = tk.Entry(box, bg=C["input"], fg=C["text"], insertbackground=C["text"],
                       relief="flat", font=F(10), width=36, highlightthickness=1,
                       highlightbackground=C["border"], highlightcolor=C["accent"])
        ent.pack(fill="x", ipady=5, ipadx=6, pady=(8, 10))
        ent.focus_set()

        def save():
            note = ent.get().strip()   # 先取值再关框: 关框会连 Entry 一起销毁,
            box.destroy()              # 先 destroy 再 get = TclError(同事 Mac 实测踩)
            self._do_create(note)

        row = tk.Frame(box, bg=C["bg"])
        row.pack(anchor="e")
        mk_btn(row, "取消", box.destroy).pack(side="left", padx=4)
        mk_btn(row, "建立", save, "accent").pack(side="left", padx=4)
        ent.bind("<Return>", lambda e: save())

    def _do_create(self, note=""):
        # 填了备注 = 明确要标记当前状态: 内容没变也照建(force)
        vid, why = version_mod.create_version("手动", note, force=bool(note))
        if vid is None:
            self.msg.configure(fg=C["dim"], text="· %s —— 想给当前状态留个名字, "
                                                   "在备注里写上再点建立" % why)
        else:
            self.msg.configure(fg=C["green"], text="✓ 已建立 %s%s"
                               % (vid, (" · " + note) if note else ""))
            self._sel = vid
        self.refresh()

    # ---- 定型(合并改动) ----
    def _do_finalize(self):
        """当前版本定型: 旧版本归档清出(不可再回退), 当前状态重开纪元当新基线."""
        if not self._confirm(
                "合并改动(定型)",
                "当前版本将作为最终版定型:\n"
                "· 旧版本与全部改动记录清出列表, 之后不能再回退到它们\n"
                "· 旧数据自动归档保存(archive 目录, 真需要时可手工找回)\n"
                "· 定型后以当前状态重新开始记版本(之后的新改动照常可回滚)\n\n"
                "确定当前软件就是你满意的样子?", ok_text="定型"):
            return
        vid, arch, err = version_mod.finalize()
        if vid is None:
            self.msg.configure(fg=C["red"], text="✗ %s" % err)
            return
        self.msg.configure(fg=C["green"],
                           text="✓ 已定型: 新基线 %s · 旧版本已归档(%s)"
                                % (vid, arch))
        self._sel = vid
        self.refresh()

    # ---- 选中详情 ----
    def _select(self, vid):
        self._sel = vid
        self.refresh()

    def _render_detail(self):
        for w in self.detail.winfo_children():
            w.destroy()
        if self._sel is None:
            tk.Label(self.detail, text="点左边一个版本看它改了什么",
                     bg=C["bg"], fg=C["dim"], font=F(10)).pack(anchor="w", pady=10)
            return
        meta = version_mod._read_meta(self._sel)
        if meta is None:
            return
        ts = time.strftime("%Y-%m-%d %H:%M", time.localtime(meta["ts"]))
        head = tk.Frame(self.detail, bg=C["bg"])
        head.pack(fill="x")
        tk.Label(head, text="%s · %s · %s" % (meta["id"], ts, meta["source"]),
                 bg=C["bg"], fg=C["text"], font=F(12, "bold")).pack(side="left")
        mk_btn(head, "⏪ 一键回滚到此版本",
               lambda: self._do_rollback(meta["id"]), "danger"
               ).pack(side="right")
        mk_btn(head, "🗑 删除此版本",
               lambda: self._do_delete(meta["id"])
               ).pack(side="right", padx=(0, 8))     # 回滚左侧: 次要动作不抢主位
        if meta["note"]:
            tk.Label(self.detail, text="备注: %s" % meta["note"], bg=C["bg"],
                     fg=C["dim"], font=F(9), anchor="w").pack(fill="x")
        chg = meta.get("changes") or {}
        # diff 面板(绿加红减, GitHub 式)
        box = tk.Frame(self.detail, bg=C["bg"])
        box.pack(fill="both", expand=True, pady=(6, 0))
        txt = tk.Text(box, bg="#fbfcfd", fg=C["text"], wrap="none", relief="flat",
                      font=(MONO, 9), padx=12, pady=8, state="disabled",
                      highlightthickness=1, highlightbackground=C["border"],
                      cursor="arrow")
        ysb = tk.Scrollbar(box, command=txt.yview, width=12, bg=C["panel2"],
                           troughcolor=C["bg"], activebackground=C["border"],
                           relief="flat", borderwidth=0, highlightthickness=0)
        txt.configure(yscrollcommand=ysb.set)
        ysb.pack(side="right", fill="y")
        txt.pack(fill="both", expand=True)
        for name, cfg in {
                "head": {"foreground": C["text"], "font": (MONO, 9, "bold")},
                "plus": {"foreground": C["green"]},
                "minus": {"foreground": C["red"]},
                "meta": {"foreground": C["dim"]}}.items():
            txt.tag_configure(name, **cfg)
        txt.configure(state="normal")
        if not meta.get("parent"):
            txt.insert("end", "初始版本 · %d 个文件入档(无对比基准):\n"
                       % len(meta["files"]), "meta")
            for n in sorted(meta["files"]):
                txt.insert("end", "  %s\n" % n, "meta")
        elif not chg:
            txt.insert("end", "(这一版没有文件级变化)", "meta")
        else:
            for n in sorted(chg):
                a, r = chg[n]
                if r is None:
                    txt.insert("end", "### %s —— 已删除\n" % n, "minus")
                    continue
                txt.insert("end", "### %s  (+%d −%d)\n" % (n, a, r), "head")
                for line in version_mod.diff_text(meta["id"], n).splitlines():
                    if line.startswith("+"):
                        txt.insert("end", line + "\n", "plus")
                    elif line.startswith("-"):
                        txt.insert("end", line + "\n", "minus")
                    elif line.startswith(("---", "+++", "@@")):
                        txt.insert("end", line + "\n", "meta")
                    else:
                        txt.insert("end", line + "\n")
        txt.configure(state="disabled")
        self.diff_txt = txt                    # 测试/诊断直摸( walk 类拿不到 Text 内容)

    # ---- 回滚 ----
    def _do_rollback(self, vid):
        if not self._confirm("回滚到 %s" % vid,
                             "当前软件文件将被覆盖为 %s 时的内容。\n"
                             "· 回滚前会自动存「回滚前快照」, 滚错了也能再滚回来\n"
                             "· 不会删除任何文件(%s 之后新增的文件原样保留)"
                             % (vid, vid), ok_text="回滚"):
            return
        rep = version_mod.rollback_to(vid)
        if rep.get("error"):
            self.msg.configure(fg=C["red"], text="✗ %s" % rep["error"])
            return
        pre = ("; 回滚前快照 %s 已存" % rep["pre_id"]) if rep.get("pre_id") \
            else "(现场与最近版本一致, 未另存)"
        self.msg.configure(
            fg=C["green"],
            text="✓ 已回滚到 %s: 还原 %d 个文件, 该版之后新增的 %d 个文件未动%s"
                 % (vid, len(rep["restored"]), len(rep["untouched"]), pre))
        self._sel = vid
        self.refresh()

    def _do_delete(self, vid):
        """删除一个版本: 快照挪到 versions/trash/(不真删), 主列表清出去 —— 回滚后
        不想要的那条改动线可以从这里清掉. 纪元基线(首版/定型)是被保护对象."""
        meta = version_mod._read_meta(vid) or {}
        if not meta.get("parent"):        # 结构判定: 无父版 = 纪元根, 不认名字
            self.msg.configure(fg=C["red"],
                               text="✗ %s 是本纪元的基线版本(首版/定型), 整条回滚链"
                                    "的根 —— 不能删除; 想清历史请用「定型」重开纪元"
                                    % vid)
            return
        if not self._confirm(
                "删除版本 %s" % vid,
                "「%s」的快照将从版本列表移除(挪到备份区 versions/trash/, 以后想找回"
                "可手工取)。\n· 当前软件文件不受影响, 回滚照常可用\n"
                "· 删除后这个版本不再出现在列表里" % vid,
                ok_text="删除"):
            return
        ok, why = version_mod.delete_version(vid)
        self.msg.configure(fg=C["green"] if ok else C["red"],
                           text=("✓ " if ok else "✗ ") + why)
        if ok and self._sel == vid:
            self._sel = None
        self.refresh()

    def _confirm(self, head, body_text, ok_text="确定"):
        """两键确认(默认取消, 关窗=取消) —— 覆盖现场的操作, 手一抖也得再点一下.
        ok_text = 确认键的名字, 跟着动作走(回滚/定型), 别共用一个词误导用户.
        不用 grab_set(同权限框的坑)."""
        box = tk.Toplevel(self.parent)
        box.title(head)
        box.configure(bg=C["panel"], padx=16, pady=14)
        box.transient(self.parent)
        result = {"v": False}
        try:
            box.update_idletasks()
            x = self.parent.winfo_rootx() + (self.parent.winfo_width()
                                             - box.winfo_width()) // 2
            y = self.parent.winfo_rooty() + (self.parent.winfo_height()
                                             - box.winfo_height()) // 2
            box.geometry("+%d+%d" % (x, y))
        except Exception:
            pass
        tk.Label(box, text=head, bg=C["panel"], fg=C["text"],
                 font=("default", 11, "bold")).pack(anchor="w")
        tk.Label(box, text=body_text, bg=C["panel"], fg=C["red"], font=F(9),
                 justify="left", wraplength=420).pack(anchor="w", pady=(8, 10))
        row = tk.Frame(box, bg=C["bg"])
        row.pack(anchor="e")

        def pick(v):
            result["v"] = v
            box.destroy()

        mk_btn(row, "取消", lambda: pick(False)).pack(side="left", padx=4)
        mk_btn(row, ok_text, lambda: pick(True), "danger").pack(side="left", padx=4)
        box.protocol("WM_DELETE_WINDOW", lambda: pick(False))
        box.wait_window()
        return result["v"]


class CustomizePanel:
    """客制化页(M12b): 口述需求 → agent 动手改软件自身.

    聊天式大窗口(仿会话页, 但**不带记忆卡列**): 头栏放 agent 选择器 + 「让 agent
    改」/「中断」, 中部是全程日志(五色 tag, 口径对齐聊天窗, 常驻大窗), 底部是
    需求输入框 + 保护清单说明. 三层防线见 CUSTOM_SP."""

    def __init__(self, parent, shell=None, provider=None, cwd=None):
        self.parent = parent
        self.shell = shell            # AppShell(选家链); 测试给 None
        self._provider = provider     # 测试注入 FakeProvider; None=走 shell._pick()
        self.cwd = cwd or BASE        # 客制化 agent 工作目录=仓库根(测试指临时目录)
        self.q = queue.Queue()        # 客制化 worker(线程) → UI: 只入队(线程铁律)
        self._app = None              # 正在跑的客制化 AgentApp(中断按钮用)
        self._custom_run = False
        self._menu = None
        self.agent_var = tk.StringVar(value="")
        self._build()
        parent.after(120, self._drain)

    # ---- 布局(聊天式大窗, 无记忆卡列) ----
    def _build(self):
        head = tk.Frame(self.parent, bg=C["bg"])
        head.pack(fill="x", padx=22, pady=(14, 4))
        tk.Label(head, text="◆", bg=C["bg"], fg=C["accent"],
                 font=F(13, "bold")).pack(side="left")
        tk.Label(head, text=" 忒修斯", bg=C["bg"], fg=C["text"],
                 font=F(13, "bold")).pack(side="left")
        tk.Label(head, text="客制化", bg=C["bg"], fg=C["dim"],
                 font=F(9)).pack(side="left", padx=(10, 0), pady=(4, 0))
        self.status = tk.Label(head, text="● 空闲", bg=C["bg"], fg=C["dim"],
                               font=F(10))
        self.status.pack(side="right", padx=(14, 0))
        self.btn_agent = mk_btn(head, "agent…  ▾", self._pick_agent)
        self.btn_agent.configure(font=F(9), padx=10, pady=5)
        self.btn_agent.pack(side="right", padx=5)

        # 中部: 全程日志(常驻, 仿会话流); 空态引导(首条日志进来即销毁)
        body = tk.Frame(self.parent, bg=C["bg"])
        body.pack(fill="both", expand=True, padx=22, pady=(8, 0))
        self.log = tk.Text(body, bg="#fbfcfd", fg=C["text"], wrap="word",
                           relief="flat", font=(MONO, 9), padx=12, pady=8,
                           state="disabled", highlightthickness=1,
                           highlightbackground=C["border"], cursor="arrow")
        bar = tk.Scrollbar(body, command=self.log.yview, width=12,
                           bg=C["panel2"], troughcolor=C["bg"],
                           activebackground=C["border"], relief="flat",
                           borderwidth=0, highlightthickness=0)
        self.log.configure(yscrollcommand=bar.set)
        bar.pack(side="right", fill="y")
        self.log.pack(fill="both", expand=True)
        for name, cfg in {
                "assistant": {"foreground": C["text"]},
                "sys": {"foreground": C["dim"]},
                "tool": {"foreground": C["tool"]},
                "res": {"foreground": C["dim"]},
                "err": {"foreground": C["red"]},
                "ok": {"foreground": C["green"]}}.items():
            self.log.tag_configure(name, **cfg)
        self.welcome = tk.Label(
            body, bg=C["bg"], fg=C["dim"], font=F(12), justify="center",
            text="给 agent 派个改软件的活\n\n例如： 会话窗发送按钮改成圆角\n"
                 "　　（改坏了随时去「回滚」页一键回滚）")
        self.welcome.place(relx=0.5, rely=0.42, anchor="center")

        # 底部: 需求输入框(右侧挂「让 agent 改」/「中断」) + 保护清单说明
        foot = tk.Frame(self.parent, bg=C["bg"])
        foot.pack(side="bottom", fill="x", padx=22, pady=(6, 14))
        row = tk.Frame(foot, bg=C["bg"])      # 一行: 输入框(左) + 动作按钮(右)
        row.pack(fill="x")
        self.btn_run = mk_btn(row, "让 agent 改", self._do_customize, "accent")
        self.btn_run.configure(font=F(11), padx=20)
        self.btn_run.pack(side="right", padx=(8, 0), fill="y")
        ring = tk.Frame(row, bg=C["border"])
        ring.pack(side="left", fill="both", expand=True)
        self.ent_req = tk.Entry(ring, bg=C["input"], fg=C["text"],
                                insertbackground=C["text"], relief="flat",
                                font=F(12), highlightthickness=0, borderwidth=0)
        self.ent_req.pack(fill="x", padx=1, pady=1, ipady=12, ipadx=10)
        self._hint(self.ent_req, "想让 agent 改什么? 如: 会话窗发送按钮改成圆角")
        self.ent_req.bind("<Return>", lambda e: self._do_customize())
        ring.bind("<FocusIn>", lambda e: ring.configure(bg=C["accent"]))
        ring.bind("<FocusOut>", lambda e: ring.configure(bg=C["border"]))
        self.cmsg = tk.Label(foot, text="", bg=C["bg"], fg=C["dim"], font=F(9),
                             justify="left", wraplength=760, anchor="w")
        self.cmsg.pack(fill="x", pady=(6, 0))
        prot = sorted(version_mod.PROTECTED)
        tk.Label(foot, bg=C["bg"], fg=C["dim"], font=F(8), justify="left",
                 wraplength=760, anchor="w",
                 text="agent 不能碰的核心文件(想改也会被拒; 绕道改了收工自动还原): "
                      "%s 等 %d 个 · 界面被改崩了还有终端逃生口: "
                      "python version.py list / python version.py rollback vNNNN"
                      % (" ".join(prot[:5]), len(prot))
                 ).pack(fill="x", pady=(4, 0))
        # agent 选择器: 默认=选家链结果, 可换
        models = self.shell.available_models() if self.shell is not None else []
        if models:
            pick = self.shell._pick()
            default = next((m["label"] for m in models
                            if pick is not None and m.get("name") == pick.name
                            and m.get("model") == pick.model), models[0]["label"])
        elif self._provider is not None:      # 测试注入: 选择器锁在注入的 provider 上
            default = "%s/%s" % (self._provider.name, self._provider.model)
        else:
            default = ""
        self.agent_var.set(default)
        self.agent_var.trace_add("write", lambda *a: self.btn_agent.configure(
            text=self._agent_btn_text()))
        self.btn_agent.configure(text=self._agent_btn_text())
        if not models:
            self.btn_agent.configure(state="disabled")

    # ---- 客制化(M12b): 口述需求 → agent 动手改软件自身 ----
    def _hint(self, ent, hint):
        ent.insert(0, hint)
        ent._hint = hint
        ent.configure(fg=C["dim"])
        ent.bind("<FocusIn>", lambda e: self._clear_hint(e.widget))

    def _clear_hint(self, ent):
        if getattr(ent, "_hint", "") and ent.get() == ent._hint:
            ent.delete(0, "end")
            ent.configure(fg=C["text"])

    def _val(self, ent):
        v = ent.get().strip()
        return "" if v == getattr(ent, "_hint", "") else v

    def _agent_btn_text(self):
        """选择器按钮文案: 标签过长中部截断, **保住尾部全角括号段** ——
        「（公司）/（个人）」是区分多 key 入口的关键后缀, 截没了两个按钮文案就一样了."""
        lab = self.agent_var.get() or "agent…"
        if len(lab) > 24:
            tail = ""
            if lab.endswith("）"):
                i = lab.rfind("（")
                if i > 0 and len(lab) - i <= 10:      # 尾部括号段短, 整段保留
                    tail = lab[i:]
            lab = lab[:max(24 - len(tail) - 1, 8)] + "…" + tail
        return lab + "  ▾"

    def _pick_agent(self):
        """弹出 agent 选择菜单(白底/蓝高亮/扁平, 同组装厂生成模型下拉)."""
        models = self.shell.available_models() if self.shell is not None else []
        if not models:
            return
        if self._menu is not None:                 # 上一只菜单收掉(防累积)
            try:
                self._menu.destroy()
            except tk.TclError:
                pass
        menu = tk.Menu(self.btn_agent, tearoff=0, bg="#ffffff", fg=C["text"],
                       activebackground=C["accent"],
                       activeforeground="#ffffff", font=F(10), bd=0,
                       relief="flat", activeborderwidth=0)
        for m in models:
            menu.add_radiobutton(label=m["label"], variable=self.agent_var)
        self._menu = menu
        try:
            menu.tk_popup(self.btn_agent.winfo_rootx(),
                          self.btn_agent.winfo_rooty()
                          + self.btn_agent.winfo_height())
        finally:
            menu.grab_release()

    def _resolve_agent(self):
        """选中的 agent → 可发请求 Provider. 测试注入优先; 选了但条目已失效
        (模型被删/没 key) → 回退选家链, 不卡死任务."""
        if self._provider is not None:
            return self._provider
        if self.shell is None:
            return None
        label = self.agent_var.get()
        if label:
            pc = self.shell._provider_for(label)
            if pc is not None:
                return pc
        return self.shell._pick()

    def _do_customize(self):
        """「让 agent 改」/「中断」共用一个按钮: 跑任务时再点 = 请求中断."""
        if self._custom_run:
            app = self._app
            if app is not None:
                app.interrupt()
                self.cmsg.configure(fg=C["yellow"],
                                    text="● 已请求中断 —— 当前调用返回后收工")
            return
        req = self._val(self.ent_req)
        if not req:
            self.cmsg.configure(fg=C["yellow"], text="先写清楚想让 agent 改什么")
            return
        pc = self._resolve_agent()
        if pc is None:
            self.cmsg.configure(fg=C["yellow"],
                                text="没有可用模型 —— 去「模型」页导入 key")
            return
        # 保险先行: 给现场拍「客制化前」快照; 内容与最近版本一致 → 该版即基准
        pre, _why = version_mod.create_version("客制化前", req[:40])
        if pre is None:
            versions = version_mod.list_versions()
            pre = versions[0]["id"] if versions else ""
        self._custom_run = True
        self._req = req
        self._set_run_btn(True)
        self.cmsg.configure(fg=C["accent"],
                            text="● agent 工作中…(改代码要点时间, 全程日志见下)")
        self._log("=== 客制化开工 ===\n需求: %s\nagent: %s\n前快照: %s\n\n"
                  % (req, "%s/%s" % (getattr(pc, "name", "?"),
                                     getattr(pc, "model", "?")),
                     pre or "(无既有版本)"), "sys")
        threading.Thread(target=self._run_customize, args=(req, pc, pre),
                         daemon=True).start()

    def _set_run_btn(self, busy):
        """按钮两态: 空闲=accent「让 agent 改」; 忙=danger「中断」(hover 跟手换)."""
        b = self.btn_run
        for tag in ("<Enter>", "<Leave>"):
            b.unbind(tag)
        if busy:
            b.configure(text="中断", bg="#fdecec", fg=C["red"],
                        activebackground="#f8d7d7", activeforeground=C["red"])
            b.bind("<Enter>", lambda e: b.configure(bg="#f8d7d7"))
            b.bind("<Leave>", lambda e: b.configure(bg="#fdecec"))
        else:
            b.configure(text="让 agent 改", bg=C["accent"], fg="#ffffff",
                        activebackground=C["accent2"], activeforeground="#ffffff")
            b.bind("<Enter>", lambda e: b.configure(bg=C["accent2"]))
            b.bind("<Leave>", lambda e: b.configure(bg=C["accent"]))

    def _run_customize(self, req, pc, pre):
        """worker 线程: agent 跑一轮 → 收工三段(校验还原→入档→报告) → 报告入队.
        全程只入 self.q, 绝不碰控件(线程铁律); 正常/异常/中断同一条收工路."""
        import perms as perms_mod
        from tools import build_registry
        app = None
        err, aborted = "", False
        try:
            app = AgentApp(pc, cwd=self.cwd, quiet=True,
                           # M23: rules={} —— 持久 allow 规则不得绕开受保护文件硬拒
                           perms=perms_mod.Perms(ask_fn=self._ask, rules={}),
                           # M14: 客制化排除 spawn —— 单线改软件任务派分身收益低, 且多路
                           # 改动+快照收工归属乱; 想留口子时去掉这个 exclude 即可
                           registry=build_registry(exclude=("spawn",)),
                           sysprompt_extra=CUSTOM_SP, auto_memory=False)
            app.subscribe(self._custom_sink)
            self._app = app
            summary = app.send(req)
            aborted = bool(getattr(summary, "aborted", False))
            err = getattr(summary, "error", "") or ""
        except Exception as ex:
            err = "%s: %s" % (type(ex).__name__, ex)
        fixed, vid, why, changed = [], None, "", []
        try:
            fixed = version_mod.check_protected(pre)   # 结构层: 绕道改的自动还原
            vid, why = version_mod.create_version("客制化改动", req[:40])
            if vid is not None:
                meta = version_mod._read_meta(vid) or {}
                changed = sorted((meta.get("changes") or {}).keys())
        except Exception as ex:
            err = err or ("收工建版失败: %s" % ex)
        if app is not None:
            try:
                app.shutdown()
            except Exception:
                pass
        self._app = None
        self.q.put({"type": "_custom_done", "pre": pre, "vid": vid, "why": why,
                    "fixed": fixed, "changed": changed, "err": err,
                    "aborted": aborted})

    def _custom_sink(self, ev):
        """事件总线 sink(worker 线程调): 复用 project() 白名单投影 → 入队."""
        p = project(ev)
        if p is not None:
            self.q.put(p)

    def _ask(self, tool, args):
        """权限门(worker 线程调): 受保护文件硬拒(deny 事件回喂模型自纠);
        可改文件静默放行; bash/其余写类弹框; memory_write 只碰记忆库直接放行."""
        name = tool.get("name", "?")
        if name in ("write", "edit"):
            path = args.get("path") or args.get("file_path") or ""
            return "deny" if version_mod.is_protected(path) else "allow"
        if name == "memory_write":
            return "allow"
        if name == "bash":
            # M13.7 版本库硬防线(用户拍板): 命中 ~/.agent-term / versions 路径 →
            # 直接拒(不弹框) —— 防 bash 绕道删掉回滚保险本身; deny 回喂模型自纠
            if version_mod.guard_bash_command(args.get("command") or ""):
                return "deny"
        app = self._app
        if app is not None and app.loop.abort.stop:   # M14: 已中断就不再弹新框
            return "deny"
        answer = {"v": "deny"}
        done = threading.Event()
        self.q.put({"type": "_perm_ask", "tool": tool, "args": args or {},
                    "answer": answer, "done": done})
        while not done.wait(0.2):
            app = self._app
            if app is not None and app.loop.abort.stop:
                return "deny"                   # 中断按钮也能解锁询问等待
        return answer["v"] or "deny"

    def _perm_dialog(self, tool, args):
        """三键确认框(UI 线程): 允许 / 本会话总允许 / 拒绝, 默认拒绝关窗=拒绝.
        不用 grab_set(同权限框的坑)."""
        box = tk.Toplevel(self.parent)
        box.title("客制化权限确认")
        box.configure(bg=C["panel"], padx=16, pady=14)
        box.transient(self.parent)
        result = {"v": "deny"}
        try:
            box.update_idletasks()
            x = self.parent.winfo_rootx() + (self.parent.winfo_width()
                                             - box.winfo_width()) // 2
            y = self.parent.winfo_rooty() + (self.parent.winfo_height()
                                             - box.winfo_height()) // 2
            box.geometry("+%d+%d" % (x, y))
        except Exception:
            pass
        name = tool.get("name", "?")
        risk = tool.get("risk", "write")
        tk.Label(box, text="agent 请求执行操作(客制化)", bg=C["panel"],
                 fg=C["text"], font=("default", 11, "bold")).pack(anchor="w")
        tk.Label(box, text="%s  (风险级: %s)" % (name, risk), bg=C["panel"],
                 fg=C["yellow"], font=("default", 11)).pack(anchor="w", pady=(6, 2))
        preview = (args.get("command") or args.get("path")
                   or json.dumps(args, ensure_ascii=False))[:400]
        tk.Label(box, text=preview, bg=C["asstbg"], fg=C["text"], justify="left",
                 font=(MONO, 10), wraplength=420, padx=12, pady=10
                 ).pack(anchor="w", pady=(0, 12))
        row = tk.Frame(box, bg=C["bg"])
        row.pack(anchor="e")

        def pick(v):
            result["v"] = v
            box.destroy()

        mk_btn(row, "拒绝", lambda: pick("deny"), "danger").pack(side="left", padx=4)
        mk_btn(row, "本会话总允许", lambda: pick("always")).pack(side="left", padx=4)
        mk_btn(row, "允许", lambda: pick("allow"), "accent").pack(side="left", padx=4)
        box.protocol("WM_DELETE_WINDOW", lambda: pick("deny"))
        box.wait_window()
        return result["v"]

    def _drain(self):
        """UI 线程出队(客制化事件 + 控制消息); 页销毁即停表, 不留僵尸定时器."""
        try:
            if not self.parent.winfo_exists():
                return
        except tk.TclError:
            return
        try:
            while True:
                ev = self.q.get_nowait()
                if ev.get("type") == "_perm_ask":   # 控制消息: UI 弹框, 答案回传
                    try:
                        ev["answer"]["v"] = self._perm_dialog(ev["tool"], ev["args"])
                    except Exception:
                        ev["answer"]["v"] = "deny"
                    finally:
                        ev["done"].set()
                elif ev.get("type") == "_custom_done":
                    self._custom_report(ev)
                else:
                    self._render_custom(ev)
        except queue.Empty:
            pass
        self.parent.after(120, self._drain)

    def _render_custom(self, ev):
        """客制化日志渲染(五色 tag, 口径对齐聊天窗的简版)."""
        t = ev.get("type")
        if t == "llm_request":
            self._log("◷ %s 请求中…\n" % (ev.get("model") or "?"), "sys")
        elif t == "llm_response":
            if ev.get("tools"):
                self._log("◦ 准备调用工具\n", "sys")
            elif ev.get("text"):
                self._log(ev["text"] + "\n", "assistant")
        elif t == "tool_call":
            self._log("● %s %s\n" % (ev.get("name"), ev.get("args")), "tool")
        elif t == "tool_result":
            secs = (ev.get("ms") or 0) / 1000.0
            self._log("⎿ %s %.1fs\n" % ("ok" if ev.get("ok") else "err", secs),
                      "res" if ev.get("ok") else "err")
            content = (ev.get("content") or "").strip()
            if content:
                lines = content.splitlines()
                shown = "\n".join(lines[:6])
                if len(lines) > 6:
                    shown += "\n…(截选前6行)"
                self._log(shown + "\n", "res" if ev.get("ok") else "err")
        elif t == "perm_decision":
            if ev.get("decision") != "allow":
                self._log("⚠ 权限拦截: %s → %s(已回喂模型)\n"
                          % (ev.get("name"), ev.get("decision")), "err")
        elif t == "memory_write":
            self._log("🗂 存了记忆卡 · %s\n" % ev.get("title"), "sys")
        elif t == "todo_update":
            marks = {"pending": "[ ]", "in_progress": "[~]", "done": "[x]"}
            for it in ev.get("items") or []:
                self._log("%s %s\n" % (marks.get(it.get("status"), "[?]"),
                                       it.get("content", "")), "sys")
        elif t == "turn_end":
            u = ev.get("usage") or {}
            self._log("— %s 轮 · in %s / out %s tokens%s —\n"
                      % (ev.get("iters"), u.get("prompt_tokens", 0),
                         u.get("completion_tokens", 0),
                         " · 已中断" if ev.get("aborted") else ""), "sys")
        elif t == "error":
            self._log("✗ %s: %s\n" % (ev.get("where"), ev.get("repr")), "err")

    def _log(self, text, tag="sys"):
        if getattr(self, "welcome", None) is not None:   # 首条日志销毁空态引导
            self.welcome.destroy()
            self.welcome = None
        self.log.configure(state="normal")
        self.log.insert("end", text, tag)
        self.log.configure(state="disabled")
        self.log.see("end")

    def _custom_report(self, ev):
        """收工报告(UI 线程): 还原警告 → 异常 → 入档/无变化 → 后续指引 + 状态行."""
        self._custom_run = False
        self._set_run_btn(False)
        fixed = ev.get("fixed") or []
        changed = ev.get("changed") or []
        if fixed:
            self._log("⚠ 受保护文件被改动, 已从开工前快照自动还原: %s\n"
                      % ", ".join(fixed), "err")
        if ev.get("err"):
            self._log("✗ 异常收工: %s\n" % ev["err"], "err")
        if ev.get("vid"):
            self._log("✓ 收工 · 已入档 %s · 改动: %s\n"
                      % (ev["vid"], "、".join(changed) if changed
                         else "(无文件级变化)"), "ok")
        elif ev.get("why"):
            self._log("· 没有改动可入档: %s\n" % ev["why"], "sys")
        tail = []
        if ev.get("aborted"):
            tail.append("已中断(改动照常入档)")
        tail.append("重启 agent-term 生效")
        if ev.get("pre"):
            tail.append("不满意可去「回滚」页一键回滚到 %s" % ev["pre"])
        self._log("→ %s\n" % " · ".join(tail), "ok" if ev.get("vid") else "sys")
        if ev.get("err") and not ev.get("vid"):
            self.cmsg.configure(fg=C["red"], text="✗ 客制化异常收工 —— 详情见日志")
        elif ev.get("vid"):
            self.cmsg.configure(
                fg=C["green"],
                text="✓ 完成并已入档 %s —— 重启 agent-term 生效 · 去「回滚」页看 diff%s"
                     % (ev["vid"],
                        "(受保护改动已自动还原, 见日志)" if fixed else ""))
        elif fixed:
            self.cmsg.configure(fg=C["red"],
                                text="⚠ 受保护文件曾被改动, 已自动还原 —— 见日志")
        else:
            self.cmsg.configure(fg=C["dim"], text="· agent 没有改动任何文件")
        # 客制化页不再内嵌版本列表 —— 收工后由「回滚」页看 diff / 一键回滚


class AppShell:
    """容器页(M8.1): 左侧模块导航 + 右侧内容区; 聊天=独立窗口(Toplevel, M8.5).

    同一模型可并发开多扇窗(M8.7): 名册键=(label, 序号), 同模型 ≥2 扇时
    窗口名带 (1)(2) 区分, 只剩一扇回裸名. 启动不自动弹窗(--resume 例外);
    聊天窗口(AgentApp+SessionPanel)懒装配 —— 没配 key 前不建会话不落空档."""

    MODULES = (("chat", "会  话"), ("models", "模  型"), ("memlib", "忆  库"),
               ("factory", "组装厂"), ("skills", "技  能"), ("ledger", "账  本"))
    # 底部组(M11): 贴导航列底边 —— 语音转文字在上, 客制化次之, 回滚再次之,
    # 设置最贴底(用户拍板: 客制化放回滚上面、语音转文字下面).
    BOTTOM_MODULES = (("voice", "语音转文字"), ("custom", "客制化"),
                      ("rollback", "回  滚"), ("settings", "设  置"))

    def __init__(self, root: tk.Tk, providers, args):
        self.root = root
        self.providers = providers
        self.args = args
        self.settings = provider_mod.load_settings()   # 默认家/档(M8.4)
        self.chats = {}          # (label, 序号) → SessionPanel: 同模型可开多扇(M8.7)
        self.models_cache = {}   # 家名 → /models 拉取结果(模型页免重复拉)
        self.chips_ui = {}       # 家名 → {query, expanded, others}: chips 展示态(跨翻页保留)
        self.frames = {}
        self.current = None
        # M27: 定时任务心跳(30s 一拍; mainloop 不跑就不触发, 冒烟无干扰)
        self._sched_last = None
        self.root.after(30000, self._sched_tick)
        self._tray = None       # M33: 托盘(惰性建, 首次退后台才有)
        self._hidden = False    # M33: 整个应用正藏后台(主窗+全部聊天窗)
        try:
            mem_mod.weekend_purge()      # 周末启动: 遗忘区自动清空(每 ISO 周一次)
        except Exception:
            pass
        self._build()
        # 启动页链: --page > 设置页的默认启动页 > 有可用家进会话, 没key进模型
        want = getattr(args, "page", None) or (self.settings.get("ui") or {}).get(
            "start_page") or ("chat" if self._pick() else "models")
        if want not in [k for k, _ in self.MODULES + self.BOTTOM_MODULES]:
            want = "chat" if self._pick() else "models"
        self.show(want)

    # ---- 布局 ----
    def _build(self):
        nav = tk.Frame(self.root, bg=C["panel2"])
        nav.pack(side="left", fill="y")
        nav.configure(width=176)
        nav.pack_propagate(False)
        tk.Label(nav, text="◆", bg=C["panel2"], fg=C["accent"],
                 font=F(14, "bold")).pack(anchor="w", padx=18, pady=(22, 0))
        tk.Label(nav, text=" 忒修斯", bg=C["panel2"], fg=C["text"],
                 font=F(12, "bold")).pack(anchor="w", padx=18)
        self.nav_btns = {}
        for key, label in self.MODULES:
            b = FlatBtn(nav, text=label, command=lambda k=key: self.show(k),
                          anchor="w", relief="flat", borderwidth=0,
                          highlightthickness=0, font=F(11),
                          padx=16, pady=8, cursor="hand2")
            b.pack(fill="x", padx=10, pady=3)
            self.nav_btns[key] = b
        # 底部组: 同一 side="bottom" 里先 pack 者最贴底 → 逆序 pack(设置打底).
        for key, label in reversed(self.BOTTOM_MODULES):
            b = FlatBtn(nav, text=label, command=lambda k=key: self.show(k),
                          anchor="w", relief="flat", borderwidth=0,
                          highlightthickness=0, font=F(11),
                          padx=16, pady=8, cursor="hand2")
            b.pack(side="bottom", fill="x", padx=10, pady=3)
            self.nav_btns[key] = b
        self.nav_foot = tk.Label(nav, text="", bg=C["panel2"], fg=C["dim"],
                                 font=F(9), justify="left", anchor="w", wraplength=150)
        self.nav_foot.pack(side="bottom", anchor="w", padx=16, pady=(0, 10))
        self.content = tk.Frame(self.root, bg=C["bg"])
        self.content.pack(side="left", fill="both", expand=True)
        # chat 页(M8.5): 「可调用 agent」条(每项 = 模型名 + ＋按钮) + 引导.
        # 聊天本身 = 独立窗口(Toplevel); frames["chat"] 必须是 content 的独立子
        # Frame —— 若直接拿 content 当页, show("models") 的 pack_forget 会连窝端
        # (2026-10-09 修的坑).
        chat_frame = tk.Frame(self.content, bg=C["bg"])
        self.frames["chat"] = chat_frame
        # 「可调用 agent」条 = AgentBar 通用件(组装厂同款: 按窗宽换行/超行
        # 悬停展开; 10-10 前是固定每行 4 个, 窄窗被裁)
        from factory import AgentBar           # 局部 import 免循环
        self.agentbar = AgentBar(chat_frame, self.available_models,
                                 self.open_chat, C, F, lab_size=10)
        self.agentbar.pack(fill="x", padx=22, pady=(10, 2))
        tk.Label(self.agentbar, text="可调用 agent", bg=C["bg"], fg=C["dim"],
                 font=F(9)).pack(side="left", padx=(0, 10))
        self.agentbar.reflow()                 # lead 摆完再排一遍
        self.open_row = tk.Frame(chat_frame, bg=C["bg"])     # 已开窗口列表(点击=置顶)
        self.open_row.pack(fill="x", padx=22, pady=(12, 0))
        self._refresh_open_windows()
        self.chat_hint = tk.Label(
            chat_frame, bg=C["bg"], fg=C["dim"], font=F(12), justify="center",
            text="点上方「＋」开一个聊天窗口（同一模型的＋可反复点）\n\n"
                 "每个窗口 = 一次独立对话；同模型开多扇时名字带 (1)(2) 区分\n"
                 "下方列表 = 已打开的窗口（点一下让它置顶；关窗即结束该对话）")
        self.chat_hint.place(relx=0.5, rely=0.42, anchor="center")
        self._refresh_nav()

    def _refresh_nav(self):
        for key in self.nav_btns:                 # 顶部组+底部组一起点亮
            on = self.current == key
            self.nav_btns[key].configure(
                bg=C["accent"] if on else C["panel2"],
                fg="#ffffff" if on else C["text"],
                activebackground=C["accent2"] if on else "#e4e7ec",
                activeforeground="#ffffff" if on else C["text"])
        p = self._pick()
        self.nav_foot.configure(
            text=("未配置模型\n去\"模型\"导入 key" if p is None else ""))

    # ---- 「可调用 agent」条(AgentBar 通用件): 名单变了重排即重建格子 ----
    @property
    def _bar_btns(self):
        """活引用: 重排会重建按钮, 快照会变僵尸(实测 invoke 报 invalid command)."""
        return self.agentbar.btns

    def _refresh_bar(self):
        self.agentbar.reflow()

    # ---- 模块切换 ----
    def show(self, mod):
        if mod == "chat" and not self.ensure_agent():
            mod = "models"
        if self.current == mod and mod != "models":
            return
        if self.current and self.current in self.frames:
            self.frames[self.current].pack_forget()
        self.current = mod
        if mod == "models":     # 每次进模型页重建(徽标/按钮随 key 库刷新)
            old = self.frames.pop("models", None)
            if old is not None:
                old.destroy()
            fr = ScrollFrame(self.content)      # 长页面: 内容超高时滚动条可拖
            fr.panel = ModelPanel(fr.inner, self.providers, self.on_models_changed,
                                  cache=self.models_cache, chips_ui=self.chips_ui)
            self.frames["models"] = fr
        if mod == "memlib":     # 忆库页(M9.1): 每次进重建, 两区卡集随操作刷新
            old = self.frames.pop("memlib", None)
            if old is not None:
                old.destroy()
            fr = tk.Frame(self.content, bg=C["bg"])
            fr.panel = MemoryLibPanel(fr, on_change=self.refresh_memcols)
            self.frames["memlib"] = fr
        if mod == "skills":     # 技能页(M17): 每次进重建, 清单随增删刷新
            old = self.frames.pop("skills", None)
            if old is not None:
                old.destroy()
            fr = tk.Frame(self.content, bg=C["bg"])
            fr.panel = SkillsPanel(fr)
            self.frames["skills"] = fr
        if mod == "ledger":     # 账本页(M19): 每次进重建, 账随新分包刷新
            old = self.frames.pop("ledger", None)
            if old is not None:
                old.destroy()
            fr = tk.Frame(self.content, bg=C["bg"])
            fr.panel = LedgerPanel(fr)
            self.frames["ledger"] = fr
        if mod == "voice":      # 语音转文字页(M11): 每次进重建(引擎/表单随配置刷)
            old = self.frames.pop("voice", None)
            if old is not None:
                old.destroy()
            sf = ScrollFrame(self.content)
            sf.panel = VoicePanel(sf.inner)
            self.frames["voice"] = sf
        if mod == "custom":     # 客制化页(M12b): 口述需求 → agent 改软件自身
            old = self.frames.pop("custom", None)
            if old is not None:
                old.destroy()
            fr = tk.Frame(self.content, bg=C["bg"])
            fr.panel = CustomizePanel(fr, shell=self)
            self.frames["custom"] = fr
        if mod == "rollback":   # 回滚页(M12a): 版本快照/日志/一键回滚
            old = self.frames.pop("rollback", None)
            if old is not None:
                old.destroy()
            fr = tk.Frame(self.content, bg=C["bg"])
            fr.panel = VersionPanel(fr, shell=self)
            self.frames["rollback"] = fr
        if mod == "settings":   # 设置页(M11): 每次进重建; M32.1 挂 ScrollFrame
            old = self.frames.pop("settings", None)   # (条目变多, 窗小时滚轮+滚动条)
            if old is not None:
                old.destroy()
            fr = ScrollFrame(self.content)
            fr.panel = SettingsPanel(fr.inner)
            self.frames["settings"] = fr
        if mod == "factory":
            # 组装厂(M10+M11.1): **只建一次** —— 画布是内存态, 原先每次进页重建,
            # 切走再回来东西全没(2026-10-13 用户实测); 常驻后画布原样保留
            import factory as factory_mod
            fr = self.frames.get("factory")
            if fr is None:
                fr = tk.Frame(self.content, bg=C["bg"])
                fr.editor = factory_mod.FactoryEditor(fr, agents_fn=self.available_models,
                                                      theme={"C": C, "F": F}, shell=self)
                self.frames["factory"] = fr
            else:
                try:
                    fr.editor.bar.reflow()   # 回页顺手刷 agent 条(模型可能增删过)
                except Exception:
                    pass
        fr = self.frames[mod]
        fr.pack(fill="both", expand=True)
        self._refresh_nav()

    def ensure_agent(self):
        """chat 页入口: 只要求有可用家 —— 不自动弹窗(用户点 ＋ 自开);

        显式 --resume 才自动开一个窗口续最近会话."""
        p = self._pick()
        if p is None:
            return False
        if getattr(self.args, "resume", False) and not self.chats:
            self.open_chat("%s/%s" % (p.name, p.model), resume=True)
        return True

    # ---- M27 定时任务: 心跳→poll→发进(默认/最近)聊天窗 ----
    def _sched_tick(self):
        try:
            import sched as sched_mod
            now = datetime.datetime.now()
            for e in sched_mod.poll(now=now, start=self._sched_last):
                try:
                    self._fire_sched(e)
                except Exception:
                    pass
            self._sched_last = now
        except Exception:
            pass
        finally:
            self.root.after(30000, self._sched_tick)

    def _fire_sched(self, entry):
        """把一条到点任务发进聊天窗(没开窗就开默认窗). UI 线程调用."""
        import sched as sched_mod
        if not self.chats:
            p = self._pick()
            if p is None:
                return
            self.open_chat("%s/%s" % (p.name, p.model))
        key = self._chat_order()[-1] if hasattr(self, "_chat_order") \
            else sorted(self.chats)[-1]
        panel = self.chats.get(key)
        if panel is None:
            return
        # M33: 后台待机(整app藏托盘)时到点 —— 目标窗要弹出来, 提醒不能憋在隐藏窗里
        try:
            if not panel.root.winfo_ismapped():
                panel.root.deiconify()
                panel.root.lift()
        except Exception:
            pass
        panel._insert("· ⏰ 定时任务 %s(%s) 触发\n"
                      % (entry.get("label") or entry["id"], entry["id"]), "dim")
        panel._launch("⏰ [定时任务 %s] %s"
                      % (entry.get("label") or entry["id"], entry["prompt"]))

    # ---- M33: 关闭行为(直接退出 / 后台待机托盘) ----
    def _on_root_close(self):
        """主窗关闭键: 按 settings.ui.close_action 分流; 托盘不可用一律回退退出."""
        mode = (provider_mod.load_settings().get("ui") or {}).get(
            "close_action") or "quit"
        if mode == "tray" and sys.platform == "win32" and self._ensure_tray():
            self._hide_to_tray()
        else:
            self.root.destroy()

    def _ensure_tray(self):
        """惰性建托盘(首次退后台才建, 平时零开销). 返回是否可用."""
        if self._tray is not None:
            return bool(self._tray.ok)
        import tray as tray_mod
        try:
            t = tray_mod.TrayIcon(self.root, self._tray_restore, self._tray_quit)
        except Exception:
            return False
        self._tray = t
        return bool(t.ok)

    def _hide_to_tray(self):
        """整个应用退后台: 主窗 + 全部聊天窗 withdraw(after/线程照常, 定时任务照跑)."""
        self._hidden = True
        try:
            self.root.withdraw()
            for pan in self.chats.values():
                try:
                    pan.root.withdraw()
                except Exception:
                    pass
        except Exception:
            pass

    def _tray_restore(self):
        """托盘左键/菜单「打开」: 全部窗口回来."""
        self._hidden = False
        try:
            self.root.deiconify()
            self.root.lift()
            for pan in self.chats.values():
                try:
                    pan.root.deiconify()
                    pan.root.lift()
                except Exception:
                    pass
            self.root.focus_force()
        except Exception:
            pass

    def _tray_quit(self):
        """托盘菜单「退出」: 走正常退出路(mainloop 退 → main() 里 shutdown 收尾)."""
        try:
            self.root.destroy()
        except Exception:
            pass

    # ---- 同模型多窗(M8.7): 名册键=(label, 序号); 单扇=裸名, 多扇=每扇带 (1)(2) ----
    def _next_chat_no(self, label):
        nos = [no for lab, no in self.chats if lab == label]
        return (max(nos) + 1) if nos else 1

    def _chat_display(self, key):
        """窗口名: 该 label 只开一扇=裸名; ≥2 扇=每扇 label(n) —— 追踪用."""
        label, no = key
        if sum(1 for k in self.chats if k[0] == label) < 2:
            return label
        return "%s(%d)" % (label, no)

    def _chat_order(self):
        """名册展平: 同 label 的窗挨在一起(按首次出现序), 组内按序号."""
        out = []
        for lab, _no in self.chats:
            if lab not in [k[0] for k in out]:
                out.extend(sorted(k for k in self.chats if k[0] == lab))
        return out

    def _relabel_chats(self, label):
        """该 label 组名册有变: 重写组内每扇窗标题(开/关第二扇时其它扇补/摘序号)."""
        for k, pan in self.chats.items():
            if k[0] == label:
                try:
                    pan.root.title(self._chat_display(k))
                except tk.TclError:
                    pass

    # ---- 已开窗口列表: 点一项 = 把该窗口置顶; 同模型多扇带 (1)(2) 序号 ----
    def _refresh_open_windows(self):
        for w in self.open_row.winfo_children():
            w.destroy()
        tk.Label(self.open_row, text="已打开的窗口", bg=C["bg"], fg=C["dim"],
                 font=F(9)).pack(side="left", padx=(0, 10))
        if not self.chats:
            tk.Label(self.open_row, text="（暂无 —— 点上方「＋」开一个）",
                     bg=C["bg"], fg=C["dim"], font=F(9)).pack(side="left")
            return
        row = self.open_row
        n = 0
        for key in self._chat_order():          # 同模型的窗挨在一起(label 归组)
            if n and n % 4 == 0:
                row = tk.Frame(self.open_row, bg=C["bg"])
                row.pack(anchor="w", pady=(2, 0))
            n += 1
            b = FlatBtn(row, text=self._chat_display(key), relief="flat",
                          borderwidth=0, highlightthickness=0, font=F(10),
                          padx=10, pady=3, cursor="hand2", bg=C["panel2"],
                          fg=C["text"], activebackground="#e4e7ec",
                          activeforeground=C["text"],
                          command=lambda k=key: self._focus_chat(k))
            b.pack(side="left", padx=(0, 6))

    # ---- 聊天窗口(点「可调用 agent」的 ＋ = 每次都新开一扇独立窗口) ----
    def open_chat(self, label, resume=False):
        """每次调用都新开一扇 Toplevel(独立会话/trace/权限门) —— 同模型可并发多扇,
        名册键=(label, 序号), 同模型 ≥2 扇时窗口名带 (1)(2) 区分."""
        pc = self._provider_for(label)
        if pc is None:
            return None
        import perms as perms_mod
        import hooks as hooks_mod   # M25: 聊天窗吃 pre/post 钩子(快照, 新开窗生效)
        app = AgentApp(pc, cwd=self.args.cwd or os.getcwd(), quiet=True,
                       perms=perms_mod.Perms(auto="allow" if self.args.yes else "deny"),
                       hooks=hooks_mod.load_hooks(),
                       knobs=at_mod._collect_knobs(self.args),
                       resume=resume, mode="frontend", stream=True,
                       # M9.3 轮末自动记忆默认开; 设置页可关(settings.json chat 节)
                       auto_memory=(provider_mod.load_settings()
                                    .get("chat") or {}).get("auto_memory", True),
                       # M13.3: 轮末记忆激进度 —— 传 callable, 每轮现读 settings,
                       # 设置一改下一轮起对所有窗生效(不用新开窗; 当天实锤踩过这个坑)
                       memory_level=(lambda: (provider_mod.load_settings()
                                              .get("chat") or {})
                                     .get("memory_digest") or "standard"),
                       # M13.6: 同名覆盖策略(ask/keep/auto) —— 同样实时读
                       memory_overwrite=(lambda: (provider_mod.load_settings()
                                                  .get("chat") or {})
                                         .get("memory_overwrite") or "ask"))
        app.attach_mcp()
        key = (label, self._next_chat_no(label))
        top = tk.Toplevel(self.root)
        top.title(label)                       # 占位; 入名册后 _relabel_chats 定名
        off = 26 * (len(self.chats) % 8)       # 级联错位: 多扇不全叠在同一处
        top.geometry("980x720+%d+%d" % (70 + off, 50 + off))
        top.minsize(720, 480)
        top.configure(bg=C["bg"])
        top.report_callback_exception = self._on_toplevel_exc
        panel = SessionPanel(top, app, shell=self)
        app.subscribe(panel.sink)
        if app.perms is not None:
            app.perms.ask_fn = panel.ask_perm   # 每窗独立权限门, 确认框归属清晰
        # M-k2: ask_user 工具的选择通道; 挂在 app 上 —— resume/clear 重建 loop 也带上
        app.ask_user = panel.ask_user
        app.loop.ctx.ask_user = panel.ask_user
        # M13.2: platform 工具的界面直控通道(跳页/生成流水线)
        app.platform = panel.platform
        app.loop.ctx.platform = panel.platform
        # M14: spawn 指定模型的解析器("家/型号" → Provider 副本); 挂 app+ctx 双份
        # (app 那份供 resume/clear 重建 loop 时带上, ctx 那份供当前 loop 立即生效)
        app.sub_provider_fn = self._sub_provider_for
        app.loop.ctx.sub_provider_fn = self._sub_provider_for
        app.sub_models = (lambda: [x["label"] for x in self.available_models()])
        app.loop.ctx.sub_models = app.sub_models   # spawn 报错回喂候选清单用
        # M32: 视觉档候选清单(look_image 报错回喂/识图分身指路 —— 只列勾了「能看图」的;
        # 条目能力位或家级 Provider 位, 与 _imagegen_for 同一双源口径)
        app.sub_vision_models = (lambda: [
            x["label"] for x in self.available_models()
            if (x.get("entry") or {}).get("vision")
            or getattr(self.providers.get(x["name"]), "vision", False)])
        app.loop.ctx.sub_vision_models = app.sub_vision_models
        # M14: 分身是否允许用非当前对话模型(设置页开关; 实时读 —— 改后下一个 spawn 即生效)
        app.sub_allow_other = (lambda: bool((provider_mod.load_settings()
                                             .get("chat") or {})
                                            .get("sub_allow_other", False)))
        app.loop.ctx.sub_allow_other = app.sub_allow_other
        # M15: 画图档解析(条目勾「能画图」的才可用) + 视觉能力位(由 _provider_for 带着)
        app.image_gen = self._imagegen_for
        app.loop.set_image_gen(self._imagegen_for)
        top.protocol("WM_DELETE_WINDOW", lambda k=key: self._close_chat(k))
        self.chats[key] = panel
        self._relabel_chats(label)             # 组内 ≥2 扇: 每扇名补 (1)(2)(含本扇)
        self._focus_chat(key)
        self._refresh_bar()
        self._refresh_open_windows()
        self._refresh_nav()
        return panel

    def _focus_chat(self, key):
        top = self.chats[key].root
        try:
            top.deiconify()
            top.lift()
            top.focus_force()
        except tk.TclError:
            pass

    def _close_chat(self, key):
        """关窗 = 结束该对话: 停 UI 定时器 + 收敛 AgentApp(杀 MCP/落会话), 移出名册."""
        pan = self.chats.pop(key, None)
        if pan is None:
            return
        try:
            pan.stop()
        except Exception:
            pass
        try:
            pan.app.shutdown()
        except Exception:
            pass
        try:
            pan.root.destroy()
        except tk.TclError:
            pass
        self._relabel_chats(key[0])            # 组内只剩一扇: 摘序号回裸名
        self._refresh_bar()
        self._refresh_open_windows()
        self._refresh_nav()

    def _on_toplevel_exc(self, exc, val, tb):
        try:
            messagebox.showerror("agent-term 内部错误", "%s: %s" % (exc.__name__, val))
        except Exception:
            pass

    def refresh_memcols(self):
        """记忆库变更(新建卡): 广播刷新所有已开窗的卡列(已读状态是各窗自己的)."""
        for pan in self.chats.values():
            try:
                pan.refresh_cards()
            except Exception:
                pass

    def _provider_for(self, label):
        """label → 可发请求的 Provider 副本(型号/条目专用 key 按条目覆盖);
        不可用返 None. open_chat 与试车场生成器共用同一条解析路."""
        m = next((x for x in self.available_models() if x["label"] == label), None)
        if m is None:
            return None
        p = self.providers.get(m["name"])
        if p is None or not p.available:
            return None
        pc = copy.copy(p)
        pc.model = m["model"]
        entry = m.get("entry") or {}
        slot = m.get("key_slot") or entry.get("key_slot") or ""
        if slot:                               # 绑槽条目: 开窗时现查槽 key(改槽即同步)
            k = provider_mod.slot_key(m["name"], slot)
            if k:
                pc.key, pc.available, pc.key_from_store = k, True, True
            # 悬空槽 → 不动 = 回退家默认 key(与"条目无 key"行为一致)
        elif entry.get("key"):                 # 条目专用 key(同模型多 api 时用)
            pc.key, pc.available, pc.key_from_store = entry["key"], True, True
        if entry:                              # M15: 条目能力位(官方家自增档)
            pc.vision = bool(entry.get("vision"))
            pc.imagegen = bool(entry.get("imagegen"))
        return pc

    def _imagegen_for(self, spec):
        """M15: 画图档解析 —— spec("家/型号" 点名, 空=第一个) → {base_url,key,model}.
        只认勾了「能画图」的条目(custom 家看 Provider.imagegen, 自增档看条目字段);
        解析不到返 None(image_gen 侧回喂指路). key 只在本进程内存里流转, 绝不进事件."""
        cands = []
        for m in self.available_models():
            entry = m.get("entry") or {}
            p = self.providers.get(m["name"])
            if not (entry.get("imagegen") or getattr(p, "imagegen", False)):
                continue
            pc = self._provider_for(m["label"])
            if pc is not None and pc.available:
                cands.append((m["label"], pc))
        if not cands:
            return None
        spec = (spec or "").strip()
        pick = None
        if spec:
            low = spec.lower()
            for lab, pc in cands:              # 点名: 精确 label 或 家/型号 前缀(宽容)
                if lab.lower() == low or lab.lower().startswith(low + "（"):
                    pick = (lab, pc)
                    break
            if pick is None:
                return None
        else:
            pick = cands[0]
        pc = pick[1]
        return {"base_url": pc.base_url, "key": pc.key, "model": pc.model}

    def _sub_provider_for(self, spec):
        """M14: 分身的模型名解析(比 _provider_for 宽容). 模型只看得见工具描述里的
        示例写法("glm/glm-5.2"), 而用户在「可调用 agent」里的条目可能带 （槽名/备注）
        后缀 —— 精确 label 不中就按 家/型号 前缀匹配; 多命中取清单靠前者(env/首槽档
        优先). 无匹配返 None(spawn 侧回喂"先确认已加入我的模型")."""
        spec = (spec or "").strip()
        if not spec:
            return None
        p = self._provider_for(spec)           # ① 精确 label(模型照抄了用户说的全名)
        if p is not None:
            return p
        low = spec.lower()
        for m in self.available_models():      # ② 前缀: "glm/glm-5.2" 命中 "glm/glm-5.2（公司）"
            lab = m["label"].lower()
            if lab == low or lab.startswith(low + "（"):
                p = self._provider_for(m["label"])
                if p is not None:
                    return p
        return None

    # ---- 可调用 agent 清单(M8.4: 「可调用 agent」条的数据源) ----
    def available_models(self):
        """可调用 agent = 官方家每把 key(env + 命名槽)各一条 + 自增档 + 中转站. label = 家/型号（备注|槽名）.

        官方家的"默认档"看 settings 里的用户默认(设过默认立即反映), 否则用配置档.
        每把 key 一条入口: env 在场出裸条(现状); 命名槽出「家/型号（槽名）」条(带
        key_slot, 开窗时现查槽 key); 无 env 时首槽顶家默认档(无名首槽=裸条, 兼容存量).
        自增档带备注/专用 key/绑槽: label 附「（备注）」(同模型多 api 区分), entry 透传.
        label 撞名(槽名撞备注名)时后到者加 ·N —— AgentBar 以 label 为键, 防互相覆盖."""
        out, seen = [], set()
        models = provider_mod.load_models()
        slots_map = provider_mod.load_key_slots()
        for name, p in self.providers.items():
            if not p.available:
                continue
            dm = (self.settings.get("defaults") or {}).get(name) or p.model
            base = "%s/%s" % (name, dm)

            def emit(label, model, **extra):
                lab, n = label, 1
                while lab in seen:              # 撞名兜底: 后缀 ·2 ·3 …
                    n += 1
                    lab = "%s·%d" % (label, n)
                seen.add(lab)
                out.append({"label": lab, "name": name, "model": model, **extra})

            slots = slots_map.get(name) or []
            if p.key_env and provider_mod.key_source(p) == "env":
                emit(base, dm)                  # env 裸入口(现状)
                for s in slots:
                    if s["label"]:
                        emit("%s（%s）" % (base, s["label"]), dm, key_slot=s["label"])
            elif slots:                         # 无 env: 首槽 = 家默认档入口
                first = slots[0]
                if first["label"]:
                    emit("%s（%s）" % (base, first["label"]), dm, key_slot=first["label"])
                else:
                    emit(base, dm)
                for s in slots[1:]:
                    emit("%s（%s）" % (base, s["label"] or "未命名"), dm,
                         key_slot=s["label"])
            else:                               # 中转站/自定义(无 key_env 无槽): 自带 key
                emit(base, dm)
            if p.key_env:                       # 官方家: 家内自增档也算可选
                for m in models:
                    if m["provider"] == name and m["model"] != dm:
                        lab = m.get("label") or ""
                        emit("%s/%s%s" % (name, m["model"],
                                          ("（%s）" % lab) if lab else ""),
                             m["model"], entry=m)
        return out

    def on_models_changed(self):
        """模型库/默认档变更(模型页任何操作): 热刷导航与「可调用 agent」条, 免重启."""
        self.settings = provider_mod.load_settings()
        self._refresh_nav()
        self._refresh_bar()

    # ---- 选家(与 at.pick_provider 同链, 但没 key 返 None 不 die;
    #      优先 --provider > AT_PROVIDER > settings 里的默认家) ----
    def _pick(self):
        want = self.args.provider
        if want and want in self.providers:
            cand = self.providers[want]
        else:
            pref = os.environ.get("AT_PROVIDER") or (
                self.settings.get("preferred_provider") or "")
            cand = self.providers.get(pref) if pref else None
            if cand is None or not cand.available:
                cand = next((p for p in self.providers.values() if p.available), None)
        if cand is not None and cand.available:
            dm = (self.settings.get("defaults") or {}).get(cand.name, "")
            model = self.args.model or dm or cand.model
            if model != cand.model:
                cand = copy.copy(cand)        # 别把覆盖档写回共享 provider 对象
                cand.model = model
            return cand
        return None

    def shutdown(self):
        if self._tray is not None:        # M33: 托盘收尾(退图标/停轮询/消息线程退)
            try:
                self._tray.remove()
            except Exception:
                pass
        for pan in self.chats.values():
            try:
                pan.app.shutdown()
            except Exception:
                pass


def main(argv=None):
    ap = argparse.ArgumentParser(prog="frontend.py",
                                 description="agent-term 前端(会话/模型)")
    ap.add_argument("--provider", help="providers.json 里的家名")
    ap.add_argument("--model", help="覆盖默认型号")
    ap.add_argument("--cwd", help="agent 工作目录(默认当前目录)")
    ap.add_argument("--resume", action="store_true", help="续最近一次会话")
    ap.add_argument("--page",
                    choices=["chat", "models", "memlib", "factory", "skills",
                             "ledger", "custom", "rollback", "voice", "settings"],
                    help="启动进哪页(默认: 有可用家进会话, 没 key 进模型页)")
    ap.add_argument("--yes", action="store_true", help="默认放行写/执行")
    ap.add_argument("--effort")
    ap.add_argument("--temperature", type=float)
    ap.add_argument("--top-p", dest="top_p", type=float)
    ap.add_argument("--max-tokens", dest="max_tokens", type=int)
    ap.add_argument("--knob", action="append", metavar="K=V")
    args = ap.parse_args(argv)

    providers = provider_mod.load_providers()
    if not providers:
        at_mod.die("找不到 providers.json")

    root = TkinterDnD.Tk() if DND_OK else tk.Tk()   # M31: 装了可选包走 DnD 根窗
    print("[启动] 真拖拽: %s" % ("已启用(tkinterdnd2, 拖文件到聊天流/输入框)"
                                if DND_OK else
                                "未启用(缺 tkinterdnd2, 可用 Ctrl+C 文件 + Ctrl+V 插路径)"))
    root.title("agent-term")
    root.geometry("1160x800")
    root.minsize(880, 600)
    root.configure(bg=C["bg"])

    def on_cb_exc(exc, val, tb):        # pythonw 无 console, 异常必须弹窗(坑1)
        try:
            messagebox.showerror("agent-term 内部错误", "%s: %s" % (exc.__name__, val))
        except Exception:
            pass

    root.report_callback_exception = on_cb_exc
    shell = AppShell(root, providers, args)
    root.protocol("WM_DELETE_WINDOW", shell._on_root_close)   # M33: 可分流后台待机
    root.mainloop()
    shell.shutdown()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
