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
面板: 输入区 Ctrl+Enter 发送; 中断=当前模型请求返回后生效(非流式限制);
写/执行默认拦截回喂, 勾选"允许写/执行"放行; 压缩=手动 /compact.
"""
from __future__ import annotations

import argparse
import os
import queue
import sys
import threading
import tkinter as tk
from tkinter import messagebox

BASE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, BASE)

import at as at_mod                       # 复用 pick_provider / _collect_knobs
import provider as provider_mod
from driver import AgentApp

# 配色(显式深色: 跨平台一致, 不赌系统主题)
C = {
    "bg": "#17181c", "panel": "#1f2127", "border": "#32363f",
    "text": "#e6e8ee", "dim": "#8d93a1", "accent": "#4f8cff",
    "green": "#3fb27f", "red": "#e0564f", "yellow": "#d9a441",
    "tool": "#7fb3ff", "input": "#262932",
}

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


class Panel:
    """会话面板: 一窗 = 头栏(状态/动作) + 会话流(Text) + 输入区."""

    def __init__(self, root: tk.Tk, app: AgentApp):
        self.root = root
        self.app = app
        self.q: queue.Queue = queue.Queue()
        self.busy = False
        self._setup_window()
        self._build_widgets()
        self.refresh_header()
        self.root.after(120, self._drain)

    # ---- 窗口与异常兜底(pythonw 无 console, 异常必须弹窗, 坑1) ----
    def _setup_window(self):
        self.root.title("agent-term")
        self.root.geometry("1060x760")
        self.root.configure(bg=C["bg"])
        self.root.report_callback_exception = self._on_cb_exc

    def _on_cb_exc(self, exc, val, tb):
        try:
            messagebox.showerror("agent-term 内部错误", "%s: %s" % (exc.__name__, val))
        except Exception:
            pass

    # ---- 控件(纯 tk; 行 Frame 先建, 子控件以它为父, 坑7/8) ----
    def _build_widgets(self):
        head = tk.Frame(self.root, bg=C["panel"])
        head.pack(fill="x", padx=0, pady=0)
        tk.Label(head, text="agent-term", bg=C["panel"], fg=C["text"],
                 font=("default", 12, "bold")).pack(side="left", padx=(12, 8),
                                                    pady=8)
        self.meta = tk.Label(head, text="…", bg=C["panel"], fg=C["dim"])
        self.meta.pack(side="left", pady=8)
        self.dot = tk.Label(head, text="●", bg=C["panel"], fg=C["dim"])
        self.dot.pack(side="right", padx=(6, 12))
        self.btn_stop = tk.Button(head, text="中断", command=self.on_interrupt,
                                  bg=C["panel"], fg=C["text"],
                                  activebackground=C["border"],
                                  relief="flat", state="disabled")
        self.btn_stop.pack(side="right", padx=4, pady=6)
        tk.Button(head, text="压缩", command=self.on_compact, bg=C["panel"],
                  fg=C["text"], activebackground=C["border"], relief="flat"
                  ).pack(side="right", padx=4, pady=6)
        self.allow = tk.BooleanVar(value=getattr(self.app.perms, "auto", "") == "allow")
        tk.Checkbutton(head, text="允许写/执行", variable=self.allow,
                       command=self.on_toggle_perm, bg=C["panel"], fg=C["dim"],
                       activebackground=C["panel"], activeforeground=C["text"],
                       selectcolor=C["input"], relief="flat"
                       ).pack(side="right", padx=8)

        body = tk.Frame(self.root, bg=C["bg"])
        body.pack(fill="both", expand=True)
        self.chat = tk.Text(body, bg=C["bg"], fg=C["text"], wrap="word",
                            state="disabled", relief="flat", padx=14, pady=10,
                            font=("default", 11), spacing1=2, spacing3=2,
                            insertbackground=C["text"])
        bar = tk.Scrollbar(body, command=self.chat.yview)
        self.chat.configure(yscrollcommand=bar.set)
        bar.pack(side="right", fill="y")
        self.chat.pack(fill="both", expand=True)
        tags = {
            "user": {"foreground": C["accent"], "font": ("default", 11, "bold")},
            "assistant": {"foreground": C["text"]},
            "dim": {"foreground": C["dim"]},
            "tool": {"foreground": C["tool"]},
            "err": {"foreground": C["red"]},
            "warn": {"foreground": C["yellow"]},
            "todo_t": {"foreground": C["yellow"]},
            "todo_done": {"foreground": C["green"]},
            "todo_prog": {"foreground": C["yellow"]},
            "todo_pend": {"foreground": C["dim"]},
        }
        for name, cfg in tags.items():
            self.chat.tag_configure(name, **cfg)

        foot = tk.Frame(self.root, bg=C["panel"])
        foot.pack(fill="x")
        self.input = tk.Text(foot, height=3, bg=C["input"], fg=C["text"],
                             relief="flat", insertbackground=C["text"],
                             font=("default", 11), padx=10, pady=8)
        self.input.pack(side="left", fill="both", expand=True, padx=10, pady=10)
        self.input.bind("<Control-Return>", lambda e: (self.on_send(), "break")[1])
        self.input.bind("<Command-Return>", lambda e: (self.on_send(), "break")[1])
        self.btn_send = tk.Button(foot, text="发送\nCtrl+Enter", command=self.on_send,
                                  bg=C["accent"], fg="#fff", activebackground="#3d74d8",
                                  activeforeground="#fff", relief="flat",
                                  font=("default", 11, "bold"))
        self.btn_send.pack(side="left", fill="y", padx=(0, 10), pady=10)
        tk.Label(foot, text="写/执行默认拦截回喂 · 中断在当前请求返回后生效",
                 bg=C["panel"], fg=C["dim"], font=("default", 9)
                 ).pack(side="left", padx=(0, 10))

    # ---- 事件入口(worker 线程调用: 只入队, 不碰控件) ----
    def sink(self, ev):
        p = project(ev)
        if p is not None:
            self.q.put(p)

    # ---- UI 线程: 出队渲染 ----
    def _drain(self):
        try:
            while True:
                ev = self.q.get_nowait()
                self._render(ev)
        except queue.Empty:
            pass
        self.root.after(120, self._drain)

    def _insert(self, text, tag="assistant"):
        self.chat.configure(state="normal")
        self.chat.insert("end", text, tag)
        self.chat.configure(state="disabled")
        self.chat.see("end")

    def _render(self, ev):
        if ev.get("type") == "_busy_off":   # 内部信号: worker 收工(经队列=不跨线程碰控件)
            return self._render_busy_off()
        t = ev["type"]
        if t == "llm_request":              # 等待期反馈: glm 单轮 2~96s, 没这行像死机
            self._insert("◷ %s 请求中…\n" % (ev.get("model") or "?"), "dim")
            return
        if t == "_worker_error":
            self._insert("✗ 面板后台异常: %s\n" % (ev.get("repr") or ""), "err")
            return
        if t == "turn_start":
            self._insert("> %s\n\n" % ev["text"], "user")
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
                         "dim" if ev["ok"] else "err")
            content = (ev["content"] or "").strip()
            if content:
                shown = "\n".join(content.splitlines()[:8])
                if len(content.splitlines()) > 8:
                    shown += "\n…(截选前8行)"
                self._insert("  " + shown.replace("\n", "\n  ") + "\n",
                             "dim" if ev["ok"] else "err")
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
                mark, tag = marks.get(it.get("status"), ("[?]", "dim"))
                self._insert("  %s %s\n" % (mark, it.get("content", "")), tag)
            self._insert("\n")
        elif t == "turn_end":
            u = ev["usage"]
            self._insert("— %s 轮 · in %s / out %s tokens%s —\n\n"
                         % (ev["iters"], u.get("prompt_tokens", 0),
                            u.get("completion_tokens", 0),
                            " · 已中断" if ev["aborted"] else ""), "dim")
        elif t == "auto_compact":
            self._insert("⇄ 上下文已自动压缩\n", "dim")
        elif t == "error":
            self._insert("✗ %s: %s\n" % (ev["where"], ev["repr"]), "err")

    # ---- 头栏/动作 ----
    def refresh_header(self):
        p = self.app.provider
        self.meta.configure(text="%s/%s · 会话 %s" % (p.name, p.model,
                                                      self.app.session.sid))
        self.dot.configure(fg=C["green"] if self.busy else C["dim"])
        self.btn_stop.configure(state="normal" if self.busy else "disabled")
        self.btn_send.configure(state="normal" if not self.busy else "disabled")

    def _set_busy(self, on):
        self.busy = on
        self.refresh_header()

    def on_send(self):
        text = self.input.get("1.0", "end").strip()
        if not text or self.busy:
            return
        self.input.delete("1.0", "end")

        def run():
            try:
                self.app.send(text)
            except Exception as ex:         # worker 崩了不能静默(pythonw 无 console)
                import traceback
                self.q.put({"type": "_worker_error",
                            "repr": "%s: %s" % (type(ex).__name__, ex)
                                    + " | " + traceback.format_exc(limit=1)})
            finally:
                self.q.put({"type": "_busy_off"})

        self._set_busy(True)
        threading.Thread(target=run, daemon=True).start()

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
        if self.app.perms is not None:
            self.app.perms.auto = "allow" if self.allow.get() else "deny"

    # _busy_off 是内部信号: worker 收工, UI 恢复(经队列=不跨线程碰控件)
    def _render_busy_off(self):
        self._set_busy(False)


def main(argv=None):
    ap = argparse.ArgumentParser(prog="frontend.py",
                                 description="agent-term 会话面板(tkinter)")
    ap.add_argument("--provider", help="providers.json 里的家名")
    ap.add_argument("--model", help="覆盖默认型号")
    ap.add_argument("--cwd", help="agent 工作目录(默认当前目录)")
    ap.add_argument("--resume", action="store_true", help="续最近一次会话")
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
    p = at_mod.pick_provider(providers, args.provider)
    if args.model:
        p.model = args.model

    import perms as perms_mod
    app = AgentApp(p, cwd=args.cwd or os.getcwd(), quiet=True,
                   perms=perms_mod.Perms(auto="allow" if args.yes else "deny"),
                   knobs=at_mod._collect_knobs(args), resume=args.resume,
                   mode="frontend")
    app.attach_mcp()

    root = tk.Tk()
    panel = Panel(root, app)
    app.subscribe(panel.sink)
    root.protocol("WM_DELETE_WINDOW", root.destroy)
    root.mainloop()
    app.shutdown()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
