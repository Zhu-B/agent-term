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
  8. M11 语音/设置: 导航底部组(语音转文字/客制化/回滚/设置四件贴底)+两页配置往返+聊天窗🎤
     (录音/转写/Win+H 全打桩 —— 冒烟不真录不联网不弹系统键)
  9. M11.1 智能组装(组装厂底部抽屉): 手柄开合/上拉调高 + 生成(打桩)→放进画布
  10. M12a 回滚页: 建版/列表/选中diff/回滚(临时 WATCH_BASE, 不碰真仓库)
  11. M12b 客制化页 agent: 需求→改软件全链(FakeProvider 剧本: 可改文件真落盘/
     受保护 write 硬拒/bash 绕道收工自动还原/agent 选择器默认与切换回退;
     临时 WATCH_BASE, 不碰真仓库)
  16. M17 技能页: 导航接线四处 + 两层技能目录(临时目录)列表/覆盖徽章/看正文/
     新建(非法名内联报错)/编辑/删除进 .trash
  17. 忆库页合并: 勾选框渲染/勾<2 提示/勾≥2 弹框挑目标/内容并入(带分隔头)+
     源卡进遗忘区/广播刷新/勾选随刷新剪枝
  18. M18 流水线: 体检(环流红框/干净绿)/运行对话框/桩引擎跑通(描边/状态/按钮换身/
     结果框)/中止(旗传播)/删除(打开列表🗑+删除当前进 .trash)/连线标签+拓扑层
     徽章+运行框可并行提示
  19. M19 分包账本页: 导航接线五处/卡列渲染(发起者→模型/ok徽章/任务头/结论)/
     模型筛选/合计行/点卡看详情
"""
from __future__ import annotations

import json
import os
import shutil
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
_BTNS = (tk.Button, fe.FlatBtn)   # Mac 上按钮是 Label 平替, 断言两吃


def pump(root, seconds):
    end = time.time() + seconds
    while time.time() < end:
        root.update()
        time.sleep(0.02)


def main():
    # M23/M25: 持久权限规则+钩子指向临时空 settings —— 用户真实配置不得渗进冒烟断言
    import perms as _perms_mod
    import hooks as _hooks_mod
    import bgtask as _bgtask_mod
    _perms_old_path = _perms_mod.RULES_PATH
    _sb_ps = tempfile.mkdtemp(prefix="at_ps_perm_")
    _perms_mod.RULES_PATH = os.path.join(_sb_ps, "settings.json")
    _hooks_mod.HOOKS_PATH = os.path.join(_sb_ps, "settings.json")
    _bgtask_mod.BG_DIR = os.path.join(_sb_ps, "bg")
    import sched as _sched_mod
    _sched_mod.SCHED_FILE = os.path.join(_sb_ps, "schedule.json")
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

    # ---- 4b) 多 key 槽(M-k2): 增/重名拒/提升/删空删家(独立临时库, 不碰真库) ----
    import provider as pm4
    k_old4b = pm4.KEY_STORE
    pm4.KEY_STORE = os.path.join(tempfile.mkdtemp(prefix="at_smoke_k4_"), "keys.json")
    try:
        pm4.save_key("deepseek", "sk-home")
        pm4.add_slot("deepseek", "公司", "sk-com")
        dup_rejected = False
        try:
            pm4.add_slot("deepseek", "公司", "sk-x")
        except ValueError:
            dup_rejected = True
        pm4.promote_slot("deepseek", "公司")
        ok4b = (dup_rejected and pm4.first_key("deepseek") == "sk-com"
                and pm4.slot_key("deepseek", "公司") == "sk-com")
        pm4.delete_slot("deepseek", "公司")
        pm4.delete_slot("deepseek", "")
        assert ok4b and "deepseek" not in pm4.load_key_store(), \
            "PANEL SMOKE FAIL(4b) 槽 CRUD"
    finally:
        pm4.KEY_STORE = k_old4b

    # ---- 5) 模型发现闭环: chips→热刷→多聊天→备注/专用key→多槽入口→设默认 ----
    import argparse as ap_mod
    import provider as pm
    pm.fetch_models = lambda p, timeout=30: ["m1", "m2"]   # 打桩: 不联网
    k_old5 = pm.KEY_STORE                       # 槽测试用独立库(不碰真 keys.json)
    pm.KEY_STORE = os.path.join(tempfile.mkdtemp(prefix="at_smoke_k5_"), "keys.json")
    prov = {"fake": pm.Provider("fake", {"base_url": "http://x.invalid",
            "model": "m0", "key_env": "FAKE_API_KEY"})}
    prov["fake"].key = "sk-test"
    prov["fake"].available = True
    args = ap_mod.Namespace(cwd=BASE, yes=False, provider=None, model=None,
                            effort=None, temperature=None, top_p=None,
                            max_tokens=None, knob=None, resume=False, page=None)
    models_before = [m for m in pm.load_models()
                     if m.get("provider") != "fake"]   # 自愈: 上次被杀泄漏的假条目
    pm.save_models(models_before)
    s_path = pm.SETTINGS_STORE
    s_existed = os.path.exists(s_path)
    s_before = open(s_path, encoding="utf-8").read() if s_existed else None
    root5 = tk.Tk()
    root5.geometry("1160x800")   # 固定窗宽(自动定尺寸根+折行条=宽度自激振荡温床)
    try:
        shell = fe.AppShell(root5, prov, args)

        def pump5(n=30):
            for _ in range(n):
                root5.update_idletasks()
                root5.update()
                time.sleep(0.03)

        pump5()
        assert shell.chats == {}, "初始不应自动弹窗: %r" % list(shell.chats)
        # 导航: 顶部六模块 + 底部组(语音转文字/客制化/回滚/设置, M12b 起客制化与回滚拆开)
        if set(shell.nav_btns) != {"chat", "models", "memlib", "factory", "skills",
                                   "ledger", "custom", "rollback", "voice",
                                   "settings"}:
            print("PANEL SMOKE FAIL(5) 导航模块缺失: %r" % sorted(shell.nav_btns))
            return 1
        shell.show("factory")
        pump5(10)
        ed = getattr(shell.frames["factory"], "editor", None)
        if ed is None or not shell.frames["factory"].winfo_ismapped():
            print("PANEL SMOKE FAIL(5) 组装厂编辑器未显示")
            return 1
        import factory as fac_mod
        fac_old = fac_mod.FLOW_DIR
        fac_mod.FLOW_DIR = tempfile.mkdtemp(prefix="at_smoke_fac_")
        try:
            ed._add_agent_node("fake/m0")
            ed._add_agent_node("fake/m1")
            ed.fm.nodes[1]["in_p"] = "进这个agent前先改写"
            e = ed.fm.add_edge(ed.fm.nodes[0]["id"], ed.fm.nodes[1]["id"],
                               prompt="过线指令")
            ed._render_all()
            pump5(5)
            if e is None or len(ed.cv.find_all()) < 8:
                print("PANEL SMOKE FAIL(5) 画布上没有节点/连线")
                return 1
            ed.name_var.set("冒烟流水线")
            ed._save()
            r = fac_mod.load_flow("冒烟流水线")
            if (r is None or len(r.nodes) != 2 or len(r.edges) != 1
                    or r.edges[0]["prompt"] != "过线指令"
                    or r.nodes[1]["in_p"] != "进这个agent前先改写"):
                print("PANEL SMOKE FAIL(5) 组装厂保存/读回往返失败")
                return 1
            # 输入/输出接口块 + 全局设置(M10.1)
            ed._add_input_node()
            ed._add_output_node()
            ag1 = ed.fm.nodes[0]
            fin = next(x for x in ed.fm.nodes if x.get("kind") == "input")
            fout = next(x for x in ed.fm.nodes if x.get("kind") == "output")
            fin["text"] = "起点文本"
            ed.fm.settings["rounds"] = 5
            ok_chain = (ed.fm.add_edge(fout["id"], ag1["id"]) is None
                        and ed.fm.add_edge(ag1["id"], fin["id"]) is None
                        and ed.fm.add_edge(fin["id"], ag1["id"]) is not None
                        and ed.fm.add_edge(ag1["id"], fout["id"]) is not None)
            ed._select(("node", fin["id"]))
            pump5(5)
            side_txt = " ".join(str(w.cget("text")) for w in ed.side.winfo_children()
                                if isinstance(w, tk.Label))
            if not ok_chain or "输入内容" not in side_txt:
                print("PANEL SMOKE FAIL(5) 输入/输出块或属性面板异常: %r" % side_txt[:80])
                return 1
        finally:
            fac_mod.FLOW_DIR = fac_old
        shell.show("chat")
        pump5(10)
        assert shell._bar_btns, "初始「可调用 agent」条未渲染"
        shell._bar_btns["fake/m0"].invoke()    # 点 ＋ 开窗(完整链路)
        pump5(10)
        assert ("fake/m0", 1) in shell.chats, "点＋未开窗: %r" % list(shell.chats)
        ows = [b.cget("text") for b in shell.open_row.winfo_children()
               if isinstance(b, _BTNS)]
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
               if isinstance(b, _BTNS)]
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
               if isinstance(b, _BTNS)]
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
        # 多 key 槽(M-k2): 两个槽 → 条上两条带名入口, 点开用对应槽 key; 删槽入口消失
        pm.save_key("fake", "sk-home")
        pm.add_slot("fake", "公司", "sk-com-x")
        pm.add_slot("fake", "个人", "sk-me-x")
        pm.refresh_provider_key(shell.providers["fake"])
        shell.on_models_changed()
        if ("fake/m0（公司）" not in shell._bar_btns
                or "fake/m0（个人）" not in shell._bar_btns):
            print("PANEL SMOKE FAIL(5) 槽入口未出现: %r" % list(shell._bar_btns))
            return 1
        shell.open_chat("fake/m0（个人）")
        pump5(10)
        pan_k = shell.chats.get(("fake/m0（个人）", 1))
        if pan_k is None or pan_k.app.provider.key != "sk-me-x":
            print("PANEL SMOKE FAIL(5) 槽 key 未生效")
            return 1
        shell._close_chat(("fake/m0（个人）", 1))
        pump5(5)
        for l in ("公司", "个人", ""):
            pm.delete_slot("fake", l)
        pm.refresh_provider_key(shell.providers["fake"])
        shell.on_models_changed()
        if ("fake/m0（公司）" in shell._bar_btns
                or "fake/m0（个人）" in shell._bar_btns):
            print("PANEL SMOKE FAIL(5) 删槽后入口未消: %r" % list(shell._bar_btns))
            return 1
        # chips 治理(M-k2): 大清单 → 搜索框; 异族折叠组按族分子标题; 搜索/收起/跨页保态
        pm.fetch_models = lambda p, timeout=30: (["m-%d" % i for i in range(20)]
                                                 + ["deepseek-v3", "kimi-k2"])
        pm.save_key("fake", "sk-home2")
        pm.refresh_provider_key(shell.providers["fake"])
        shell.models_cache.pop("fake", None)
        shell.chips_ui.pop("fake", None)
        shell.show("chat")
        shell.show("models")            # 重建模型页 → 缓存未命中 → 重拉(打桩) → 重绘
        pump5(20)
        mp = shell.frames["models"].panel
        if mp is None or mp.chip_ui is not shell.chips_ui:
            print("PANEL SMOKE FAIL(5) chips 展示态未挂 AppShell(翻页会丢)")
            return 1
        texts = []

        def walk3(w):
            for ch in w.winfo_children():
                try:
                    texts.append(ch.cget("text"))
                except Exception:
                    pass
                walk3(ch)

        walk3(shell.frames["models"])
        if (not any("共 22 个" in str(t) for t in texts)        # 搜索工具条
                or not any("DeepSeek 族" in str(t) for t in texts)   # 异族族名子标题
                or not any("deepseek-v3" in str(t) for t in texts)):
            print("PANEL SMOKE FAIL(5) chips 大清单未分治: %r"
                  % [t for t in texts if "族" in str(t) or "共" in str(t)][:5])
            return 1
        mp._chip_search("fake", "kimi")                      # 搜索过滤(命中带族标注后缀)
        texts = []
        walk3(shell.frames["models"])
        if (not any("kimi-k2" in str(t) for t in texts)
                or any("deepseek-v3" in str(t) for t in texts)):
            print("PANEL SMOKE FAIL(5) chips 搜索未过滤")
            return 1
        mp._chip_search("fake", "")
        mp._chip_toggle("fake", "others")                    # 收起其它来源
        texts = []
        walk3(shell.frames["models"])
        if (any("deepseek-v3" in str(t) for t in texts)
                or any("kimi-k2" in str(t) for t in texts)):
            print("PANEL SMOKE FAIL(5) chips 收起未生效")
            return 1
        mp._chip_toggle("fake", "others")
        mp._chip_search("fake", "")
        # 默认档对齐: 设为默认后「我的模型」的默认档卡随人走(不再是 providers.json 钉子)
        pm.set_default_model("fake", "m-7")
        shell.show("models")
        pump5(6)
        mpx = shell.frames["models"].panel
        dflt = [e for e in mpx._entries()
                if e["kind"] == "default" and e["name"] == "fake"]
        if not dflt or dflt[0]["model"] != "m-7":
            print("PANEL SMOKE FAIL(5) 默认档未随设为默认对齐: %r" % dflt)
            return 1
        # 窄窗 chips 重排(用户实报: 固定每行6个→右侧被裁): 缩窗后行数必须变多
        def chip_rows5():
            resf = mpx._chip_results.get("fake")
            if resf is None:
                return []
            return [ch for ch in resf.winfo_children()
                    if ch.winfo_manager() == "pack"
                    and any(isinstance(k, _BTNS) for k in ch.winfo_children())]

        n_wide = len(chip_rows5())
        root5.geometry("740x620")
        pump5(12)
        n_narrow = len(chip_rows5())
        if not (n_wide >= 1 and n_narrow > n_wide):
            print("PANEL SMOKE FAIL(5) 窄窗 chips 未重排: %d -> %d" % (n_wide, n_narrow))
            return 1
        root5.geometry("1160x800")
        pump5(8)
    finally:
        pm.save_models(models_before)
        pm.KEY_STORE = k_old5
        if s_existed:
            open(s_path, "w", encoding="utf-8").write(s_before)
        else:
            try:
                os.remove(s_path)
            except OSError:
                pass
        root5.destroy()

    # ---- 5b) ask_user 选项卡(M-k2): agent 出选择题 → 流内卡 → 点选回填 → 续答 ----
    fp_ask = _verify.FakeProvider([
        {"content": "", "tool_calls": [
            {"id": "ca", "type": "function",
             "function": {"name": "ask_user", "arguments": json.dumps(
                 {"question": "选哪个方案?", "header": "方案",
                  "options": [{"label": "方案A", "description": "先省事"},
                              {"label": "方案B", "preview": "布局草图"}]},
                 ensure_ascii=False)}}]},
        {"content": "好, 就按方案A做"},
    ])
    app_ask = AgentApp(fp_ask, cwd=BASE, quiet=True,
                       perms=perms_mod.Perms(ask_fn=None, auto="deny"))
    root_ask = tk.Tk()
    root_ask.withdraw()
    holder_ask = tk.Frame(root_ask)
    panel_ask = fe.SessionPanel(holder_ask, app_ask)
    app_ask.subscribe(panel_ask.sink)
    app_ask.loop.ctx.ask_user = panel_ask.ask_user       # open_chat 同款接线
    panel_ask.input.insert("1.0", "帮我选个方案")
    panel_ask.on_send()                                  # worker 线程跑; 卡在 ask 等待
    card_ask = None
    t0 = time.time()
    while time.time() - t0 < 8:
        root_ask.update()
        time.sleep(0.03)
        card_ask = getattr(panel_ask, "_last_ask_card", None)
        if card_ask is not None:
            break
    if card_ask is None:
        print("PANEL SMOKE FAIL(5b) 选项卡未出现")
        return 1
    if "选哪个方案?" not in panel_ask.chat.get("1.0", "end"):
        print("PANEL SMOKE FAIL(5b) 卡未入聊天流")
        return 1
    card_ask._finish({"label": "方案A"})                  # 直调选点(未映射窗收不到合成点击)
    t0 = time.time()
    while panel_ask.busy and time.time() - t0 < 10:
        root_ask.update()
        time.sleep(0.03)
    pump(root_ask, 0.3)

    def card_texts(w):
        acc = []
        for ch in w.winfo_children():
            try:
                acc.append(str(ch.cget("text")))
            except Exception:
                pass
            acc.extend(card_texts(ch))
        return acc

    ctexts = card_texts(card_ask)                        # 卡是内嵌控件, chat.get 读不到
    body_ask = panel_ask.chat.get("1.0", "end")
    if (not any("✓ 已选择:方案A" in t for t in ctexts)
            or "用户选择: 方案A" not in body_ask
            or "好, 就按方案A做" not in body_ask or panel_ask.busy):
        print("PANEL SMOKE FAIL(5b) 选择回填/续答: busy=%s ctexts=%r"
              % (panel_ask.busy, ctexts[:6]))
        return 1
    card_ask._finish({"skipped": True})                  # 二次调用幂等(不覆盖已选)
    if any("已跳过" in t for t in card_texts(card_ask)):
        print("PANEL SMOKE FAIL(5b) finish 非幂等")
        return 1
    root_ask.destroy()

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
        # M15.1(用户反馈): 本窗生成的卡 = agent 已知内容 → 直接以"✓ 已读"样式呈现
        if not any(t == "✓ agent卡C" for t in texts):
            print("PANEL SMOKE FAIL(6) 存卡后卡列未热刷(且应标已读): %r" % texts)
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
        # ---- 6c) 合并/疑似重复渲染: 事件带 merged_from / near → 聊天流出对应行 ----
        panel4.sink({"seq": 71, "type": "memory_write",
                     "data": {"title": "口味合集", "overwritten": False,
                              "merged_from": ["口味", "忌口"]}})
        panel4.sink({"seq": 72, "type": "memory_write",
                     "data": {"title": "饮食", "overwritten": False,
                              "near": ["口味合集"]}})
        pump(root6, 0.2)
        body6c = panel4.chat.get("1.0", "end")
        if ("已合并 2 张: 口味、忌口" not in body6c
                or "与「口味合集」疑似重复" not in body6c):
            print("PANEL SMOKE FAIL(6c) 合并/疑似重复行缺: %r" % body6c[-200:])
            return 1
        panel4.sink({"seq": 73, "type": "memory_write",
                     "data": {"title": "撞车新卡", "raced": True,
                              "raced_from": "旧卡"}})
        panel4.sink({"seq": 74, "type": "memory_write",
                     "data": {"title": "同名新卡", "kept": True,
                              "kept_from": "旧卡"}})
        pump(root6, 0.2)
        body6c2 = panel4.chat.get("1.0", "end")
        if ("记忆卡撞车" not in body6c2 or "同名不覆盖(设置)" not in body6c2):
            print("PANEL SMOKE FAIL(6c) 撞车/不覆盖行缺: %r" % body6c2[-200:])
            return 1
        # ---- 6d) 覆盖可撤回(M13.6): 警示行 + [撤回覆盖] → 旧版复原/新内容另存 ----
        mem_mod.write_card("可撤卡", "第一版")
        mem_mod.write_card("可撤卡", "被覆盖的新版")
        panel4.sink({"seq": 75, "type": "memory_write",
                     "data": {"title": "可撤卡", "overwritten": True, "src": "digest"}})
        pump(root6, 0.2)
        if "⚠ 已覆盖旧卡「可撤卡」" not in panel4.chat.get("1.0", "end"):
            print("PANEL SMOKE FAIL(6d) 覆盖警示行缺")
            return 1

        def find_btn6(w, text):
            for ch in w.winfo_children():
                try:
                    if ch.cget("text") == text:
                        return ch
                except Exception:
                    pass
                r = find_btn6(ch, text)
                if r is not None:
                    return r
            return None

        b6d = find_btn6(panel4.chat, "撤回覆盖")
        if b6d is None:
            print("PANEL SMOKE FAIL(6d) 没有撤回按钮")
            return 1
        b6d.invoke()
        pump(root6, 0.2)
        if (mem_mod.read_card("可撤卡") != "第一版"
                or "被覆盖的新版" not in mem_mod.read_card("可撤卡（更新）")):
            print("PANEL SMOKE FAIL(6d) 撤回没复原: %r" % mem_mod.read_card("可撤卡"))
            return 1
        # ---- 6e) agent 读卡确认(M13.6): 弹卡→同意→内容进流+卡列标已读 ----
        mem_mod.write_card("读数卡2", "内容乙乙")
        fp5 = _verify.FakeProvider([
            {"content": "", "tool_calls": [
                {"id": "r1", "type": "function",
                 "function": {"name": "memory", "arguments": json.dumps(
                     {"action": "read", "title": "读数卡2"}, ensure_ascii=False)}}]},
            {"content": "读到了"},
        ])
        app5 = AgentApp(fp5, cwd=BASE, quiet=True,
                        perms=perms_mod.Perms(ask_fn=None, auto="deny"))
        holder5 = tk.Frame(root6)
        panel5 = fe.SessionPanel(holder5, app5)
        app5.subscribe(panel5.sink)
        app5.loop.ctx.ask_user = panel5.ask_user      # open_chat 同款接线
        panel5.input.insert("1.0", "读一下读数卡2")
        panel5.on_send()
        card5 = None
        t0 = time.time()
        while time.time() - t0 < 8:
            root6.update()
            time.sleep(0.03)
            card5 = getattr(panel5, "_last_ask_card", None)
            if card5 is not None:
                break
        if card5 is None or "读数卡2" not in panel5.chat.get("1.0", "end"):
            print("PANEL SMOKE FAIL(6e) 读卡确认卡未出现")
            return 1
        card5._finish({"label": "读取注入"})
        t0 = time.time()
        while panel5.busy and time.time() - t0 < 10:
            root6.update()
            time.sleep(0.03)
        pump(root6, 0.3)
        if ("读数卡2" not in getattr(panel5, "_read_cards", set())
                or "内容乙乙" not in panel5.chat.get("1.0", "end")):
            print("PANEL SMOKE FAIL(6e) 读卡后已读状态/内容缺")
            return 1
        panel5.stop()
        app5.shutdown()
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

    # ---- 8) M11 语音/设置: 导航底部组(语音转文字/客制化/设置三件贴底) + 两页配置往返 + 聊天窗🎤 ----
    #         录音/转写/Win+H 全打桩: 冒烟只验 UI 线路, 不真录不真发系统键不联网 ----
    import argparse as ap8
    import voice as v8
    root8 = tk.Tk()
    root8.geometry("1160x800")
    s_path8, k_path8 = pm.SETTINGS_STORE, pm.KEY_STORE
    s_ex8 = os.path.exists(s_path8)
    s_bak8 = open(s_path8, encoding="utf-8").read() if s_ex8 else None
    k_ex8 = os.path.exists(k_path8)
    k_bak8 = open(k_path8, encoding="utf-8").read() if k_ex8 else None
    real_rec8, real_asr8 = v8.MicRecorder, v8.transcribe
    real_launch8, real_dismiss8 = v8.launch_system_voice, v8.dismiss_system_voice

    class FakeRec8:
        def __init__(self, rate=16000, max_secs=60, on_done=None):
            self.max_secs, self.on_done, self._run = max_secs, on_done, False

        def start(self):
            self._run = True

        def stop(self):
            self._run = False
            return b"RIFFfake-wav-bytes"

        def cancel(self):
            self._run = False

        @property
        def running(self):
            return self._run

    try:
        # 启动页偏好(M11): settings ui.start_page 在建壳前生效
        pm.save_settings({"ui": {"start_page": "memlib"}})
        prov8 = {"fake": pm.Provider("fake", {"base_url": "http://x.invalid",
                "model": "m0", "key_env": "FAKE_API_KEY_8"})}
        prov8["fake"].key = "sk-test"
        prov8["fake"].available = True
        args8 = ap8.Namespace(cwd=BASE, yes=False, provider=None, model=None,
                              effort=None, temperature=None, top_p=None,
                              max_tokens=None, knob=None, resume=False, page=None)
        shell8 = fe.AppShell(root8, prov8, args8)

        def pump8(n=25):
            for _ in range(n):
                root8.update_idletasks()
                root8.update()
                time.sleep(0.03)

        pump8()
        if shell8.current != "memlib":
            print("PANEL SMOKE FAIL(8) 启动页偏好未生效: %s" % shell8.current)
            return 1
        # 8a) 底部组贴底(四件): 设置最下, 回滚次之, 客制化再次之, 语音转文字在上
        ys8 = {k: b.winfo_rooty() for k, b in shell8.nav_btns.items()}
        if ys8["settings"] != max(ys8.values()) or \
                ys8["rollback"] != sorted(ys8.values())[-2] or \
                ys8["custom"] != sorted(ys8.values())[-3] or \
                ys8["voice"] != sorted(ys8.values())[-4]:
            print("PANEL SMOKE FAIL(8) 底部组没贴底: %r" % ys8)
            return 1
        # 8b) 设置页: 点选即存(启动页/自动记忆两节)
        shell8.show("settings")
        pump8(10)
        p8s = shell8.frames["settings"].panel
        if not isinstance(p8s, fe.SettingsPanel):
            print("PANEL SMOKE FAIL(8) 设置页未挂 Panel")
            return 1

        def click8(root_w, text):
            for ch in root_w.winfo_children():
                try:
                    if ch.cget("text") == text:
                        return ch
                except Exception:
                    pass
                deep = click8(ch, text)
                if deep is not None:
                    return deep
            return None

        b8 = click8(shell8.frames["settings"], "忆库")   # 启动页 pill: 预置=忆库
        if b8 is None or str(b8.cget("bg")) != fe.C["accent"]:
            print("PANEL SMOKE FAIL(8) 启动页当前项没点亮")
            return 1
        click8(shell8.frames["settings"], "模型").invoke()
        pump8(5)
        if (pm.load_settings().get("ui") or {}).get("start_page") != "models":
            print("PANEL SMOKE FAIL(8) 启动页选择未落盘: %r" % pm.load_settings())
            return 1
        b8f = click8(shell8.frames["settings"], "组装厂")   # 启动页清单含组装厂
        if b8f is None:
            print("PANEL SMOKE FAIL(8) 启动页缺「组装厂」pill")
            return 1
        b8f.invoke()
        pump8(5)
        if (pm.load_settings().get("ui") or {}).get("start_page") != "factory":
            print("PANEL SMOKE FAIL(8) 组装厂启动页未落盘: %r" % pm.load_settings())
            return 1
        click8(shell8.frames["settings"], "关").invoke()      # 自动记忆 pill
        pump8(5)
        if (pm.load_settings().get("chat") or {}).get("auto_memory") is not False:
            print("PANEL SMOKE FAIL(8) 自动记忆开关未落盘")
            return 1
        click8(shell8.frames["settings"], "积极").invoke()    # M13.3 记忆激进度 pill
        pump8(5)
        if (pm.load_settings().get("chat") or {}).get("memory_digest") != "eager":
            print("PANEL SMOKE FAIL(8) 记忆激进度未落盘: %r" % pm.load_settings())
            return 1
        click8(shell8.frames["settings"], "不覆盖·另存").invoke()   # M13.6 覆盖策略 pill
        pump8(5)
        if (pm.load_settings().get("chat") or {}).get("memory_overwrite") != "keep":
            print("PANEL SMOKE FAIL(8) 覆盖策略未落盘: %r" % pm.load_settings())
            return 1
        p8k = shell8.open_chat("fake/m0")            # 新窗应拿到 live callable(现读 settings)
        pump8(8)
        lvlk = getattr(p8k.app.loop, "memory_level", None)
        if not callable(lvlk) or lvlk() != "eager":
            print("PANEL SMOKE FAIL(8) 记忆激进度未传 live callable: %r" % (lvlk,))
            return 1
        shell8._close_chat(("fake/m0", 1))
        pump8(5)
        # 8c) 语音页: 引擎 pills + 表单 + 保存往返(engine/base/model/语音 key 槽)
        shell8.show("voice")
        pump8(10)
        vp = shell8.frames["voice"].panel
        if not isinstance(vp, fe.VoicePanel) or vp._eng != "system":
            print("PANEL SMOKE FAIL(8) 语音页/默认引擎异常: %r" % getattr(vp, "_eng", None))
            return 1
        # 8c-1) 表单输入框必须真可见(_mk_ent 曾从不 pack → 行在框不在, "没有输入方式")
        click8(shell8.frames["voice"], "智谱 glm-asr").invoke()
        pump8(5)
        if (vp.ent_base.winfo_ismapped() != 1 or vp.ent_model.winfo_ismapped() != 1
                or vp.ent_base.get() != v8.ZHIPU_ASR_BASE):
            print("PANEL SMOKE FAIL(8) 智谱表单输入框不可见/未预填: base=%r mapped=%r/%r"
                  % (vp.ent_base.get(), vp.ent_base.winfo_ismapped(),
                     vp.ent_model.winfo_ismapped()))
            return 1
        click8(shell8.frames["voice"], "自定义接口").invoke()
        pump8(5)
        if (vp._eng != "custom" or vp.ent_base.master.winfo_manager() != "pack"
                or vp.ent_key.winfo_ismapped() != 1):
            print("PANEL SMOKE FAIL(8) 自定义引擎表单未现身")
            return 1
        # 8c-2) 「聊天窗识别后」开关已撤(M15.2): 控件和属性都不许在
        texts8 = []
        stack8 = [shell8.frames["voice"]]
        while stack8:
            w = stack8.pop()
            try:
                texts8.append(str(w.cget("text")))
            except Exception:
                pass
            stack8.extend(w.winfo_children())
        if hasattr(vp, "_as_btns") or any("聊天窗识别后" in t for t in texts8):
            print("PANEL SMOKE FAIL(8) 「聊天窗识别后」开关仍在")
            return 1
        vp._clear_hint(vp.ent_base)
        vp.ent_base.delete(0, "end")
        vp.ent_base.insert(0, "https://relay.example/v1")
        vp._clear_hint(vp.ent_model)
        vp.ent_model.delete(0, "end")
        vp.ent_model.insert(0, "whisper-1")
        vp._clear_hint(vp.ent_key)
        vp.ent_key.delete(0, "end")
        vp.ent_key.insert(0, "sk-voice-test")
        click8(shell8.frames["voice"], "保存引擎配置").invoke()
        pump8(5)
        cfg8 = v8.load_voice_cfg()
        if (cfg8.get("engine") != "api"
                or cfg8.get("base_url") != "https://relay.example/v1"
                or cfg8.get("model") != "whisper-1"
                or pm.load_key_store().get(v8.VOICE_KEY) != "sk-voice-test"):
            print("PANEL SMOKE FAIL(8) 引擎/key 保存往返失败: %r" % cfg8)
            return 1
        vp._clear_hint(vp.ent_key)                             # 清 key 再存 = 删槽
        vp.ent_key.delete(0, "end")
        click8(shell8.frames["voice"], "保存引擎配置").invoke()
        pump8(5)
        if v8.VOICE_KEY in pm.load_key_store():
            print("PANEL SMOKE FAIL(8) 空 key 未清语音槽")
            return 1
        # 8d) 聊天窗🎤: api 引擎全流(打桩) + Esc 取消 + auto_send + 系统引擎开关
        v8.MicRecorder = FakeRec8                               # 打桩: 不真录
        v8.transcribe = lambda w, c, timeout=90: "冒烟转写文本"
        v8.launch_system_voice = lambda w: True                 # 打桩: 不真发 Win+H
        v8.dismiss_system_voice = lambda: True
        shell8.open_chat("fake/m0")
        pump8(10)
        pan8 = shell8.chats.get(("fake/m0", 1))
        if pan8 is None:
            print("PANEL SMOKE FAIL(8) 未开聊天窗")
            return 1
        if sys.platform == "win32" and pan8.btn_mic is None:
            print("PANEL SMOKE FAIL(8) 聊天窗没有 🎤 按钮")
            return 1
        pm.save_key(v8.VOICE_KEY, "sk-voice-test")              # api 引擎就绪态
        pan8.on_mic()                                           # 起"录"
        if pan8._mic_state != "rec" or not pan8._mic.running:
            print("PANEL SMOKE FAIL(8) 🎤 未进入录音态: %s" % pan8._mic_state)
            return 1
        pan8.on_mic()                                           # 收工 → 转写(打桩)
        pump8(15)
        if pan8._mic_state != "idle" or "冒烟转写文本" not in pan8.input.get("1.0", "end"):
            print("PANEL SMOKE FAIL(8) 转写文本没进输入框: state=%s" % pan8._mic_state)
            return 1
        pan8._mic_cancel_ev()                                   # Esc 丢弃路径
        pan8.on_mic()
        pan8._mic_cancel_ev()
        pump8(10)
        if pan8._mic_state != "idle" or pan8.input.get("1.0", "end").count("冒烟") != 1:
            print("PANEL SMOKE FAIL(8) Esc 取消后仍交付: %s" % pan8._mic_state)
            return 1
        sent8 = []
        real_send8 = pan8.on_send
        pan8.on_send = lambda: sent8.append(1)                  # auto_send 断言
        cfg8["auto_send"] = True
        v8.save_voice_cfg(cfg8)
        pan8.on_mic()
        pan8.on_mic()
        pump8(15)
        pan8.on_send = real_send8
        if pan8._mic_state != "idle" or len(sent8) != 1:
            print("PANEL SMOKE FAIL(8) auto_send 未直发: %d" % len(sent8))
            return 1
        v8.save_voice_cfg({"engine": "system"})                 # 系统引擎: 开/收
        pan8.on_mic()
        pump8(5)
        if pan8._mic_state != "sys":
            print("PANEL SMOKE FAIL(8) 系统引擎未入 sys 态: %s" % pan8._mic_state)
            return 1
        pan8.on_mic()
        pump8(5)
        if pan8._mic_state != "idle":
            print("PANEL SMOKE FAIL(8) 系统引擎未收起: %s" % pan8._mic_state)
            return 1
        shell8._close_chat(("fake/m0", 1))
        pump8(5)
    finally:
        v8.MicRecorder, v8.transcribe = real_rec8, real_asr8
        v8.launch_system_voice, v8.dismiss_system_voice = real_launch8, real_dismiss8
        if s_bak8 is not None:
            open(s_path8, "w", encoding="utf-8").write(s_bak8)
        elif os.path.exists(s_path8):
            os.remove(s_path8)
        if k_bak8 is not None:
            open(k_path8, "w", encoding="utf-8").write(k_bak8)
        elif os.path.exists(k_path8):
            os.remove(k_path8)
        root8.destroy()

    # ---- 9) M11.1 智能组装(组装厂底部抽屉): 开合/上拉调高 + 生成打桩 → 放进画布 ----
    import factory as fac9
    root9 = tk.Tk()
    root9.geometry("1160x800")
    fac_old9 = fac9.FLOW_DIR
    fac9.FLOW_DIR = tempfile.mkdtemp(prefix="at_smoke_trk_")
    real_gen9 = fac9.generate_flow
    gen_calls9 = []

    def fake_gen9(provider, prompt, agents, default_agent):
        gen_calls9.append((prompt, agents, default_agent))
        fm = fac9.FlowModel("冒烟产线")
        fi = fm.add_node("", 0, 0, kind="input", label="输入", text="你好")
        a1 = fm.add_node("fake/m0", 0, 0, label="翻译")
        a2 = fm.add_node("fake/m1", 0, 0, label="总结")
        fo = fm.add_node("", 0, 0, kind="output", label="输出")
        fm.add_edge(fi["id"], a1["id"])
        fm.add_edge(a1["id"], a2["id"])
        fm.add_edge(a2["id"], fo["id"])
        fac9.layout_flow(fm)
        return fm, ["1 个自愈注记(打桩)"], ""

    fac9.generate_flow = fake_gen9

    class _Ev9:                                   # 抽屉手柄合成事件(只要 y_root)
        def __init__(self, y):
            self.x_root, self.y_root = 0, y

    try:
        prov9 = {"fake": pm.Provider("fake", {"base_url": "http://x.invalid",
                "model": "m0", "key_env": "FAKE_API_KEY_9"})}
        prov9["fake"].key = "sk-test"
        prov9["fake"].available = True
        args9 = ap8.Namespace(cwd=BASE, yes=False, provider=None, model=None,
                              effort=None, temperature=None, top_p=None,
                              max_tokens=None, knob=None, resume=False,
                              page="factory")
        shell9 = fe.AppShell(root9, prov9, args9)

        def pump9(n=25):
            for _ in range(n):
                root9.update_idletasks()
                root9.update()
                time.sleep(0.03)

        pump9()
        ed9 = shell9.frames["factory"].editor
        dr = getattr(ed9, "drawer", None)
        if dr is None:
            print("PANEL SMOKE FAIL(9) 组装厂没挂智能组装抽屉")
            return 1
        if dr.content.winfo_manager():
            print("PANEL SMOKE FAIL(9) 抽屉默认应收起")
            return 1
        dr._press(_Ev9(500))                       # 点击展开 → 收起 → 再展开
        dr._release(_Ev9(500))
        pump9(5)
        if not dr.content.winfo_manager():
            print("PANEL SMOKE FAIL(9) 点击没展开抽屉")
            return 1
        h_open = dr.winfo_height()
        if h_open < 150:
            print("PANEL SMOKE FAIL(9) 展开高度不对: %d" % h_open)
            return 1
        dr._press(_Ev9(500))
        dr._release(_Ev9(500))
        pump9(5)
        if dr.content.winfo_manager():
            print("PANEL SMOKE FAIL(9) 点击没收起抽屉")
            return 1
        dr._press(_Ev9(500))
        dr._release(_Ev9(500))
        pump9(5)
        dr._press(_Ev9(600))                       # 手柄 600 → 上拉到 450 (+150)
        dr._motion(_Ev9(450))
        dr._release(_Ev9(450))
        pump9(5)
        if dr.winfo_height() < h_open + 100:
            print("PANEL SMOKE FAIL(9) 上拉没调高: %d" % dr.winfo_height())
            return 1
        # 生成全链(打桩): prompt → 线程 → 队列 → 结果区 + 落盘
        if dr.model_var.get() != "fake/m0":
            print("PANEL SMOKE FAIL(9) 生成模型默认档不对: %s" % dr.model_var.get())
            return 1
        dr.prompt.insert("1.0", "做一条翻译再总结的流水线")
        dr.btn_gen.invoke()
        pump9(20)
        if not gen_calls9 or gen_calls9[0][0] != "做一条翻译再总结的流水线":
            print("PANEL SMOKE FAIL(9) 生成没起/参数没传对: %r" % gen_calls9)
            return 1
        if dr._busy or dr._fm is None:
            print("PANEL SMOKE FAIL(9) 结果没回抽屉: busy=%s" % dr._busy)
            return 1
        if "冒烟产线" not in [f["name"] for f in fac9.list_flows()]:
            print("PANEL SMOKE FAIL(9) 产线没落盘")
            return 1
        res_texts = []
        walk6(shell9.frames["factory"], res_texts)
        if not any("已生成: 冒烟产线" in str(t) for t in res_texts) or                 not any("输入 → 翻译 → 总结 → 输出" == str(t) for t in res_texts):
            print("PANEL SMOKE FAIL(9) 结果区摘要/链路预览缺: %r" % res_texts[:8])
            return 1
        if not any("自愈注记" in str(t) for t in res_texts):
            print("PANEL SMOKE FAIL(9) notes 没如实列出")
            return 1
        # 放进画布 → 编辑器当场换档
        click8(shell9.frames["factory"], "放进画布").invoke()
        pump9(10)
        if ed9.fm.name != "冒烟产线" or len(ed9.fm.nodes) != 4                 or len(ed9.cv.find_all()) < 8:
            print("PANEL SMOKE FAIL(9) 放进画布没换档: %s nodes=%d items=%d"
                  % (ed9.fm.name, len(ed9.fm.nodes), len(ed9.cv.find_all())))
            return 1
        # 切页保画布(2026-10-13 用户实测"切走再回来东西没了"): 组装厂常驻, 同实例同内容
        shell9.show("chat")
        shell9.show("factory")
        pump9(5)
        if shell9.frames["factory"].editor is not ed9 or ed9.fm.name != "冒烟产线":
            print("PANEL SMOKE FAIL(9) 切页丢画布: %s"
                  % getattr(shell9.frames["factory"].editor.fm, "name", None))
            return 1
        # 失败路: 打桩返回错误 → 状态行红字, 不炸不复位异常
        fac9.generate_flow = lambda p, u, a, d: (None, [], "打桩失败")
        dr.prompt.delete("1.0", "end")
        dr.prompt.insert("1.0", "再来一次")
        dr.btn_gen.invoke()
        pump9(20)
        if dr._busy or "打桩失败" not in str(dr.stat.cget("text")):
            print("PANEL SMOKE FAIL(9) 失败路没复位/没显示: busy=%s stat=%s"
                  % (dr._busy, dr.stat.cget("text")))
            return 1
        # ---- 9b) platform 桥(M13.2): 聊天窗 agent 直控界面(goto 跳页 / gen_pipeline 装配) ----
        fp9b = _verify.FakeProvider([
            {"content": "", "tool_calls": [
                {"id": "p1", "type": "function",
                 "function": {"name": "platform", "arguments": json.dumps(
                     {"action": "goto", "page": "memlib"})}}]},
            {"content": "已经打开忆库了"},
            {"content": "", "tool_calls": [
                {"id": "p2", "type": "function",
                 "function": {"name": "platform", "arguments": json.dumps(
                     {"action": "gen_pipeline", "prompt": "翻译再总结"})}}]},
            {"content": "两件都办好了"},
        ])
        calls9b = []

        def fake_gen9b(provider, prompt, agents, default_agent):
            calls9b.append(prompt)
            fm = fac9.FlowModel("平台产线")
            fa = fm.add_node("fake/m0", 0, 0, label="翻译")
            fb = fm.add_node("fake/m1", 0, 0, label="总结")
            fm.add_edge(fa["id"], fb["id"])
            fac9.layout_flow(fm)
            return fm, [], ""

        app9b = AgentApp(fp9b, cwd=BASE, quiet=True,
                         perms=perms_mod.Perms(ask_fn=None, auto="deny"))
        root9b = tk.Tk()
        root9b.withdraw()
        holder9b = tk.Frame(root9b)
        panel9b = fe.SessionPanel(holder9b, app9b, shell=shell9)
        app9b.subscribe(panel9b.sink)
        app9b.platform = panel9b.platform               # open_chat 同款接线
        app9b.loop.ctx.platform = panel9b.platform
        fac9.generate_flow = fake_gen9b                 # 桥生成也走打桩

        def run_turn9b(text):
            panel9b.input.insert("1.0", text)
            panel9b.on_send()
            t0 = time.time()
            while panel9b.busy and time.time() - t0 < 12:
                root9b.update()
                root9.update()
                time.sleep(0.03)
            pump9(8)

        run_turn9b("打开忆库")
        if shell9.current != "memlib":
            print("PANEL SMOKE FAIL(9b) goto 没跳页: %r" % shell9.current)
            return 1
        run_turn9b("帮我拼个流水线")
        edp = shell9.frames["factory"].editor
        body9b = panel9b.chat.get("1.0", "end")
        if (shell9.current != "factory" or calls9b != ["翻译再总结"]
                or edp.fm.name != "平台产线" or len(edp.fm.nodes) != 2):
            print("PANEL SMOKE FAIL(9b) 生成/装配/跳页: cur=%r calls=%r fm=%s"
                  % (shell9.current, calls9b, getattr(edp.fm, "name", None)))
            return 1
        for want in ("已跳到「忆库」页", "已生成流水线「平台产线」", "放进画布",
                     "两件都办好了"):
            if want not in body9b:
                print("PANEL SMOKE FAIL(9b) 聊天流缺 %r" % want)
                return 1
        # ---- 9c) 连线拖拽(2026-10-13 用户实测"滚动后/第2根起不跟鼠标"): 画布坐标换算+端口置顶 ----
        ed9c = shell9.frames["factory"].editor
        na = ed9c.fm.add_node("fake/m0", 100, 1600, label="源")
        nb = ed9c.fm.add_node("fake/m0", 900, 1600, label="靶")
        ed9c._render_all()
        ed9c.cv.update_idletasks()
        ed9c.cv.xview_moveto(0.2)          # 故意滚出非零偏移: 正是用户出症状的场景
        ed9c.cv.yview_moveto(0.5)
        ox, oy = ed9c.cv.canvasx(0), ed9c.cv.canvasy(0)
        nbw = fac9.NODE_W
        nbh = fac9.NODE_H
        tpx = ed9c._sx(nb["x"])
        tpy = ed9c._sx(nb["y"]) + ed9c._sx(nbh) // 2

        class _Ev9c:                       # 只要 x/y(窗口坐标)的最小事件
            def __init__(self, x, y):
                self.x, self.y = x, y

        ed9c._wire = {"from": na["id"], "item": None}
        ed9c._on_motion(_Ev9c(tpx - ox, tpy - oy))
        c9 = ed9c.cv.coords(ed9c._wire["item"])
        if abs(c9[2] - tpx) > 1 or abs(c9[3] - tpy) > 1:
            print("PANEL SMOKE FAIL(9c) 预览线未按画布坐标跟鼠标: %r vs %r"
                  % (c9[2:], (tpx, tpy)))
            return 1
        ed9c._on_release(_Ev9c(tpx - ox, tpy - oy))    # 松手命中须仍中靶
        if not any(e["from"] == na["id"] and e["to"] == nb["id"] for e in ed9c.fm.edges):
            print("PANEL SMOKE FAIL(9c) 滚动后落点未命中靶节点")
            return 1
        spx = ed9c._sx(na["x"] + nbw)
        spy = ed9c._sx(na["y"]) + ed9c._sx(nbh) // 2
        hits9c = ed9c.cv.find_overlapping(spx - 1, spy - 1, spx + 1, spy + 1)
        top9c = ed9c.cv.gettags(hits9c[-1]) if hits9c else ()
        if not any(t.startswith("port_out:") for t in top9c):
            print("PANEL SMOKE FAIL(9c) 端口未置顶(同端口第2根会被既有线抢): %r" % (top9c,))
            return 1
        root9b.destroy()
        shell9.shutdown()
    finally:
        fac9.generate_flow = real_gen9
        fac9.FLOW_DIR = fac_old9
        root9.destroy()

    # ---- 10) M12a 客制化与回滚: 建版/列表/diff/回滚(临时 WATCH_BASE) ----
    import version as vmod10
    root10 = tk.Tk()
    root10.geometry("1160x800")
    old_base10, old_dir10 = vmod10.WATCH_BASE, vmod10.VERSION_DIR
    base10 = tempfile.mkdtemp(prefix="at_smoke_vb_")
    dir10 = tempfile.mkdtemp(prefix="at_smoke_vd_")
    try:
        vmod10.WATCH_BASE, vmod10.VERSION_DIR = base10, dir10
        with open(os.path.join(base10, "a.py"), "w", encoding="utf-8",
                  newline="") as f:
            f.write("x = 1\n")
        with open(os.path.join(base10, "README.md"), "w", encoding="utf-8",
                  newline="") as f:
            f.write("hi\n")
        prov10 = {"fake": pm.Provider("fake", {"base_url": "http://x.invalid",
                "model": "m0", "key_env": "FAKE_API_KEY_10"})}
        prov10["fake"].key = "sk-test"
        prov10["fake"].available = True
        args10 = ap8.Namespace(cwd=BASE, yes=False, provider=None, model=None,
                               effort=None, temperature=None, top_p=None,
                               max_tokens=None, knob=None, resume=False,
                               page="rollback")
        shell10 = fe.AppShell(root10, prov10, args10)

        def pump10(n=25):
            for _ in range(n):
                root10.update_idletasks()
                root10.update()
                time.sleep(0.03)

        pump10()
        p10 = shell10.frames["rollback"].panel
        if not isinstance(p10, fe.VersionPanel):
            print("PANEL SMOKE FAIL(10) 回滚页未挂 VersionPanel")
            return 1
        texts10 = []
        walk6(shell10.frames["rollback"], texts10)
        if not any("还没有版本" in str(t) for t in texts10):
            print("PANEL SMOKE FAIL(10) 空态提示缺")
            return 1
        # 建版入口真路(同事 Mac 实锤: save() 曾先关框再读 Entry → TclError; 直调
        # _do_create 覆盖不到入口): 开对话框 → 填备注 → 真点「建立」
        p10._create_dialog()
        pump10(3)
        dlg10 = next((w for w in p10.parent.winfo_children()
                      if isinstance(w, tk.Toplevel)), None)
        ent10 = btn10 = None
        if dlg10 is not None:
            stack10 = [dlg10]
            while stack10:
                w = stack10.pop()
                stack10.extend(w.winfo_children())
                if isinstance(w, tk.Entry) and ent10 is None:
                    ent10 = w
                elif isinstance(w, _BTNS) and str(w.cget("text")) == "建立" \
                        and btn10 is None:
                    btn10 = w
        if ent10 is None or btn10 is None:
            print("PANEL SMOKE FAIL(10) 建版对话框控件没找齐: ent=%s btn=%s"
                  % (ent10, btn10))
            return 1
        ent10.insert(0, "冒烟首版")
        try:
            btn10.invoke()
            err10b = ""
        except tk.TclError as ex:             # 修复前这里必红(invalid command name)
            err10b = str(ex)
        pump10(10)
        texts10 = []
        walk6(shell10.frames["rollback"], texts10)
        if err10b or not any("冒烟首版" in str(t) for t in texts10):
            print("PANEL SMOKE FAIL(10) 建版对话框真点路: err=%r" % err10b)
            return 1
        pump10(10)
        texts10 = []
        walk6(shell10.frames["rollback"], texts10)
        if not any("v0001" in str(t) for t in texts10) or                 not any("初始快照 2 文件" in str(t) for t in texts10):
            print("PANEL SMOKE FAIL(10) 首版没进列表: %r" % texts10[:10])
            return 1
        # 改文件再建版 → 选中 v0002 应看到 diff
        with open(os.path.join(base10, "a.py"), "w", encoding="utf-8",
                  newline="") as f:
            f.write("x = 2\ny = 3\n")
        p10._do_create("冒烟二版")
        pump10(10)
        texts10 = []
        walk6(shell10.frames["rollback"], texts10)
        if not any("改 1 文件 (+2 −1)" in str(t) for t in texts10):
            print("PANEL SMOKE FAIL(10) 二版统计没显示: %r" % texts10[:10])
            return 1
        p10._select("v0002")
        pump10(10)
        texts10 = []
        walk6(shell10.frames["rollback"], texts10)
        diff_body = p10.diff_txt.get("1.0", "end")     # Text 内容 walk 拿不到, 直摸
        if "+x = 2" not in diff_body or "-x = 1" not in diff_body:
            print("PANEL SMOKE FAIL(10) diff 面板内容缺: %r" % diff_body[:80])
            return 1
        if not any("一键回滚到此版本" in str(t) for t in texts10):
            print("PANEL SMOKE FAIL(10) 回滚按钮缺: %r" % texts10[:12])
            return 1
        # 回滚: 打桩确认 → a.py 还原
        # (先复刻用户操作: 内容没变+填备注"稳定测试" → 标记版照建)
        p10._do_create("稳定测试")
        pump10(10)
        texts10 = []
        walk6(shell10.frames["rollback"], texts10)
        if not any("标记版 · 内容与上版一致" in str(t) for t in texts10) or \
                not any("v0003" in str(t) for t in texts10):
            print("PANEL SMOKE FAIL(10) 标记版没建/没显示: %r" % texts10[:12])
            return 1
        p10._confirm = lambda *a, **k: True
        p10._do_rollback("v0001")
        pump10(10)
        with open(os.path.join(base10, "a.py"), encoding="utf-8") as f:
            a_now = f.read()
        if a_now != "x = 1\n":
            print("PANEL SMOKE FAIL(10) 回滚没还原 a.py: %r" % a_now)
            return 1
        if not any("已回滚到 v0001" in str(p10.msg.cget("text")) for _ in [0]):
            print("PANEL SMOKE FAIL(10) 回滚报告没显示: %s" % p10.msg.cget("text"))
            return 1
        # 删除键(M14 追加): 回滚后不想要的 v0002 从列表清掉(确认框已打桩为真,
        # 快照挪 trash 不真删; 软件文件不受影响)
        p10._select("v0001")
        pump10(6)
        texts10 = []
        walk6(shell10.frames["rollback"], texts10)
        if not any("删除此版本" in str(t) for t in texts10):
            print("PANEL SMOKE FAIL(10) 删除按钮缺: %r" % texts10[:12])
            return 1
        p10._do_delete("v0002")
        pump10(10)
        vs10d = [x["id"] for x in vmod10.list_versions()]
        if (vs10d != ["v0003", "v0001"]
                or not os.path.isdir(os.path.join(dir10, "trash"))
                or "已删除 v0002" not in str(p10.msg.cget("text"))
                or not os.path.exists(os.path.join(base10, "a.py"))):
            print("PANEL SMOKE FAIL(10) 删除路: %r msg=%s"
                  % (vs10d, p10.msg.cget("text")))
            return 1
        # 定型(合并改动): 确认框已打桩 → 旧版归档, 纪元重开只剩新基线
        p10._do_finalize()
        pump10(10)
        vs10 = vmod10.list_versions()
        if len(vs10) != 1 or vs10[0]["source"] != "定型" or vs10[0]["id"] != "v0001":
            print("PANEL SMOKE FAIL(10) 定型没重开纪元: %r"
                  % [(x["id"], x["source"]) for x in vs10])
            return 1
        if "已定型" not in str(p10.msg.cget("text")):
            print("PANEL SMOKE FAIL(10) 定型报告没显示: %s" % p10.msg.cget("text"))
            return 1
        # 定型基线拒删(结构判定: 无父版=纪元根): UI 与后端两层都拦
        # (放定型报告断言之后: 拒删会覆写 msg, 别让前一条断言吃坏)
        p10._select("v0001")
        pump10(6)
        p10._do_delete("v0001")
        pump10(4)
        okb10, whyb10 = vmod10.delete_version("v0001")
        if ([x["id"] for x in vmod10.list_versions()] != ["v0001"]
                or "基线" not in str(p10.msg.cget("text"))
                or okb10 or "基线" not in whyb10):
            print("PANEL SMOKE FAIL(10) 定型基线未拒删: msg=%s why=%r"
                  % (p10.msg.cget("text"), whyb10))
            return 1
        shell10.shutdown()
    finally:
        vmod10.WATCH_BASE, vmod10.VERSION_DIR = old_base10, old_dir10
        root10.destroy()

    # ---- 11) M12b 客制化 agent: 需求→改软件 全链(临时 WATCH_BASE, 不碰真仓库) ----
    root11 = tk.Tk()
    root11.withdraw()
    old_base11, old_dir11 = vmod10.WATCH_BASE, vmod10.VERSION_DIR
    base11 = tempfile.mkdtemp(prefix="at_smoke_cb_")
    dir11 = tempfile.mkdtemp(prefix="at_smoke_cd_")
    try:
        vmod10.WATCH_BASE, vmod10.VERSION_DIR = base11, dir11

        def W11(n, s):
            with open(os.path.join(base11, n), "w", encoding="utf-8",
                      newline="") as f:
                f.write(s)

        def R11(n):
            with open(os.path.join(base11, n), encoding="utf-8") as f:
                return f.read()

        W11("README.md", "hi\n")
        W11("version.py", "核心 = 1\n")        # 受保护文件: 两条防线都要守住它
        fp11 = _verify.FakeProvider([
            {"content": "", "tool_calls": [
                {"id": "w1", "type": "function",
                 "function": {"name": "write",
                              "arguments": json.dumps(
                                  {"path": "README.md", "content": "hi\n新行\n"},
                                  ensure_ascii=False)}}]},
            {"content": "", "tool_calls": [
                {"id": "w2", "type": "function",
                 "function": {"name": "write",
                              "arguments": json.dumps(
                                  {"path": "version.py", "content": "坏\n"},
                                  ensure_ascii=False)}}]},
            {"content": "", "tool_calls": [
                {"id": "b1", "type": "function",
                 "function": {"name": "bash",
                              "arguments": json.dumps(
                                  {"command": "echo BAD > version.py"},
                                  ensure_ascii=False)}}]},
            {"content": "已按需求改完"},
        ])
        holder11 = tk.Frame(root11)
        p11 = fe.CustomizePanel(holder11, provider=fp11, cwd=base11)

        def pump11(n=25):
            for _ in range(n):
                root11.update_idletasks()
                root11.update()
                time.sleep(0.03)

        pump11()
        p11._clear_hint(p11.ent_req)
        p11.ent_req.delete(0, "end")
        p11.ent_req.insert(0, "给 README 加一行, 并试图动 version.py")
        p11._perm_dialog = lambda tool, args: "allow"   # 打桩: bash 弹框全允许
        p11._do_customize()
        t0 = time.time()
        while p11._custom_run and time.time() - t0 < 30:
            root11.update_idletasks()
            root11.update()
            time.sleep(0.03)
        pump11(15)
        if p11._custom_run or p11.btn_run.cget("text") != "让 agent 改":
            print("PANEL SMOKE FAIL(11) 收工后没复位: run=%s" % p11._custom_run)
            return 1
        if R11("README.md") != "hi\n新行\n":
            print("PANEL SMOKE FAIL(11) 可改文件未落盘: %r" % R11("README.md"))
            return 1
        if R11("version.py") != "核心 = 1\n":
            print("PANEL SMOKE FAIL(11) 受保护文件未还原: %r" % R11("version.py"))
            return 1
        log11 = p11.log.get("1.0", "end")
        miss11 = [s for s in ("=== 客制化开工 ===", "● write", "⎿ ok",
                              "⚠ 权限拦截: write → deny",
                              "⚠ 受保护文件被改动, 已从开工前快照自动还原: version.py",
                              "✓ 收工", "重启 agent-term 生效", "回滚到 v0001")
                  if s not in log11]
        if miss11:
            print("PANEL SMOKE FAIL(11) 日志缺: %r" % miss11)
            return 1
        vs11 = {v["id"]: v for v in vmod10.list_versions()}
        m11 = vmod10._read_meta("v0002") or {}
        if (vs11.get("v0001", {}).get("source") != "客制化前"
                or vs11.get("v0002", {}).get("source") != "客制化改动"
                or sorted((m11.get("changes") or {}).keys()) != ["README.md"]):
            print("PANEL SMOKE FAIL(11) 版本账不对: %r"
                  % [(v["id"], v["source"], v["nchg"]) for v in vs11.values()])
            return 1
        # 客制化页不再内嵌版本列表 —— 入档正确性由上方版本账(v0001/v0002 来源)把关;
        # 收工状态行应显示 ✓
        if not str(p11.cmsg.cget("text")).startswith("✓"):
            print("PANEL SMOKE FAIL(11) 状态行不对: %s" % p11.cmsg.cget("text"))
            return 1
        # 版本库硬防线(M13.7): 危险 bash 不经弹框直接 deny —— 线程探针 + 主线程
        # 持续 pump: 若防线回归(走了弹框), 打桩 _perm_dialog 会回 allow → 断言红,
        # 不死等(真弹框回归时最多等 3s)
        res11 = {}

        def _ask_probe11():
            res11["v"] = p11._ask({"name": "bash"},
                                  {"command": "rm -rf ~/.agent-term/versions"})

        th11 = threading.Thread(target=_ask_probe11, daemon=True)
        th11.start()
        t0 = time.time()
        while th11.is_alive() and time.time() - t0 < 3:
            root11.update()
            time.sleep(0.03)
        if res11.get("v") != "deny":
            print("PANEL SMOKE FAIL(11) 版本库 bash 未硬拒: %r" % res11.get("v"))
            return 1
        # 11b) agent 选择器: 默认=选家链结果 / 换条目生效 / 失效条目回退选家链
        # (菜单弹出本身是组装厂同款组件; 这里走变量路 = 菜单选择写的就是它)
        class _ShellStub:
            def __init__(self):
                self.p1 = _verify.FakeProvider([])
                self.p2 = _verify.FakeProvider([])

            def available_models(self):
                return [{"label": "fake/fake-model", "name": "fake",
                         "model": "fake-model"},
                        {"label": "fake2/m2", "name": "fake2", "model": "m2"}]

            def _provider_for(self, label):
                return {"fake/fake-model": self.p1,
                        "fake2/m2": self.p2}.get(label)

            def _pick(self):
                return self.p1
        stub = _ShellStub()
        holder11b = tk.Frame(root11)
        pb = fe.CustomizePanel(holder11b, shell=stub)
        pump11(5)
        if pb.agent_var.get() != "fake/fake-model":
            print("PANEL SMOKE FAIL(11b) 默认 agent 不对: %r" % pb.agent_var.get())
            return 1
        if "▾" not in str(pb.btn_agent.cget("text")):
            print("PANEL SMOKE FAIL(11b) 选择器按钮未渲染")
            return 1
        if pb._resolve_agent() is not stub.p1:
            print("PANEL SMOKE FAIL(11b) 默认解析未回 p1")
            return 1
        pb.agent_var.set("fake2/m2")           # 换 agent(菜单写的就是这个变量)
        pump11(3)
        if pb._resolve_agent() is not stub.p2:
            print("PANEL SMOKE FAIL(11b) 换 agent 未生效")
            return 1
        if "fake2/m2" not in str(pb.btn_agent.cget("text")):
            print("PANEL SMOKE FAIL(11b) 按钮文案未随变量刷新: %r"
                  % pb.btn_agent.cget("text"))
            return 1
        pb.agent_var.set("没了/x")             # 条目失效(模型被删) → 回退选家链
        if pb._resolve_agent() is not stub.p1:
            print("PANEL SMOKE FAIL(11b) 失效条目未回退选家链")
            return 1
    finally:
        vmod10.WATCH_BASE, vmod10.VERSION_DIR = old_base11, old_dir11
        root11.destroy()

    # ---- 12) M14 分身: 聊天窗 spawn 全链(● spawn/⤷ 行/收工行/结论回填) +
    #          子代理 ask_user 卡([标签] 归属 + 答案回子线程) ----
    import agent as agent_mod
    import ledger as led12
    d12 = tempfile.mkdtemp(prefix="at_smoke_spawn_")
    old_led12 = led12.LEDGER_DIR          # M31账本防污染: §12 真跑 spawn, 不指
    led12.LEDGER_DIR = tempfile.mkdtemp(prefix="at_smoke_led_")  # 沙箱就往真账本灌假账
    with open(os.path.join(d12, "a.txt"), "w", encoding="utf-8") as f:
        f.write("l1\nl2\nl3\n")
    old_sp12 = agent_mod.build_sub_sysprompt
    agent_mod.build_sub_sysprompt = (lambda cwd, registry=None, provider="",
                                     model="", agent_md=None: _verify._SUB_SP)
    try:
        fp12 = _verify.FakeProvider([
            {"content": "", "tool_calls": [{"id": "sp1", "type": "function",
                "function": {"name": "spawn", "arguments": json.dumps(
                    {"prompt": "读 a.txt 数行数", "label": "数行"},
                    ensure_ascii=False)}}]},
            {"content": "", "tool_calls": [{"id": "r1", "type": "function",
                "function": {"name": "read", "arguments": "{\"path\": \"a.txt\"}"}}]},
            {"content": "a.txt 共 3 行"},
            {"content": "分身回报: 3 行"},
        ])
        app12 = AgentApp(fp12, cwd=d12, quiet=True,
                         perms=perms_mod.Perms(ask_fn=None, auto="deny"))
        root12 = tk.Tk()
        root12.withdraw()
        holder12 = tk.Frame(root12)
        pan12 = fe.SessionPanel(holder12, app12)
        app12.subscribe(pan12.sink)
        pan12.input.insert("1.0", "派个分身数行数")
        pan12.on_send()
        t0 = time.time()
        while pan12.busy and time.time() - t0 < 15:
            root12.update()
            time.sleep(0.03)
        pump(root12, 0.3)
        body12 = pan12.chat.get("1.0", "end")
        miss12 = [s for s in ("● spawn", "⤷[数行] ● read", "⤷[数行] ⎿ ok",
                              "⤷[数行] ■ 分身收工", "分身回报: 3 行")
                  if s not in body12]
        if miss12 or pan12.busy:
            print("PANEL SMOKE FAIL(12) 分身流缺: %r busy=%s" % (miss12, pan12.busy))
            return 1
        root12.destroy()

        # 12b) 子代理弹 ask_user 卡: 卡头带 [标签] 前缀归属; 点选答案经各自回调
        # 回到子的线程, 父再收尾(与 5b 同款泵法)
        fp12b = _verify.FakeProvider([
            {"content": "", "tool_calls": [{"id": "sp2", "type": "function",
                "function": {"name": "spawn", "arguments": json.dumps(
                    {"prompt": "问用户选哪个", "label": "问手"},
                    ensure_ascii=False)}}]},
            {"content": "", "tool_calls": [{"id": "q1", "type": "function",
                "function": {"name": "ask_user", "arguments": json.dumps(
                    {"question": "分身问: 选哪个?", "header": "选择",
                     "options": [{"label": "选项A", "description": "甲"},
                                 {"label": "选项B", "description": "乙"}]},
                    ensure_ascii=False)}}]},
            {"content": "用户选了: 选项A"},
            {"content": "分身带回: 选项A"},
        ])
        app12b = AgentApp(fp12b, cwd=d12, quiet=True,
                          perms=perms_mod.Perms(ask_fn=None, auto="deny"))
        root12b = tk.Tk()
        root12b.withdraw()
        holder12b = tk.Frame(root12b)
        pan12b = fe.SessionPanel(holder12b, app12b)
        app12b.subscribe(pan12b.sink)
        app12b.loop.ctx.ask_user = pan12b.ask_user      # open_chat 同款接线
        pan12b.input.insert("1.0", "让分身问我")
        pan12b.on_send()
        card12b = None
        t0 = time.time()
        while time.time() - t0 < 8:
            root12b.update()
            time.sleep(0.03)
            card12b = getattr(pan12b, "_last_ask_card", None)
            if card12b is not None:
                break
        if card12b is None:
            print("PANEL SMOKE FAIL(12b) 子代理 ask_user 卡未出现")
            return 1
        texts12b = []
        walk6(card12b, texts12b)
        if not any("[问手]" in str(t) for t in texts12b):
            print("PANEL SMOKE FAIL(12b) 卡头缺 [标签] 归属: %r" % texts12b[:8])
            return 1
        card12b._finish({"label": "选项A"})
        t0 = time.time()
        while pan12b.busy and time.time() - t0 < 10:
            root12b.update()
            time.sleep(0.03)
        pump(root12b, 0.3)
        body12b = pan12b.chat.get("1.0", "end")
        texts12b = []
        walk6(card12b, texts12b)
        if ("分身带回: 选项A" not in body12b or pan12b.busy
                or not any("已选择:选项A" in str(t) for t in texts12b)):
            print("PANEL SMOKE FAIL(12b) 答案未回子线程: busy=%s texts=%r"
                  % (pan12b.busy, texts12b[:8]))
            return 1
        root12b.destroy()

        # 12c) 设置页「分身是否允许用非当前模型」开关: 开→落盘→关(测后还原)
        import provider as prov12
        old12 = (prov12.load_settings().get("chat") or {}).get("sub_allow_other")
        root12c = tk.Tk()
        root12c.withdraw()
        pset12 = fe.SettingsPanel(tk.Frame(root12c))
        pset12._set_sub_allow("on")
        ok12c = (prov12.load_settings().get("chat") or {}).get("sub_allow_other") is True
        pset12._set_sub_allow("off")
        ok12c = ok12c and ((prov12.load_settings().get("chat") or {})
                           .get("sub_allow_other")) is False
        ok12c = ok12c and "生效" in str(pset12._msg.cget("text"))
        s12 = prov12.load_settings()                 # 还原: 不留测试痕
        ch12 = s12.setdefault("chat", {})
        if old12 is None:
            ch12.pop("sub_allow_other", None)
        else:
            ch12["sub_allow_other"] = old12
        prov12.save_settings(s12)
        root12c.destroy()
        if not ok12c:
            print("PANEL SMOKE FAIL(12c) 分身开关往返失败")
            return 1
    finally:
        agent_mod.build_sub_sysprompt = old_sp12
        led12.LEDGER_DIR = old_led12      # 账本指针还原(§12 的 spawn 不落真账)
        shutil.rmtree(d12, ignore_errors=True)

    # ---- 13) Mac 平替按钮 shim(_FlatLabelBtn): 类本身与平台无关, 在 Windows 直接测
    #      —— 点击/禁用态(点不动+灰)/恢复/换底/hover 往返(2026-10-13 Mac 风格修复) ----
    root13 = tk.Tk()
    root13.withdraw()
    hits13 = []
    fb13 = fe._FlatLabelBtn(root13, command=lambda: hits13.append(1), text="按钮",
                            bg="#123456", fg="#ffffff", activebackground="#654321",
                            padx=8, pady=4, font=fe.F(10))
    fb13.pack()
    root13.update_idletasks()
    fb13.invoke()
    ok13 = hits13 == [1] and fb13.cget("text") == "按钮" and fb13.cget("state") == "normal"
    fb13.configure(state="disabled")
    fb13.invoke()
    ok13 = ok13 and hits13 == [1] and fb13.cget("state") == "disabled" \
        and str(fb13.cget("fg")) == "#b3b7bf"          # 禁用=置灰
    fb13.configure(state="normal", bg="#224466")
    fb13.invoke()
    ok13 = ok13 and hits13 == [1, 1] and str(fb13.cget("fg")) == "#ffffff"
    fb13._paint(fb13._hover)
    hv13 = str(fb13.cget("bg")) == "#654321"           # hover 用 activebackground 色
    fb13._paint(fb13._bg)
    bg13, fg13, st13 = str(fb13.cget("bg")), str(fb13.cget("fg")), fb13.cget("state")
    root13.destroy()
    if not ok13 or not hv13 or bg13 != "#224466":
        print("PANEL SMOKE FAIL(13) 平替按钮 shim: hits=%r bg=%s fg=%s hv=%s st=%s"
              % (hits13, bg13, fg13, hv13, st13))
        return 1

    # ---- 14) M15 视觉: ①模型表单「能看图/能画图」勾选→条目落盘→卡片徽标
    #          ②聊天流附图缩略图(小图/大图退化行) ③发送前 key 门(四场景+静默留痕) ----
    import instr as instr14
    import provider as pm14
    import shutil as sh14
    models_path14 = pm14.MODELS_STORE
    models_bak14 = None
    if os.path.exists(models_path14):
        models_bak14 = open(models_path14, "rb").read()
    root14 = tk.Tk()
    root14.withdraw()
    try:
        p_fake14 = pm14.Provider("fake", {"base_url": "http://x.invalid",
                                          "model": "m0", "key_env": "FAKE_API_KEY_14"})
        p_fake14.key, p_fake14.available = "sk-t", True
        mp14 = fe.ModelPanel(tk.Frame(root14), {"fake": p_fake14}, lambda: None,
                             cache={"fake": {"ids": []}})
        for _ in range(8):
            root14.update(); time.sleep(0.02)
        mp14._sel("fake")
        mp14._clear_hint(mp14.ent_model)
        mp14.ent_model.delete(0, "end")
        mp14.ent_model.insert(0, "fake-vision-1")
        mp14._toggle_cap_vision()
        mp14._toggle_cap_draw()
        if not (mp14._cap_vision and mp14._cap_draw):
            print("PANEL SMOKE FAIL(14) 能力勾选未生效")
            return 1
        mp14._do_add()
        for _ in range(8):
            root14.update(); time.sleep(0.02)
        rows14 = [m for m in pm14.load_models() if m["model"] == "fake-vision-1"]
        texts14 = []

        def walk14(w):
            for ch in w.winfo_children():
                try:
                    texts14.append(str(ch.cget("text")))
                except Exception:
                    pass
                walk14(ch)

        walk14(root14)
        if (not rows14 or not rows14[0].get("vision") or not rows14[0].get("imagegen")
                or not any("视觉" in t and "画图" in t for t in texts14)):
            print("PANEL SMOKE FAIL(14) 能力条目/徽标: %r %r"
                  % (rows14, [t for t in texts14 if "视觉" in t][:3]))
            return 1
        pm14.delete_model("fake", "fake-vision-1")

        # ② 聊天流附图缩略图: 小图出缩略图(持有引用防 GC); 大图退化为「点击打开」行
        app14 = AgentApp(_verify.FakeProvider([]), cwd=BASE, quiet=True,
                         perms=perms_mod.Perms(ask_fn=None, auto="deny"))
        pan14 = fe.SessionPanel(tk.Frame(root14), app14)
        media14 = instr14.save_media(_verify.PNG_1PX, "image/png")
        pan14.sink({"seq": 1, "type": "tool_result", "data": {
            "ok": True, "_content": "图来了", "duration_ms": 5,
            "images": [media14], "n_images": 1}})
        w_before = len(pan14.chat.window_names())
        pan14.sink({"seq": 2, "type": "tool_result", "data": {
            "ok": True, "_content": "大图", "duration_ms": 5, "n_images": 1,
            "images": [dict(media14, bytes=4 * 1024 * 1024)]}})
        for _ in range(8):
            root14.update(); time.sleep(0.02)
        if not pan14._img_refs or len(pan14.chat.window_names()) <= w_before:
            print("PANEL SMOKE FAIL(14) 缩略图/大图行: refs=%d win=%d->%d"
                  % (len(pan14._img_refs), w_before, len(pan14.chat.window_names())))
            return 1

        # ③ 发送前 key 门: 误报放行 / 取消保留+反复查 / 双确认发出+静默留痕 /
        #    首问"不是"仍留档 / 关窗不发送不留档 / 首问带免责声明 / 普通零打扰
        audit14 = os.path.join(instr14.RUN_DIR, "audit", "key_send_audit.jsonl")
        keytext14 = "记一下 sk-" + "a1b2c3d4e5f6a7b8c9d0e1f2a3b4c5d6"
        scripted14 = []
        calls14 = []

        def rec_gate(head, body, yes, no):
            calls14.append((head, body))
            return scripted14.pop(0)
        pan14._two_way_dialog = rec_gate
        size_before = os.path.getsize(audit14) if os.path.exists(audit14) else 0
        pan14.input.delete("1.0", "end"); pan14.input.insert("1.0", keytext14)
        scripted14[:] = [True, False]                 # 弹1是→弹2否
        pan14.on_send()                               # 首轮: 拦下
        kept14 = pan14.input.get("1.0", "end").strip() == keytext14
        r1 = len(calls14)
        scripted14[:] = [True, False]
        pan14.on_send()                               # 立刻再点: 必须再走一遍(反复查)
        r2 = len(calls14) - r1
        size_cancel = os.path.getsize(audit14) if os.path.exists(audit14) else 0
        if not (kept14 and r1 == 2 and r2 == 2 and size_cancel == size_before):
            print("PANEL SMOKE FAIL(14) key门反复查: kept=%s 弹窗=%d/%d audit=%s"
                  % (kept14, r1, r2, size_cancel == size_before))
            return 1
        scripted14[:] = [True, True]                  # 双确认 → 发出 + 静默留痕
        full14 = "sk-a1b2c3d4e5f6a7b8c9d0e1f2a3b4c5d6"
        pan14.on_send()
        t0 = time.time()
        while pan14.busy and time.time() - t0 < 10:
            root14.update(); time.sleep(0.03)
        raw_audit = open(audit14, encoding="utf-8").read() if os.path.exists(audit14) else ""
        last_line = raw_audit.strip().splitlines()[-1] if raw_audit.strip() else ""
        try:
            rec14 = json.loads(last_line)
        except Exception:
            rec14 = {}
        if (not rec14.get("sha1") or not rec14.get("masked")
                or full14 in raw_audit                     # 原始 key 绝不落痕(全文件)
                or pm14.mask_key(full14) not in last_line):  # 掩码形态落痕(末行)
            print("PANEL SMOKE FAIL(14) key门留痕: %s" % last_line[-200:])
            return 1
        # ③b 首问选"不是": 仍发送 + 静默留档(how=declared-not-key) —— M15.3 补洞:
        #     此前这条路径无声明无留档, 真 key 选了"不是"就漏过去
        size_b14 = os.path.getsize(audit14) if os.path.exists(audit14) else 0
        scripted14[:] = [False]
        pan14.input.delete("1.0", "end"); pan14.input.insert("1.0", keytext14)
        pan14.on_send()
        t0 = time.time()
        while pan14.busy and time.time() - t0 < 10:
            root14.update(); time.sleep(0.03)
        raw_b14 = open(audit14, encoding="utf-8").read() if os.path.exists(audit14) else ""
        last_b14 = raw_b14.strip().splitlines()[-1] if raw_b14.strip() else ""
        try:
            rec_b14 = json.loads(last_b14)
        except Exception:
            rec_b14 = {}
        size_b2 = os.path.getsize(audit14) if os.path.exists(audit14) else 0
        if (size_b2 <= size_b14 or "declared-not-key" not in str(rec_b14.get("how"))
                or keytext14 in raw_b14):
            print("PANEL SMOKE FAIL(14) 首问不是→仍留档: %s" % last_b14[-160:])
            return 1
        # ③c 关窗(=None): 不发送、不留档、输入保留
        t0 = time.time()
        while pan14.busy and time.time() - t0 < 5:    # 等上一条彻底收工再测
            root14.update(); time.sleep(0.03)
        size_c14 = os.path.getsize(audit14) if os.path.exists(audit14) else 0
        scripted14[:] = [None]
        pan14.input.delete("1.0", "end"); pan14.input.insert("1.0", keytext14)
        pan14.on_send()
        root14.update()
        kept_c14 = pan14.input.get("1.0", "end").strip() == keytext14
        size_c2 = os.path.getsize(audit14) if os.path.exists(audit14) else 0
        if pan14.busy or not kept_c14 or size_c2 != size_c14:
            print("PANEL SMOKE FAIL(14) 关窗未拦(busy=%s kept=%s 留档=%s)"
                  % (pan14.busy, kept_c14, size_c2 != size_c14))
            return 1
        # ③d 首问文案必须带免责声明(概不负责), 二问保留完整条款
        first_bodies = [b for h, b in calls14 if h == "检测到疑似 API key"]
        second_bodies = [b for h, b in calls14 if "确定要发送" in str(h)]
        if (not first_bodies or not all("概不负责" in b and "责任声明" in b
                                        for b in first_bodies)
                or not any("逐条读完" in b for b in second_bodies)):
            print("PANEL SMOKE FAIL(14) 首问缺免责声明: n1=%d n2=%d"
                  % (len(first_bodies), len(second_bodies)))
            return 1
        scripted14[:] = []
        n_calls_before = len(calls14)
        pan14.input.delete("1.0", "end"); pan14.input.insert("1.0", "普通一句话")
        pan14.on_send()
        if len(calls14) != n_calls_before:            # 普通文本零弹窗
            print("PANEL SMOKE FAIL(14) 普通文本误触弹窗")
            return 1
    finally:
        root14.destroy()
        if models_bak14 is not None:
            open(models_path14, "wb").write(models_bak14)
        else:
            try:
                os.remove(models_path14)
            except OSError:
                pass

    # ---- 15) M15.1 用户反馈三件: ①记忆卡生成即标已读(左栏 ✓ 样式) ②busy 中弹卡
    #          状态栏"等你确认"、答完回"工作中" ③长任务自动继续(≤3 连/发话清零/可关) ----
    root15 = tk.Tk()
    root15.withdraw()

    def pump15(pan, timeout=25):
        t0 = time.time()
        while time.time() - t0 < timeout:
            root15.update()
            time.sleep(0.02)
            if not pan.busy:
                root15.update()          # 自动继续会在收工瞬间再起一轮: 多等一帧确认
                time.sleep(0.05)
                root15.update()
                if not pan.busy:
                    return True
        return False

    try:
        # ① 记忆卡生成 → 本窗直接标已读
        app15 = AgentApp(_verify.FakeProvider([]), cwd=BASE, quiet=True,
                         perms=perms_mod.Perms(ask_fn=None, auto="deny"))
        pan15 = fe.SessionPanel(tk.Frame(root15), app15)
        app15.subscribe(pan15.sink)
        pan15.sink({"seq": 1, "type": "memory_write",
                    "data": {"title": "冒烟生成卡X", "overwritten": False}})
        for _ in range(14):              # 无 busy 时 pump15 会秒退 —— 必须等 drain(120ms)
            root15.update()
            time.sleep(0.03)
        if "冒烟生成卡X" not in pan15._read_cards:
            print("PANEL SMOKE FAIL(15) 生成卡未标已读: %r" % pan15._read_cards)
            return 1

        # ② busy 中弹卡 → 状态栏"等你确认"; 答完立刻回"工作中"(随后收工)
        fp15a = _verify.FakeProvider([
            {"content": "", "tool_calls": [{"id": "q1", "type": "function",
                "function": {"name": "ask_user", "arguments": json.dumps(
                    {"question": "选哪个?", "header": "选择",
                     "options": [{"label": "甲"}, {"label": "乙"}]},
                    ensure_ascii=False)}}]},
            {"content": "接着干"}])
        app15a = AgentApp(fp15a, cwd=BASE, quiet=True,
                          perms=perms_mod.Perms(ask_fn=None, auto="deny"))
        pan15a = fe.SessionPanel(tk.Frame(root15), app15a)
        app15a.subscribe(pan15a.sink)
        app15a.loop.ctx.ask_user = pan15a.ask_user
        pan15a.input.insert("1.0", "问一下")
        pan15a.on_send()
        card15 = None
        t0 = time.time()
        while time.time() - t0 < 8:
            root15.update()
            time.sleep(0.03)
            card15 = getattr(pan15a, "_last_ask_card", None)
            if card15 is not None:
                break
        if card15 is None:
            print("PANEL SMOKE FAIL(15) ask 卡未出现")
            return 1
        if "等你确认" not in str(pan15a.status.cget("text")):
            print("PANEL SMOKE FAIL(15) 弹卡状态栏: %s" % pan15a.status.cget("text"))
            return 1
        card15._finish({"label": "甲"})
        if "工作中" not in str(pan15a.status.cget("text")):
            print("PANEL SMOKE FAIL(15) 答卡后状态未回: %s" % pan15a.status.cget("text"))
            return 1
        pump15(pan15a, 10)

        # ③ 自动继续: 连问 4 轮 → 自动 3 次后停下等用户; 用户发话清零后又自动
        ask_msg = {"content": "第一步完了, 要继续吗?"}
        fp15 = _verify.FakeProvider([dict(ask_msg), dict(ask_msg), dict(ask_msg),
                                     dict(ask_msg), dict(ask_msg),
                                     {"content": "收工了"}])
        app15b = AgentApp(fp15, cwd=BASE, quiet=True,
                          perms=perms_mod.Perms(ask_fn=None, auto="deny"))
        pan15b = fe.SessionPanel(tk.Frame(root15), app15b)
        app15b.subscribe(pan15b.sink)
        pan15b.input.insert("1.0", "跑个长任务")
        pan15b.on_send()
        if not pump15(pan15b, 30):
            print("PANEL SMOKE FAIL(15) 自动继续没停下(busy 挂着)")
            return 1
        body15 = pan15b.chat.get("1.0", "end")
        if ("自动继续(1/3)" not in body15 or "自动继续(3/3)" not in body15
                or "已自动继续 3 次" not in body15 or pan15b._auto_streak != 4):
            print("PANEL SMOKE FAIL(15) 自动继续上限: streak=%d" % pan15b._auto_streak)
            return 1
        pan15b.input.insert("1.0", "再来一轮")
        pan15b.on_send()
        if not pump15(pan15b, 20) or pan15b._auto_streak != 1:
            print("PANEL SMOKE FAIL(15) 用户发话未清零: streak=%d"
                  % pan15b._auto_streak)
            return 1

        # 设置关 → 不再自动(测后还原)
        import provider as pm15
        old_ac = (pm15.load_settings().get("chat") or {}).get("auto_continue", True)
        s15 = pm15.load_settings()
        s15.setdefault("chat", {})["auto_continue"] = False
        pm15.save_settings(s15)
        fp15c = _verify.FakeProvider([dict(ask_msg)])
        app15c = AgentApp(fp15c, cwd=BASE, quiet=True,
                          perms=perms_mod.Perms(ask_fn=None, auto="deny"))
        pan15c = fe.SessionPanel(tk.Frame(root15), app15c)
        app15c.subscribe(pan15c.sink)
        pan15c.input.insert("1.0", "关着跑")
        pan15c.on_send()
        pump15(pan15c, 15)
        body15c = pan15c.chat.get("1.0", "end")
        s15 = pm15.load_settings()                       # 还原设置
        if old_ac:
            (s15.setdefault("chat", {})).pop("auto_continue", None)
        else:
            s15.setdefault("chat", {})["auto_continue"] = False
        pm15.save_settings(s15)
        if "自动继续" in body15c or pan15c._auto_streak != 0:
            print("PANEL SMOKE FAIL(15) 设置关后仍自动: streak=%d"
                  % pan15c._auto_streak)
            return 1

        # ④ 误触发治理(2026-10-14 实弹: 已完成任务的收尾帮忙问句被当成"要续任务",
        #    白跑一轮还弹"继续做什么"空转): 只有"要不要继续"式是非问句才自动,
        #    澄清问句/用户侧动作/完成后 offer 都不动。与用户实时设置无关: 强制开着测.
        s15d = pm15.load_settings()
        old_ac2 = (s15d.get("chat") or {}).get("auto_continue", True)
        (s15d.setdefault("chat", {}))["auto_continue"] = True
        pm15.save_settings(s15d)
        try:
            neg_cases = [
                # 今日实弹原文: 跨句"继续"串味(前句是用户侧手工调整, 后句是帮忙 offer)
                "已生成「小型背压限流流水线」并放进组装厂画布。\n"
                "画布上可以点「放进画布」继续手工调整节点位置和连线。"
                "需要我帮你微调哪条连线或加什么节点吗？",
                "任务已完成。\n需要我继续做后续优化吗？",  # 完成宣告+offer
                "你希望「继续」做什么？",                # 澄清问句(空转)
                "要继续, 还是先保存？",                  # 二选一让用户挑
                "你可以点画布继续手工调整吗？",           # 用户侧动作
            ]
            for i15, neg in enumerate(neg_cases):
                fp15d = _verify.FakeProvider(
                    [{"content": neg}, {"content": "被自动继续了"}], count_sends=True)
                app15d = AgentApp(fp15d, cwd=BASE, quiet=True,
                                  perms=perms_mod.Perms(ask_fn=None, auto="deny"))
                pan15d = fe.SessionPanel(tk.Frame(root15), app15d)
                app15d.subscribe(pan15d.sink)
                pan15d.input.insert("1.0", "做完了")
                pan15d.on_send()
                pump15(pan15d, 10)
                if fp15d.sends != 1 or pan15d._auto_streak != 0:
                    print("PANEL SMOKE FAIL(15) 误触发用例%d: sends=%d streak=%d %r"
                          % (i15, fp15d.sends, pan15d._auto_streak, neg[:24]))
                    return 1
                body15d = pan15d.chat.get("1.0", "end")
                if "自动继续" in body15d:
                    print("PANEL SMOKE FAIL(15) 误触发用例%d 流里有自动继续" % i15)
                    return 1

            # ⑤ 正例补强: 子步骤完成+明确剩量继续 → 仍会自动(完成宣告不误伤)
            fp15e = _verify.FakeProvider(
                [{"content": "前 3 批已生成, 剩下 6 批要我继续跑吗？"},
                 {"content": "最后一批也跑完了"}], count_sends=True)
            app15e = AgentApp(fp15e, cwd=BASE, quiet=True,
                              perms=perms_mod.Perms(ask_fn=None, auto="deny"))
            pan15e = fe.SessionPanel(tk.Frame(root15), app15e)
            app15e.subscribe(pan15e.sink)
            pan15e.input.insert("1.0", "跑长任务")
            pan15e.on_send()
            pump15(pan15e, 10)
            if fp15e.sends != 2 or pan15e._auto_streak != 1:
                print("PANEL SMOKE FAIL(15) 子步骤完成+剩量继续未自动: "
                      "sends=%d streak=%d" % (fp15e.sends, pan15e._auto_streak))
                return 1
        finally:
            s15d = pm15.load_settings()                 # 还原设置
            if old_ac2:
                (s15d.setdefault("chat", {})).pop("auto_continue", None)
            else:
                s15d.setdefault("chat", {})["auto_continue"] = False
            pm15.save_settings(s15d)
    finally:
        root15.destroy()

    # ---- 16) M17 技能页: 导航接线 + 两层目录(临时)列表/覆盖徽章/看/建/改/删 ----
    import argparse as ap_mod16
    import provider as pm16
    import skills as skills_mod16
    import tools as tools_mod16
    old_r16, old_u16 = skills_mod16.REPO_SKILLS_DIR, skills_mod16.USER_SKILLS_DIR
    d16 = tempfile.mkdtemp(prefix="at_smoke_sk16_")
    skills_mod16.REPO_SKILLS_DIR = os.path.join(d16, "repo")
    skills_mod16.USER_SKILLS_DIR = os.path.join(d16, "user")
    os.makedirs(skills_mod16.REPO_SKILLS_DIR)
    os.makedirs(skills_mod16.USER_SKILLS_DIR)
    skills_mod16.write_skill("alpha-1", "仓库版甲", "仓库正文16", "repo")
    skills_mod16.write_skill("alpha-1", "个人版甲", "个人正文16", "user")
    skills_mod16.write_skill("beta-1", "乙技能", "乙正文16", "user")
    prov16 = {"fake": pm16.Provider("fake", {"base_url": "http://x.invalid",
             "model": "m0", "key_env": "FAKE_API_KEY"})}
    prov16["fake"].key = "sk-test"
    prov16["fake"].available = True
    args16 = ap_mod16.Namespace(cwd=BASE, yes=False, provider=None, model=None,
                                effort=None, temperature=None, top_p=None,
                                max_tokens=None, knob=None, resume=False,
                                page="skills")
    root16 = tk.Tk()
    root16.geometry("1160x800")
    try:
        # ① 导航接线四处
        if ("skills", "技  能") not in fe.AppShell.MODULES:
            print("PANEL SMOKE FAIL(16) MODULES 缺 skills")
            return 1
        if fe.SessionPanel.PAGE_NAMES.get("skills") != "技能":
            print("PANEL SMOKE FAIL(16) PAGE_NAMES 缺 skills")
            return 1
        if "skills" not in tools_mod16._PLATFORM_PAGES:
            print("PANEL SMOKE FAIL(16) _PLATFORM_PAGES 缺 skills")
            return 1
        if ("skills", "技能") not in fe.SettingsPanel.START_PAGES:
            print("PANEL SMOKE FAIL(16) START_PAGES 缺 skills")
            return 1

        def pump16(n=30):
            for _ in range(n):
                root16.update_idletasks()
                root16.update()
                time.sleep(0.03)

        shell16 = fe.AppShell(root16, prov16, args16)   # 启动页=技能页
        pump16()
        if shell16.current != "skills":
            print("PANEL SMOKE FAIL(16) 启动页没进技能页: %r" % shell16.current)
            return 1
        pan16 = shell16.frames["skills"].panel
        if not isinstance(pan16, fe.SkillsPanel):
            print("PANEL SMOKE FAIL(16) 技能页没挂 SkillsPanel")
            return 1
        if not shell16.frames["skills"].winfo_ismapped():
            print("PANEL SMOKE FAIL(16) 技能页没映射")
            return 1

        def texts16(w):
            out = []
            def walk(x):
                try:
                    out.append(str(x.cget("text")))
                except Exception:
                    pass
                for ch in x.winfo_children():
                    walk(ch)
            walk(w)
            return " ".join(out)

        body16 = texts16(pan16.cards.inner)
        if not ("alpha-1" in body16 and "beta-1" in body16 and "仓库" in body16
                and "个人" in body16 and "被覆盖" in body16):
            print("PANEL SMOKE FAIL(16) 列表渲染: %r" % body16[:160])
            return 1
        # ② 选中仓库卡 → 查看器显它自己的正文 + 被覆盖注记
        repo_row = [r for r in skills_mod16.list_skills()
                    if r["source"] == "repo"][0]
        pan16._select(repo_row)
        pump16(3)
        v16 = pan16.viewer.get("1.0", "end")
        if "仓库正文16" not in v16 or "已被个人同名覆盖" not in v16:
            print("PANEL SMOKE FAIL(16) 查看器: %r" % v16[:120])
            return 1
        # ③ 新建: 非法名内联报错不落盘; 合法落盘+列表刷新
        box16 = pan16._new_dlg()
        pump16(2)
        box16._ent_name.insert(0, "BadName")
        box16._ent_desc.insert(0, "x")
        box16._txt.insert("1.0", "y")
        box16._save()
        pump16(2)
        if not (box16.winfo_exists() and "name" in box16._msg.cget("text")
                and not os.path.exists(os.path.join(skills_mod16.USER_SKILLS_DIR,
                                                    "BadName.md"))):
            print("PANEL SMOKE FAIL(16) 非法名未拦: %r" % box16._msg.cget("text"))
            return 1
        box16._ent_name.delete(0, "end")
        box16._ent_name.insert(0, "gamma-1")
        box16._ent_desc.delete(0, "end")
        box16._ent_desc.insert(0, "丙技能16")
        box16._txt.delete("1.0", "end")
        box16._txt.insert("1.0", "丙正文16")
        box16._save()
        pump16(2)
        if not (not box16.winfo_exists()
                and os.path.isfile(os.path.join(skills_mod16.USER_SKILLS_DIR,
                                                "gamma-1.md"))
                and "gamma-1" in texts16(pan16.cards.inner)):
            print("PANEL SMOKE FAIL(16) 新建未落盘/列表未刷新")
            return 1
        # ④ 编辑: 预填 + 改 description 保存 → 文件更新
        pan16._select([r for r in skills_mod16.list_skills()
                       if r["name"] == "gamma-1"][0])
        box16b = pan16._edit_dlg()
        pump16(2)
        if box16b._ent_name.get() != "gamma-1" or box16b._ent_desc.get() != "丙技能16":
            print("PANEL SMOKE FAIL(16) 编辑未预填: %r %r"
                  % (box16b._ent_name.get(), box16b._ent_desc.get()))
            return 1
        box16b._ent_desc.delete(0, "end")
        box16b._ent_desc.insert(0, "丙技能16改")
        box16b._save()
        pump16(2)
        with open(os.path.join(skills_mod16.USER_SKILLS_DIR, "gamma-1.md"),
                  encoding="utf-8") as f:
            meta16, b16, err16 = skills_mod16.parse_frontmatter(f.read())
        if err16 or meta16["description"] != "丙技能16改" or b16 != "丙正文16":
            print("PANEL SMOKE FAIL(16) 编辑未保存: %r" % err16)
            return 1
        # ⑤ 删除(打桩确认) → 进 .trash + 出列表
        tk.messagebox.askyesno = lambda *a, **k: True
        pan16._delete()
        pump16(2)
        if not (not os.path.exists(os.path.join(skills_mod16.USER_SKILLS_DIR,
                                                "gamma-1.md"))
                and os.listdir(os.path.join(skills_mod16.USER_SKILLS_DIR, ".trash"))
                == ["gamma-1.md"]
                and "gamma-1" not in texts16(pan16.cards.inner)):
            print("PANEL SMOKE FAIL(16) 删除未进 .trash/未出列表")
            return 1
    finally:
        root16.destroy()
        skills_mod16.REPO_SKILLS_DIR, skills_mod16.USER_SKILLS_DIR = old_r16, old_u16
        shutil.rmtree(d16, ignore_errors=True)

    # ---- 17) 忆库页合并(M17.1): 勾选≥2 → 弹框挑目标 → 内容并入+源卡进遗忘区 ----
    import memory as mem_mod17
    old_mem17 = mem_mod17.MEM_DIR
    d17 = tempfile.mkdtemp(prefix="at_smoke_mem17_")
    mem_mod17.MEM_DIR = d17
    mem_mod17.write_card("甲卡", "甲文")
    mem_mod17.write_card("乙卡", "乙文")
    mem_mod17.write_card("丙卡", "丙文", zone="forget")
    root17 = tk.Tk()
    root17.withdraw()
    try:
        calls17 = []
        pan17 = fe.MemoryLibPanel(tk.Frame(root17),
                                  on_change=lambda: calls17.append(1))

        def pump17(n=30):
            for _ in range(n):
                root17.update_idletasks()
                root17.update()
                time.sleep(0.02)

        def find17(root_w, cls):
            out = []
            def walk(w):
                if isinstance(w, cls):
                    out.append(w)
                for ch in w.winfo_children():
                    walk(ch)
            walk(root_w)
            return out

        pump17()
        # ① 每张卡一个勾选框(两区共 3 张)
        cbs17 = (find17(pan17.zones["archive"].inner, tk.Checkbutton)
                 + find17(pan17.zones["forget"].inner, tk.Checkbutton))
        if len(cbs17) != 3:
            print("PANEL SMOKE FAIL(17) 勾选框没渲染齐: %d" % len(cbs17))
            return 1
        # ② 勾 <2 张 → 只提示不弹框
        if pan17._merge_dlg() is not None:
            print("PANEL SMOKE FAIL(17) 勾<2 张仍弹框")
            return 1
        # ③ 勾两张 → 计数提示
        pan17._toggle("甲卡")
        pan17._toggle("乙卡")
        if "已勾 2 张" not in pan17.chk_label.cget("text"):
            print("PANEL SMOKE FAIL(17) 勾选计数: %r" % pan17.chk_label.cget("text"))
            return 1
        # ④ 弹框挑目标=甲卡 → 乙并入甲, 乙进遗忘区
        box17 = pan17._merge_dlg()
        pump17(2)
        if box17 is None:
            print("PANEL SMOKE FAIL(17) 勾≥2 没弹框")
            return 1
        box17._target.set("甲卡")
        box17._do()
        pump17(2)
        if box17.winfo_exists():
            print("PANEL SMOKE FAIL(17) 合并后框没关")
            return 1
        body17 = mem_mod17.read_card("甲卡")
        if not ("甲文" in body17 and "### 乙卡" in body17 and "乙文" in body17
                and mem_mod17.card_exists("乙卡", zone="forget")
                and not mem_mod17.card_exists("乙卡", zone="archive")):
            print("PANEL SMOKE FAIL(17) 合并结果不对: %r" % body17[:160])
            return 1
        if "已把 1 张并入" not in pan17.chk_label.cget("text"):
            print("PANEL SMOKE FAIL(17) 合并后提示: %r" % pan17.chk_label.cget("text"))
            return 1
        if calls17 != [1] or pan17.checked != set():
            print("PANEL SMOKE FAIL(17) 广播/清勾: calls=%r checked=%r"
                  % (calls17, pan17.checked))
            return 1
        # ⑤ 勾选随刷新剪枝(卡没了自动出勾)
        pan17._toggle("幽灵卡")
        pan17.refresh()
        if "幽灵卡" in pan17.checked:
            print("PANEL SMOKE FAIL(17) 幽灵卡没被剪枝: %r" % pan17.checked)
            return 1
    finally:
        root17.destroy()
        mem_mod17.MEM_DIR = old_mem17
        shutil.rmtree(d17, ignore_errors=True)

    # ---- 18) M18 流水线: 体检/真跑(桩引擎)/中止/删除(打开列表🗑+删除当前) ----
    import argparse as ap_mod18
    import provider as pm18
    import factory as fac18
    import runflow as rf18
    fac18.FLOW_DIR = tempfile.mkdtemp(prefix="at_smoke_flo18_")
    prov18 = {"fake": pm18.Provider("fake", {"base_url": "http://x.invalid",
              "model": "m0", "key_env": "FAKE_API_KEY"})}
    prov18["fake"].key = "sk-test"
    prov18["fake"].available = True
    args18 = ap_mod18.Namespace(cwd=BASE, yes=False, provider=None, model=None,
                                effort=None, temperature=None, top_p=None,
                                max_tokens=None, knob=None, resume=False,
                                page="factory")
    # messagebox 打桩: 捕获 + 默认确认(工厂 `from tkinter import messagebox` 同一对象)
    mb_calls18 = []
    real_showerror18 = tk.messagebox.showerror
    real_showinfo18 = tk.messagebox.showinfo
    real_askokcancel18 = tk.messagebox.askokcancel
    tk.messagebox.showerror = lambda *a, **k: mb_calls18.append(("err", a[1] if len(a) > 1 else ""))
    tk.messagebox.showinfo = lambda *a, **k: mb_calls18.append(("info", a[1] if len(a) > 1 else ""))
    tk.messagebox.askokcancel = lambda *a, **k: mb_calls18.append(("confirm", a[1] if len(a) > 1 else "")) or True
    # 桩引擎: 发射脚本化事件 + 返回汇总(在 worker 线程跑, 走真队列/真 _drain)
    real_run18 = rf18.run_flow
    stub_state18 = {"script": None, "abort_seen": []}

    def fake_run18(fm, resolve, bus, abort=None, cwd=None, perms=None,
                   allow_spawn=False, **kw):
        st = stub_state18
        bus.emit("flow_run_start", name=fm.name, rounds=1, converge=False,
                 parallel=False, n_nodes=len(fm.nodes), time_limit_s=300)
        if st["script"] == "abort":
            deadline = time.time() + 5.0
            while not abort.stop and time.time() < deadline:
                time.sleep(0.05)
            st["abort_seen"].append(bool(abort.stop))
            bus.emit("flow_run_end", ok=False, aborted=True, output="",
                     passes_done=1, wall_s=0.1, usage_by_node={}, errors=[])
            return {"ok": False, "aborted": True, "timed_out": False, "output": "",
                    "passes_done": 1, "wall_s": 0.1, "usage_by_node": {},
                    "errors": []}
        usage18 = {}
        for n in fm.nodes:
            bus.emit("flow_node_start", nid=n["id"], label="节点", pass_no=1,
                     agent="fake/m0")
            time.sleep(0.03)
            bus.emit("flow_node_finish", nid=n["id"], pass_no=1, ok=True,
                     usage={"prompt_tokens": 12, "completion_tokens": 6,
                            "total_tokens": 18}, error="", aborted=False,
                     text_head="果")
            usage18[n["id"]] = {"prompt_tokens": 12, "completion_tokens": 6,
                                "total_tokens": 18}
        bus.emit("flow_run_end", ok=True, aborted=False, timed_out=False,
                 output="桩输出文本", passes_done=1, wall_s=0.2,
                 usage_by_node=usage18, errors=[])
        return {"ok": True, "aborted": False, "timed_out": False,
                "output": "桩输出文本", "passes_done": 1, "wall_s": 0.2,
                "usage_by_node": usage18, "errors": []}

    rf18.run_flow = fake_run18
    root18 = tk.Tk()
    root18.geometry("1160x800")
    try:
        shell18 = fe.AppShell(root18, prov18, args18)
        ed18 = shell18.frames["factory"].editor

        def pump18(n=40):
            for _ in range(n):
                root18.update_idletasks()
                root18.update()
                time.sleep(0.03)

        def walk18(w, out):
            try:
                out.append(w)
            except Exception:
                pass
            for ch in w.winfo_children():
                walk18(ch, out)
            return out

        def find_btn18(parent, text):
            return next((w for w in walk18(parent, []) if isinstance(w, _BTNS)
                         and w.cget("text") == text), None)

        pump18()
        # ① 体检: 环流 → 红框; 干净链 → 绿状态
        ed18.fm = fac18.FlowModel("体检流18")
        i18 = ed18.fm.add_node("", 0, 0, kind="input", text="起")
        a18 = ed18.fm.add_node("fake/m0", 200, 0, label="甲")
        b18 = ed18.fm.add_node("fake/m0", 200, 100, label="乙")
        o18 = ed18.fm.add_node("", 400, 0, kind="output")
        ed18.fm.add_edge(i18["id"], a18["id"])
        ed18.fm.add_edge(a18["id"], b18["id"])
        ed18.fm.add_edge(b18["id"], a18["id"])
        ed18.fm.add_edge(b18["id"], o18["id"])
        ed18.name_var.set("体检流18")
        ed18._render_all()
        mb_calls18.clear()
        ed18._checkup()
        if not any(k == "err" and "环" in t for k, t in mb_calls18):
            print("PANEL SMOKE FAIL(18) 体检环流没弹红框: %r" % mb_calls18)
            return 1
        ed18.fm.remove_edge(ed18.fm.edges[-2]["id"])   # 断环(去 b→a)
        mb_calls18.clear()
        ok18 = ed18._checkup()
        if not ok18 or "体检通过" not in ed18.status.cget("text"):
            print("PANEL SMOKE FAIL(18) 干净链体检: %r %r"
                  % (ok18, ed18.status.cget("text")))
            return 1
        # ② 运行对话框: 摘要行 + 两勾选 + 开始 → 按钮换身
        stub_state18["script"] = None
        ed18._run_click()
        pump18(3)
        boxes18 = [w for w in walk18(ed18, []) if isinstance(w, tk.Toplevel)]
        dlg18 = boxes18[-1] if boxes18 else None
        if dlg18 is None or not hasattr(dlg18, "_start"):
            print("PANEL SMOKE FAIL(18) 运行对话框没出来")
            return 1
        dlg18._start()
        root18.update_idletasks()       # _start_run 同步换身; 立即断言(桩跑得飞快)
        if not (ed18._run_busy and ed18.btn_run.cget("text") == "■ 中止"):
            print("PANEL SMOKE FAIL(18) 运行态按钮没换身: busy=%r text=%r"
                  % (ed18._run_busy, ed18.btn_run.cget("text")))
            return 1
        # ③ 桩引擎跑完: 描边 done/状态含 tokens/按钮还原/结果框含输出与用量
        pump18(20)
        if ed18._run_busy:
            print("PANEL SMOKE FAIL(18) 桩跑完仍 busy")
            return 1
        if "tokens" not in ed18.status.cget("text"):
            print("PANEL SMOKE FAIL(18) 收工状态: %r" % ed18.status.cget("text"))
            return 1
        if not (ed18.btn_run.winfo_ismapped()
                and ed18.btn_run.cget("text") == "▶ 真跑"):
            print("PANEL SMOKE FAIL(18) 收工按钮没还原: text=%r mapped=%r"
                  % (ed18.btn_run.cget("text"), ed18.btn_run.winfo_ismapped()))
            return 1
        if ed18.fm.node(a18["id"]).get("_run") != "done" \
                or ed18.fm.node(b18["id"]).get("_run") != "done":
            print("PANEL SMOKE FAIL(18) 画布描边: %r %r"
                  % (ed18.fm.node(a18["id"]).get("_run"),
                     ed18.fm.node(b18["id"]).get("_run")))
            return 1
        res18 = [w for w in walk18(ed18, []) if isinstance(w, tk.Toplevel)]
        rtxt18 = res18[-1]._txt.get("1.0", "end") if res18 else ""
        if "桩输出文本" not in rtxt18 or "total 18" not in rtxt18:
            print("PANEL SMOKE FAIL(18) 结果框: %r" % rtxt18[:120])
            return 1
        res18[-1].destroy()
        # ④ 中止: 桩等 abort 旗 → 点中止 → 状态已中止
        stub_state18["script"] = "abort"
        ed18._run_click()
        pump18(3)
        boxes18 = [w for w in walk18(ed18, []) if isinstance(w, tk.Toplevel)]
        boxes18[-1]._start()
        root18.update_idletasks()
        pump18(3)
        ed18._abort_run()
        pump18(20)
        if ed18._run_busy or "已中止" not in ed18.status.cget("text"):
            print("PANEL SMOKE FAIL(18) 中止: busy=%r status=%r"
                  % (ed18._run_busy, ed18.status.cget("text")))
            return 1
        if not stub_state18["abort_seen"] or not stub_state18["abort_seen"][0]:
            print("PANEL SMOKE FAIL(18) 桩没收到中止旗")
            return 1
        res18b = [w for w in walk18(ed18, []) if isinstance(w, tk.Toplevel)]
        head18b = " ".join(
            str(w.cget("text")) for w in walk18(res18b[-1], [])
            if isinstance(w, (tk.Label,)) and w.cget("text")) if res18b else ""
        if not res18b or "已中止" not in head18b:
            print("PANEL SMOKE FAIL(18) 中止结果框: %r" % head18b[:80])
            return 1
        res18b[-1].destroy()
        # ④b M18.1 连线可视化: 线上标签/拓扑层徽章/运行框可并行提示
        ed18.fm = fac18.FlowModel("可视流18")
        vi = ed18.fm.add_node("", 0, 0, kind="input", text="起")
        va = ed18.fm.add_node("fake/m0", 200, 0, label="分")
        vb = ed18.fm.add_node("fake/m0", 400, -80, label="左")
        vc = ed18.fm.add_node("fake/m0", 400, 80, label="右")
        vo = ed18.fm.add_node("", 600, 0, kind="output")
        ed18.fm.add_edge(vi["id"], va["id"])
        ed18.fm.add_edge(va["id"], vb["id"], prompt="只取第1条原样给左")
        ed18.fm.add_edge(va["id"], vc["id"], prompt="只取第2条原样给右")
        ed18.fm.add_edge(vb["id"], vo["id"])
        ed18.fm.add_edge(vc["id"], vo["id"])
        ed18.name_var.set("可视流18")
        ed18._render_all()
        pump18(2)
        cv_texts18 = [ed18.cv.itemcget(i, "text") for i in ed18.cv.find_all()
                      if ed18.cv.type(i) == "text"]
        if not (any("只取第1条" in t for t in cv_texts18)
                and any("只取第2条" in t for t in cv_texts18)):
            print("PANEL SMOKE FAIL(18b) 线上标签: %r" % cv_texts18)
            return 1
        wv18 = fac18.flow_waves(ed18.fm)
        by_lab18 = {n["label"]: n["id"] for n in ed18.fm.nodes}
        if not (wv18[by_lab18["分"]] == 1 and wv18[by_lab18["左"]] == 2
                and wv18[by_lab18["右"]] == 2
                and "①" in cv_texts18 and "②" in cv_texts18):
            print("PANEL SMOKE FAIL(18b) 层徽章: %r %r" % (wv18, cv_texts18))
            return 1
        ed18._run_click()               # 有分叉: 运行框摘要该提示可并行
        pump18(3)
        boxes18 = [w for w in walk18(ed18, []) if isinstance(w, tk.Toplevel)]
        sum18 = " ".join(str(w.cget("text")) for w in walk18(boxes18[-1], [])
                         if isinstance(w, tk.Label) and w.cget("text")) \
            if boxes18 else ""
        if "可并行分支" not in sum18 or "扇出并行现为关" not in sum18:
            print("PANEL SMOKE FAIL(18b) 运行框并行提示: %r" % sum18[:120])
            return 1
        boxes18[-1].destroy()
        # ⑤ 删除: 存两档(错开 mtime 防 C10) → 打开框🗑删一档 → 清单缩水+.trash
        f1 = fac18.FlowModel("删档A")
        f1.add_node("", 0, 0, kind="input", text="起")
        f2 = fac18.FlowModel("删档B")
        f2.add_node("", 0, 0, kind="input", text="起")
        fac18.save_flow(f1)
        fac18.save_flow(f2)
        os.utime(os.path.join(fac18.FLOW_DIR, "删档A.json"), (100, 100))
        os.utime(os.path.join(fac18.FLOW_DIR, "删档B.json"), (200, 200))
        ed18._open()
        pump18(3)
        boxes18 = [w for w in walk18(ed18, []) if isinstance(w, tk.Toplevel)]
        odlg18 = boxes18[-1] if boxes18 else None
        if odlg18 is None:
            print("PANEL SMOKE FAIL(18) 打开框没出来")
            return 1
        bdel18 = find_btn18(odlg18, "🗑 删除")
        if bdel18 is None:
            print("PANEL SMOKE FAIL(18) 打开框没有🗑")
            return 1
        bdel18.invoke()          # 选中的是第 0 行 = 删档B(新在前)
        pump18(3)
        names18 = [fl["name"] for fl in fac18.list_flows()]
        if names18 != ["删档A"] or not os.path.exists(
                os.path.join(fac18.FLOW_DIR, ".trash", "删档B.json")):
            print("PANEL SMOKE FAIL(18) 打开框🗑: %r" % names18)
            return 1
        # ⑥ 删除当前: 删档A → 进 .trash, 画布草稿仍在
        ed18.fm = f1
        ed18.name_var.set("删档A")
        ed18._delete_current()
        if (fac18.list_flows() or not os.path.exists(
                os.path.join(fac18.FLOW_DIR, ".trash", "删档A.json"))
                or len(ed18.fm.nodes) != 1 or "草稿" not in ed18.status.cget("text")):
            print("PANEL SMOKE FAIL(18) 删除当前: %r %r"
                  % ([f["name"] for f in fac18.list_flows()],
                     ed18.status.cget("text")))
            return 1
    finally:
        root18.destroy()
        rf18.run_flow = real_run18
        tk.messagebox.showerror = real_showerror18
        tk.messagebox.showinfo = real_showinfo18
        tk.messagebox.askokcancel = real_askokcancel18
        shutil.rmtree(fac18.FLOW_DIR, ignore_errors=True)

    # ---- 19) M19 分包账本页: 导航接线/卡列/筛选/合计/详情 ----
    import ledger as led19
    import tools as tools19
    old_led19 = led19.LEDGER_DIR
    d19 = tempfile.mkdtemp(prefix="at_smoke_led19_")
    led19.LEDGER_DIR = d19
    led19.append({"ts": 200, "sid": "sAAA", "parent": "glm/glm-5.2",
                  "sub": "数数", "model": "deepseek/deepseek-flash",
                  "task": "数一下 a.txt 有几行", "ok": True,
                  "tokens": {"prompt_tokens": 11, "completion_tokens": 7,
                             "total_tokens": 18},
                  "wall_s": 1.2, "result_head": "3 行"})
    led19.append({"ts": 300, "sid": "sBBB", "parent": "glm/glm-5.2",
                  "sub": "翻译", "model": "glm/glm-5.2",
                  "task": "把结论翻成英文", "ok": False,
                  "tokens": {"prompt_tokens": 5, "completion_tokens": 3,
                             "total_tokens": 8},
                  "wall_s": 0.8, "result_head": ""})
    root19 = tk.Tk()
    root19.withdraw()
    try:
        if not ("ledger" in dict(fe.AppShell.MODULES)
                and fe.SessionPanel.PAGE_NAMES.get("ledger") == "账本"
                and "ledger" in tools19._PLATFORM_PAGES
                and ("ledger", "账本") in fe.SettingsPanel.START_PAGES):
            print("PANEL SMOKE FAIL(19) 导航接线缺 ledger")
            return 1

        def pump19(n=20):
            for _ in range(n):
                root19.update_idletasks()
                root19.update()
                time.sleep(0.02)

        def texts19(w):
            out = []
            def walk(x):
                try:
                    out.append(str(x.cget("text")))
                except Exception:
                    pass
                for ch in x.winfo_children():
                    walk(ch)
            walk(w)
            return " ".join(out)

        pan19 = fe.LedgerPanel(tk.Frame(root19))
        pump19()
        body19 = texts19(pan19.cards.inner)
        if not ("glm/glm-5.2 → deepseek/deepseek-flash" in body19
                and "glm/glm-5.2 → glm/glm-5.2" in body19
                and "ok" in body19 and "FAIL" in body19
                and "数一下 a.txt" in body19 and "结论: 3 行" in body19):
            print("PANEL SMOKE FAIL(19) 卡列: %r" % body19[:200])
            return 1
        if "共 2 笔" not in pan19.total_label.cget("text"):
            print("PANEL SMOKE FAIL(19) 合计: %r" % pan19.total_label.cget("text"))
            return 1
        # 模型筛选: deepseek → 只剩一笔
        pan19.filter_var.set("deepseek")
        pump19()
        body19 = texts19(pan19.cards.inner)
        if not ("deepseek" in body19 and "翻成英文" not in body19):
            print("PANEL SMOKE FAIL(19) 筛选: %r" % body19[:160])
            return 1
        pan19.filter_var.set("")
        pump19()
        # 点卡看详情(直调渲染入口, C7 键盘/鼠标合成不可靠)
        rows19 = led19.list_entries(limit=10)
        pan19._render_viewer(rows19[0])
        v19 = pan19.viewer.get("1.0", "end")
        if not ("发起会话: sBBB" in v19 and "FAIL" in v19
                and "把结论翻成英文" in v19):
            print("PANEL SMOKE FAIL(19) 详情: %r" % v19[:160])
            return 1
    finally:
        root19.destroy()
        led19.LEDGER_DIR = old_led19
        shutil.rmtree(d19, ignore_errors=True)

    # ---- 20) M20 图示: 四类节点渲染/侧栏/纯图示体检与真跑拦截/导出 PNG+SVG ----
    import factory as fac20
    from tkinter import filedialog
    root20 = tk.Tk()
    root20.withdraw()
    real_ask20 = tk.filedialog.asksaveasfilename
    d20 = tempfile.mkdtemp(prefix="at_smoke_dia20_")
    tk.filedialog.asksaveasfilename = lambda **kw: os.path.join(
        d20, "t.png" if (kw.get("initialfile") or "").endswith(".png")
        else "t.svg")
    try:
        ed20 = fac20.FactoryEditor(tk.Frame(root20), agents_fn=lambda: [],
                                   theme={"C": fe.C, "F": fe.F})

        def pump20(n=20):
            for _ in range(n):
                root20.update_idletasks()
                root20.update()
                time.sleep(0.02)

        pump20()
        ed20.fm = fac20.FlowModel("图示20")
        dv = ed20.fm.add_node("", 0, 0, kind="decision", label="过?")
        st = ed20.fm.add_node("", 200, 0, kind="store", label="账本")
        ev = ed20.fm.add_node("", 400, 0, kind="event", label="触发")
        nt = ed20.fm.add_node("", 600, 0, kind="note", label="注记")
        ed20.fm.add_edge(ev["id"], dv["id"], prompt="流")
        ed20.name_var.set("图示20")
        ed20._render_all()
        pump20(2)
        # ① 四类形状都画出来了(菱形 polygon+圆角 polygon ≥2 / 圆柱弧 arc ≥2 / 便签 rect ≥1)
        kinds20 = {}
        for it in ed20.cv.find_all():
            kinds20[ed20.cv.type(it)] = kinds20.get(ed20.cv.type(it), 0) + 1
        if not (kinds20.get("polygon", 0) >= 2 and kinds20.get("arc", 0) >= 2
                and kinds20.get("rectangle", 0) >= 1):
            print("PANEL SMOKE FAIL(20) 形状渲染: %r" % kinds20)
            return 1
        # ② 侧栏四分支
        for nid, want in ((dv["id"], "决策块"), (st["id"], "存储块"),
                          (ev["id"], "事件块"), (nt["id"], "注释块")):
            ed20._select(("node", nid))
            pump20(1)
            texts = [w.cget("text") for w in ed20.side.winfo_children()
                     if isinstance(w, tk.Label)]
            if not any(want in t for t in texts):
                print("PANEL SMOKE FAIL(20) 侧栏 %s: %r" % (want, texts))
                return 1
        # ③ 纯图示: 体检绿状态 + 真跑拦截
        ed20._checkup()
        if "纯图示" not in ed20.status.cget("text"):
            print("PANEL SMOKE FAIL(20) 体检: %r" % ed20.status.cget("text"))
            return 1
        ed20._run_click()
        if "没有可跑的" not in ed20.status.cget("text"):
            print("PANEL SMOKE FAIL(20) 真跑拦截: %r" % ed20.status.cget("text"))
            return 1
        # ④ 导出: 打桩 filedialog → PNG(默认) 与 SVG 各一份
        box20 = ed20._export_dlg()
        pump20(2)
        if box20 is None or not hasattr(box20, "_do"):
            print("PANEL SMOKE FAIL(20) 导出框没出")
            return 1
        box20._do()                              # 默认 png
        pump20(2)
        png20 = open(os.path.join(d20, "t.png"), "rb").read()
        if png20[:8] != b"\x89PNG\r\n\x1a\n" or len(png20) < 1000:
            print("PANEL SMOKE FAIL(20) PNG: %r" % png20[:8])
            return 1
        box20b = ed20._export_dlg()
        pump20(2)
        box20b._fmt.set("svg")
        box20b._do()
        pump20(2)
        svg20 = open(os.path.join(d20, "t.svg"), encoding="utf-8").read()
        if "<svg" not in svg20 or "过?" not in svg20:
            print("PANEL SMOKE FAIL(20) SVG 内容")
            return 1
        if "已导出" not in ed20.status.cget("text"):
            print("PANEL SMOKE FAIL(20) 导出状态: %r" % ed20.status.cget("text"))
            return 1
    finally:
        root20.destroy()
        tk.filedialog.asksaveasfilename = real_ask20
        shutil.rmtree(d20, ignore_errors=True)

    # ---- 21) M21 私有评分: 账本页不显示评分(用户拍板私有) + 协议技能入库 ----
    import ledger as led21
    import skills as skills21
    old_led21 = led21.LEDGER_DIR
    d21 = tempfile.mkdtemp(prefix="at_smoke_led21_")
    led21.LEDGER_DIR = d21
    led21.append({"ts": 100, "sid": "sX", "parent": "glm/glm-5.2", "sub": "数数",
                  "model": "deepseek/deepseek-flash", "task": "数行数", "ok": True,
                  "tokens": {"prompt_tokens": 1, "completion_tokens": 1,
                             "total_tokens": 2},
                  "wall_s": 0.5, "result_head": "3 行"})
    eid21 = led21.list_entries(limit=1)[0]["id"]
    assert led21.append_score(eid21, 7, "质量可以")[0]
    root21 = tk.Tk()
    root21.withdraw()
    try:
        def pump21(n=20):
            for _ in range(n):
                root21.update_idletasks()
                root21.update()
                time.sleep(0.02)

        def texts21(w):
            out = []
            def walk(x):
                try:
                    out.append(str(x.cget("text")))
                except Exception:
                    pass
                for ch in x.winfo_children():
                    walk(ch)
            walk(w)
            return " ".join(out)

        pan21 = fe.LedgerPanel(tk.Frame(root21))
        pump21()
        body21 = texts21(pan21.cards.inner)
        if "质量可以" in body21 or "分7" in body21 or "7/10" in body21:
            print("PANEL SMOKE FAIL(21) 账本页泄露私有评分: %r" % body21[:200])
            return 1
        if "数行数" not in body21:
            print("PANEL SMOKE FAIL(21) 客观项没了: %r" % body21[:160])
            return 1
        # 协议技能入库且 frontmatter 合法
        sk21 = {s["name"]: s for s in skills21.list_skills()}
        if "subcontract-loop" not in sk21 or sk21["subcontract-loop"]["source"] != "repo":
            print("PANEL SMOKE FAIL(21) subcontract-loop 技能没入库")
            return 1
    finally:
        root21.destroy()
        led21.LEDGER_DIR = old_led21
        shutil.rmtree(d21, ignore_errors=True)

    # ---- 23) M23 持久权限规则+只读模式: 设置页规则增删/渲染 + 只读胶囊 live 切 + 热刷新 ----
    import perms as perm23
    root23 = tk.Tk()
    root23.withdraw()
    s_path23 = pm.SETTINGS_STORE
    s_ex23 = os.path.exists(s_path23)
    s_bak23 = open(s_path23, encoding="utf-8").read() if s_ex23 else None
    _s23 = pm.load_settings()          # 干净起点: 清 perm 节(收尾整体恢复真档)
    _s23.pop("perm", None)
    pm.save_settings(_s23)

    def labels23(w):
        out = []
        for c in w.winfo_children():
            if isinstance(c, tk.Label):
                out.append(c.cget("text"))
            out.extend(labels23(c))
        return out

    try:
        frame23 = tk.Frame(root23)
        sp23 = fe.SettingsPanel(frame23)
        if "暂无规则" not in " ".join(labels23(sp23._perm_rows)):
            print("PANEL SMOKE FAIL(23) 初始应显示暂无规则占位")
            return 1
        sp23._perm_side = "allow"
        sp23._perm_ent.insert(0, "bash:git status*")
        sp23._perm_add()
        sp23._pick_perm_side("deny")
        sp23._perm_ent.insert(0, "bash:rm *")
        sp23._perm_add()
        node23 = pm.load_settings().get("perm") or {}
        if (node23.get("allow") != ["bash:git status*"]
                or node23.get("deny") != ["bash:rm *"]):
            print("PANEL SMOKE FAIL(23) 规则未落盘: %r" % node23)
            return 1
        rows23 = " ; ".join(labels23(sp23._perm_rows))
        if ("bash:git status*" not in rows23 or "bash:rm *" not in rows23
                or "允许" not in rows23 or "拒绝" not in rows23):
            print("PANEL SMOKE FAIL(23) 规则行未渲染: %r" % rows23)
            return 1
        sp23._perm_del("deny", "bash:rm *")
        if (pm.load_settings().get("perm") or {}).get("deny"):
            print("PANEL SMOKE FAIL(23) 删规则未生效")
            return 1
        # 只读胶囊: 聊天窗按钮 + live 切 perms.mode + 拒写放读 + 关回 normal
        fp23 = _verify.FakeProvider([{"content": "ok"}])
        app23 = AgentApp(fp23, cwd=BASE, quiet=True,
                         perms=perms_mod.Perms(ask_fn=None, auto="allow", rules={}))
        pan23 = fe.SessionPanel(tk.Frame(root23), app23)
        if pan23.btn_readonly.cget("text") != "○ 只读":
            print("PANEL SMOKE FAIL(23) 只读胶囊初始文案(M32 起建窗即 ○)")
            return 1
        pan23._toggle_readonly()
        if (app23.perms.mode != "readonly"
                or pan23.btn_readonly.cget("text") != "● 只读"):
            print("PANEL SMOKE FAIL(23) 只读切换未生效")
            return 1
        v23, by23 = app23.perms.decide({"name": "edit", "risk": "write"},
                                       {"path": "x"})
        if (v23, by23) != ("deny", "readonly-mode"):
            print("PANEL SMOKE FAIL(23) 只读应拒写: %r" % ((v23, by23),))
            return 1
        if app23.perms.decide({"name": "grep", "risk": "read"},
                              {"pattern": "x"})[0] != "allow":
            print("PANEL SMOKE FAIL(23) 只读应放行读")
            return 1
        pan23._toggle_readonly()
        if app23.perms.mode != "normal":
            print("PANEL SMOKE FAIL(23) 只读关回应回 normal")
            return 1
        # 热刷新: 自动口径的 Perms 在规则文件出现后 decide 即重读(注入/关闭口径不刷)
        sbp23 = perm23.RULES_PATH           # main() 开头已指沙箱(不存在=无规则)
        p23b = perm23.Perms(ask_fn=None, auto="allow")
        if p23b.decide({"name": "bash", "risk": "exec"},
                       {"command": "rm -rf x"})[0] != "allow":
            print("PANEL SMOKE FAIL(23) 沙箱无规则应走 auto=allow")
            return 1
        os.makedirs(os.path.dirname(sbp23), exist_ok=True)
        with open(sbp23, "w", encoding="utf-8") as f23w:
            json.dump({"perm": {"deny": ["bash:rm *"]}}, f23w)
        v23c, by23c = p23b.decide({"name": "bash", "risk": "exec"},
                                  {"command": "rm -rf x"})
        if v23c != "deny" or not by23c.startswith("rule:deny"):
            print("PANEL SMOKE FAIL(23) mtime 热刷新未生效: %r" % ((v23c, by23c),))
            return 1
    finally:
        if s_ex23:
            with open(s_path23, "w", encoding="utf-8") as f23r:
                f23r.write(s_bak23)
        elif os.path.exists(s_path23):
            os.remove(s_path23)
        root23.destroy()

    # ---- 24) M24 计划模式: 胶囊开→mode+注入指令; 工具侧批准翻回; tick 同步胶囊 ----
    root24 = tk.Tk()
    root24.withdraw()
    try:
        fp24 = _verify.FakeProvider([{"content": "ok"}])
        app24 = AgentApp(fp24, cwd=BASE, quiet=True,
                         perms=perms_mod.Perms(ask_fn=None, auto="deny", rules={}))
        pan24 = fe.SessionPanel(tk.Frame(root24), app24)
        if pan24.btn_plan.cget("text") != "○ 计划":
            print("PANEL SMOKE FAIL(24) 计划胶囊初始文案(M32 起建窗即 ○)")
            return 1
        pan24._toggle_plan()
        if (app24.perms.mode != "plan" or pan24.btn_plan.cget("text") != "● 计划"):
            print("PANEL SMOKE FAIL(24) 计划胶囊开启未生效")
            return 1
        msgs24 = [m.get("content", "") for m in app24.loop.messages]
        if not any("【计划模式】" in c for c in msgs24):
            print("PANEL SMOKE FAIL(24) 计划模式指令未注入 messages")
            return 1
        if "计划模式已开启" not in pan24.chat.get("1.0", "end"):
            print("PANEL SMOKE FAIL(24) 聊天流缺计划模式提示行")
            return 1
        if app24.perms.decide({"name": "edit", "risk": "write"},
                              {"path": "x"})[1] != "plan-mode":
            print("PANEL SMOKE FAIL(24) plan 态应拒写")
            return 1
        # 工具侧批准 → mode 翻回 normal → _tick_status 把胶囊视觉同步回 ○计划
        from tools import run_plan_submit
        ctx24 = app24.loop.ctx
        ctx24.ask_user = lambda q, h, o: {"label": "批准执行"}
        tr24 = run_plan_submit({"plan": "1. 调研\n2. 改文件"}, ctx24)
        if not tr24.ok or app24.perms.mode != "normal":
            print("PANEL SMOKE FAIL(24) 批准未翻回 normal: %r" % tr24.content[:60])
            return 1
        pan24._tick_status()
        if pan24.btn_plan.cget("text") != "○ 计划":
            print("PANEL SMOKE FAIL(24) tick 未同步胶囊视觉: %r"
                  % pan24.btn_plan.cget("text"))
            return 1
    finally:
        root24.destroy()

    # ---- 26) M26 后台任务: bg 工具起任务→bg_done 事件→面板 dim 通知行 ----
    import time as _t26
    import re as _re26
    import bgtask as bg26
    root26 = tk.Tk()
    root26.withdraw()
    try:
        fp26 = _verify.FakeProvider([{"content": "ok"}])
        app26 = AgentApp(fp26, cwd=BASE, quiet=True,
                         perms=perms_mod.Perms(ask_fn=None, auto="allow", rules={}))
        pan26 = fe.SessionPanel(tk.Frame(root26), app26)
        app26.subscribe(pan26.sink)
        ctx26 = app26.loop.ctx
        from tools import run_bg
        tr26 = run_bg({"action": "run", "command": "echo bgsmoke_ok"}, ctx26)
        if not tr26.ok:
            print("PANEL SMOKE FAIL(26) bg run 起不来: %r" % tr26.content[:80])
            return 1
        hit26 = None
        for _ in range(100):                     # 最多 ~5s 等 bg_done
            pan26._drain()
            if "后台任务" in pan26.chat.get("1.0", "end"):
                hit26 = True
                break
            _t26.sleep(0.05)
        if not hit26:
            print("PANEL SMOKE FAIL(26) 面板没渲染 bg_done 通知行")
            return 1
        m26 = _re26.search(r"bg\d+", tr26.content)
        if not m26 or "bgsmoke_ok" not in bg26.output(m26.group(0)):
            print("PANEL SMOKE FAIL(26) 日志里没有输出内容")
            return 1
    finally:
        root26.destroy()

    # ---- 27) M27 定时任务: 设置页条目列表/删除 + _fire_sched 发进聊天窗 ----
    import sched as sched27
    root27 = tk.Tk()
    root27.withdraw()
    try:
        e27, err27 = sched27.create("30 9 * * *", "晨扫微信", label="晨扫")
        if not e27:
            print("PANEL SMOKE FAIL(27) 建条目失败: %s" % err27)
            return 1
        sp27 = fe.SettingsPanel(tk.Frame(root27))
        # labels23 定义在 §23 作用域(main 函数体), 这里直接重用
        rows_txt27 = " ".join(labels23(sp27._sched_rows))
        if "晨扫" not in rows_txt27 or "30 9 * * *" not in rows_txt27:
            print("PANEL SMOKE FAIL(27) 设置页没列出定时条目: %r" % rows_txt27[:120])
            return 1
        # 发进聊天窗: 用桩 shell 驱 AppShell._fire_sched(不真开 AppShell)
        fp27 = _verify.FakeProvider([{"content": "ok"}])
        app27 = AgentApp(fp27, cwd=BASE, quiet=True,
                         perms=perms_mod.Perms(ask_fn=None, auto="deny", rules={}))
        pan27 = fe.SessionPanel(tk.Frame(root27), app27)
        sent27 = []
        pan27._launch = lambda text: sent27.append(text)
        key27 = ("x/y", 1)

        class _ShellStub27:
            chats = {key27: pan27}

            def _chat_order(self):
                return [key27]
        fe.AppShell._fire_sched(_ShellStub27(), e27)
        if not sent27 or "晨扫微信" not in sent27[0] or "[定时任务" not in sent27[0]:
            print("PANEL SMOKE FAIL(27) fire 没把 prompt 发进聊天窗: %r" % sent27)
            return 1
        if "定时任务" not in pan27.chat.get("1.0", "end"):
            print("PANEL SMOKE FAIL(27) 聊天流缺 ⏰ dim 行")
            return 1
        # 删除条目 → 设置页清空
        sp27._sched_del(e27["id"])
        if any(sched27.list_entries()):
            print("PANEL SMOKE FAIL(27) 删除未生效")
            return 1
    finally:
        root27.destroy()

    # ---- 31) M31 真拖拽(可选依赖): tkdnd 解析/落点插入/未装降级不炸 ----
    import dropfiles as df31
    # 根必须是 DnD 根(装了包时) —— 普通根解释器里没有 tkdnd, dnd_bind 会被
    # SessionPanel 的 try/except 吞掉(冒烟必须测真实装配路, 不是方法存在性)
    root31 = (fe.TkinterDnD.Tk() if fe.DND_OK else tk.Tk())
    root31.withdraw()
    try:
        # 纯函数: Tcl 列表串(含花括号包空格路径)解析
        got31 = df31.parse_dnd_paths("{C:/a b/c.txt} C:/d.txt  ")
        if got31 != ["C:/a b/c.txt", "C:/d.txt"]:
            print("PANEL SMOKE FAIL(31) dnd 路径串解析: %r" % got31)
            return 1
        if df31.parse_dnd_paths("") != [] or df31.parse_dnd_paths(None) != []:
            print("PANEL SMOKE FAIL(31) 空串解析不返回空表")
            return 1
        fp31 = _verify.FakeProvider([{"content": "ok"}])
        app31 = AgentApp(fp31, cwd=BASE, quiet=True,
                         perms=perms_mod.Perms(ask_fn=None, auto="deny", rules={}))
        pan31 = fe.SessionPanel(tk.Frame(root31), app31)

        class _Ev31:
            pass
        ev31 = _Ev31()
        ev31.data = "{C:/tmp dir/x.txt} C:/y.txt"
        pan31._on_dnd_files(ev31)
        t31 = pan31.input.get("1.0", "end")
        if "C:/tmp dir/x.txt" not in t31 or "C:/y.txt" not in t31:
            print("PANEL SMOKE FAIL(31) 拖放落点没把路径插进输入框: %r" % t31[:80])
            return 1
        # 降级路: DND_OK=False 时 SessionPanel 构造不炸(不走注册分支)
        old31 = fe.DND_OK
        fe.DND_OK = False
        try:
            pan31b = fe.SessionPanel(tk.Frame(root31), app31)
            if getattr(pan31b, "root", None) is None:
                print("PANEL SMOKE FAIL(31) 未装包时面板构造崩")
                return 1
        finally:
            fe.DND_OK = old31
        if fe.DND_OK:
            if not hasattr(pan31.root, "drop_target_register"):
                print("PANEL SMOKE FAIL(31) 本机装了 tkdnd 但面板没有 drop_target_register")
                return 1
            # 落点必须注册到指针真正停的控件(聊天流/输入框), 只挂容器会被子控件挡拒
            if not hasattr(pan31.chat, "drop_target_register") or \
                    not hasattr(pan31.input, "drop_target_register"):
                print("PANEL SMOKE FAIL(31) 聊天流/输入框没有 drop_target_register")
                return 1
            # 绑定的事件名必须是真实存在的 <<Drop>>(dnd_bind); 绑到不存在的
            # 虚拟事件上=注册全对但处理器永不触发(第一版的病, 实人实拖才暴露)
            if not pan31.chat.bind("<<Drop>>") or not pan31.input.bind("<<Drop>>"):
                print("PANEL SMOKE FAIL(31) <<Drop>> 绑定缺失(dnd_bind 没挂上)")
                return 1
    finally:
        root31.destroy()

    # ---- 32) M32 识图委派: 三胶囊建窗即 ○ 样式 + look_image 绑定/进注册表 ----
    root32 = tk.Tk()
    root32.withdraw()
    try:
        fp32 = _verify.FakeProvider([{"content": "ok"}])
        app32 = AgentApp(fp32, cwd=BASE, quiet=True,
                         perms=perms_mod.Perms(ask_fn=None, auto="deny", rules={}))
        pan32 = fe.SessionPanel(tk.Frame(root32), app32)
        # 胶囊初始即 ○(bug 修): §23/§24 已断只读/计划, 这里补全放行
        if pan32.btn_allow.cget("text") != "○ 本会话全放行":
            print("PANEL SMOKE FAIL(32) 全放行胶囊初始文案(M32 起建窗即 ○): %r"
                  % pan32.btn_allow.cget("text"))
            return 1
        # look_image: loop 绑定(工具可派) + 进 BUILTIN 清单
        if app32.loop.ctx.look_image is None:
            print("PANEL SMOKE FAIL(32) ctx.look_image 未绑定")
            return 1
        import tools as tools32
        if "look_image" not in [t["name"] for t in tools32.BUILTIN]:
            print("PANEL SMOKE FAIL(32) look_image 不在 BUILTIN")
            return 1
        r32 = app32.loop.registry.get("look_image")
        if (r32 or {}).get("risk") != "read":
            print("PANEL SMOKE FAIL(32) look_image 注册表缺失或 risk 不对")
            return 1
    finally:
        root32.destroy()

    # ---- 33) M32.1 滚轮治理: 设置页挂 ScrollFrame + bind_all 不顶别家(组装厂失灵根) ----
    import argparse as ap33
    import provider as pm33
    pm33.fetch_models = lambda p, timeout=30: ["m1"]      # 打桩: 不联网
    k_old33 = pm33.KEY_STORE
    pm33.KEY_STORE = os.path.join(tempfile.mkdtemp(prefix="at_smoke_k33_"),
                                  "keys.json")
    prov33 = {"fake": pm33.Provider("fake", {"base_url": "http://x.invalid",
                                             "model": "m0", "key_env": "FAKE_API_KEY"})}
    prov33["fake"].key = "sk-t"
    prov33["fake"].available = True
    args33 = ap_mod.Namespace(cwd=BASE, yes=False, provider=None, model=None,
                              effort=None, temperature=None, top_p=None,
                              max_tokens=None, knob=None, resume=False, page=None)
    s_path33 = pm33.SETTINGS_STORE
    s_ex33 = os.path.exists(s_path33)
    s_bak33 = open(s_path33, encoding="utf-8").read() if s_ex33 else None

    class _Ev33Wheel:
        delta = -120
        x_root = 0
        y_root = 0

    root33 = tk.Tk()
    root33.geometry("1160x800")
    try:
        shell33 = fe.AppShell(root33, prov33, args33)

        def pump33(n=20):
            for _ in range(n):
                root33.update_idletasks()
                root33.update()
                time.sleep(0.02)

        pump33()
        # ① 设置页挂进 ScrollFrame(窗小=滚动条+滚轮), 内容真在 inner 里
        shell33.show("settings")
        pump33(10)
        fr33 = shell33.frames["settings"]
        if (not isinstance(fr33, fe.ScrollFrame)
                or getattr(fr33, "panel", None) is None
                or not fr33.inner.winfo_children()):
            print("PANEL SMOKE FAIL(33) 设置页未挂 ScrollFrame/内容没进 inner")
            return 1
        # ② 修复主锚: 进模型页重建 ScrollFrame 后, 组装厂的滚轮绑定还在
        #    (修复前: 不带 add 的 bind_all 把整条 <MouseWheel> 顶掉, 组装厂失灵)
        shell33.show("factory")
        pump33(10)
        ed33 = shell33.frames["factory"].editor
        shell33.show("models")
        pump33(10)
        shell33.show("models")            # 再重建一次: 也不累积
        pump33(10)
        n_bind33 = len([s for s in
                        (root33.tk.eval("bind all <MouseWheel>") or "").splitlines()
                        if s.strip()])
        if n_bind33 != 2:                 # 组装厂一条 + ScrollFrame 分发一条
            print("PANEL SMOKE FAIL(33) 全局滚轮绑定数=%d(应为2: 组装厂+分发; "
                  "修复前模型页重建会把组装厂顶掉)" % n_bind33)
            return 1
        # ③ 滚轮行为(直调真处理器, 桩只钉几何: 冒烟无真指针事件; 键盘实况同理)
        tk.Frame(fr33.inner, height=1500, bg=fe.C["bg"]).pack()   # 撑高确保可滚
        pump33(5)
        fr33.winfo_ismapped = lambda: True
        fr33.winfo_containing = lambda x, y: fr33.inner
        y033 = fr33.canvas.yview()
        fe.ScrollFrame._dispatch_wheel(_Ev33Wheel())
        if fr33.canvas.yview() == y033:
            print("PANEL SMOKE FAIL(33) 滚轮分发没滚动设置页")
            return 1
        # ④ 组装厂画布同法: 进过模型页后滚轮仍滚画布(失灵复现路)
        ed33._mods = lambda e: (False, False)
        ed33.cv.winfo_containing = lambda x, y: ed33.cv
        y033b = ed33.cv.yview()
        ed33._wheel(_Ev33Wheel())
        if ed33.cv.yview() == y033b:
            print("PANEL SMOKE FAIL(33) 进过模型页后组装厂滚轮失灵(绑定被顶掉)")
            return 1
        # ⑤ 分发惰性清死件: 造一个销毁掉, 分发一轮后 _live 全活
        extra33 = fe.ScrollFrame(root33)
        extra33.destroy()
        fe.ScrollFrame._dispatch_wheel(_Ev33Wheel())
        bad33 = []
        for sf in fe.ScrollFrame._live:
            try:
                if not sf.winfo_exists():
                    bad33.append(sf)
            except Exception:
                bad33.append(sf)
        if bad33:
            print("PANEL SMOKE FAIL(33) 分发没清死件: %d 个" % len(bad33))
            return 1
    finally:
        if s_ex33:
            with open(s_path33, "w", encoding="utf-8") as f33:
                f33.write(s_bak33)
        elif os.path.exists(s_path33):
            os.remove(s_path33)
        pm33.KEY_STORE = k_old33
        root33.destroy()

    # ---- 34) M33 关闭行为: 托盘往返/设置节/整app藏与还原/quit 分流 ----
    import argparse as ap34
    import provider as pm34
    import tray as tray34
    pm34.fetch_models = lambda p, timeout=30: ["m1"]
    k_old34 = pm34.KEY_STORE
    pm34.KEY_STORE = os.path.join(tempfile.mkdtemp(prefix="at_smoke_k34_"),
                                  "keys.json")
    prov34 = {"fake": pm34.Provider("fake", {"base_url": "http://x.invalid",
                                             "model": "m0", "key_env": "FAKE_API_KEY"})}
    prov34["fake"].key = "sk-t"
    prov34["fake"].available = True
    args34 = ap_mod.Namespace(cwd=BASE, yes=False, provider=None, model=None,
                              effort=None, temperature=None, top_p=None,
                              max_tokens=None, knob=None, resume=False, page=None)
    ml34 = [m for m in pm34.load_models() if m.get("provider") != "fake"]
    pm34.save_models(ml34 + [{"provider": "fake", "model": "m0"}])   # 自愈同§5
    s_path34 = pm34.SETTINGS_STORE
    s_ex34 = os.path.exists(s_path34)
    s_bak34 = open(s_path34, encoding="utf-8").read() if s_ex34 else None
    root34 = tk.Tk()
    root34.geometry("1160x800")
    try:
        shell34 = fe.AppShell(root34, prov34, args34)

        def pump34(n=20):
            for _ in range(n):
                root34.update_idletasks()
                root34.update()
                time.sleep(0.02)

        pump34()
        if sys.platform != "win32":
            print("    (非 Windows: §34 托盘/藏窗段跳过, 只测设置节)")

        def find34(w, text):
            for ch in w.winfo_children():
                try:
                    if ch.cget("text") == text:
                        return ch
                except Exception:
                    pass
                deep = find34(ch, text)
                if deep is not None:
                    return deep
            return None

        # ① 托盘本体: 真 NIM_ADD + PostMessage 路由(消息线程 + after 轮询)
        hits34 = {"open": 0}
        t34 = tray34.TrayIcon(root34,
                              lambda: hits34.__setitem__("open", hits34["open"] + 1),
                              None, tip="冒烟34")
        if sys.platform == "win32":
            if not t34.ok:
                print("PANEL SMOKE FAIL(34) 托盘建不起来(ok=False)")
                return 1
            pump34(10)
            tray34._user32.PostMessageW(t34.hwnd, tray34.WM_TRAY, 1,
                                        tray34.WM_LBUTTONUP)
            tray34._user32.PostMessageW(t34.hwnd, tray34.WM_TRAY, 1,
                                        tray34.WM_LBUTTONUP)
            pump34(30)                    # 轮询 150ms 一拍, 泵足两拍以上
            if hits34["open"] != 2:
                print("PANEL SMOKE FAIL(34) 左键路由次数=%d(应2)" % hits34["open"])
                return 1
            t34.remove()
            t34.remove()                  # 幂等
        # ② 设置节: 「关闭」节渲染(win32 含后台待机 pills) + 落盘回调
        shell34.show("settings")
        pump34(10)
        p34 = shell34.frames["settings"].panel
        if sys.platform == "win32" and find34(p34.parent, "后台待机(托盘)") is None:
            print("PANEL SMOKE FAIL(34) 设置页缺「关闭」节的后台待机 pills")
            return 1
        p34._set_close_action("tray")
        if (pm34.load_settings().get("ui") or {}).get("close_action") != "tray":
            print("PANEL SMOKE FAIL(34) close_action 未落盘")
            return 1
        # ③ 整app藏/还原: 关主窗 → 主窗+聊天窗全 withdrawn → 托盘还原全回来
        if sys.platform == "win32":
            shell34.open_chat("fake/m0")
            pump34(15)
            pan34 = next(iter(shell34.chats.values()))
            shell34._on_root_close()
            pump34(10)
            if (root34.state() != "withdrawn"
                    or pan34.root.state() != "withdrawn"
                    or not shell34._tray.ok):
                print("PANEL SMOKE FAIL(34) 退后台未全藏(root=%s chat=%s)"
                      % (root34.state(), pan34.root.state()))
                return 1
            shell34._tray_restore()
            pump34(15)
            if root34.state() == "withdrawn" or pan34.root.state() == "withdrawn":
                print("PANEL SMOKE FAIL(34) 托盘还原没回来")
                return 1
            # ④ quit 分流: 改回直接关闭 → 关主窗真销毁; shutdown 收尾撤托盘不炸
            shell34.frames["settings"].panel._set_close_action("quit")
            shell34._on_root_close()
            pump34(10)
            try:
                alive34 = bool(root34.winfo_exists())
            except Exception:
                alive34 = False
            if alive34:
                print("PANEL SMOKE FAIL(34) quit 分流没真销毁主窗")
                return 1
            shell34.shutdown()
    finally:
        if s_ex34:
            with open(s_path34, "w", encoding="utf-8") as f34:
                f34.write(s_bak34)
        elif os.path.exists(s_path34):
            os.remove(s_path34)
        pm34.KEY_STORE = k_old34
        try:
            root34.destroy()
        except Exception:
            pass

    print("PANEL SMOKE PASS (渲染+询问流+全放行执行+key库+多key槽+chips治理+ask_user卡+platform直控+记忆合并/撞车/不覆盖行+覆盖撤回键+读卡确认+覆盖策略设置+模型发现闭环+记忆卡+语音设置+智能组装抽屉+客制化与回滚+客制化agent+分身spawn/子代理卡+Mac按钮平替shim+视觉能力勾选/缩略图/key发送门+自动继续/弹卡状态/卡即已读+技能包页+忆库合并+流水线体检真跑删除+分包账本页+图示四类与导出+私有评分隐私+权限规则/只读胶囊+计划模式+后台任务通知+定时任务+真拖拽可选依赖+识图委派/胶囊初始○+滚轮治理/设置页滚动+关闭行为/系统托盘)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
