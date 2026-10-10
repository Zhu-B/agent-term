# -*- coding: utf-8 -*-
"""run/panel_smoke.py — tkinter 面板无头冒烟(需显示环境, 不进 _verify 回归网).

FakeProvider(/models 打桩) 驱动五段:
  1. 手动事件渲染 + 真发送(worker线程全链路) + busy 复位 + 流式渲染去重 + 消息排队
  2. 权限询问: 打桩弹框返 always → 会话 always 表记入, 二次同工具不再问
  3. 本会话全放行勾选 → bash 直接放行真执行(echo)
  4. 本地 key 库: 存取往返 + env 优先 + load_providers 合并
  5. 模型发现闭环: chips→加入→「可调用 agent」热刷→多聊天开页(同模型并发多开,
     序号 (1)(2) 追踪)→备注/专用 key(同模型多 api)→设默认(全程备份/恢复
     models.json 与 settings.json)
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
import mcpclient  # noqa: E402
import perms as perms_mod  # noqa: E402
from driver import AgentApp  # noqa: E402

mcpclient.boot_mcp = lambda reg=None, *a, **k: []   # 打桩: 冒烟不挂真 MCP 子进程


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

    # ---- 1b) 流式渲染(M6): chunk 增量逐字 + llm_response 不重打正文 ----
    panel.sink({"seq": 20, "type": "llm_chunk",
                "data": {"kind": "reasoning", "text": "(思考)"}})
    panel.sink({"seq": 21, "type": "llm_chunk",
                "data": {"kind": "content", "text": "流式"}})
    panel.sink({"seq": 22, "type": "llm_chunk",
                "data": {"kind": "content", "text": "答案"}})
    panel.sink({"seq": 23, "type": "llm_response",
                "data": {"message": {"content": "流式答案"}, "usage": {}}})
    pump(root, 0.2)
    body1b = panel.chat.get("1.0", "end")
    if body1b.count("流式答案") != 1 or "(思考)" not in body1b:
        print("PANEL SMOKE FAIL(1b) 流式渲染/去重: count=%d"
              % body1b.count("流式答案"))
        return 1
    if panel._streamed:
        print("PANEL SMOKE FAIL(1b) _streamed 未随 llm_response 复位")
        return 1

    # ---- 1c) 消息排队(M8.8): busy 时 Enter 入队不丢字, 收工自动续发, 点条清空 ----
    fp2 = _verify.FakeProvider([{"content": "排队后答B"}])
    app2 = AgentApp(fp2, cwd=BASE, quiet=True,
                    perms=perms_mod.Perms(ask_fn=None, auto="deny"))
    holder2 = tk.Frame(root)
    panel2 = fe.SessionPanel(holder2, app2)
    app2.subscribe(panel2.sink)
    panel2._set_busy(True)                  # 模拟当前轮进行中
    panel2.input.insert("1.0", "排队消息B")
    panel2.on_send()
    pump(root, 0.1)
    if panel2._queue != ["排队消息B"] or panel2.input.get("1.0", "end").strip():
        print("PANEL SMOKE FAIL(1c) 忙时未入队/输入未清: %r" % panel2._queue)
        return 1
    if panel2.queuelab.winfo_manager() != "pack":   # root 是 withdraw 的, 只能看 pack 逻辑态
        print("PANEL SMOKE FAIL(1c) 排队条未显示")
        return 1
    panel2._render_busy_off()               # worker 收工信号 → 自动续发队首
    t0 = time.time()
    while panel2.busy and time.time() - t0 < 10:
        root.update()
        time.sleep(0.03)
    pump(root, 0.3)
    body1c = panel2.chat.get("1.0", "end")
    if "> 排队消息B" not in body1c or "排队后答B" not in body1c:
        print("PANEL SMOKE FAIL(1c) 排队消息未续发: %r" % body1c[-120:])
        return 1
    if panel2.queuelab.winfo_manager():
        print("PANEL SMOKE FAIL(1c) 发完后排队条未收起")
        return 1
    panel2._set_busy(True)                  # 再入两条 → 点排队条 = 全清
    panel2.input.insert("1.0", "x1")
    panel2.on_send()
    panel2.input.insert("1.0", "x2")
    panel2.on_send()
    if len(panel2._queue) != 2:
        print("PANEL SMOKE FAIL(1c) 二次入队异常: %r" % panel2._queue)
        return 1
    if not panel2.queuelab.bind("<Button-1>"):    # 挂线检查(未映射控件收不到合成点击)
        print("PANEL SMOKE FAIL(1c) 排队条没绑清空动作")
        return 1
    panel2._clear_queue()
    pump(root, 0.1)
    if panel2._queue or panel2.queuelab.winfo_manager():
        print("PANEL SMOKE FAIL(1c) 清空未生效: %r" % panel2._queue)
        return 1
    panel2.stop()
    app2.shutdown()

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

    # ---- 5) 模型发现闭环: chips→热刷→多聊天→备注/专用key→设默认 ----
    import argparse as ap_mod
    import provider as pm
    pm.fetch_models = lambda p, timeout=30: ["m1", "m2"]   # 打桩: 不联网
    prov = {"fake": pm.Provider("fake", {"base_url": "http://x.invalid",
            "model": "m0", "key_env": "FAKE_API_KEY"})}
    prov["fake"].key = "sk-test"
    prov["fake"].available = True
    args = ap_mod.Namespace(cwd=BASE, yes=False, provider=None, model=None,
                            effort=None, temperature=None, top_p=None,
                            max_tokens=None, knob=None, resume=False, page=None)
    models_before = pm.load_models()
    s_path = pm.SETTINGS_STORE
    s_existed = os.path.exists(s_path)
    s_before = open(s_path, encoding="utf-8").read() if s_existed else None
    root5 = tk.Tk()
    try:
        shell = fe.AppShell(root5, prov, args)

        def pump5(n=30):
            for _ in range(n):
                root5.update_idletasks()
                root5.update()
                time.sleep(0.03)

        pump5()
        assert shell.chats == {}, "初始不应自动弹窗: %r" % list(shell.chats)
        assert shell._bar_btns, "初始「可调用 agent」条未渲染"
        shell._bar_btns["fake/m0"].invoke()    # 点 ＋ 开窗(完整链路)
        pump5(10)
        assert ("fake/m0", 1) in shell.chats, "点＋未开窗: %r" % list(shell.chats)
        ows = [b.cget("text") for b in shell.open_row.winfo_children()
               if isinstance(b, tk.Button)]
        assert ows == ["fake/m0"], "已开窗口列表未追踪: %r" % ows
        # 同模型并发多开(M8.7): 再点 ＋ = 新开第二扇, 名字带 (1)(2)
        shell._bar_btns["fake/m0"].invoke()
        pump5(10)
        nos = sorted(no for lab, no in shell.chats if lab == "fake/m0")
        if nos != [1, 2]:
            print("PANEL SMOKE FAIL(5) 同模型未并发多开: %r" % list(shell.chats))
            return 1
        titles = sorted(pan.root.title() for k, pan in shell.chats.items()
                        if k[0] == "fake/m0")
        if titles != ["fake/m0(1)", "fake/m0(2)"]:
            print("PANEL SMOKE FAIL(5) 多窗名未带序号: %r" % titles)
            return 1
        ows = [b.cget("text") for b in shell.open_row.winfo_children()
               if isinstance(b, tk.Button)]
        if sorted(ows) != ["fake/m0(1)", "fake/m0(2)"]:
            print("PANEL SMOKE FAIL(5) 列表未按序号追踪: %r" % ows)
            return 1
        shell._close_chat(("fake/m0", 1))      # 关一扇; 剩单扇应摘序号回裸名
        pump5(5)
        if ("fake/m0", 1) in shell.chats or ("fake/m0", 2) not in shell.chats:
            print("PANEL SMOKE FAIL(5) 关窗未从名册移除: %r" % list(shell.chats))
            return 1
        if shell.chats[("fake/m0", 2)].root.title() != "fake/m0":
            print("PANEL SMOKE FAIL(5) 剩单扇未摘序号: %s"
                  % shell.chats[("fake/m0", 2)].root.title())
            return 1
        shell.show("models")
        pump5()
        chips = []

        def walk(w):
            for ch in w.winfo_children():
                try:
                    if ch.cget("text") in ("m1", "m2"):
                        chips.append(ch)
                except Exception:
                    pass
                walk(ch)

        walk(shell.frames["models"])
        if len(chips) != 2:
            print("PANEL SMOKE FAIL(5) chips=%r" % chips)
            return 1
        chips[0].invoke()
        pump5()
        if {"provider": "fake", "model": "m1"} not in pm.load_models():
            print("PANEL SMOKE FAIL(5) chip 加入异常: %r" % pm.load_models())
            return 1
        shell.show("chat")
        pump5(10)
        if "fake/m1" not in shell._bar_btns:
            print("PANEL SMOKE FAIL(5) 「可调用 agent」未热刷: %r"
                  % list(shell._bar_btns))
            return 1
        shell.open_chat("fake/m1")
        pump5(10)
        pan = shell.chats.get(("fake/m1", 1))
        if pan is None or not isinstance(pan.root, tk.Toplevel):
            print("PANEL SMOKE FAIL(5) 未开独立聊天窗口")
            return 1
        shell._close_chat(("fake/m1", 1))     # 关窗 = 结束对话
        pump5(5)
        if ("fake/m1", 1) in shell.chats:
            print("PANEL SMOKE FAIL(5) 关窗未从名册移除")
            return 1
        ows = [b.cget("text") for b in shell.open_row.winfo_children()
               if isinstance(b, tk.Button)]
        if "fake/m1" in ows:
            print("PANEL SMOKE FAIL(5) 关窗后列表未移除: %r" % ows)
            return 1
        shell.open_chat("fake/m1")            # 关后可重开(组空 → 序号回到 1)
        pump5(10)
        if ("fake/m1", 1) not in shell.chats:
            print("PANEL SMOKE FAIL(5) 关窗后重开失败")
            return 1
        # 同模型多 api: 带备注+专用 key 的条目
        pm.add_model("fake", "m1", label="公司号", key="sk-com")
        shell.on_models_changed()
        if "fake/m1（公司号）" not in shell._bar_btns:
            print("PANEL SMOKE FAIL(5) 备注未同步: %r" % list(shell._bar_btns))
            return 1
        shell.open_chat("fake/m1（公司号）")
        pump5(10)
        pan = shell.chats.get(("fake/m1（公司号）", 1))
        if pan is None or pan.app.provider.key != "sk-com":
            print("PANEL SMOKE FAIL(5) 专用 key 未生效")
            return 1
        # 设默认
        shell.show("models")
        pump5()
        defm = []

        def walk2(w):
            for ch in w.winfo_children():
                try:
                    if ch.cget("text") == "设为默认":
                        defm.append(ch)
                except Exception:
                    pass
                walk2(ch)

        walk2(shell.frames["models"])
        if not defm:
            print("PANEL SMOKE FAIL(5) 无「设为默认」按钮")
            return 1
        defm[0].invoke()
        pump5(5)
        st = pm.load_settings()
        if st.get("preferred_provider") != "fake" or not (st.get("defaults") or {}).get("fake"):
            print("PANEL SMOKE FAIL(5) settings 未写: %r" % st)
            return 1
    finally:
        pm.save_models(models_before)
        if s_existed:
            open(s_path, "w", encoding="utf-8").write(s_before)
        else:
            try:
                os.remove(s_path)
            except OSError:
                pass
        root5.destroy()

    print("PANEL SMOKE PASS (渲染+询问流+全放行执行+key库+模型发现闭环)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
