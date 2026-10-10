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
M6: 聊天窗口默认 SSE 流式(正文逐字, 思考流暗色); 中断在当前请求返回后生效;
M8.8: 忙时 Enter 自动排队(收工续发, 排队条点击清空);
写/执行弹确认框, 胶囊开关=本会话全放行.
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
    """一个聊天页面(单模型单路) —— 多聊天编排在 AppShell(点"可调用 agent"开新页).

    只管自己这一页: 头栏(状态/动作) + 会话流 + 输入区; 用户气泡本地渲染一次."""

    def __init__(self, parent, app: AgentApp, shell=None):
        self.root = parent          # 容器 Frame; after/Toplevel 都能以它为锚
        self.app = app
        self.shell = shell          # AppShell(多模型工厂); None=单模型模式(测试)
        self.q: queue.Queue = queue.Queue()
        self.busy = False
        self._streamed = False    # M6: 本响应的增量已渲染过(llm_response 不重打正文)
        self.primary_label = "%s/%s" % (app.provider.name, app.provider.model)
        self._build_widgets()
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
        # 键位(微信默认模式): Enter=发送 · Ctrl/Cmd+Enter=换行 · Shift+Enter=换行.
        # 坑: 中文输入法会把 Shift+Enter 翻成无修饰的 Enter 再下发,
        # 单独绑 <Shift-Return> 拦不住 —— 在 <Return> 处理器里检查 Shift 位兜底.
        self.input.bind("<Return>", self._key_enter)
        self.input.bind("<Control-Return>", self._key_newline)
        self.input.bind("<Command-Return>", self._key_newline)
        self.btn_send = mk_btn(inputrow, "发 送", self.on_send, "accent")
        self.btn_send.configure(font=F(11, "bold"), padx=22, pady=10)
        self.btn_send.pack(side="left", fill="y", padx=(10, 0))
        tk.Label(foot, text="Enter 发送(忙时自动排队) · Shift+Enter / Ctrl+Enter 换行 · 写 / 执行类工具会弹确认框 · 中断在当前请求返回后生效",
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
        if self.busy:
            self._tick_status()
        self._after = self.root.after(120, self._drain)

    def stop(self):
        """关窗前停掉 UI 轮询(取消 after; 其余收敛由 AppShell._close_chat 负责)."""
        try:
            self.root.after_cancel(getattr(self, "_after", None))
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
        self.meta.configure(text="%s · …%s"      # 短格式: 长文本会把头栏按钮挤出窗
                            % (p.model, self.app.session.sid[-8:]))
        self._tick_status()

    def _tick_status(self):
        if self.busy:
            secs = int(time.time() - getattr(self, "_busy_t0", time.time()))
            self.status.configure(text="● 工作中 %ds" % secs, fg=C["accent"])
        else:
            self.status.configure(text="● 空闲", fg=C["dim"])
        self.btn_stop.configure(state="normal" if self.busy else "disabled")
        # 发送键不再随 busy 禁用: 忙时点击/Enter = 排队(M8.8)

    def _set_busy(self, on):
        self.busy = on
        if on:
            self._busy_t0 = time.time()
        self._tick_status()

    def on_send(self):
        text = self.input.get("1.0", "end").strip()
        if not text:
            return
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
        try:
            self.app.send(text)
        except Exception as ex:         # worker 崩了不能静默(pythonw 无 console)
            import traceback
            self.q.put({"type": "_worker_error",
                        "repr": "%s: %s" % (type(ex).__name__, ex)
                                + " | " + traceback.format_exc(limit=1)})
        finally:
            self.q.put({"type": "_busy_off"})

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

    # _busy_off 是内部信号: worker 收工(经队列=不跨线程碰控件)
    def _render_busy_off(self):
        self._set_busy(False)
        if self._queue:                     # M8.8: 排队消息, 上轮收工(含中断)即续发队首
            self._launch(self._queue.pop(0))
            self._refresh_queue_label()


class ModelPanel:
    """模型模块(M8.4): 模型库管理 + key 导入 + 中转站接入 + 真实模型清单.

    三节: 我的模型(家默认档/自增档/中转站, 可删除·可设默认) /
    新增模型(官方家 pills + 中转站 pill: base_url+名称+key) /
    API Key(每家导入·删除·测试; 有 key 自动拉 /models 清单 → chips 点选加入).
    key 与模型条目都存 ~/.agent-term/ 下(仓库外); 官方家连接配置仍以 providers.json
    为准; "设默认"存 settings.json(不动共享的 providers.json)."""

    def __init__(self, parent, providers, on_change, cache=None):
        self.parent = parent
        self.providers = providers
        self.on_change = on_change
        self.cache = cache if cache is not None else {}   # 家名→{ids|err}; AppShell 持有
        self.q: queue.Queue = queue.Queue()      # 后台线程 → UI(同一条线程铁律)
        self.entries = {}
        self.tests = {}
        self._chip_holders = {}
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
                                     font=F(9), justify="left")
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
                            "kind": "user", "name": m["provider"],
                            "label": m.get("label") or ""})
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
        if e["kind"] == "default":
            tk.Label(row, text=kind_txt, bg=C["asstbg"], fg=C["dim"],
                     font=F(9)).pack(side="right")
        else:
            mk_btn(row, "删除", lambda e=e: self._del_model(e), "danger"
                   ).pack(side="right")
        if e["kind"] != "custom":              # 官方家档可设默认(中转站条目自带配置)
            mk_btn(row, "设为默认", lambda e=e: self._set_default(e)
                   ).pack(side="right", padx=(0, 6))
        src = provider_mod.key_source(p) if p is not None else (
            "store" if e["kind"] == "custom" else "")
        badge = {"env": ("● 环境变量", C["green"]), "store": ("● 可用", C["accent"]),
                 "": ("● 缺 key", C["dim"])}[src]
        tk.Label(row, text=badge[0], bg=C["asstbg"], fg=badge[1],
                 font=F(9)).pack(side="right", padx=(0, 12))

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
            label = self._val(self.ent_label)   # 备注(可空): 同模型多 key 时区分
            provider_mod.add_model(name, model, label=label, key=key)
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
        holder = tk.Frame(card, bg=C["bg"])    # 该家的"真实可调模型"chips 容器
        holder.pack(fill="x", padx=14, pady=(0, 6))
        self._chip_holders[name] = holder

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
            self.q.put({"kind": "test", "name": name, "out": out})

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
        """渲染某家的模型 chips: 点亮 = 已加入(会出现在会话页「可调用 agent」)."""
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
        listed = {(m["provider"], m["model"]) for m in provider_mod.load_models()
                  if not m.get("label") and not m.get("key")}   # 点亮只看裸条目
        row = None
        for i, mid in enumerate(ids):
            if i % 6 == 0:
                row = tk.Frame(holder, bg=C["bg"])
                row.pack(anchor="w", pady=(1, 0))
            on = (name, mid) in listed
            b = tk.Button(row, text=mid, relief="flat", borderwidth=0,
                          highlightthickness=0, font=F(9), padx=9, pady=2,
                          cursor="hand2",
                          command=lambda n=name, m=mid: self._toggle_model_pick(n, m))
            b.configure(bg=C["accent"] if on else C["panel2"],
                        fg="#ffffff" if on else C["text"],
                        activebackground=C["accent2"] if on else "#e4e7ec",
                        activeforeground="#ffffff" if on else C["text"])
            b.pack(side="left", padx=(0, 4))
        tk.Label(holder, text="点亮 = 加入「我的模型」(会话页「可调用 agent」出现, 即点即用)",
                 bg=C["bg"], fg=C["dim"], font=F(8)).pack(anchor="w", pady=(2, 0))

    def _retry_fetch(self, name):
        self.cache.pop(name, None)
        self._start_fetch(name, self.providers[name])

    def _toggle_model_pick(self, name, model):
        """点 chip: 增删"裸条目"(无备注/无专用 key); 当场热生效(免重启).

        带备注的条目(同模型多 api)请在上方卡片上管理, 不在此处误伤."""
        listed = provider_mod.load_models()
        bare = any(m["provider"] == name and m["model"] == model
                   and not m.get("label") and not m.get("key") for m in listed)
        if bare:
            provider_mod.save_models(
                [m for m in listed
                 if not (m["provider"] == name and m["model"] == model
                         and not m.get("label") and not m.get("key"))])
        else:
            provider_mod.add_model(name, model)
        self.on_change()                       # 热刷: 导航 + 「可调用 agent」条
        self._rebuild()                        # 重绘本页(缓存已在, 不重拉)

    def _drain(self):
        try:
            while True:
                msg = self.q.get_nowait()
                if msg.get("kind") == "test":
                    lab = self.tests.get(msg["name"])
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


class AppShell:
    """容器页(M8.1): 左侧模块导航 + 右侧内容区; 聊天=独立窗口(Toplevel, M8.5).

    同一模型可并发开多扇窗(M8.7): 名册键=(label, 序号), 同模型 ≥2 扇时
    窗口名带 (1)(2) 区分, 只剩一扇回裸名. 启动不自动弹窗(--resume 例外);
    聊天窗口(AgentApp+SessionPanel)懒装配 —— 没配 key 前不建会话不落空档."""

    MODULES = (("chat", "会  话"), ("models", "模  型"))

    def __init__(self, root: tk.Tk, providers, args):
        self.root = root
        self.providers = providers
        self.args = args
        self.settings = provider_mod.load_settings()   # 默认家/档(M8.4)
        self.chats = {}          # (label, 序号) → SessionPanel: 同模型可开多扇(M8.7)
        self.models_cache = {}   # 家名 → /models 拉取结果(模型页免重复拉)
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
        # chat 页(M8.5): 「可调用 agent」条(每项 = 模型名 + ＋按钮) + 引导.
        # 聊天本身 = 独立窗口(Toplevel); frames["chat"] 必须是 content 的独立子
        # Frame —— 若直接拿 content 当页, show("models") 的 pack_forget 会连窝端
        # (2026-10-09 修的坑).
        chat_frame = tk.Frame(self.content, bg=C["bg"])
        self.frames["chat"] = chat_frame
        self.bar_row = tk.Frame(chat_frame, bg=C["bg"])
        self.bar_row.pack(fill="x", padx=22, pady=(10, 2))
        self._refresh_bar()                    # 初始就渲染(修: 首屏曾空, 切页才被触发)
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
        for key, _ in self.MODULES:
            on = self.current == key
            self.nav_btns[key].configure(
                bg=C["accent"] if on else C["panel2"],
                fg="#ffffff" if on else C["text"],
                activebackground=C["accent2"] if on else "#e4e7ec",
                activeforeground="#ffffff" if on else C["text"])
        p = self._pick()
        self.nav_foot.configure(
            text=("未配置模型\n去\"模型\"导入 key" if p is None else ""))

    # ---- 「可调用 agent」条: 模型名(text) + ＋按钮(点击=开一个聊天窗口) ----
    def _refresh_bar(self):
        for w in self.bar_row.winfo_children():
            w.destroy()
        self._bar_btns = {}
        row = tk.Frame(self.bar_row, bg=C["bg"])
        row.pack(anchor="w", pady=(2, 0))
        tk.Label(row, text="可调用 agent", bg=C["bg"], fg=C["dim"],
                 font=F(9)).pack(side="left", padx=(0, 10))
        n = 0
        for m in self.available_models():
            if n and n % 4 == 0:               # 每行 4 个(模型多时自动折行)
                row = tk.Frame(self.bar_row, bg=C["bg"])
                row.pack(anchor="w", pady=(2, 0))
            n += 1
            cell = tk.Frame(row, bg=C["bg"])
            cell.pack(side="left", padx=(0, 14))
            tk.Label(cell, text=m["label"], bg=C["bg"], fg=C["text"],
                     font=F(10)).pack(side="left")
            b = tk.Button(cell, text="＋", relief="flat", borderwidth=0,
                          highlightthickness=0, font=F(10, "bold"),
                          padx=7, pady=0, cursor="hand2",
                          bg=C["accent"], fg="#ffffff",
                          activebackground=C["accent2"], activeforeground="#ffffff",
                          command=lambda l=m["label"]: self.open_chat(l))
            b.pack(side="left", padx=(5, 0))
            self._bar_btns[m["label"]] = b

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
            ModelPanel(fr.inner, self.providers, self.on_models_changed,
                       cache=self.models_cache)
            self.frames["models"] = fr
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
            b = tk.Button(row, text=self._chat_display(key), relief="flat",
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
        m = next((x for x in self.available_models() if x["label"] == label), None)
        if m is None:
            return None
        p = self.providers.get(m["name"])
        if p is None or not p.available:
            return None
        import perms as perms_mod
        pc = copy.copy(p)
        pc.model = m["model"]
        entry = m.get("entry") or {}
        if entry.get("key"):                   # 条目专用 key(同模型多 api 时用)
            pc.key, pc.available, pc.key_from_store = entry["key"], True, True
        app = AgentApp(pc, cwd=self.args.cwd or os.getcwd(), quiet=True,
                       perms=perms_mod.Perms(auto="allow" if self.args.yes else "deny"),
                       knobs=at_mod._collect_knobs(self.args),
                       resume=resume, mode="frontend", stream=True)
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

    # ---- 可调用 agent 清单(M8.4: 「可调用 agent」条的数据源) ----
    def available_models(self):
        """可调用 agent = 官方家(有 key: 默认档+自增档) + 中转站条目. label = 家/型号.

        官方家的"默认档"看 settings 里的用户默认(设过默认立即反映), 否则用配置档.
        自增档带备注/专用 key: label 附「（备注）」(同模型多 api 区分), entry 透传给
        open_chat 使用."""
        out = []
        models = provider_mod.load_models()
        for name, p in self.providers.items():
            if not p.available:
                continue
            dm = (self.settings.get("defaults") or {}).get(name) or p.model
            out.append({"label": "%s/%s" % (name, dm), "name": name, "model": dm})
            if p.key_env:                       # 官方家: 家内自增档也算可选
                for m in models:
                    if m["provider"] == name and m["model"] != dm:
                        lab = m.get("label") or ""
                        out.append({"label": "%s/%s%s" % (
                                        name, m["model"],
                                        ("（%s）" % lab) if lab else ""),
                                    "name": name, "model": m["model"], "entry": m})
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
