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
面板: Enter 发送 / Shift+Enter 或 Ctrl+Enter 换行(微信默认模式, IME 稳);
中断=当前模型请求返回后生效(非流式限制); 写/执行弹确认框, 胶囊开关=本会话全放行.
"""
from __future__ import annotations

import argparse
import copy
import json
import os
import queue
import sys
import threading
import time
import tkinter as tk
from tkinter import messagebox

BASE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, BASE)

import at as at_mod                       # 复用 pick_provider / _collect_knobs
import provider as provider_mod
from driver import AgentApp

# 配色: 白蓝黑(用户 2026-10-09 拍板) —— 白底为主, 蓝只做点睛(用户气泡/按钮/焦点), 黑字
C = {
    "bg": "#ffffff", "panel": "#ffffff", "panel2": "#f0f2f5",
    "border": "#e4e7ec", "text": "#181b20", "dim": "#71767f",
    "accent": "#2563eb", "accent2": "#1d4ed8",
    "userbg": "#2563eb", "usertext": "#ffffff", "asstbg": "#f2f4f7",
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


def mk_btn(parent, text, cmd, kind="ghost"):
    """统一按钮: ghost(浅灰)/accent(实心蓝)/danger(浅红). 带 hover 态(tk 原生无)."""
    if kind == "accent":
        bg, fg, hover = C["accent"], "#ffffff", C["accent2"]
    elif kind == "danger":
        bg, fg, hover = "#fdecec", C["red"], "#f8d7d7"
    else:
        bg, fg, hover = C["panel2"], C["text"], "#e4e7ec"
    b = tk.Button(parent, text=text, command=cmd, bg=bg, fg=fg,
                  activebackground=hover, activeforeground=fg, relief="flat",
                  borderwidth=0, highlightthickness=0, padx=13, pady=5,
                  font=F(10), cursor="hand2", disabledforeground="#b3b7bf")
    b.bind("<Enter>", lambda e: b.configure(bg=hover))
    b.bind("<Leave>", lambda e: b.configure(bg=bg))
    return b


class ScrollFrame(tk.Frame):
    """可滚动容器(模型页等长页面): 内容挂 `inner`, 高于视口时滚动条可拖.

    滚轮不抢别处: bind_all 常驻 + 回调里按指针位置判断(winfo_containing),
    指针不在本容器内直接放行 —— 聊天区 Text 自身的滚动不受影响."""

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
        self.canvas.bind_all("<MouseWheel>", self._on_wheel)   # 常驻; 指针判定防抢滚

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
    if t == "llm_request":
        return {"type": t, "model": d.get("model")}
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
        return {"type": t, "ok": bool(d.get("ok")),
                "content": (d.get("_content") or "")[:1200],
                "ms": d.get("duration_ms")}
    if t == "perm_decision":
        return {"type": t, "name": d.get("name"), "decision": d.get("decision")}
    if t == "todo_update":
        return {"type": t, "items": d.get("items") or []}
    if t == "turn_end":
        return {"type": t, "iters": d.get("iterations"),
                "usage": d.get("usage_total") or {}, "aborted": bool(d.get("aborted"))}
    if t == "auto_compact":
        return {"type": t}
    if t == "error":
        return {"type": t, "where": d.get("where"),
                "repr": (d.get("repr_") or "")[:200]}
    return None


class SessionPanel:
    """会话模块(M8.2: 支持同时调用多个模型 —— 同模型多路或不同模型并行).

    挂进 AppShell 内容区; 头栏(状态/动作) + 并行模型 pills + 会话流 + 输入区.
    并行实现: 每个选中模型一个独立 AgentApp(独立会话/trace), 同一提示各自整轮,
    事件经 wrapper sink 打 who 标签进同一条渲染队列; 用户气泡本地渲染一次."""

    def __init__(self, parent, app: AgentApp, shell=None):
        self.root = parent          # 容器 Frame; after/Toplevel 都能以它为锚
        self.app = app
        self.shell = shell          # AppShell(多模型工厂); None=单模型模式(测试)
        self.q: queue.Queue = queue.Queue()
        self.busy = False
        self.primary_label = "%s/%s" % (app.provider.name, app.provider.model)
        self.agents = {self.primary_label: app}   # label → AgentApp(懒建)
        self._selected = [self.primary_label]     # pills 选中(并行目标)
        self._turn_who = set()                    # 本轮已打头的模型(分块头去重)
        self._workers = 0
        self._build_widgets()
        self.refresh_header()
        self.root.after(120, self._drain)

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
        tk.Label(head, text=" agent-term", bg=C["bg"], fg=C["text"],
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
        self._build_pills()          # 并行模型多选行(单模型模式无此行)

        body = tk.Frame(self.root, bg=C["bg"])
        # body 的 pack 延后到输入区之后(见本方法底部): pack 按调用序分配空间,
        # 后 pack 的先被挤没 —— chat(tk.Text 自带大 reqheight) 若先 expand,
        # 缩窗时输入行会被吃成 1px / 顶出窗外("缩到最小输入行消失", 2026-10-09 实测).
        self.chat = tk.Text(body, bg=C["bg"], fg=C["text"], wrap="word",
                            state="disabled", relief="flat", padx=16, pady=10,
                            font=F(11), spacing1=1, spacing3=1,
                            insertbackground=C["text"], cursor="arrow",
                            highlightthickness=0, borderwidth=0,
                            selectbackground="#dbe7ff")
        bar = tk.Scrollbar(body, command=self.chat.yview, width=12,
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
            "who": {"foreground": C["accent"], "font": F(10, "bold"),
                    "lmargin1": 10, "spacing1": 6},
        }
        for name, cfg in tags.items():
            self.chat.tag_configure(name, **cfg)
        # 空状态引导(首条消息进来即销毁)
        self.welcome = tk.Label(
            body, justify="center", bg=C["bg"], fg=C["dim"], font=F(12),
            text="给 agent 派个活试试\n\n例如： 帮我看看这个目录里有什么文件\n"
                 "　　　 用 todo 列个两步计划并执行")
        self.welcome.place(relx=0.5, rely=0.42, anchor="center")

        # 输入区: 1px 描边环 + 聚焦变蓝(环变色, 控件本体仍白)
        foot = self.foot = tk.Frame(self.root, bg=C["bg"])
        foot.pack(side="bottom", fill="x", padx=22, pady=(6, 14))   # 先占底, 缩窗保命
        inputrow = tk.Frame(foot, bg=C["bg"])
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
        # 键位(微信默认模式): Enter=发送 · Ctrl/Cmd+Enter=换行 · Shift+Enter=换行.
        # 坑: 中文输入法会把 Shift+Enter 翻成无修饰的 Enter 再下发,
        # 单独绑 <Shift-Return> 拦不住 —— 在 <Return> 处理器里检查 Shift 位兜底.
        self.input.bind("<Return>", self._key_enter)
        self.input.bind("<Control-Return>", self._key_newline)
        self.input.bind("<Command-Return>", self._key_newline)
        self.btn_send = mk_btn(inputrow, "发 送", self.on_send, "accent")
        self.btn_send.configure(font=F(11, "bold"), padx=22, pady=10)
        self.btn_send.pack(side="left", fill="y", padx=(10, 0))
        tk.Label(foot, text="Enter 发送 · Shift+Enter / Ctrl+Enter 换行 · 写 / 执行类工具会弹确认框 · 中断在当前请求返回后生效",
                 bg=C["bg"], fg=C["dim"], font=F(9)).pack(anchor="w", pady=(7, 0))

        body.pack(fill="both", expand=True, padx=10, pady=(2, 2))   # 收尾: 填中间剩余

    # ---- 输入区键位 ----
    def _key_enter(self, event):
        if event.state & 0x0001:            # Shift 按住 → 换行(IME 吞位时的兜底)
            return self._key_newline(event)
        self.on_send()
        return "break"

    def _key_newline(self, event):
        self.input.insert("insert", "\n")
        self.input.see("insert")
        return "break"

    def _toggle_allow(self):
        """胶囊开关: 点击换底色(开=蓝底白字●, 关=灰底○)."""
        self._allow_all = not self._allow_all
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

    # ---- 事件入口(worker 线程调用: 只入队, 不碰控件) ----
    def sink(self, ev, who=None):
        """事件入口(worker 线程调用: 只入队, 不碰控件). who=并行路次的模型标签."""
        p = project(ev)
        if p is not None:
            p["who"] = who or self.primary_label
            self.q.put(p)

    # ---- 并行模型 pills ----
    def _build_pills(self):
        if self.shell is None:
            return
        models = self.shell.available_models()
        if not models:               # 空安全: 无可用家时无行可画(正常流程进不到这)
            return
        row = tk.Frame(self.root, bg=C["bg"])
        row.pack(fill="x", padx=22, pady=(0, 2))
        tk.Label(row, text="并行", bg=C["bg"], fg=C["dim"], font=F(9)).pack(side="left")
        self._model_btns = {}
        for m in models[:8]:
            label = m["label"]
            b = tk.Button(row, text=label, relief="flat", borderwidth=0,
                          highlightthickness=0, font=F(9), padx=10, pady=3,
                          cursor="hand2",
                          command=lambda l=label: self._toggle_model(l))
            b.pack(side="left", padx=(6, 0))
            self._model_btns[label] = b
        self._style_pills()

    def _toggle_model(self, label):
        if label in self._selected:
            if len(self._selected) > 1:          # 至少留一路
                self._selected.remove(label)
        elif label not in self._selected:
            self._selected.append(label)
        self._style_pills()

    def _style_pills(self):
        for label, b in getattr(self, "_model_btns", {}).items():
            on = label in self._selected
            b.configure(bg=C["accent"] if on else C["panel2"],
                        fg="#ffffff" if on else C["dim"],
                        activebackground=C["accent2"] if on else "#e4e7ec",
                        activeforeground="#ffffff" if on else C["text"])

    # ---- UI 线程: 出队渲染(busy 时顺带刷计时) ----
    def _drain(self):
        try:
            while True:
                ev = self.q.get_nowait()
                self._render(ev)
        except queue.Empty:
            pass
        if self.busy:
            self._tick_status()
        self.root.after(120, self._drain)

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
            return self._render_busy_off()
        if ev.get("type") == "_perm_ask":   # 控制消息: UI 线程弹框, 答案回传 worker
            try:
                ev["answer"]["v"] = self._perm_dialog(ev["tool"], ev["args"])
            except Exception:
                ev["answer"]["v"] = "deny"
            finally:
                ev["done"].set()
            return
        t = ev["type"]
        who = ev.get("who") or self.primary_label
        multi = len(self._selected) > 1
        if multi and who != self.primary_label and who not in self._turn_who:
            self._turn_who.add(who)         # 并行路次的分块头(每轮每模型一次)
            self._insert("▍ %s\n" % who, "who")
        if t == "llm_request":              # 等待期反馈: glm 单轮 2~96s, 没这行像死机
            self._insert("◷ %s 请求中…\n" % (who if multi else ev.get("model") or "?"),
                         "sys")
            return
        if t == "_worker_error":
            self._insert("✗ 面板后台异常[%s]: %s\n" % (who, ev.get("repr") or ""),
                         "err")
            return
        if t == "turn_start":
            return                          # 用户气泡在 on_send 里本地渲染(只一次)
        elif t == "llm_response":
            if ev["tools"]:
                self._insert("◦ 准备调用工具\n", "dim")
                if ev["text"]:
                    self._insert(ev["text"] + "\n", "dim")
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
        elif t == "perm_decision":
            if ev["decision"] != "allow":
                self._insert("⚠ 权限拦截: %s → %s(已回喂模型)\n"
                             % (ev["name"], ev["decision"]), "warn")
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

    # ---- 头栏/动作 ----
    def refresh_header(self):
        p = self.app.provider
        self.meta.configure(text="%s/%s · 会话 %s" % (p.name, p.model,
                                                      self.app.session.sid))
        self._tick_status()

    def _tick_status(self):
        if self.busy:
            secs = int(time.time() - getattr(self, "_busy_t0", time.time()))
            self.status.configure(text="● 工作中 %ds" % secs, fg=C["accent"])
        else:
            self.status.configure(text="● 空闲", fg=C["dim"])
        self.btn_stop.configure(state="normal" if self.busy else "disabled")
        self.btn_send.configure(state="normal" if not self.busy else "disabled")

    def _set_busy(self, on):
        self.busy = on
        if on:
            self._busy_t0 = time.time()
        self._tick_status()

    def on_send(self):
        text = self.input.get("1.0", "end").strip()
        if not text or self.busy:
            return
        self.input.delete("1.0", "end")
        self._insert("> %s\n\n" % text, "user")   # 用户气泡本地渲染一次
        self._turn_who = set()
        targets = []
        for label in self._selected:
            app = self.agents.get(label)
            if app is None and self.shell is not None:
                app = self.shell.make_agent(label)   # 并行路次懒建(独立会话/trace)
                if app is not None:
                    self.agents[label] = app
                    app.subscribe(lambda ev, w=label: self.sink(ev, w))
                    if app.perms is not None:
                        app.perms.ask_fn = self.ask_perm
            if app is not None:
                targets.append(app)
        if not targets:
            return
        self._workers = len(targets)
        self._set_busy(True)
        for app in targets:
            threading.Thread(target=self._run_one, args=(app, text),
                             daemon=True).start()

    def _run_one(self, app, text):
        try:
            app.send(text)
        except Exception as ex:         # worker 崩了不能静默(pythonw 无 console)
            import traceback
            self.q.put({"type": "_worker_error",
                        "who": "%s/%s" % (app.provider.name, app.provider.model),
                        "repr": "%s: %s" % (type(ex).__name__, ex)
                                + " | " + traceback.format_exc(limit=1)})
        finally:
            self.q.put({"type": "_busy_off"})

    def on_interrupt(self):
        for app in self.agents.values():   # 中断所有并行路次
            app.interrupt()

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

    # _busy_off 是内部信号: 一路 worker 收工(经队列=不跨线程碰控件), 全收完才解除 busy
    def _render_busy_off(self):
        self._workers = max(0, self._workers - 1)
        if self._workers == 0:
            self._set_busy(False)


class ModelPanel:
    """模型模块(M8.2): 模型库管理 + key 导入 + 中转站接入.

    三节: 我的模型(家默认档/自增档/中转站, 自增与中转可删) /
    新增模型(官方家 pills + 中转站 pill: base_url+名称+key) /
    API Key(每家导入·删除·测试). key 与模型条目都存 ~/.agent-term/ 下(仓库外);
    官方家连接配置仍以 providers.json 为准."""

    def __init__(self, parent, providers, on_change):
        self.parent = parent
        self.providers = providers
        self.on_change = on_change
        self.q: queue.Queue = queue.Queue()      # 测试线程 → UI(同一条线程铁律)
        self.entries = {}
        self.tests = {}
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
        for name, p in self.providers.items():
            if p.key_env:                      # 官方家才有 key_env; 中转站的 key 在条目里
                self._key_row(name, p)

    def _sec(self, text):
        bar = tk.Frame(self.parent, bg=C["bg"])
        bar.pack(fill="x", padx=30, pady=(16, 4))
        tk.Label(bar, text=text, bg=C["bg"], fg=C["text"],
                 font=F(11, "bold")).pack(side="left")
        tk.Frame(bar, bg=C["border"], height=1
                 ).pack(fill="x", side="bottom", pady=(7, 0))

    # ---- 我的模型 ----
    def _entries(self):
        """清单 = 官方家有 key 的默认档 + 家内自增档 + 中转站条目."""
        out = []
        models = provider_mod.load_models()
        listed = {(m["provider"], m["model"]) for m in models}
        for name, p in self.providers.items():
            if not p.key_env or not p.available:      # 官方家+有 key 才列默认档
                continue
            if (name, p.model) not in listed:
                out.append({"provider": name, "model": p.model,
                            "kind": "default", "name": name})
        for m in models:
            if m["provider"] == "custom" and m.get("base_url"):
                out.append({"provider": "custom", "model": m["model"], "kind": "custom",
                            "name": m.get("label") or ("中转-" + m["model"])})
            elif m["provider"] in self.providers:
                out.append({"provider": m["provider"], "model": m["model"],
                            "kind": "user", "name": m["provider"]})
        return out

    def _model_card(self, e):
        p = self.providers.get(e["name"])
        family = (p.family if p is not None else None) or (
            "中转站" if e["kind"] == "custom" else "-")
        card = tk.Frame(self.parent, bg=C["asstbg"])
        card.pack(fill="x", padx=30, pady=4)
        row = tk.Frame(card, bg=C["asstbg"])
        row.pack(fill="x", padx=14, pady=8)
        tk.Label(row, text=e["model"], bg=C["asstbg"], fg=C["text"],
                 font=F(11, "bold")).pack(side="left")
        kind_txt = {"default": "默认档", "user": "自增", "custom": "中转站"}[e["kind"]]
        tk.Label(row, text="%s · %s" % (e["name"], family), bg=C["asstbg"],
                 fg=C["dim"], font=F(9)).pack(side="left", padx=(10, 0))
        if e["kind"] == "default":
            tk.Label(row, text=kind_txt, bg=C["asstbg"], fg=C["dim"],
                     font=F(9)).pack(side="right")
        else:
            mk_btn(row, "删除", lambda e=e: self._del_model(e), "danger"
                   ).pack(side="right")
        src = provider_mod.key_source(p) if p is not None else (
            "store" if e["kind"] == "custom" else "")
        badge = {"env": ("● 环境变量", C["green"]), "store": ("● 可用", C["accent"]),
                 "": ("● 缺 key", C["dim"])}[src]
        tk.Label(row, text=badge[0], bg=C["asstbg"], fg=badge[1],
                 font=F(9)).pack(side="right", padx=(0, 12))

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
            b = tk.Button(r1, text=txt, command=lambda n=name: self._sel(n),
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
        self._hint(self.ent_label, "名称(中转站, 可空)")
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
        self._hint(self.ent_key, "API key(中转站必填; 官方家已有可留空)")
        mk_btn(r2, "保存", self._do_add, "accent").pack(side="left", padx=(8, 0))
        self.add_msg = tk.Label(r2, text="", bg=C["asstbg"], fg=C["dim"], font=F(9))
        self.add_msg.pack(side="left", padx=(10, 0))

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
        if self._pick == "__custom__":
            base = self._val(self.ent_base)
            label = self._val(self.ent_label)
            if not base.startswith("http"):
                self.add_msg.configure(text="中转站要填 Base URL(http…)", fg=C["yellow"])
                return
            label = label or ("中转-" + model)
            provider_mod.add_model("custom", model, label=label, base_url=base,
                                   key=key, family="OpenAI-compat")
            p = provider_mod.Provider(label, {"base_url": base, "model": model,
                                              "family": "OpenAI-compat", "key_env": ""})
            if key:
                p.key, p.available, p.key_from_store = key, True, True
            self.providers[label] = p
        else:
            name = self._pick
            if not name or name not in self.providers:
                self.add_msg.configure(text="先选家", fg=C["yellow"])
                return
            if key:
                provider_mod.save_key(name, key)
                p = self.providers[name]
                if provider_mod.key_source(p) != "env":
                    p.key, p.available, p.key_from_store = key, True, True
            provider_mod.add_model(name, model)
        self.on_change()
        self._rebuild()

    def _del_model(self, e):
        if e["kind"] == "custom":
            provider_mod.delete_model("custom", e["model"], label=e["name"])
            self.providers.pop(e["name"], None)
        else:
            provider_mod.delete_model(e["provider"], e["model"])
        self.on_change()
        self._rebuild()

    # ---- API Key ----
    def _key_row(self, name, p):
        card = tk.Frame(self.parent, bg=C["asstbg"])
        card.pack(fill="x", padx=30, pady=3)
        row = tk.Frame(card, bg=C["asstbg"])
        row.pack(fill="x", padx=14, pady=7)
        tk.Label(row, text=name, bg=C["asstbg"], fg=C["text"],
                 font=F(10, "bold"), width=12, anchor="w").pack(side="left")
        src = provider_mod.key_source(p)
        badge = {"env": ("● 环境变量", C["green"]), "store": ("● 本地导入", C["accent"]),
                 "": ("● 未配置", C["dim"])}[src]
        tk.Label(row, text=badge[0], bg=C["asstbg"], fg=badge[1],
                 font=F(9), width=10, anchor="w").pack(side="left")
        ent = tk.Entry(row, show="•", bg=C["input"], fg=C["text"],
                       insertbackground=C["text"], relief="flat", font=(MONO, 10),
                       width=34, highlightthickness=1,
                       highlightbackground=C["border"], highlightcolor=C["accent"])
        ent.pack(side="left", ipady=4, ipadx=6)
        self._hint(ent, "粘贴 %s" % p.key_env)
        self.entries[name] = ent
        mk_btn(row, "保存", lambda n=name, w=ent: self._save_key(n, w), "accent"
               ).pack(side="left", padx=(8, 0))
        if src == "store":
            mk_btn(row, "删除", lambda n=name: self._del_key(n), "danger"
                   ).pack(side="left", padx=(5, 0))
        mk_btn(row, "测试", lambda n=name: self._test(n)).pack(side="left", padx=(5, 0))
        lab = tk.Label(row, text="", bg=C["asstbg"], fg=C["dim"], font=F(9))
        lab.pack(side="left", padx=(8, 0))
        self.tests[name] = lab

    def _save_key(self, name, ent):
        key = self._val(ent)
        if not key:
            self.tests[name].configure(text="先粘贴 key 再保存", fg=C["yellow"])
            return
        provider_mod.save_key(name, key)
        p = self.providers[name]
        if provider_mod.key_source(p) != "env":
            p.key, p.available, p.key_from_store = key, True, True
        self.on_change()
        self._rebuild()

    def _del_key(self, name):
        provider_mod.delete_key(name)
        p = self.providers[name]
        if provider_mod.key_source(p) != "env":
            p.key, p.available, p.key_from_store = None, False, False
        self.on_change()
        self._rebuild()

    def _test(self, name):
        p = self.providers[name]
        if not p.available:
            self.tests[name].configure(text="未配置 key", fg=C["yellow"])
            return
        self.tests[name].configure(text="测试中…", fg=C["dim"])

        def run():
            try:
                out = provider_mod.probe({name: self.providers[name]}, name)
            except Exception as ex:
                out = "%s: %s" % (type(ex).__name__, ex)
            self.q.put((name, out))

        threading.Thread(target=run, daemon=True).start()

    def _drain(self):
        try:
            while True:
                name, out = self.q.get_nowait()
                ok = "ok" in out[:40]
                self.tests[name].configure(text=out[:60],
                                           fg=C["green"] if ok else C["red"])
        except queue.Empty:
            pass
        self.parent.after(200, self._drain)

    def _rebuild(self):
        for w in self.parent.winfo_children():
            w.destroy()
        self.entries = {}
        self.tests = {}
        self._build()


class AppShell:
    """容器页(M8.1): 左侧模块导航 + 右侧内容区.

    新用户无任何 key 时默认落在"模型"页先配 key; 有可用家则直接进"会话".
    会话模块(AgentApp+SessionPanel)懒装配 —— 没配 key 前不建会话不落空档."""

    MODULES = (("chat", "会  话"), ("models", "模  型"))

    def __init__(self, root: tk.Tk, providers, args):
        self.root = root
        self.providers = providers
        self.args = args
        self.agent_app = None
        self.panel = None
        self.frames = {}
        self.current = None
        self._build()
        want = getattr(args, "page", None) or ("chat" if self._pick() else "models")
        self.show(want)

    # ---- 布局 ----
    def _build(self):
        nav = tk.Frame(self.root, bg=C["panel2"])
        nav.pack(side="left", fill="y")
        nav.configure(width=176)
        nav.pack_propagate(False)
        tk.Label(nav, text="◆", bg=C["panel2"], fg=C["accent"],
                 font=F(14, "bold")).pack(anchor="w", padx=18, pady=(22, 0))
        tk.Label(nav, text=" agent-term", bg=C["panel2"], fg=C["text"],
                 font=F(12, "bold")).pack(anchor="w", padx=18)
        self.nav_btns = {}
        for key, label in self.MODULES:
            b = tk.Button(nav, text=label, command=lambda k=key: self.show(k),
                          anchor="w", relief="flat", borderwidth=0,
                          highlightthickness=0, font=F(11),
                          padx=16, pady=8, cursor="hand2")
            b.pack(fill="x", padx=10, pady=3)
            self.nav_btns[key] = b
        self.nav_foot = tk.Label(nav, text="", bg=C["panel2"], fg=C["dim"],
                                 font=F(9), justify="left", anchor="w", wraplength=150)
        self.nav_foot.pack(side="bottom", anchor="w", padx=16, pady=(0, 16))
        self.content = tk.Frame(self.root, bg=C["bg"])
        self.content.pack(side="left", fill="both", expand=True)
        self._refresh_nav()

    def _refresh_nav(self):
        for key, _ in self.MODULES:
            on = self.current == key
            self.nav_btns[key].configure(
                bg=C["accent"] if on else C["panel2"],
                fg="#ffffff" if on else C["text"],
                activebackground=C["accent2"] if on else "#e4e7ec",
                activeforeground="#ffffff" if on else C["text"])
        p = self._pick()
        self.nav_foot.configure(
            text=("未配置模型\n去\"模型\"导入 key" if p is None
                  else "%s/%s" % (p.name, p.model)))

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
            ModelPanel(fr.inner, self.providers, self.on_models_changed)
            self.frames["models"] = fr
        fr = self.frames[mod]
        fr.pack(fill="both", expand=True)
        self._refresh_nav()

    def ensure_agent(self):
        if self.panel is not None:
            return True
        p = self._pick()
        if p is None:
            return False
        import perms as perms_mod
        self.perms = perms_mod.Perms(auto="allow" if self.args.yes else "deny")
        self.agent_app = AgentApp(
            p, cwd=self.args.cwd or os.getcwd(), quiet=True,
            perms=self.perms,
            knobs=at_mod._collect_knobs(self.args),
            resume=getattr(self.args, "resume", False), mode="frontend")
        self.agent_app.attach_mcp()
        # 会话面板必须包一层 Frame 再进 content: frames["chat"] 若直接拿 content,
        # show("models") 的 pack_forget 会把整个右侧内容区摘掉, 模型页(建在
        # content 里)随之"什么都没有" —— 2026-10-09 用户实测 + 无头复现, 此坑修.
        chat_frame = tk.Frame(self.content, bg=C["bg"])
        self.panel = SessionPanel(chat_frame, self.agent_app, shell=self)
        self.frames["chat"] = chat_frame
        self.agent_app.subscribe(self.panel.sink)
        if self.agent_app.perms is not None:
            self.agent_app.perms.ask_fn = self.panel.ask_perm
        return True

    # ---- 多模型并行(M8.2): 可用模型清单 + 按标签造独立 AgentApp ----
    def available_models(self):
        """可选模型 = 官方家(有 key: 默认档+自增档) + 中转站条目. label = 家/型号."""
        out = []
        models = provider_mod.load_models()
        for name, p in self.providers.items():
            if not p.available:
                continue
            out.append({"label": "%s/%s" % (name, p.model),
                        "name": name, "model": p.model})
            if p.key_env:                       # 官方家: 家内自增档也算可选
                for m in models:
                    if m["provider"] == name and m["model"] != p.model:
                        out.append({"label": "%s/%s" % (name, m["model"]),
                                    "name": name, "model": m["model"]})
        return out

    def make_agent(self, label):
        """按 label 造一路并行 AgentApp(独立会话/trace, 共享权限门与旋钮)."""
        for m in self.available_models():
            if m["label"] != label:
                continue
            p = copy.copy(self.providers[m["name"]])
            p.model = m["model"]
            app = AgentApp(p, cwd=self.args.cwd or os.getcwd(), quiet=True,
                           perms=self.perms,
                           knobs=at_mod._collect_knobs(self.args),
                           mode="frontend-parallel")
            app.attach_mcp()
            return app
        return None

    def on_models_changed(self):
        self._refresh_nav()     # key 库变动: 刷导航底部; 会话已建不换家(重启生效)

    # ---- 选家(与 at.pick_provider 同链, 但没 key 返 None 不 die) ----
    def _pick(self):
        want = self.args.provider
        if want and want in self.providers:
            cand = self.providers[want]
        else:
            env_pick = os.environ.get("AT_PROVIDER")
            cand = (self.providers[env_pick]
                    if env_pick in self.providers else None)
            if cand is None or not cand.available:
                cand = next((p for p in self.providers.values() if p.available), None)
        if cand is not None and cand.available:
            if self.args.model:
                cand.model = self.args.model
            return cand
        return None

    def shutdown(self):
        if self.agent_app is not None:
            self.agent_app.shutdown()


def main(argv=None):
    ap = argparse.ArgumentParser(prog="frontend.py",
                                 description="agent-term 前端(会话/模型)")
    ap.add_argument("--provider", help="providers.json 里的家名")
    ap.add_argument("--model", help="覆盖默认型号")
    ap.add_argument("--cwd", help="agent 工作目录(默认当前目录)")
    ap.add_argument("--resume", action="store_true", help="续最近一次会话")
    ap.add_argument("--page", choices=["chat", "models"],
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

    root = tk.Tk()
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
    root.protocol("WM_DELETE_WINDOW", root.destroy)
    root.mainloop()
    shell.shutdown()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
