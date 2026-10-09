# -*- coding: utf-8 -*-
"""run/panel_smoke.py — tkinter 面板无头冒烟(需显示环境, 不进 _verify 回归网).

FakeProvider 驱动三段:
  1. 手动事件渲染 + 真发送(worker线程全链路) + busy 复位
  2. 权限询问: 打桩弹框返 always → 会话 always 表记入, 二次同工具不再问
  3. 本会话全放行勾选 → bash 直接放行真执行(echo)
"""
from __future__ import annotations

import json
import os
import sys
import threading
import time

BASE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, BASE)
os.chdir(BASE)

import tkinter as tk  # noqa: E402
import _verify  # noqa: E402
import frontend as fe  # noqa: E402
import perms as perms_mod  # noqa: E402
from driver import AgentApp  # noqa: E402


def pump(root, seconds):
    end = time.time() + seconds
    while time.time() < end:
        root.update()
        time.sleep(0.02)


def main():
    fp = _verify.FakeProvider([
        {"content": "", "tool_calls": [
            {"id": "c1", "type": "function",
             "function": {"name": "todo",
                          "arguments": json.dumps(
                              {"items": [{"content": "一步", "status": "done"}]},
                              ensure_ascii=False)}}]},
        {"content": "答案: 2"},
        {"content": "", "tool_calls": [
            {"id": "c2", "type": "function",
             "function": {"name": "bash",
                          "arguments": json.dumps({"command": "echo panel_ok"},
                                                   ensure_ascii=False)}}]},
        {"content": "命令已执行"},
    ])
    app = AgentApp(fp, cwd=BASE, quiet=True, perms=perms_mod.Perms(ask_fn=None,
                                                                  auto="deny"))
    root = tk.Tk()
    root.withdraw()
    holder = tk.Frame(root)                 # M8.1: 面板挂容器, 不再独占窗口
    panel = fe.SessionPanel(holder, app)
    app.subscribe(panel.sink)
    app.perms.ask_fn = panel.ask_perm       # 与 AppShell.ensure_agent 同款接线

    # ---- 1) 手动事件 + 真发送(turn_start 已改为本地渲染, 事件流里应被跳过) ----
    for ev in [
        {"seq": 2, "type": "perm_decision", "data": {"name": "bash",
                                                     "decision": "deny"}},
        {"seq": 9, "type": "turn_start", "data": {"user_text": "不应出现的重复行"}},
    ]:
        panel.sink(ev)
    panel.input.insert("1.0", "1+1?")
    panel.on_send()
    t0 = time.time()
    while panel.busy and time.time() - t0 < 10:
        root.update()
        time.sleep(0.03)
    pump(root, 0.3)
    body = panel.chat.get("1.0", "end")
    missing = [n for n in ["⚠ 权限拦截", "> 1+1?", "● todo",
                           "☑ 任务清单", "[x] 一步", "⎿ ok", "答案: 2", "— 2 轮"]
               if n not in body]
    assert "不应出现的重复行" not in body, "turn_start 未跳过(应本地渲染)"
    assert not panel.busy, "busy 未复位"
    if missing:
        print("PANEL SMOKE FAIL(1) missing=%r" % missing)
        return 1

    # ---- 2) 询问流: 打桩弹框返 always, 走 perms.decide 全链路(always 入表在 decide) ----
    panel._allow_all = False
    panel._perm_dialog = lambda tool, args: "always"
    res = {}

    def decide():
        res["r"] = app.perms.decide({"name": "bash", "risk": "exec"},
                                    {"command": "x"})
    t = threading.Thread(target=decide)
    t.start()
    while t.is_alive():
        root.update()
        time.sleep(0.02)
    verdict, by = res.get("r", ("?", "?"))
    if verdict != "allow" or by != "user-always" or "bash" not in app.perms.always:
        print("PANEL SMOKE FAIL(2) verdict=%s by=%s always=%s"
              % (verdict, by, app.perms.always))
        return 1
    # always 表生效: 同工具再问直接放行(不再弹=不再走 ask_fn)
    called = {"n": 0}
    panel._perm_dialog = lambda tool, args: called.__setitem__("n", called["n"] + 1) or "deny"
    verdict, by = app.perms.decide({"name": "bash", "risk": "exec"}, {})
    if verdict != "allow" or called["n"]:
        print("PANEL SMOKE FAIL(2b) verdict=%s by=%s dialogs=%d" % (verdict, by, called["n"]))
        return 1

    # ---- 3) 全放行勾选 → bash 真执行 ----
    panel._allow_all = True
    panel.input.insert("1.0", "跑个 echo")
    panel.on_send()
    t0 = time.time()
    while panel.busy and time.time() - t0 < 15:
        root.update()
        time.sleep(0.03)
    pump(root, 0.3)
    body3 = panel.chat.get("1.0", "end")
    if "panel_ok" not in body3 or "⎿ ok" not in body3:
        print("PANEL SMOKE FAIL(3) bash 未放行/未执行")
        return 1

    root.destroy()

    # ---- 4) 本地 key 库: 存取往返 + env 优先 + load_providers 合并 ----
    import provider as pm
    store_before = pm.load_key_store()
    if "deepseek" not in store_before:      # 防覆盖用户已有 key
        pm.save_key("deepseek", "sk-smoke-temp")
        try:
            merged = pm.load_providers()
            ds = merged.get("deepseek")
            assert ds and ds.available and ds.key_from_store, "本地库 key 未合并"
            assert pm.key_source(merged["glm"]) in ("env", "store", ""), "key_source 崩"
        finally:
            pm.delete_key("deepseek")
        assert "deepseek" not in pm.load_key_store(), "清理失败"

    print("PANEL SMOKE PASS (渲染+询问流+全放行执行+key库)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
