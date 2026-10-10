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
  6. 记忆卡(M9): 新建→列显→点卡注入(打桩确认)→已读样式→memory_read 事件同源
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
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

    # ---- 1d) Enter 键路由(2026-10-10 终版): Enter 恒发送(任何污染位都不拦),
    #          Ctrl+Enter 换行; 不再判 Shift(IME 污染免疫的用户拍板方案) ----
    class _Ev:
        def __init__(self, state=0):
            self.state = state
    sent = []
    real_send = panel.on_send
    panel.on_send = lambda: sent.append(1)
    panel._key_enter(_Ev(0x0001))              # 带 Shift 位(IME 污染)也照发
    panel._enter_at = 0.0                      # 模拟过了去重窗(真实连击 >250ms)
    panel._key_enter(_Ev(0x0009))              # 带 Alt 位(用户 IME 实测值)也照发
    if len(sent) != 2:
        print("PANEL SMOKE FAIL(1d) 带污染位的 Enter 未发送")
        return 1
    panel.input.event_generate("<Control-Return>")
    pump(root, 0.1)
    if len(sent) != 2 or "\n" not in panel.input.get("1.0", "end"):
        print("PANEL SMOKE FAIL(1d) Ctrl+Enter 未换行")
        return 1
    # OS 层回车兜底(M9.4): wndproc 入队 → _drain 消费; 与 Tk 绑定 250ms 去重
    panel.root.focus_get = lambda: panel.input    # 打桩焦点(withdraw 窗拿不准)
    panel._enter_at = 0.0                          # 过掉上一发的去重窗
    panel._os_enter_cb()
    panel._key_enter(_Ev())                        # 同帧双路 → 只发一次
    pump(root, 0.3)
    if len(sent) != 3:
        print("PANEL SMOKE FAIL(1d) 双路回车去重失效: %d" % len(sent))
        return 1
    pump(root, 0.3)                                # 过了去重窗后单走 OS 路
    panel._os_enter_cb()
    pump(root, 0.3)
    if len(sent) != 4:
        print("PANEL SMOKE FAIL(1d) OS 回车兜底未发: %d" % len(sent))
        return 1
    panel.on_send = real_send
    panel.input.delete("1.0", "end")

    # ---- 1e) 粘贴插入文件路径(M9.2 路线⑤): CF_HDROP→插路径; 无文件→放行默认 ----
    import dropfiles as df_mod
    real_cf = df_mod.clipboard_files
    if not isinstance(real_cf(), list):        # 真剪贴板调用不崩即可
        print("PANEL SMOKE FAIL(1e) clipboard_files 崩")
        return 1
    df_mod.clipboard_files = lambda: ["C:\\a\\b.txt"]
    panel.input.event_generate("<<Paste>>")
    pump(root, 0.1)
    if "C:/a/b.txt" not in panel.input.get("1.0", "end"):
        print("PANEL SMOKE FAIL(1e) 粘贴未插入路径")
        return 1
    df_mod.clipboard_files = lambda: []
    panel.input.delete("1.0", "end")
    root.clipboard_clear()
    root.clipboard_append("纯文本")
    panel.input.event_generate("<<Paste>>")
    pump(root, 0.1)
    if "纯文本" not in panel.input.get("1.0", "end"):
        print("PANEL SMOKE FAIL(1e) 文本粘贴默认行为被吞")
        return 1
    df_mod.clipboard_files = real_cf
    panel.input.delete("1.0", "end")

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
        # 文件拖放(M9.2): 聊天窗(Toplevel)应挂上拖放子类化, 路径插入输入框
        pan0 = shell.chats[("fake/m0", 2)]
        if sys.platform == "win32" and not getattr(pan0.root, "_drop_proc_ref", None):
            print("PANEL SMOKE FAIL(5) 聊天窗未挂文件拖放")
            return 1
        if sys.platform == "win32" and not getattr(pan0.root, "_enter_proc_ref", None):
            print("PANEL SMOKE FAIL(5) 聊天窗未挂 OS 回车兜底")
            return 1
        pan0._on_drop_files(["C:\\a\\b.txt", "C:\\c d\\e.md"])
        if "C:/a/b.txt C:/c d/e.md" not in pan0.input.get("1.0", "end"):
            print("PANEL SMOKE FAIL(5) 拖放路径未插入输入框")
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

    # ---- 6) 记忆卡(M9): 新建→列显→点卡注入→已读样式→事件同源标已读 ----
    import memory as mem_mod
    mem_old = mem_mod.MEM_DIR
    mem_dir = tempfile.mkdtemp(prefix="at_smoke_mem_")
    root6 = tk.Tk()
    root6.withdraw()
    try:
        mem_mod.MEM_DIR = mem_dir
        fp3 = _verify.FakeProvider([{"content": "ok"}])
        app3 = AgentApp(fp3, cwd=BASE, quiet=True,
                        perms=perms_mod.Perms(ask_fn=None, auto="deny"))
        holder3 = tk.Frame(root6)
        panel3 = fe.SessionPanel(holder3, app3)
        app3.subscribe(panel3.sink)

        def walk6(w, out):
            for ch in w.winfo_children():
                try:
                    out.append(ch.cget("text"))
                except Exception:
                    pass
                walk6(ch, out)
            return out

        mem_mod.write_card("卡A", "甲内容第一行")
        panel3.refresh_cards()
        pump(root6, 0.15)
        texts = walk6(panel3._memlist.inner, [])
        if not any(t == "卡A" for t in texts):
            print("PANEL SMOKE FAIL(6) 卡列未显示: %r" % texts)
            return 1
        panel3._confirm_card = lambda t, c: True      # 打桩: 确认框直接放行
        panel3._pick_card("卡A")
        pump(root6, 0.2)
        if "卡A" not in panel3._read_cards:
            print("PANEL SMOKE FAIL(6) 点卡未标已读")
            return 1
        sys_msgs = [m for m in app3.loop.messages
                    if m.get("role") == "system" and "记忆卡" in (m.get("content") or "")]
        if not sys_msgs or "甲内容第一行" not in sys_msgs[-1]["content"]:
            print("PANEL SMOKE FAIL(6) 未注入上下文: %r" % app3.loop.messages[-1])
            return 1
        panel3._pick_card("卡A")                       # 已读卡再点: 不得重复注入
        pump(root6, 0.2)
        n_after = len([m for m in app3.loop.messages
                       if m.get("role") == "system" and "记忆卡" in (m.get("content") or "")])
        if n_after != len(sys_msgs):
            print("PANEL SMOKE FAIL(6) 已读卡被重复注入")
            return 1
        body6 = panel3.chat.get("1.0", "end")
        if "🗂 记忆卡 · 卡A" not in body6:
            print("PANEL SMOKE FAIL(6) 聊天流无卡片渲染")
            return 1
        texts = walk6(panel3._memlist.inner, [])
        if not any(isinstance(t, str) and t.startswith("✓ 卡A") for t in texts):
            print("PANEL SMOKE FAIL(6) 已读样式未变: %r" % texts)
            return 1
        panel3.sink({"seq": 60, "type": "memory_read", "data": {"title": "卡B"}})
        pump(root6, 0.2)
        if "卡B" not in panel3._read_cards:
            print("PANEL SMOKE FAIL(6) memory_read 事件未标已读")
            return 1
        # agent 自己存卡: 走真 registry dispatch(事件→队列→UI 刷列+聊天流提示)
        wret = app3.registry.dispatch(
            "memory_write",
            json.dumps({"title": "agent卡C", "content": "事实丙"}), app3.loop.ctx)
        pump(root6, 0.3)
        if not wret.ok or not mem_mod.card_exists("agent卡C"):
            print("PANEL SMOKE FAIL(6) memory_write 未落盘: %r" % wret.content[:80])
            return 1
        texts = walk6(panel3._memlist.inner, [])
        if not any(t == "agent卡C" for t in texts):
            print("PANEL SMOKE FAIL(6) 存卡后卡列未热刷: %r" % texts)
            return 1
        if "🗂 已存记忆卡 · agent卡C" not in panel3.chat.get("1.0", "end"):
            print("PANEL SMOKE FAIL(6) 聊天流无存卡提示")
            return 1
        mem_mod.write_card("卡F", "遗忘内容", zone="forget")
        panel3.refresh_cards()
        pump(root6, 0.15)
        texts = walk6(panel3._memlist.inner, [])
        if not any(t == "卡F" for t in texts):
            print("PANEL SMOKE FAIL(6) 遗忘区卡不出现在卡列(应可读): %r" % texts)
            return 1
        if not any("遗忘区·会清理" in str(t) for t in texts):
            print("PANEL SMOKE FAIL(6) 遗忘区卡无区标")
            return 1
        panel3.stop()
        app3.shutdown()

        # ---- 6b) 轮末自动记忆(M9.3): 收工后自动落卡+聊天流提示, internal 调用不进 UI ----
        fp4 = _verify.FakeProvider([{"content": "好的知道了"},
                                    {"content": "【记忆】口味\n用户吃辣, 不吃香菜\n【/记忆】"}])
        app4 = AgentApp(fp4, cwd=BASE, quiet=True, auto_memory=True,
                        perms=perms_mod.Perms(ask_fn=None, auto="deny"))
        holder4 = tk.Frame(root6)
        panel4 = fe.SessionPanel(holder4, app4)
        app4.subscribe(panel4.sink)
        panel4.input.insert("1.0", "记住我吃辣不吃香菜")
        panel4.on_send()
        t0 = time.time()
        while panel4.busy and time.time() - t0 < 10:
            root6.update()
            time.sleep(0.03)
        pump(root6, 0.3)
        body4 = panel4.chat.get("1.0", "end")
        if "🗂 已存记忆卡 · 口味" not in body4:
            print("PANEL SMOKE FAIL(6b) 轮末自动记忆未提示: %r" % body4[-120:])
            return 1
        if "吃辣, 不吃香菜" not in mem_mod.read_card("口味"):
            print("PANEL SMOKE FAIL(6b) 自动记忆未落盘")
            return 1
        if "请求中" in body4.split("— 1 轮")[-1]:
            print("PANEL SMOKE FAIL(6b) internal 调用泄漏进 UI")
            return 1
        panel4.sink({"seq": 70, "type": "memory_digest", "data": {"cards": []}})
        pump(root6, 0.2)
        if "本轮没有需要长期记住的内容" not in panel4.chat.get("1.0", "end"):
            print("PANEL SMOKE FAIL(6b) digest 空轮无反馈行")
            return 1
        panel4.stop()
        app4.shutdown()
    finally:
        mem_mod.MEM_DIR = mem_old
        root6.destroy()

    # ---- 7) 忆库(M9.1): 两区渲染/拖拽换区API/彻底删除/无落点拖拽不崩 ----
    import argparse as ap7
    import memory as mem7
    mem7.MEM_DIR = tempfile.mkdtemp(prefix="at_smoke_lib_")
    root7 = tk.Tk()
    root7.withdraw()
    try:
        prov7 = {"fake": pm.Provider("fake", {"base_url": "http://x.invalid",
                "model": "m0", "key_env": "FAKE_API_KEY_7"})}
        prov7["fake"].key = "sk-test"
        prov7["fake"].available = True
        args7 = ap7.Namespace(cwd=BASE, yes=False, provider=None, model=None,
                              effort=None, temperature=None, top_p=None,
                              max_tokens=None, knob=None, resume=False, page="memlib")
        shell7 = fe.AppShell(root7, prov7, args7)
        shell7.show("memlib")
        for _ in range(10):
            root7.update_idletasks(); root7.update(); time.sleep(0.03)
        p7 = shell7.frames["memlib"].panel
        mem7.write_card("卡X", "内容X")
        mem7.write_card("卡Y", "内容Y")
        mem7.move_zone("卡Y", "archive", "forget")
        p7.refresh()
        for _ in range(10):
            root7.update_idletasks(); root7.update(); time.sleep(0.03)
        if p7.zcount["archive"].cget("text") != "1 张" or \
           p7.zcount["forget"].cget("text") != "1 张":
            print("PANEL SMOKE FAIL(7) 两区计数错: %s / %s"
                  % (p7.zcount["archive"].cget("text"), p7.zcount["forget"].cget("text")))
            return 1
        mem7.move_zone("卡X", "archive", "forget")
        p7.refresh()
        if not mem7.card_exists("卡X", zone="forget"):
            print("PANEL SMOKE FAIL(7) 换区未落盘")
            return 1
        p7._confirm = lambda h, b: False          # 取消: 卡不动
        p7._purge_card("forget", "卡X")
        if not mem7.card_exists("卡X", zone="forget"):
            print("PANEL SMOKE FAIL(7) 取消确认却删了卡")
            return 1
        p7._confirm = lambda h, b: True           # 确认: 彻底删除
        p7._purge_card("forget", "卡X")
        if mem7.card_exists("卡X", zone="forget"):
            print("PANEL SMOKE FAIL(7) 彻底删除未生效")
            return 1

        class _Ev7:
            def __init__(self, x, y):
                self.x_root, self.y_root = x, y
        # 拖拽手势全流程(落点在 withdrawn 窗外=取消): 不崩, 卡不动
        p7._press("forget", "卡Y", _Ev7(10, 10))
        p7._motion(_Ev7(80, 80))
        p7._release(_Ev7(99999, 99999))
        for _ in range(5):
            root7.update_idletasks(); root7.update(); time.sleep(0.03)
        if not mem7.card_exists("卡Y", zone="forget"):
            print("PANEL SMOKE FAIL(7) 取消拖拽却动了卡")
            return 1
        # 整卡克隆拖拽: 带 row 的 press → ghost 是全尺寸 Frame, 取消后原卡复原
        card_w = [w for w in p7.zones["forget"].inner.winfo_children()
                  if isinstance(w, tk.Frame)]
        if not card_w:
            print("PANEL SMOKE FAIL(7) 遗忘区没有卡控件")
            return 1
        p7._press("forget", "卡Y", _Ev7(30, 10), card_w[0])
        p7._motion(_Ev7(90, 80))
        for _ in range(5):
            root7.update_idletasks(); root7.update(); time.sleep(0.02)
        g = p7._drag["ghost"] if p7._drag else None
        full = g is not None and isinstance(g, tk.Frame) and g.winfo_width() >= 100
        p7._release(_Ev7(99999, 99999))
        for _ in range(5):
            root7.update_idletasks(); root7.update(); time.sleep(0.02)
        if not full:
            print("PANEL SMOKE FAIL(7) 拖拽幽灵不是整卡: %r" % g)
            return 1
        if not mem7.card_exists("卡Y", zone="forget"):
            print("PANEL SMOKE FAIL(7) 整卡拖拽取消却动了卡")
            return 1
        shell7.shutdown()
    finally:
        mem7.MEM_DIR = mem_old
        root7.destroy()

    print("PANEL SMOKE PASS (渲染+询问流+全放行执行+key库+模型发现闭环+记忆卡)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
