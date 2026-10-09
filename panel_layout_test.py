# -*- coding: utf-8 -*-
"""panel_layout_test.py — 会话面板布局回归(缩窗输入行存活 + 页面切换).

点检的坑(pack 顺序): chat(tk.Text 自带大 reqheight) 若先于输入区 expand,
窗口高度不足时输入区被挤到窗口外/压成 0 —— 用户实测"上下缩到最小, 输入行消失".
断言: 三种窗口高度下输入框都可见(高度 > 30px), 输入区贴住容器底边.
修复前跑 = FAIL, 修复后 = PASS. 仅需能建 Tk, 不联网不花钱.
"""
from __future__ import annotations

import os
import sys
import time

BASE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, BASE)
os.chdir(BASE)

import argparse  # noqa: E402
import tkinter as tk  # noqa: E402
import _verify  # noqa: E402
import frontend as fe  # noqa: E402
import mcpclient  # noqa: E402
import perms as perms_mod  # noqa: E402
import provider as pm  # noqa: E402
from driver import AgentApp  # noqa: E402

mcpclient.boot_mcp = lambda reg=None, *a, **k: []   # 打桩: 切换场景不挂真 MCP 子进程
pm.fetch_models = lambda p, timeout=30: ["m1", "m2"]   # 打桩: 模型页不联网


def build_panel(root):
    root.report_callback_exception = lambda *a: None   # destroy 后残留 after 的 Tcl 噪音, 测试静音
    fp = _verify.FakeProvider([{"content": "ok"}])
    app = AgentApp(fp, cwd=BASE, quiet=True, perms=perms_mod.Perms(auto="deny"))
    holder = tk.Frame(root, bg=fe.C["bg"])
    holder.pack(fill="both", expand=True)
    return fe.SessionPanel(holder, app)


def pump(root, n=30):
    for _ in range(n):
        root.update_idletasks()
        root.update()
        time.sleep(0.03)


def check(root, panel, H, label):
    root.geometry("900x%d" % H)
    panel.meta.configure(text="deepseek/deepseek-flash · …174639_00bc")  # 模拟长 meta
    pump(root)
    inp = panel.input
    foot = panel.foot
    holder_h = panel.root.winfo_height()     # foot 的坐标系父级(容器)
    ih, fy, fh = inp.winfo_height(), foot.winfo_y(), foot.winfo_height()
    bad = []
    if ih < 30:
        bad.append("输入框高度只剩 %dpx" % ih)
    if not foot.winfo_ismapped():
        bad.append("输入区未映射")
    if fy + fh > holder_h + 2:
        bad.append("输入区底边越界(y=%d h=%d 容器=%d)" % (fy, fh, holder_h))
    b = panel.btn_allow
    if b.winfo_width() < b.winfo_reqwidth():
        bad.append("头栏按钮被挤压(%d<%d)" % (b.winfo_width(), b.winfo_reqwidth()))
    print("[%s] 窗口高=%d: 输入框h=%d 输入区(y=%d,h=%d) 容器h=%d -> %s"
          % (label, H, ih, fy, fh, holder_h, "OK" if not bad else "FAIL: " + "; ".join(bad)))
    return not bad


def check_switch():
    """页面切换回归: 会话→模型→会话, 右侧内容区必须存活.

    2026-10-09 修的坑: frames["chat"] 曾直接指向 content 本体, show("models")
    的 pack_forget 会把整个内容区摘掉 → 模型页"什么都没有"(用户实测)."""
    root = tk.Tk()
    root.report_callback_exception = lambda *a: None   # 同上, 静音 destroy 后残留 after
    root.geometry("1160x800")
    prov = {"fake": pm.Provider("fake", {"base_url": "http://x.invalid", "model": "m1"})}
    prov["fake"].key = "sk-test"
    prov["fake"].available = True
    args = argparse.Namespace(cwd=BASE, yes=False, provider=None, model=None,
                              effort=None, temperature=None, top_p=None,
                              max_tokens=None, knob=None, resume=False, page=None)
    shell = fe.AppShell(root, prov, args)
    pump(root)
    ok = True
    for page in ("models", "chat", "models"):
        shell.show(page)
        pump(root)
        content_m = shell.content.winfo_ismapped()
        fr = shell.frames.get(page)
        fr_m = fr.winfo_ismapped() if fr is not None else False
        print("[切换] show(%s): content映射=%d 页面映射=%d -> %s"
              % (page, content_m, fr_m, "OK" if (content_m and fr_m) else "FAIL"))
        ok &= bool(content_m and fr_m)
    root.destroy()
    return ok


def check_scroll():
    """模型页滚动回归: 矮窗下内容超高时 ScrollFrame 可滚(scrollregion 覆盖内容)."""
    root = tk.Tk()
    root.report_callback_exception = lambda *a: None
    root.geometry("880x300")            # 矮窗: 模型页内容必然超高(留足差值)
    prov = {"fake": pm.Provider("fake", {"base_url": "http://x.invalid", "model": "m1"})}
    prov["fake"].key = "sk-test"
    prov["fake"].available = True
    args = argparse.Namespace(cwd=BASE, yes=False, provider=None, model=None,
                              effort=None, temperature=None, top_p=None,
                              max_tokens=None, knob=None, resume=False, page=None)
    shell = fe.AppShell(root, prov, args)
    shell.show("models")
    pump(root)
    sf = shell.frames.get("models")
    if not isinstance(sf, fe.ScrollFrame):
        print("[滚动] 模型页未用 ScrollFrame -> FAIL")
        root.destroy()
        return False
    inner_h = sf.inner.winfo_reqheight()
    view_h = sf.canvas.winfo_height()
    region = sf.canvas.bbox("all")
    y0 = sf.canvas.yview()[0]
    sf.canvas.yview_scroll(3, "units")   # 滚轮回调=指针判定外壳, 滚动本体同此
    pump(root, 6)
    y1 = sf.canvas.yview()[0]
    ok = (inner_h > view_h) and region and region[3] >= inner_h - 5 and y1 > y0
    print("[滚动] 内容高=%d 视口高=%d scrollregion底=%s 滚动前y=%.3f 后y=%.3f -> %s"
          % (inner_h, view_h, region[3] if region else "-", y0, y1,
             "OK" if ok else "FAIL"))
    root.destroy()
    return ok


def main():
    root = tk.Tk()
    root.geometry("900x600")
    panel = build_panel(root)
    pump(root)
    ok = True
    ok &= check(root, panel, 600, "初始")
    ok &= check(root, panel, 320, "缩到最小")
    ok &= check(root, panel, 180, "极端压缩")
    root.destroy()
    ok &= check_switch()
    ok &= check_scroll()
    print("PANEL LAYOUT " + ("PASS" if ok else "FAIL"))
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
