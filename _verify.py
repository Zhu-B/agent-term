# -*- coding: utf-8 -*-
"""_verify.py — 回放自证(M3): 剧本驱动真 agent loop, golden trace 逐字节 diff.

家法(wechat-eye req.jsonl 灌 stdin 的升级版):
  req/<场景>.jsonl 剧本 → FakeProvider(不联网) + 真工具(临时沙箱) + 真权限门 →
  断言终态 → trace 归一化(剥 ts/latency/duration, 沙箱路径→<SB>) →
  与 req/golden/<场景>.golden.jsonl 逐行 diff, 一模一样才过.

确定性来源: FakeProvider 灭网络方差, 沙箱灭环境方差 —— loop/权限/事件序列
逐字节可复现, 这是 trace-diff 能当回归判据的前提, 也是研究定位要的
"可复现仪器"性质.

场景文件行类型:
  {"type":"prompt","text":...}                      本轮用户指令
  {"type":"setup","files":{相对路径:内容}}           沙箱预置文件
  {"type":"ask","answers":["deny"|"allow"|"always"]} 权限问答(按提问顺序消费)
  {"type":"step","message":{assistant 消息}}          FakeProvider 剧本一步
  {"type":"expect",...}                              终态断言

用法:
  python _verify.py                  # 全场景回归(golden 缺失时新建并标注 NEW)
  python _verify.py --update-golden  # 刻意改了行为之后重铸 golden
"""
from __future__ import annotations

import base64
import glob
import json
import os
import shutil
import sys
import tempfile
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import agent
import instr
import mcpclient
import perms as perms_mod
import provider as provider_mod
import session as session_mod
from provider import ChatResult
from tools import ToolCtx, build_registry
import tools

BASE = os.path.dirname(os.path.abspath(__file__))
REQ = os.path.join(BASE, "req")
GOLDEN = os.path.join(REQ, "golden")
# 归一化时剥掉的随机量: ts/latency/duration 天然随机; content_sha1 是对原始内容
# (可能内嵌绝对路径)算的哈希, 路径归一救不了它, 当回归判据会假红 —— trace 里保留, 只是不 diff
VOLATILE = {"ts", "latency_ms", "duration_ms", "content_sha1"}


# ------ FakeProvider ------
class FakeProvider(provider_mod.Provider):
    """照剧本吐响应; 剧本耗尽 = 场景或实现有 bug, 大声失败.
    继承真 Provider —— AT_CACHE 回放路径会调 self._parse(hit) 重构缓存响应,
    假 provider 没有这方法的话命中也会被吞成 miss(实测踩过)."""

    def __init__(self, steps, count_sends=False):
        super().__init__("fake", {"base_url": "", "key_env": "AT_FAKE_KEY",
                                  "model": "fake-model", "family": "test"})
        self.available = True
        self.steps = list(steps)
        self.i = 0
        self.sends = 0
        self.count_sends = count_sends

    def build_payload(self, messages, tools=None, **extra):
        return {"model": self.model, "messages": messages, "tools": tools or []}

    def send(self, payload, on_chunk=None):
        if self.count_sends:
            self.sends += 1
        if self.i >= len(self.steps):
            raise RuntimeError("剧本耗尽但 loop 还在要响应(场景或实现有 bug)")
        msg = dict(self.steps[self.i])
        self.i += 1
        finish = "tool_calls" if msg.get("tool_calls") else "stop"
        usage = {"prompt_tokens": 11, "completion_tokens": 7, "total_tokens": 18}
        # raw 要长成真响应信封的形状: AT_CACHE 回放路径会拿它走 provider._parse
        raw = {"choices": [{"message": {"role": "assistant", **msg},
                            "finish_reason": finish}], "usage": usage}
        return ChatResult(message={"role": "assistant", **msg},
                          usage=usage, finish_reason=finish,
                          latency_ms=3, raw=raw)


class RuleProvider(provider_mod.Provider):
    """内容分发 provider(M14 并行/分身测试用): 按 payload 特征选响应, 与线程调度无关.
    rules=[(pred(payload)->bool, message_dict), ...]; 都不命中 → default(无则大声失败).

    message 里两个私有键: "_sleep"=返回前先睡(并行墙钟测试), "_usage"=覆盖记账(水位测试).
    判定水印: 子系统提示词含 _SUB_SP ⇒ 这是子请求 —— 注意不能只按任务子串判父/子:
    子的派活 prompt 会以 tool_calls 形式出现在父的收尾轮请求里."""

    def __init__(self, rules, default=None, name="rule", model="rule-model"):
        super().__init__(name, {"base_url": "", "key_env": "AT_FAKE_KEY",
                                "model": model, "family": "test"})
        self.available = True
        self.rules = list(rules)
        self.default = default
        self.sends = 0

    def build_payload(self, messages, tools=None, **extra):
        return {"model": self.model, "messages": messages, "tools": tools or []}

    def send(self, payload, on_chunk=None):
        self.sends += 1
        for pred, msg in self.rules:
            if pred(payload):
                msg = dict(msg)
                delay = msg.pop("_sleep", 0)
                if delay:
                    time.sleep(delay)
                return self._mk(msg)
        if self.default is None:
            raise RuntimeError("RuleProvider 无规则命中: %s"
                               % json.dumps(payload, ensure_ascii=False)[:200])
        return self._mk(dict(self.default))

    def _mk(self, msg):
        usage = msg.pop("_usage", None) or {"prompt_tokens": 11,
                                            "completion_tokens": 7, "total_tokens": 18}
        finish = "tool_calls" if msg.get("tool_calls") else "stop"
        raw = {"choices": [{"message": {"role": "assistant", **msg},
                            "finish_reason": finish}], "usage": usage}
        return ChatResult(message={"role": "assistant", **msg},
                          usage=usage, finish_reason=finish,
                          latency_ms=3, raw=raw)


# M14: 子代理系统提示词的打桩常量 —— 真实构建含日期(跨天漂移破 golden);
# 场景/自检里 agent.build_sub_sysprompt 被替换成它, RuleProvider 也拿它当"子请求"水印
_SUB_SP = "verify-sub"


# ------ Scenario ------
def load_scenario(path):
    prompt, setup, asks, steps, expect, mcp = "", {}, [], [], {}, ""
    vision = False
    with open(path, encoding="utf-8") as f:
        for ln in f:
            ln = ln.strip()
            if not ln:
                continue
            d = json.loads(ln)
            t = d.get("type")
            if t == "prompt":
                prompt = d["text"]
            elif t == "setup":
                setup.update(d.get("files") or {})
            elif t == "ask":
                asks.extend(d.get("answers") or [])
            elif t == "step":
                steps.append(d["message"])
            elif t == "mcp":
                mcp = d.get("manifest") or ""
            elif t == "expect":
                expect.update(d)
            elif t == "vision":            # M15: 本场景的模型是视觉档(附图为默认行为)
                vision = True
    return {"name": os.path.splitext(os.path.basename(path))[0], "prompt": prompt,
            "setup": setup, "asks": asks, "steps": steps, "expect": expect,
            "mcp": mcp, "vision": vision}


def run_scenario(sc):
    """跑一场. 返回 (归一化 trace 行, 断言结果 [(名,ok,详情)], 沙箱路径)."""
    sb = tempfile.mkdtemp(prefix="at_v_")
    for rel, content in sc["setup"].items():
        fp = os.path.join(sb, rel.replace("/", os.sep))
        if os.path.dirname(rel):
            os.makedirs(os.path.dirname(fp), exist_ok=True)
        with open(fp, "w", encoding="utf-8") as f:
            f.write(content)

    trace_path = os.path.join(sb, "trace.jsonl")
    bus = instr.EventBus("v_" + sc["name"], [instr.jsonl_sink(trace_path)])
    sess = session_mod.Session("v_" + sc["name"], os.path.join(sb, "session.jsonl"))
    queue = list(sc["asks"])

    def ask_fn(tool, args):
        return queue.pop(0) if queue else "deny"

    registry = build_registry()
    mcp = []
    if sc.get("mcp"):
        # 剧本声明的假 MCP 清单(req/ 下, 确定性 echo server)
        mcp = mcpclient.boot_mcp(registry, os.path.join(REQ, sc["mcp"]))
    old_sub_sp = agent.build_sub_sysprompt      # M14: 子系统提示词打桩(日期漂移破 golden)
    agent.build_sub_sysprompt = lambda cwd, registry=None, provider="", model="", agent_md=None: _SUB_SP
    old_media = os.environ.get("AT_MEDIA_DIR")  # M15: 媒体落沙箱 → 路径 <SB> 归一
    os.environ["AT_MEDIA_DIR"] = os.path.join(sb, "media")
    try:
        fp = FakeProvider(sc["steps"])
        fp.vision = bool(sc.get("vision"))
        loop = agent.AgentLoop(fp, registry, bus,
                               sysprompt="verify", cwd=sb, session=sess,
                               perms=perms_mod.Perms(ask_fn=ask_fn))
        summary = loop.run_turn(sc["prompt"])
    finally:
        agent.build_sub_sysprompt = old_sub_sp
        if old_media is None:
            os.environ.pop("AT_MEDIA_DIR", None)
        else:
            os.environ["AT_MEDIA_DIR"] = old_media
        for c in mcp:
            c.shutdown()

    with open(trace_path, encoding="utf-8") as f:
        raw_trace = f.read()
    events = [json.loads(ln) for ln in raw_trace.splitlines() if ln.strip()]
    canon = [canon_line(ev, sb) for ev in events]

    ex = sc["expect"]
    results = []

    def chk(name, cond, detail=""):
        results.append((name, bool(cond), detail))

    chk("iterations", summary.iterations == ex.get("iterations"),
        "%s != %s" % (summary.iterations, ex.get("iterations")))
    if sc.get("vision"):
        # M15 红线: 图像本体绝不进 trace —— 落盘原文里不许出现 base64, 只许 media 占位
        chk("trace_no_b64", ("base64" not in raw_trace) and ("media:" in raw_trace),
            "base64在=%s" % ("base64" in raw_trace))
    tcs = [e for e in events if e["type"] == "tool_call"]
    chk("tool_calls", len(tcs) == ex.get("tool_calls"),
        "%s != %s" % (len(tcs), ex.get("tool_calls")))
    if "final_text" in ex:
        chk("final_text", summary.final_text == ex["final_text"],
            repr(summary.final_text))
    if "final_contains" in ex:
        chk("final_contains", ex["final_contains"] in summary.final_text,
            repr(summary.final_text))
    if "perm_decisions" in ex:
        got = [e["data"]["decision"] for e in events if e["type"] == "perm_decision"]
        chk("perm_decisions", got == ex["perm_decisions"], "%s != %s" % (got, ex["perm_decisions"]))
    chk("asks_consumed", (len(sc["asks"]) - len(queue)) == ex.get("asks_consumed", len(sc["asks"])),
        "剩 %d 未消费" % len(queue))
    for rel in ex.get("files_exist", []):
        chk("exist:%s" % rel, os.path.exists(os.path.join(sb, rel)))
    for rel in ex.get("files_absent", []):
        chk("absent:%s" % rel, not os.path.exists(os.path.join(sb, rel)))
    if "tool_oks" in ex:
        got = [e["data"]["ok"] for e in events if e["type"] == "tool_result"]
        chk("tool_oks", got == ex["tool_oks"], "%s != %s" % (got, ex["tool_oks"]))
    if sc.get("mcp"):
        # 孤儿检测: shutdown 后所有 MCP 子进程必须真退了
        chk("mcp:proc_exit", mcp and all(c.proc is not None and c.proc.poll() is not None
                                         for c in mcp))

    return canon, results, sb


# ------ Normalize ------
def canon_line(ev, sandbox):
    """事件归一化: 剥随机键 + 沙箱路径(原样/正斜杠/JSON转义双反斜杠 三种形态)替换成
    <SB>, 再排序键输出. 双反斜杠变体是 M15 补的: 媒体引用 path 是 Windows 绝对路径,
    json.dumps 后成 `C:\\\\...\\\\at_v_x`, 前两种变体都匹配不到(M15 视觉场景实测)."""
    def strip(o):
        if isinstance(o, dict):
            return {k: strip(v) for k, v in sorted(o.items()) if k not in VOLATILE}
        if isinstance(o, list):
            return [strip(x) for x in o]
        return o
    s = json.dumps(strip(ev), ensure_ascii=False, sort_keys=True)
    for variant in (sandbox, sandbox.replace("\\", "/"), sandbox.replace("\\", "\\\\")):
        s = s.replace(variant, "<SB>")
    return s


# ------ Cache self-check ------
def cache_selfcheck() -> list:
    """AT_CACHE=1: 同 payload 第二次调用应命中缓存, provider.send 零调用."""
    checks = []
    cache_dir = tempfile.mkdtemp(prefix="at_v_cache_")
    old = (os.environ.get("AT_CACHE"), os.environ.get("AT_CACHE_DIR"))
    steps = [{"content": "缓存答案"}]
    try:
        os.environ["AT_CACHE"] = "1"
        os.environ["AT_CACHE_DIR"] = cache_dir
        outs = []
        for _ in range(2):
            fp = FakeProvider(steps, count_sends=True)
            bus = instr.EventBus("v_cache", [])
            loop = agent.AgentLoop(fp, build_registry(), bus, sysprompt="verify",
                                   cwd=tempfile.gettempdir())
            s = loop.run_turn("同一问题")
            outs.append((s.final_text, fp.sends))
        checks.append(("cache:二次 send=0", outs[0][1] == 1 and outs[1][1] == 0,
                       "sends=%s,%s" % (outs[0][1], outs[1][1])))
        checks.append(("cache:答案一致", outs[0][0] == outs[1][0] == "缓存答案", ""))
    finally:
        os.environ.pop("AT_CACHE", None)
        if old[0] is not None:
            os.environ["AT_CACHE"] = old[0]
        os.environ.pop("AT_CACHE_DIR", None)
        if old[1] is not None:
            os.environ["AT_CACHE_DIR"] = old[1]
        shutil.rmtree(cache_dir, ignore_errors=True)
    return checks


# ------ Bash pick self-check ------
def bash_pick_selfcheck() -> list:
    """_find_bash 必须跳过 WSL 启动器(两条判据: 目录名 + 同目录 wsl.exe).
    同事机 Store 版 WSL(C:\\Program Files\\WSL\\bash.exe)漏网实测: bash 工具整个
    跑进 /mnt 世界, 路径两世界互不可达 —— 本机绿≠跨机绿, 这类环境坑进回归网."""
    import tools as tools_mod
    checks = []
    root = tempfile.mkdtemp(prefix="at_v_bash_")
    old_path = os.environ.get("PATH")
    try:
        def mk(name, with_wsl=False):
            d = os.path.join(root, name)
            os.makedirs(d, exist_ok=True)
            open(os.path.join(d, "bash.exe"), "wb").close()
            if with_wsl:
                open(os.path.join(d, "wsl.exe"), "wb").close()
            return d
        git_dir = mk("gitbin")                    # 真 bash(Git Bash 目录无 wsl.exe)
        store_wsl = mk("wslstore", with_wsl=True)  # Store 版 WSL: 同目录 wsl.exe
        app_dir = mk("WindowsApps")               # 老位置: 目录名名单拦
        os.environ["PATH"] = os.pathsep.join([app_dir, store_wsl])
        got = tools_mod._find_bash()
        checks.append(("bash:纯WSL启动器宁缺毋滥", got is None, str(got)))
        os.environ["PATH"] = os.pathsep.join([app_dir, store_wsl, git_dir])
        got = tools_mod._find_bash()
        checks.append(("bash:真bash在场必选它",
                       got == os.path.join(git_dir, "bash.exe"), str(got)))
    finally:
        if old_path is not None:
            os.environ["PATH"] = old_path
        shutil.rmtree(root, ignore_errors=True)
    return checks


# ------ Prompts / AGENT.md self-check (M5) ------
def prompts_selfcheck() -> list:
    """AGENT.md 三级发现顺序 + 截断 + sysprompt 装配(环境块/工具清单自动生成)."""
    import prompts as prompts_mod
    checks = []
    root = tempfile.mkdtemp(prefix="at_v_p_")
    try:
        sub = os.path.join(root, "proj", "sub")
        os.makedirs(sub)
        with open(os.path.join(root, "AGENT.md"), "w", encoding="utf-8") as f:
            f.write("根级约定 ROOT-MARK")
        with open(os.path.join(sub, "AGENT.md"), "w", encoding="utf-8") as f:
            f.write("子级约定 SUB-MARK")
        user_md = os.path.join(root, "user-agent.md")
        with open(user_md, "w", encoding="utf-8") as f:
            f.write("用户级约定 USER-MARK")

        found = prompts_mod.discover_agent_md(sub, user_path=user_md)
        marks = [t.split()[-1] for _, t in found]
        checks.append(("agent-md:三级发现且顺序=用户→根→子",
                       marks == ["USER-MARK", "ROOT-MARK", "SUB-MARK"], str(marks)))

        sp = prompts_mod.build_sysprompt(sub, registry=build_registry(),
                                         provider="fake", model="m1", agent_md=found,
                                         today="2026-10-09")
        checks.append(("sysprompt:环境块含cwd(正斜杠)与日期",
                       sub.replace("\\", "/") in sp and "2026-10-09" in sp, ""))
        checks.append(("sysprompt:三级指引全注入",
                       all(m in sp for m in ("ROOT-MARK", "SUB-MARK", "USER-MARK")), ""))

        reg = build_registry()
        sp_tools = prompts_mod.build_sysprompt(sub, registry=reg)
        names = sorted(reg.tools)
        checks.append(("sysprompt:工具清单随注册表自动生成",
                       all(("- %s (" % n) in sp_tools for n in names),
                       "缺: %s" % [n for n in names if ("- %s (" % n) not in sp_tools]))

        big = os.path.join(root, "big.md")
        with open(big, "w", encoding="utf-8") as f:
            f.write("X" * (prompts_mod.PER_FILE_CAP + 500))
        capped = prompts_mod._read_capped(big)
        checks.append(("agent-md:超长单文件截断留标记",
                       "已截断" in capped
                       and len(capped) <= prompts_mod.PER_FILE_CAP + 60,
                       "len=%d" % len(capped)))
    finally:
        shutil.rmtree(root, ignore_errors=True)
    return checks


# ------ Compact self-check (M5) ------
def compact_selfcheck() -> list:
    """/compact: 摘要换旧消息 + transcript 轮转保留 + resume 读到压缩后上下文."""
    import at as at_mod
    checks = []
    sb = tempfile.mkdtemp(prefix="at_v_c_")
    trace_path = os.path.join(sb, "trace.jsonl")
    with open(os.path.join(sb, "a.txt"), "w", encoding="utf-8") as f:
        f.write("hello")
    steps = [
        {"content": "", "tool_calls": [
            {"id": "c1", "type": "function",
             "function": {"name": "read", "arguments": "{\"path\": \"a.txt\"}"}}]},
        {"content": "结论甲: " + "甲" * 1200},
        {"content": "结论乙: " + "乙" * 1200},
        {"content": "摘要: 目标是整理文件; read 已核实 a.txt; 待办是收尾."},
    ]
    bus = instr.EventBus("v_compact", [instr.jsonl_sink(trace_path)])
    sess = session_mod.Session("v_compact", os.path.join(sb, "s.jsonl"))
    fp = FakeProvider(steps)
    try:
        loop = agent.AgentLoop(fp, build_registry(), bus, sysprompt="verify",
                               cwd=sb, session=sess)
        loop.run_turn("第一问")
        loop.run_turn("第二问")
        n_before = len(loop.messages)
        c_before = sum(len(json.dumps(m, ensure_ascii=False)) for m in loop.messages)
        checks.append(("compact:前置历史够大", n_before >= 5 and c_before >= 2000,
                       "%d条/%d字" % (n_before, c_before)))

        # 系统提示词长度前后各取一次(M16 修: 旧写法拿"压缩后"的新提示词去减"压缩前"的
        # 旧总量 —— 两边基准不一致: 压缩前系统词="verify"(6字), 压缩后=真实装配(含
        # BASE_RULES/环境块) 两千多字, 相减后 conv_before 随提示词变长而塌(实测 397→177),
        # 提示词加一行就误报"对话没变小". 基准必须同源: before 用 before 时刻的, after 用
        # after 时刻的)
        sp_before = len(loop.messages[0].get("content") or "") if loop.messages else 0
        stats, err = at_mod.do_compact(fp, loop, sess, bus, sb, build_registry(), None)
        if stats is None:
            checks.append(("compact:执行", False, err))
            return checks
        bn, bc = stats["before"]
        an, ac = stats["after"]
        sp_after = len(loop.messages[0].get("content") or "") if loop.messages else 0
        conv_before, conv_after = max(bc - sp_before, 1), max(ac - sp_after, 1)
        checks.append(("compact:消息与字符大降",
                       an <= 2 and conv_after < conv_before * 0.5,
                       "%d/%d → %d/%d (对话 %d→%d)"
                       % (bn, bc, an, ac, conv_before, conv_after)))
        checks.append(("compact:旧档轮转保留",
                       os.path.isfile(stats["rotated"]), stats["rotated"]))
        resumed = session_mod.Session.resume(sess.path).messages()
        checks.append(("compact:resume读到压缩后上下文",
                       len(resumed) == 2 and resumed == stats["loop"].messages
                       and any("[前情摘要]" in (m.get("content") or "") for m in resumed),
                       "resume=%d条" % len(resumed)))
        with open(trace_path, encoding="utf-8") as f:
            evs = [json.loads(ln) for ln in f if ln.strip()]
        # 轮1两迭代(调用+回填后再请求) + 轮2一次 + 摘要一次 = 4
        checks.append(("compact:摘要调用进trace记账",
                       sum(1 for e in evs if e["type"] == "llm_request") == 4,
                       "llm_request=%d" % sum(1 for e in evs if e["type"] == "llm_request")))
    finally:
        shutil.rmtree(sb, ignore_errors=True)
    return checks


# ------ Knobs self-check (M6) ------
def knobs_selfcheck() -> list:
    """旋钮层: 值解析(JSON→类型) / 家映射 / unmapped 不猜 / generic 直通 /
    agent 缝注入后 trace 事件带 record."""
    import knobs as knobs_mod
    checks = []

    kv = knobs_mod.parse_pairs(["effort=low", "temperature=0.3", "seed=42",
                                'thinking={"type":"enabled"}', "坏形状"])
    checks.append(("knobs:值解析(JSON→bool/num/obj, 坏形状跳过)",
                   kv.get("effort") == "low" and kv.get("temperature") == 0.3
                   and kv.get("seed") == 42
                   and kv.get("thinking") == {"type": "enabled"}
                   and len(kv) == 4, str(kv)))

    p1, r1 = knobs_mod.apply({"model": "m", "messages": []}, kv, "deepseek")
    checks.append(("knobs:effort按家映射+直通顶层",
                   p1.get("reasoning_effort") == "low" and p1.get("temperature") == 0.3
                   and p1.get("seed") == 42
                   and p1.get("thinking") == {"type": "enabled"},
                   str({k: p1.get(k) for k in ("reasoning_effort", "temperature")}),))

    p2, r2 = knobs_mod.apply({"model": "m"}, {"effort": "low"}, "glm")
    checks.append(("knobs:未映射家不注入不猜",
                   "reasoning_effort" not in p2
                   and r2["effort"]["applied"] is False
                   and "unmapped" in r2["effort"]["note"], str(r2)))

    p0, r0 = knobs_mod.apply({"model": "m"}, None, "glm")
    checks.append(("knobs:无旋钮零改动", p0 == {"model": "m"} and r0 == {}, ""))

    # agent 缝: 带 knobs 的 loop, llm_request 事件应带 record 且 payload 已注入
    sb = tempfile.mkdtemp(prefix="at_v_k_")
    trace_path = os.path.join(sb, "trace.jsonl")
    steps = [{"content": "ok"}]
    try:
        bus = instr.EventBus("v_knobs", [instr.jsonl_sink(trace_path)])
        loop = agent.AgentLoop(FakeProvider(steps), build_registry(), bus,
                               sysprompt="verify", cwd=sb,
                               knobs={"effort": "low", "temperature": 0.1})
        loop.run_turn("问题")
        with open(trace_path, encoding="utf-8") as f:
            evs = [json.loads(ln) for ln in f if ln.strip()]
        req = next(e for e in evs if e["type"] == "llm_request")
        rec = req["data"].get("knobs") or {}
        payload = req["data"]["payload"]
        checks.append(("knobs:缝注入进payload+trace带record",
                       payload.get("temperature") == 0.1
                       and rec.get("temperature", {}).get("applied") is True
                       and rec.get("effort", {}).get("applied") is False,
                       str(rec)))
    finally:
        shutil.rmtree(sb, ignore_errors=True)
    return checks


# ------ Stream self-check (M6 SSE) ------
class FakeStreamProvider(FakeProvider):
    """流式剧本 provider: send 带 on_chunk 时把正文拆两块回调后再返整块结果
    (测 agent 缝的 llm_chunk 事件流; SSE 行解析由 _consume_sse 直测, 见下)."""

    def send(self, payload, on_chunk=None):
        if self.count_sends:
            self.sends += 1
        if self.i >= len(self.steps):
            raise RuntimeError("剧本耗尽但 loop 还在要响应(场景或实现有 bug)")
        msg = dict(self.steps[self.i])
        self.i += 1
        if on_chunk and msg.get("content"):
            half = len(msg["content"]) // 2
            on_chunk("content", msg["content"][:half])
            on_chunk("content", msg["content"][half:])
        finish = "tool_calls" if msg.get("tool_calls") else "stop"
        usage = {"prompt_tokens": 11, "completion_tokens": 7, "total_tokens": 18}
        raw = {"choices": [{"message": {"role": "assistant", **msg},
                            "finish_reason": finish}], "usage": usage}
        return ChatResult(message={"role": "assistant", **msg},
                          usage=usage, finish_reason=finish,
                          latency_ms=3, raw=raw)


class FlakyStreamProvider(FakeProvider):
    """半途而废: 吐一块增量后返回 None —— loop 必须放弃重试(重发会重复正文)."""

    def send(self, payload, on_chunk=None):
        if self.count_sends:
            self.sends += 1
        if on_chunk:
            on_chunk("content", "吐了一半")
        self.last_error = "flaky stream died"
        return None


def stream_selfcheck() -> list:
    """SSE 流式三层: ① _consume_sse 纯函数(合成行: 组装/回调/分片拼装) ② loop 缝
    (llm_chunk 事件 + llm_response 规范形不变 + llm_request 带 stream 标注) ③ 半途
    失败不重试."""
    checks = []

    def sse(obj):
        return "data: %s\n\n" % json.dumps(obj, ensure_ascii=False)

    lines = [
        ": keep-alive\n\n",
        sse({"choices": [{"delta": {"role": "assistant", "content": "你"}}]}),
        sse({"choices": [{"delta": {"reasoning_content": "想:"}}]}),
        sse({"choices": [{"delta": {"content": "好"}}]}),
        sse({"choices": [{"delta": {"tool_calls": [
            {"index": 0, "id": "c1", "type": "function",
             "function": {"name": "bash", "arguments": '{"comm'}}]}}]}),
        sse({"choices": [{"delta": {"tool_calls": [
            {"index": 0, "function": {"arguments": 'and":"ls"}'}}]}}]}),
        sse({"choices": [{"delta": {}, "finish_reason": "tool_calls"}]}),
        sse({"choices": [], "usage": {"prompt_tokens": 9, "completion_tokens": 4,
                                      "total_tokens": 13}}),
        "data: [DONE]\n\n",
        sse({"choices": [{"delta": {"content": "[DONE]后的行不该被吃进来"}}]}),
    ]
    got = []
    raw = provider_mod.Provider._consume_sse(lines, lambda k, t: got.append((k, t)))
    msg = raw["choices"][0]["message"]
    tc0 = (msg.get("tool_calls") or [{}])[0]
    fn0 = tc0.get("function") or {}
    checks.append(("stream:SSE行组装(content/usage/finish/[DONE]截断)",
                   msg.get("content") == "你好"
                   and raw["usage"].get("total_tokens") == 13
                   and raw["choices"][0]["finish_reason"] == "tool_calls"
                   and raw.get("streamed") is True,
                   json.dumps(raw, ensure_ascii=False)[:160]))
    checks.append(("stream:回调只吐content+reasoning且保序",
                   got == [("content", "你"), ("reasoning", "想:"), ("content", "好")],
                   str(got)))
    checks.append(("stream:tool_call分片拼装(id一次/args跨块拼接)",
                   len(msg.get("tool_calls") or []) == 1 and tc0.get("id") == "c1"
                   and fn0.get("name") == "bash"
                   and fn0.get("arguments") == '{"command":"ls"}',
                   json.dumps(msg.get("tool_calls"), ensure_ascii=False)))
    p = provider_mod.Provider("fake", {"base_url": "", "model": "m", "key_env": ""})
    r = p._parse(raw, 12)
    checks.append(("stream:组装后走_parse(规范形/reasoning剥离)",
                   r.message["content"] == "你好"
                   and "reasoning_content" not in r.message
                   and r.reasoning == "想:" and r.usage.get("prompt_tokens") == 9,
                   str(r.reasoning)))

    # loop 缝: llm_chunk 事件 + llm_response 仍是组装后的规范形
    sb = tempfile.mkdtemp(prefix="at_v_s_")
    trace_path = os.path.join(sb, "trace.jsonl")
    try:
        bus = instr.EventBus("v_stream", [instr.jsonl_sink(trace_path)])
        loop = agent.AgentLoop(FakeStreamProvider([{"content": "流式答案"}]),
                               build_registry(), bus, sysprompt="verify",
                               cwd=sb, stream=True)
        s = loop.run_turn("问")
        with open(trace_path, encoding="utf-8") as f:
            evs = [json.loads(ln) for ln in f if ln.strip()]
        chunks = [e for e in evs if e["type"] == "llm_chunk"]
        req = next(e for e in evs if e["type"] == "llm_request")
        resp = next(e for e in evs if e["type"] == "llm_response")
        checks.append(("stream:loop发llm_chunk且规范形不变",
                       [c["data"]["text"] for c in chunks] == ["流式", "答案"]
                       and resp["data"]["message"]["content"] == "流式答案"
                       and s.final_text == "流式答案",
                       str([c["data"]["text"] for c in chunks])))
        checks.append(("stream:llm_request带stream标注(payload不动)",
                       req["data"].get("stream") is True
                       and "stream" not in req["data"]["payload"], ""))
        # 半途失败不重试: 剧本只该被咬一口, 且本轮带 error 收场
        fp = FlakyStreamProvider([], count_sends=True)
        loop2 = agent.AgentLoop(fp, build_registry(), instr.EventBus("v_stream2", []),
                                sysprompt="v", cwd=sb, stream=True)
        s2 = loop2.run_turn("问")
        checks.append(("stream:半途失败不重试(防正文重复)",
                       fp.sends == 1 and s2.error and not s2.final_text,
                       "sends=%d error=%r" % (fp.sends, s2.error)))
    finally:
        shutil.rmtree(sb, ignore_errors=True)
    return checks


# ------ Memory self-check (M9 记忆卡) ------
def memory_selfcheck() -> list:
    """存储层(卡名清洗/落盘/list 倒序/覆写留 bak) + 工具路(list/read/坏卡名报错/
    memory_read 事件)."""
    import memory as mem
    checks = []
    old = mem.MEM_DIR
    d = tempfile.mkdtemp(prefix="at_v_mem_")
    try:
        mem.MEM_DIR = d
        t = mem.write_card("测试/卡:一", "内容甲\n第二行")
        checks.append(("memory:卡名清洗+落盘", t == "测试卡一" and mem.card_exists("测试卡一"), t))
        checks.append(("memory:读卡(空卡/坏名返空)",
                       mem.read_card("测试卡:一") == "内容甲\n第二行"
                       and mem.read_card("没有的") == "", ""))
        mem.write_card("第二张", "内容乙")
        got = [c["title"] for c in mem.list_cards()]
        checks.append(("memory:list 摘要+新卡在前",
                       got == ["第二张", "测试卡一"]
                       and mem.list_cards()[0]["head"].startswith("内容乙"), str(got)))
        mem.write_card("第二张", "内容乙改")            # 覆写留底
        import glob as _g
        checks.append(("memory:覆写留 .bak",
                       bool(_g.glob(os.path.join(d, "第二张.md.bak*")))
                       and "内容乙改" in mem.read_card("第二张"), ""))
        # 工具路: registry dispatch → list/read + memory_read 事件 + 坏卡名报错
        evs = []
        bus = instr.EventBus("v_mem", [evs.append])
        ctx = tools.ToolCtx(cwd=d, bus=bus)
        reg = build_registry()
        r1 = reg.dispatch("memory", json.dumps({"action": "list"}), ctx)
        r2 = reg.dispatch("memory", json.dumps({"action": "read", "title": "第二张"}), ctx)
        r3 = reg.dispatch("memory", json.dumps({"action": "read", "title": "没有的"}), ctx)
        marks = [e["data"]["title"] for e in evs if e["type"] == "memory_read"]
        checks.append(("memory:工具 list/read+事件+坏卡名报错",
                       r1.ok and "第二张" in r1.content and r2.ok
                       and "内容乙改" in r2.content and not r3.ok
                       and marks == ["第二张"],
                       "r3=%r marks=%r" % (r3.content[:60], marks)))
        # 写卡工具路: 新建→事件; 同名覆写→overwritten 标记; 空内容→报错
        w1 = reg.dispatch("memory_write",
                          json.dumps({"title": "agent存卡", "content": "事实丙"}), ctx)
        w2 = reg.dispatch("memory_write",
                          json.dumps({"title": "agent存卡", "content": "事实丙改"}), ctx)
        w3 = reg.dispatch("memory_write", json.dumps({"title": "空内容"}), ctx)
        wmarks = [e["data"] for e in evs if e["type"] == "memory_write"]
        checks.append(("memory_write:存卡/覆写/事件/空内容报错",
                       w1.ok and w2.ok and not w3.ok
                       and len(wmarks) == 2
                       and wmarks[0].get("overwritten") is False
                       and wmarks[1].get("overwritten") is True
                       and "事实丙改" in mem.read_card("agent存卡"),
                       str(wmarks)))
        # 分区(M9.1 忆库): 换区/硬删/周末清理
        import datetime
        mem.write_card("留档卡", "甲")
        mem.write_card("遗忘卡", "乙", zone="forget")
        zones = {c["title"]: c.get("zone") for c in mem.list_cards()}
        checks.append(("memory:两区都进默认清单(带区标, 都可读)",
                       zones.get("留档卡") == "archive" and zones.get("遗忘卡") == "forget"
                       and not mem.card_exists("遗忘卡", zone="archive")
                       and mem.read_card("遗忘卡") == "乙", str(zones)))
        moved = mem.move_zone("留档卡", "archive", "forget")
        checks.append(("memory:拖入遗忘区(换区)",
                       moved == "留档卡" and not mem.card_exists("留档卡", zone="archive")
                       and mem.card_exists("留档卡", zone="forget"), moved))
        sat = datetime.date.today()
        sat += datetime.timedelta(days=(5 - sat.weekday()) % 7)   # 最近一个周六
        wed = sat - datetime.timedelta(days=3)                    # 周三
        r0 = mem.weekend_purge(today=wed)
        r1 = mem.weekend_purge(today=sat)
        r2 = mem.weekend_purge(today=sat)
        checks.append(("memory:周末自动清理遗忘区(非周末不动/每周一次)",
                       "非周末" in r0 and "清掉" in r1 and "本周已清过" in r2
                       and not mem.card_exists("留档卡", zone="forget")
                       and mem.card_exists("遗忘卡", zone="forget") is False,
                       " | ".join((r0, r1, r2))))
        mem.write_card("次周卡", "丙", zone="forget")
        r3 = mem.weekend_purge(today=sat)
        r4 = mem.weekend_purge(today=sat + datetime.timedelta(days=7))
        checks.append(("memory:次周周末再清",
                       "本周已清过" in r3 and "清掉" in r4
                       and not mem.card_exists("次周卡", zone="forget"), r3 + " / " + r4))
        mem.delete_card("agent存卡")                              # 彻底删除
        import glob as _g2
        left = _g2.glob(os.path.join(d, "agent存卡*"))
        checks.append(("memory:彻底删除(直接消失不留尾巴)", not left, str(left)))
    finally:
        mem.MEM_DIR = old
        shutil.rmtree(d, ignore_errors=True)
    return checks


# ------ Memory-digest self-check (M9.3 轮末自动记忆) ------
def memory_digest_selfcheck() -> list:
    """轮末自动记忆: 块解析→写卡+事件+internal 标记; 回"无"零写; 默认关."""
    import memory as mem
    checks = []
    old = mem.MEM_DIR
    d = tempfile.mkdtemp(prefix="at_v_dig_")
    try:
        mem.MEM_DIR = d
        checks.append(("digest:块解析(含多块/空块剔除)",
                       agent.parse_memory_blocks("前噪音\n【记忆】甲\n内容一\n【/记忆】\n"
                                                 "【记忆】乙\n内容二\n【/记忆】")
                       == [("甲", "内容一"), ("乙", "内容二")]
                       and agent.parse_memory_blocks("无") == [], ""))
        evs = []
        bus = instr.EventBus("v_dig", [evs.append])
        fp = FakeProvider([{"content": "回复正文"},
                           {"content": "【记忆】用户称呼\n用户希望被称为小朱\n【/记忆】"}])
        loop = agent.AgentLoop(fp, build_registry(), bus, sysprompt="v", cwd=d,
                               auto_memory=True)
        s = loop.run_turn("顺便说下, 叫我小朱就行")
        marks = [e["data"]["title"] for e in evs if e["type"] == "memory_write"]
        digs = [e for e in evs if e["type"] == "memory_digest"]
        internal = [e for e in evs if e["type"] == "llm_request"
                    and e["data"].get("internal") == "memory_digest"]
        checks.append(("digest:轮末自动存卡+memory_write+internal 标记",
                       s.final_text == "回复正文"
                       and [c["title"] for c in mem.list_cards()] == ["用户称呼"]
                       and "小朱" in mem.read_card("用户称呼")
                       and marks == ["用户称呼"] and len(digs) == 1
                       and len(internal) == 1, ""))
        evs2 = []
        bus2 = instr.EventBus("v_dig2", [evs2.append])
        fp2 = FakeProvider([{"content": "好的"}, {"content": "无"}])
        loop2 = agent.AgentLoop(fp2, build_registry(), bus2, sysprompt="v", cwd=d,
                                auto_memory=True)
        loop2.run_turn("帮我个忙")
        checks.append(("digest:无价值零写",
                       [c["title"] for c in mem.list_cards()] == ["用户称呼"]
                       and not [e for e in evs2 if e["type"] == "memory_write"], ""))
        evs3 = []
        bus3 = instr.EventBus("v_dig3", [evs3.append])
        fp3 = FakeProvider([{"content": "普通回复"}])   # 剧本只给一步: 误触发会耗尽报错
        loop3 = agent.AgentLoop(fp3, build_registry(), bus3, sysprompt="v", cwd=d)
        loop3.run_turn("问")
        checks.append(("digest:默认关(runlab 实验口径零污染)",
                       not [e for e in evs3 if e["type"] == "memory_digest"], ""))
        evs5 = []
        bus5 = instr.EventBus("v_dig5", [evs5.append])
        fp5 = FakeProvider([{"content": "回复"}, {"content": "无"}])
        loop5 = agent.AgentLoop(fp5, build_registry(), bus5, sysprompt="v", cwd=d,
                                auto_memory=True, memory_level="eager")
        loop5.run_turn("问")
        sys5 = [(e["data"]["payload"]["messages"][0].get("content") or "")
                for e in evs5 if e["type"] == "llm_request"
                and e["data"].get("internal") == "memory_digest"]
        sys_std = [(e["data"]["payload"]["messages"][0].get("content") or "")
                   for e in evs if e["type"] == "llm_request"
                   and e["data"].get("internal") == "memory_digest"]
        checks.append(("digest:激进度分档(积极进系统提示词/标准不带)",
                       len(sys5) == 1 and "你的倾向: 积极" in sys5[0]
                       and sys_std and "你的倾向" not in sys_std[0], ""))
        evs6 = []
        bus6 = instr.EventBus("v_dig6", [evs6.append])
        fp6 = FakeProvider([{"content": "回复"}, {"content": "无"}])
        loop6 = agent.AgentLoop(fp6, build_registry(), bus6, sysprompt="v", cwd=d,
                                auto_memory=True, memory_level=lambda: "eager")
        loop6.run_turn("问")
        sys6 = [e["data"]["payload"]["messages"][0].get("content") or ""
                for e in evs6 if e["type"] == "llm_request"
                and e["data"].get("internal") == "memory_digest"]
        checks.append(("digest:激进度可传 callable(设置实时生效)",
                       len(sys6) == 1 and "你的倾向: 积极" in sys6[0], ""))
    finally:
        mem.MEM_DIR = old
        shutil.rmtree(d, ignore_errors=True)
    return checks


# ------ Factory self-check (M10 组装厂数据模型) ------
def factory_selfcheck() -> list:
    """节点/连线模型: id 自增, 自环与重复边拒绝, 环检测, dict 往返+_键剥落,
    落盘/读回/名字清洗/覆写留 bak."""
    import factory as fac
    checks = []
    fm = fac.FlowModel("测试流")
    a = fm.add_node("glm/glm-5.2", 10, 20, label="规划", in_p="入指令", out_p="出指令")
    b = fm.add_node("deepseek/deepseek-chat", 200, 20)
    c = fm.add_node("qwen/qwen-max", 400, 20)
    checks.append(("factory:节点id自增", [a["id"], b["id"], c["id"]] == ["n1", "n2", "n3"], ""))
    e1 = fm.add_edge(a["id"], b["id"], prompt="翻译成英文")
    checks.append(("factory:连线prompt+自环/重复拒绝",
                   e1 is not None and fm.add_edge(a["id"], a["id"]) is None
                   and fm.add_edge(a["id"], b["id"]) is None, ""))
    fm.add_edge(b["id"], c["id"])
    fm.add_edge(c["id"], a["id"])
    cyc = fm.find_cycle()
    checks.append(("factory:环检测", len(cyc) == 3 and set(cyc) == {"n1", "n2", "n3"},
                   str(cyc)))
    d = fm.to_dict()
    a["_items"] = ["画布私有"]                     # 画布键不落盘
    fm2 = fac.FlowModel()
    fm2.load_dict(d)
    fm3 = fac.FlowModel()
    fm3.load_dict(d)                               # seq 探针用一次性实例, 别污染 fm2
    checks.append(("factory:dict往返+_键剥落+seq续增",
                   fm2.name == "测试流" and len(fm2.nodes) == 3 and len(fm2.edges) == 3
                   and fm2.node("n1")["in_p"] == "入指令"
                   and "_items" not in fm2.node("n1")
                   and fm3.add_node("新", 0, 0)["id"] == "n7", ""))  # 计数器节点/边共享: n1-3+e4-6
    fm.remove_node(b["id"])                        # 删节点级联删边(剩 c→a)
    checks.append(("factory:删节点级联删边",
                   len(fm.nodes) == 2 and len(fm.edges) == 1
                   and fm.edges[0]["from"] == c["id"]
                   and fm.edges[0]["to"] == a["id"], ""))
    old = fac.FLOW_DIR
    dtemp = tempfile.mkdtemp(prefix="at_v_fac_")
    try:
        fi = fm3.add_node("", 0, 0, kind="input", label="输入1")
        fo = fm3.add_node("", 0, 0, kind="output", label="输出1")
        ag = fm3.node("n1")
        checks.append(("factory:输入块只出/输出块只进",
                       fm3.add_edge(fo["id"], ag["id"]) is None
                       and fm3.add_edge(ag["id"], fi["id"]) is None
                       and fm3.add_edge(fi["id"], ag["id"]) is not None
                       and fm3.add_edge(ag["id"], fo["id"]) is not None, ""))
        d2 = fm3.to_dict()
        d2["settings"] = {"rounds": 7}
        fm4 = fac.FlowModel()
        fm4.load_dict(d2)
        fm5 = fac.FlowModel()
        fm5.load_dict({"name": "旧档", "nodes": [{"id": "n1", "agent": "a",
                                                 "x": 0, "y": 0}]})
        checks.append(("factory:设置默认合并+旧档kind补全",
                       fm4.settings["rounds"] == 7
                       and fm4.settings["time_limit_s"] == 300
                       and fm4.settings["node_max_iters"] == 8
                       and fm4.settings["parallel"] is False
                       and fm5.nodes[0].get("kind") == "agent"
                       and fm5.settings == fac.DEFAULT_SETTINGS,
                       str(fm4.settings)))
        fac.FLOW_DIR = dtemp
        t = fac.save_flow(fm2)
        r = fac.load_flow("测试流")
        bad = fac.save_flow(fac.FlowModel("坏/名:字"))
        import glob as _g
        checks.append(("factory:落盘读回+名字清洗+清单",
                       t == "测试流" and r is not None and len(r.nodes) == 3
                       and r.node("n2")["agent"] == "deepseek/deepseek-chat"
                       and bad == "坏名字"
                       and [f["name"] for f in fac.list_flows()] == ["坏名字", "测试流"],
                       str([f["name"] for f in fac.list_flows()])))
        fac.save_flow(fm2)
        checks.append(("factory:覆写留bak",
                       bool(_g.glob(os.path.join(dtemp, "测试流.json.bak*"))), ""))
    finally:
        fac.FLOW_DIR = old
        shutil.rmtree(dtemp, ignore_errors=True)
    return checks


# ------ Factory gen self-check (M11.1 试车场 prompt→产线) ------
def factory_gen_selfcheck() -> list:
    """生成器纯逻辑: 消息对/JSON 抠取(围栏+平衡块)/spec 自愈(补缺丢坏截超破环)/
    布局分层/一次反馈重试/无 agent 块拒绝."""
    import json as _json
    import factory as fac
    from provider import ChatResult
    checks = []

    msgs = fac.build_gen_messages("三步流水线", ["glm/glm-5.2", "deepseek/deepseek-chat"])
    m2 = fac.build_gen_messages("x", ["a"], feedback="JSON 没闭合")
    checks.append(("gen:消息对含schema与agent清单",
                   "流水线生成器" in msgs[0]["content"]
                   and "glm/glm-5.2" in msgs[0]["content"]
                   and msgs[1]["content"] == "三步流水线"
                   and "解析不了" in m2[1]["content"], ""))

    ok_js = '{"name":"t","nodes":[{"kind":"input"}]}'
    tricky = '{"name":"含}花括号","nodes":[{"kind":"input"}],"edges":[]}'
    p = fac.parse_flow_json
    checks.append(("gen:JSON抠取(围栏/平衡块/字符串内花括号)",
                   p(ok_js)[0] is not None
                   and p("前置 ```json\n%s\n``` 后置" % ok_js)[0] is not None
                   and p("说明 " + tricky)[0] is not None
                   and p("说明 " + tricky)[0]["name"] == "含}花括号"
                   and p('{"name":"x"')[0] is None
                   and p("完全没有")[0] is None
                   and p('{"name":"t"}')[0] is None, ""))

    spec = {"name": "翻译三步", "nodes": [
        {"kind": "input", "label": "输入", "text": "你好"},
        {"kind": "agent", "agent": "glm/glm-5.2", "label": "翻译", "in_p": "译成英文"},
        {"kind": "agent", "agent": "deepseek/deepseek-chat", "label": "润色"},
        {"kind": "output", "label": "输出"}],
        "edges": [{"from": "0", "to": "1"}, {"from": "1", "to": "2"},
                  {"from": "2", "to": "3"}]}
    fm, notes = fac.flow_from_spec(spec, ["glm/glm-5.2", "deepseek/deepseek-chat"],
                                   "glm/glm-5.2")
    xs = [n["x"] for n in fm.nodes]
    checks.append(("gen:干净spec→4节点3线+布局左→右",
                   not notes and len(fm.nodes) == 4 and len(fm.edges) == 3
                   and xs[0] < xs[1] < xs[2] < xs[3], str(notes)))

    spec2 = {"name": "", "nodes": [
        {"kind": "input", "label": "a"}, {"kind": "input", "label": "多"},
        {"kind": "agent", "agent": "不存在的模型"},
        {"kind": "agent", "agent": "glm/glm-5.2"},
        {"kind": "output", "label": "o"}, {"kind": "output", "label": "多2"}],
        "edges": [{"from": "1", "to": "2"}, {"from": "2", "to": "3"},
                  {"from": "3", "to": "9"}, {"from": "3", "to": "4"}]}
    fm2, notes2 = fac.flow_from_spec(spec2, ["glm/glm-5.2"], "glm/glm-5.2")
    kinds = [n["kind"] for n in fm2.nodes]
    # 恰好一进一出 + 边全落在存活节点 + 原 spec 下标(丢弃块)不串线:
    # 丢掉的 input(下标1) 的边(1→2)必须失效, 3→2 仍应接上
    ag_nodes = [n for n in fm2.nodes if n["kind"] == "agent"]
    got_pairs = sorted((e["from"], e["to"]) for e in fm2.edges)
    checks.append(("gen:自愈(一进一出/坏agent换默认/丢坏边)",
                   kinds.count("input") == 1 and kinds.count("output") == 1
                   and any("agent 名无效" in n for n in notes2)
                   and any("无效连线" in n for n in notes2)
                   and fm2.node(ag_nodes[0]["id"])["agent"] == "glm/glm-5.2"
                   and len(got_pairs) == 2, str(notes2)))

    cyc = {"name": "环", "nodes": [{"kind": "input"}, {"kind": "agent", "agent": "a/m"},
                                    {"kind": "agent", "agent": "a/m"},
                                    {"kind": "output"}],
           "edges": [{"from": "0", "to": "1"}, {"from": "1", "to": "2"},
                     {"from": "2", "to": "1"}, {"from": "2", "to": "3"}]}
    fmc, nc = fac.flow_from_spec(cyc, ["a/m"], "a/m")
    outs = [n for n in fmc.nodes if n["kind"] == "output"]
    checks.append(("gen:破环丢回边不伤输出线",
                   not fmc.find_cycle() and any("环" in n for n in nc)
                   and any(e["to"] == outs[0]["id"] for e in fmc.edges), str(nc)))

    spec3 = {"name": "x", "nodes": [{"kind": "input"}]
             + [{"kind": "agent", "agent": "a/m"} for _ in range(20)]
             + [{"kind": "output"}], "edges": []}
    fm3, notes3 = fac.flow_from_spec(spec3, ["a/m"], "a/m")
    checks.append(("gen:节点上限截断",
                   len(fm3.nodes) <= fac.GEN_MAX_NODES + 2
                   and any("上限" in n for n in notes3),
                   "%d nodes" % len(fm3.nodes)))

    class _P:                                   # 打桩 provider: 脚本化回复
        def __init__(self, outs):
            self.outs = list(outs)
            self.last_error = ""

        def build_payload(self, msgs):
            return {"model": "m", "messages": msgs}

        def send(self, payload):
            return ChatResult(message={"role": "assistant",
                                       "content": self.outs.pop(0)},
                              usage={}, finish_reason="stop", latency_ms=1, raw={})

    labs = ["glm/glm-5.2", "deepseek/deepseek-chat"]
    good = _json.dumps(spec, ensure_ascii=False)
    fm4, _, err4 = fac.generate_flow(_P([good]), "三步", labs, "glm/glm-5.2")
    fm5, _, err5 = fac.generate_flow(_P(["垃圾", "还是垃圾"]), "x", ["a"], "a")
    fm6, _, err6 = fac.generate_flow(_P(["坏了一次", good]), "三步", labs,
                                     "glm/glm-5.2")
    fm7, _, err7 = fac.generate_flow(
        _P([_json.dumps({"name": "x", "nodes": [{"kind": "input"},
                                                 {"kind": "output"}],
                         "edges": [{"from": "0", "to": "1"}]})]), "x", ["a"], "a")
    checks.append(("gen:generate_flow(成/败/重试成/无agent拒)",
                   fm4 is not None and not err4
                   and fm5 is None and "JSON" in err5
                   and fm6 is not None
                   and fm7 is None and "agent 块" in err7,
                   "%r %r" % (err5, err7)))
    return checks


# ------ Version self-check (M12a 客制化与回滚) ------
def version_selfcheck() -> list:
    """快照/日志/回滚全语义: 首版建立, 无变化拒建, +/−统计, diff 文本,
    回滚只覆盖不删除, 回滚前自动快照(无新变化时免建), manifest 事无巨细."""
    import version as vm
    checks = []
    old_base, old_dir = vm.WATCH_BASE, vm.VERSION_DIR
    base = tempfile.mkdtemp(prefix="at_v_base_")
    vdir = tempfile.mkdtemp(prefix="at_v_dir_")

    def W(n, s):
        with open(os.path.join(base, n), "w", encoding="utf-8",
                  newline="") as f:
            f.write(s)

    def R(n):
        with open(os.path.join(base, n), encoding="utf-8") as f:
            return f.read()

    try:
        vm.WATCH_BASE, vm.VERSION_DIR = base, vdir
        W("a.py", "x = 1\n")
        W("b.py", "print(2)\n")
        W("README.md", "hi\n")
        W("noise.txt", "junk\n")                       # 不该入档
        checks.append(("version:跟踪范围(根一层, 杂物不入)",
                       vm.watched_files() == ["README.md", "a.py", "b.py"],
                       str(vm.watched_files())))
        v1, why = vm.create_version("手动", "首版")
        checks.append(("version:首版建立", v1 == "v0001" and why == "", why))
        snap = sorted(os.listdir(os.path.join(vdir, "v0001")))
        checks.append(("version:快照=文件+meta", snap == ["README.md", "a.py",
                                                          "b.py", "meta.json"],
                       str(snap)))
        checks.append(("version:无变化且无备注拒建",
                       vm.create_version() == (None, "内容与 v0001 完全一致, 没有变化"),
                       ""))
        W("a.py", "x = 2\ny = 3\n")                    # 改 a + 新增 c
        W("c.py", "new = 1\n")
        v2, _ = vm.create_version("手动", "二版")
        m2 = vm._read_meta("v0002")
        checks.append(("version:+/−统计", v2 == "v0002"
                       and m2["changes"] == {"a.py": [2, 1], "c.py": [1, 0]},
                       str(m2.get("changes"))))
        d = vm.diff_text("v0002", "a.py")
        checks.append(("version:diff文本含增删行",
                       "+x = 2" in d and "-x = 1" in d, d[:80]))
        v3, _ = vm.create_version("手动", "稳定测试", force=True)   # 标记版
        m3 = vm._read_meta("v0003")
        checks.append(("version:有备注时内容没变也建标记版",
                       v3 == "v0003" and m3["changes"] == {}
                       and m3["files"] == m2["files"], str(m3.get("changes"))))
        rep = vm.rollback_to("v0001")                  # 现场=v0002 已入档
        checks.append(("version:回滚只覆盖不删除",
                       R("a.py") == "x = 1\n"
                       and os.path.exists(os.path.join(base, "c.py"))
                       and rep["pre_id"] is None
                       and set(rep["untouched"]) == {"c.py"}, str(rep)[:120]))
        checks.append(("version:无新变化时免建快照",
                       [x["id"] for x in vm.list_versions()] ==
                       ["v0003", "v0002", "v0001"],
                       str([x["id"] for x in vm.list_versions()])))
        W("a.py", "x = 99\n")                          # 未入档改动 → 真建快照
        rep2 = vm.rollback_to("v0001")
        checks.append(("version:回滚前自动快照(有新变化时)",
                       rep2["pre_id"] == "v0004" and R("a.py") == "x = 1\n"
                       and [x["id"] for x in vm.list_versions()][0] == "v0004",
                       str(rep2.get("pre_id"))))
        os.remove(os.path.join(base, "c.py"))
        v4, _ = vm.create_version("手动", "删文件")
        checks.append(("version:删除文件记特标",
                       v4 == "v0005"
                       and vm._read_meta("v0005")["changes"].get("c.py") == [0, None],
                       ""))
        with open(os.path.join(vdir, "manifest.md"), encoding="utf-8") as f:
            md = f.read()
        checks.append(("version:manifest事无巨细",
                       "初始快照" in md and "已删除" in md and "+++" in md
                       and "标记版" in md and "v0005" in md and "-x = 1" in md, ""))
        # 删版本(M14 追加): 挪 trash 不真删 / 列表清出 + manifest 注记 / 号不回收
        okd, whyd = vm.delete_version("v0002")
        lvd = [x["id"] for x in vm.list_versions()]
        trashd = os.path.join(vdir, "trash")
        in_trash = [n for n in os.listdir(trashd)] if os.path.isdir(trashd) else []
        with open(os.path.join(vdir, "manifest.md"), encoding="utf-8") as f:
            md_del = f.read()
        checks.append(("version:删版=挪trash不真删+列表清出+manifest注记",
                       okd and lvd == ["v0005", "v0004", "v0003", "v0001"]
                       and len(in_trash) == 1 and in_trash[0].startswith("v0002_")
                       and os.path.isfile(os.path.join(trashd, in_trash[0], "meta.json"))
                       and "已删除" in md_del, "%s %s" % (whyd, in_trash)))
        W("a.py", "x = 7\n")                           # 改一下再建: 内容变化才能建
        v6, _ = vm.create_version("手动", "删后再建")
        checks.append(("version:删过的号不回收(新号跳过 trash 高水位)",
                       v6 == "v0006", str(v6)))
        nf, arch, err = vm.finalize()                  # 定型: 归档旧版+重开纪元
        lv = vm.list_versions()
        checks.append(("version:定型=归档旧版+重开纪元",
                       nf == "v0001" and err == ""
                       and [x["id"] for x in lv] == ["v0001"]
                       and lv[0]["source"] == "定型" and not lv[0]["parent"]
                       and os.path.isdir(arch)
                       and os.path.exists(os.path.join(arch, "v0005"))
                       and os.path.exists(os.path.join(arch, "manifest.md"))
                       and os.path.isdir(os.path.join(arch, "trash")),   # 删除记录随纪元归档
                       "%s %s" % (nf, err)))
        with open(os.path.join(vdir, "manifest.md"), encoding="utf-8") as f:
            md2 = f.read()
        checks.append(("version:定型后日志重开(旧diff不残留)",
                       "定型" in md2 and "已删除" not in md2
                       and "-x = 1" not in md2, ""))
        nf2, _, err2 = vm.finalize()                   # 纯基线再定型 = 拒
        checks.append(("version:纯基线时定型被拒",
                       nf2 is None and "没有改动可合并" in err2, err2))
        okb, whyb = vm.delete_version("v0001")         # 纪元基线(定型版)拒删
        checks.append(("version:纪元基线(定型/首版)拒删 — 结构判定不认名字",
                       (not okb) and "基线" in whyb and "不能删除" in whyb
                       and [x["id"] for x in vm.list_versions()] == ["v0001"],
                       whyb))
    finally:
        vm.WATCH_BASE, vm.VERSION_DIR = old_base, old_dir
        shutil.rmtree(base, ignore_errors=True)
        shutil.rmtree(vdir, ignore_errors=True)
    return checks


# ------ Custom self-check (M12b 客制化防护) ------
def custom_selfcheck() -> list:
    """客制化三层防线的结构性部分: 受保护判定(路径形态全归一) / 收工校验还原
    (改坏·删掉的受保护文件从开工前快照原样还原, 可改文件不误伤) /
    sysprompt_extra 透传到 loop(且默认零影响) / CLI 逃生口(list 打印/rollback 还原)."""
    import contextlib
    import io
    import version as vm
    checks = []

    cases = [("version.py", True), ("VERSION.PY", True), ("C:\\x\\version.py", True),
             ("/a/b/driver.py", True), ("sub\\tools.py", True), ("a/b/version.py", True),
             ("vision.py", True),                       # M15: 视觉管道入受保护核心
             ("frontend.py", False), ("voice.py", False), ("readme.md", False),
             ("version2.py", False), ("", False)]
    checks.append(("custom:is_protected 形态归一判定",
                   all(vm.is_protected(p) == want for p, want in cases),
                   str([(p, vm.is_protected(p)) for p, _ in cases])))
    checks.append(("custom:bash 版本库硬防线(路径命中拒/正常命令放行)",
                   vm.guard_bash_command("rm -rf ~/.agent-term/versions") != ""
                   and vm.guard_bash_command("del C:\\Users\\x\\.agent-term\\versions") != ""
                   and vm.guard_bash_command("ls ./versions/") != ""
                   and vm.guard_bash_command("echo BAD > version.py") == ""
                   and vm.guard_bash_command("grep -rn conversions .") == ""
                   and vm.guard_bash_command("ls -la") == "", ""))

    old_base, old_dir = vm.WATCH_BASE, vm.VERSION_DIR
    base = tempfile.mkdtemp(prefix="at_v_cb_")
    vdir = tempfile.mkdtemp(prefix="at_v_cd_")

    def W(n, s):
        with open(os.path.join(base, n), "w", encoding="utf-8", newline="") as f:
            f.write(s)

    def R(n):
        with open(os.path.join(base, n), encoding="utf-8") as f:
            return f.read()

    try:
        vm.WATCH_BASE, vm.VERSION_DIR = base, vdir
        W("version.py", "核心 = 1\n")
        W("agent.py", "loop = 1\n")
        W("frontend.py", "ui = 1\n")
        vid, _ = vm.create_version("客制化前", "防护自检")
        W("version.py", "坏\n")                        # 改坏受保护
        os.remove(os.path.join(base, "agent.py"))      # 删掉受保护(bash 绕道形态)
        W("frontend.py", "ui = 2\n")                   # 可改文件: 不许被还原
        fixed = vm.check_protected(vid)
        checks.append(("custom:check_protected 改坏·删除都还原且可改文件不误伤",
                       sorted(fixed) == ["agent.py", "version.py"]
                       and R("version.py") == "核心 = 1\n"
                       and R("agent.py") == "loop = 1\n"
                       and R("frontend.py") == "ui = 2\n", str(fixed)))

        # sysprompt_extra: 真 AgentApp 透传到 loop 最末; 默认 None 零影响.
        # sessions/trace 落盘目录也指到临时区, 回归网不脏真家目录.
        from driver import AgentApp
        old_sdir, old_tdir = session_mod.SESSIONS_DIR, instr.TRACE_DIR
        session_mod.SESSIONS_DIR = tempfile.mkdtemp(prefix="at_v_cs_")
        instr.TRACE_DIR = tempfile.mkdtemp(prefix="at_v_ct_")
        try:
            app = AgentApp(FakeProvider([{"content": "ok"}]), cwd=base, quiet=True,
                           sysprompt_extra="【客制化模式】自检约束块")
            sp = app.loop.messages[0]
            checks.append(("custom:sysprompt_extra 追加在提示词最末",
                           sp.get("role") == "system"
                           and sp["content"].rstrip().endswith("自检约束块"),
                           repr(sp["content"][-40:])))
            app0 = AgentApp(FakeProvider([{"content": "ok"}]), cwd=base, quiet=True)
            checks.append(("custom:默认零影响",
                           "自检约束块" not in app0.loop.messages[0]["content"], ""))
            app.shutdown()
            app0.shutdown()
        finally:
            session_mod.SESSIONS_DIR, instr.TRACE_DIR = old_sdir, old_tdir

        # CLI 逃生口: list 打印现况
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = vm.main(["list"])
        out = buf.getvalue()
        checks.append(("custom:CLI list 打印版本清单",
                       rc == 0 and vid in out and "初始快照 3 文件" in out,
                       out[:90]))
        # rollback: 覆盖新改动 + 报回滚前快照; 不存在的版本=失败退出码
        W("frontend.py", "ui = 3\n")
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = vm.main(["rollback", vid])
        out = buf.getvalue()
        checks.append(("custom:CLI rollback 还原+自动存回滚前快照",
                       rc == 0 and R("frontend.py") == "ui = 1\n"
                       and "回滚前快照" in out, out[:120]))
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = vm.main(["rollback", "v9999"])
        checks.append(("custom:CLI rollback 坏版本号报错退出",
                       rc == 1 and "回滚失败" in buf.getvalue(), ""))
    finally:
        vm.WATCH_BASE, vm.VERSION_DIR = old_base, old_dir
        shutil.rmtree(base, ignore_errors=True)
        shutil.rmtree(vdir, ignore_errors=True)
    return checks


# ------ Runlab self-check (M7) ------
def runlab_selfcheck() -> list:
    """批跑器: 格数=任务×reps, 每格独立沙箱/trace, summary 字段齐, 单格崩不烧批."""
    import runlab as runlab_mod
    checks = []
    out = tempfile.mkdtemp(prefix="at_v_lab_")
    jobs = [
        {"id": "a", "prompt": "问一", "reps": 2, "sysprompt": "v", "tools": False,
         "knobs": {"temperature": 0.1}},
        {"id": "b", "prompt": "问二", "reps": 1, "sysprompt": "v", "tools": False},
    ]

    def provider_get(name):
        # 一问一答: FakeProvider 剧本按格重建
        return FakeProvider([{"content": "答"}])

    rows = runlab_mod.run_batch(jobs, provider_get, out, os.path.join(out, "sb"),
                                log=lambda *a: None)
    checks.append(("runlab:格数=任务×reps", len(rows) == 3,
                   "rows=%d" % len(rows)))
    checks.append(("runlab:summary逐行落盘",
                   os.path.isfile(os.path.join(out, "summary.jsonl"))
                   and sum(1 for _ in open(os.path.join(out, "summary.jsonl"),
                                           encoding="utf-8")) == 3, ""))
    r0 = rows[0]
    checks.append(("runlab:因变量字段齐",
                   all(k in r0 for k in ("iterations", "prompt_tokens",
                                         "completion_tokens", "wall_s", "final_head",
                                         "knob_record")), str(sorted(r0))))
    checks.append(("runlab:旋钮record从trace摘出",
                   r0["knob_record"].get("temperature", {}).get("applied") is True,
                   str(r0["knob_record"])))
    traces = sorted(f for f in os.listdir(out) if f.endswith(".trace.jsonl"))
    checks.append(("runlab:每格独立trace", len(traces) == 3, str(traces)))

    def boom_get(name):
        raise RuntimeError("provider 没了")
    rows2 = runlab_mod.run_batch([{"id": "x", "prompt": "p", "reps": 1,
                                   "sysprompt": "v", "tools": False}],
                                 boom_get, out, os.path.join(out, "sb2"),
                                 log=lambda *a: None)
    checks.append(("runlab:单格崩不烧批(记error)",
                   len(rows2) == 1 and rows2[0]["error"], str(rows2[0].get("error"))))
    shutil.rmtree(out, ignore_errors=True)
    return checks


# ------ M7 self-check (todo 续传 / auto-compact) ------
def m7_selfcheck() -> list:
    import json as _json
    checks = []
    sb = tempfile.mkdtemp(prefix="at_v_m7_")
    trace_path = os.path.join(sb, "trace.jsonl")
    todo_items = [{"content": "第一步", "status": "done"},
                  {"content": "第二步", "status": "in_progress"}]
    todo_call = {"content": "", "tool_calls": [
        {"id": "t1", "type": "function",
         "function": {"name": "todo",
                      "arguments": _json.dumps({"items": todo_items},
                                                ensure_ascii=False)}}]}
    steps = [todo_call, {"content": "清单已列: " + "甲" * 1200},
             {"content": "结论乙: " + "乙" * 1200},
             {"content": "摘要: 目标X; 待办Y."},
             {"content": "续答完成"}]
    bus = instr.EventBus("v_m7", [instr.jsonl_sink(trace_path)])
    sess = session_mod.Session("v_m7", os.path.join(sb, "s.jsonl"))
    fp = FakeProvider(steps)
    try:
        loop = agent.AgentLoop(fp, build_registry(), bus, sysprompt="verify",
                               cwd=sb, session=sess)
        loop.run_turn("列清单")            # 消耗 todo_call + final
        checks.append(("todo:落transcript", sess.todos() == todo_items,
                       str(sess.todos())))
        loop2 = agent.AgentLoop(fp, build_registry(), bus, sysprompt="verify",
                                cwd=sb, session=None, todos=todo_items)
        checks.append(("todo:构造参数恢复", loop2.ctx.todos == todo_items, ""))

        # auto-compact: 阈值只在第三轮前设 1 → 第三轮 run_turn 开工前自动压缩一次
        loop.run_turn("第二问")            # 消耗 结论乙
        loop.autocompact_tokens = 1
        loop.run_turn("第三问")            # 触发 auto_compact + 摘要 + 续答
        with open(trace_path, encoding="utf-8") as f:
            evs = [json.loads(ln) for ln in f if ln.strip()]
        autos = [e for e in evs if e["type"] == "auto_compact"]
        checks.append(("autocompact:超线自动压缩触发",
                       len(autos) == 1 and (autos[0]["data"].get("stats") or {}).get("after"),
                       str(len(autos))))
        checks.append(("autocompact:压缩后水位重置",
                       loop._last_prompt_tokens > 0 and loop.messages[0].get("role") == "system",
                       "last=%s msgs=%d" % (loop._last_prompt_tokens, len(loop.messages))))
    finally:
        shutil.rmtree(sb, ignore_errors=True)
    return checks


def key_slots_selfcheck() -> list:
    """多槽 key 库(双视图/增删提升/重名拒/旧形状归一) + 模型族推断(通道≠族)."""
    checks = []
    old_store = provider_mod.KEY_STORE
    d = tempfile.mkdtemp(prefix="at_v_keys_")
    try:
        provider_mod.KEY_STORE = os.path.join(d, "keys.json")
        # 旧接口落旧形状(单无名槽写回字符串) + 旧形状归一化读
        provider_mod.save_key("deepseek", "sk-a")
        with open(provider_mod.KEY_STORE, encoding="utf-8") as f:
            raw = json.load(f)
        with open(provider_mod.KEY_STORE, "w", encoding="utf-8") as f:
            json.dump({"glm": "sk-old", "bad": 123}, f)
        checks.append(("key槽:旧接口回字符串形状+坏值丢弃",
                       raw == {"deepseek": "sk-a"}
                       and provider_mod.load_key_slots() == {
                           "glm": [{"label": "", "key": "sk-old"}]}
                       and provider_mod.load_key_store() == {"glm": "sk-old"},
                       ""))
        # 加槽 + 重名/空名/空 key/双粘同一把拒 + 首槽视图不变
        provider_mod.add_slot("glm", "公司", "sk-com")
        provider_mod.add_slot("glm", "个人", "sk-me")
        rej = 0
        for label, key in (("", "sk-x"), ("公司", "sk-x"), ("X", ""), ("第三人", "sk-com")):
            try:
                provider_mod.add_slot("glm", label, key)
            except ValueError:
                rej += 1
        checks.append(("key槽:加槽+重名/空名/空key/双粘拒",
                       rej == 4 and len(provider_mod.load_key_slots()["glm"]) == 3
                       and provider_mod.load_key_store()["glm"] == "sk-old", ""))
        # 提升置顶 = 首槽视图(CLI/默认档视角)生效; 按名查槽; refresh 后 p.key 跟随
        provider_mod.promote_slot("glm", "个人")
        p_glm = provider_mod.Provider("glm", {"base_url": "http://x.invalid",
                                              "model": "m", "key_env": "AT_V_NOENV_KEY"})
        provider_mod.refresh_provider_key(p_glm)
        env_ok = False
        os.environ["AT_V_NOENV_KEY"] = "sk-env"
        try:
            provider_mod.refresh_provider_key(p_glm)
            env_ok = (p_glm.key == "sk-env" and not p_glm.key_from_store
                      and p_glm.key_slot == "")
        finally:
            os.environ.pop("AT_V_NOENV_KEY", None)
            provider_mod.refresh_provider_key(p_glm)     # 摘掉 env 再合成一次(防陈旧)
        checks.append(("key槽:提升置顶+按名查槽+refresh(env优先/首槽跟随)",
                       provider_mod.first_key("glm") == "sk-me"
                       and provider_mod.load_key_store()["glm"] == "sk-me"
                       and provider_mod.slot_key("glm", "公司") == "sk-com"
                       and p_glm.key == "sk-me" and p_glm.key_slot == "个人"
                       and env_ok, ""))
        # 掩码不泄明文 + 槽引用清单
        mk = provider_mod.mask_key("sk-abcdef1234567890")
        checks.append(("key槽:掩码不泄明文",
                       "cdef12" not in mk and mk.startswith("sk-abc")
                       and mk.endswith("7890")
                       and provider_mod.mask_key("short") == "•••••"
                       and provider_mod.mask_key("") == "", mk))
        for label in ("", "公司", "个人"):
            provider_mod.delete_slot("glm", label)
        checks.append(("key槽:删槽删空即删家", "glm" not in provider_mod.load_key_slots(), ""))
        # 族推断: 前缀/vendor 段/未识别/不误伤 (gemini 不落 MiniMax; openai 家值可归一)
        fam_ok = (provider_mod.model_family("deepseek-v3") == "DeepSeek"
                  and provider_mod.model_family("Qwen/Qwen2.5-7B-Instruct") == "Qwen"
                  and provider_mod.model_family("qwq-32b") == "Qwen"
                  and provider_mod.model_family("glm-4.6") == "GLM"
                  and provider_mod.model_family("kimi-k2") == "Kimi"
                  and provider_mod.model_family("gemini-1.5-pro") == "Gemini"
                  and provider_mod.model_family("OpenAI-compat") == "OpenAI"
                  and provider_mod.model_family("按模型定") == ""
                  and provider_mod.model_family("内测型号") == "")
        checks.append(("族推断:前缀/vendor段/未识别/家值归一", fam_ok, ""))
    finally:
        provider_mod.KEY_STORE = old_store
        shutil.rmtree(d, ignore_errors=True)
    return checks


def ask_user_selfcheck() -> list:
    """ask_user 工具: 参数校验 / 注入通道 / 跳过自填语义 / 无界面优雅降级 / 事件记账."""
    checks = []
    reg = build_registry()
    evs = []
    bus = instr.EventBus("v_ask", [evs.append])
    ctx0 = tools.ToolCtx(cwd=".", bus=bus, ask_user=lambda q, h, o: {"label": "A"})
    bad = [
        reg.dispatch("ask_user", json.dumps(
            {"options": [{"label": "A"}, {"label": "B"}]}), ctx0),      # 缺 question
        reg.dispatch("ask_user", json.dumps(
            {"question": "?", "options": [{"label": "A"}]}), ctx0),     # 只有 1 个
        reg.dispatch("ask_user", json.dumps(
            {"question": "?", "options": [{"label": "A"}] * 5}), ctx0),  # 5 个
        reg.dispatch("ask_user", json.dumps(
            {"question": "?", "options": [{"label": ""}, {"label": "B"}]}), ctx0),
    ]
    checks.append(("ask_user:参数校验(缺问/2~4/缺label)",
                   all(not r.ok for r in bad), ""))
    got = {}

    def fake(question, header, options):
        got.update({"q": question, "h": header, "opts": options})
        return {"label": "方案B"}

    ctx = tools.ToolCtx(cwd=".", bus=bus, ask_user=fake)
    r = reg.dispatch("ask_user", json.dumps({
        "question": "选哪个?", "header": "方案",
        "options": [{"label": "方案A", "description": "先省事"},
                    {"label": "方案B", "preview": "line1\nline2"}]}), ctx)
    asked = [e for e in evs if e["type"] == "ask_user"]
    answered = [e for e in evs if e["type"] == "ask_user_answered"]
    checks.append(("ask_user:正常路+ask/answered事件+延迟秒数",
                   r.ok and "方案B" in r.content and got["q"] == "选哪个?"
                   and got["opts"][1]["preview"] == "line1\nline2"
                   and len(asked) == 1 and len(answered) == 1
                   and answered[0]["data"]["label"] == "方案B"
                   and isinstance(answered[0]["data"]["seconds"], float), ""))
    ctx_s = tools.ToolCtx(cwd=".", bus=bus, ask_user=lambda q, h, o: {"skipped": True})
    r_s = reg.dispatch("ask_user", json.dumps(
        {"question": "?", "options": [{"label": "A"}, {"label": "B"}]}), ctx_s)
    ctx_c = tools.ToolCtx(cwd=".", bus=bus, ask_user=lambda q, h, o: {"custom": "都不对"})
    r_c = reg.dispatch("ask_user", json.dumps(
        {"question": "?", "options": [{"label": "A"}, {"label": "B"}]}), ctx_c)
    checks.append(("ask_user:跳过/自填语义",
                   r_s.ok and "跳过" in r_s.content and "自行拿主意" in r_s.content
                   and r_c.ok and "都不对" in r_c.content, ""))
    n_before = len(evs)
    ctx_none = tools.ToolCtx(cwd=".", bus=bus)      # REPL/批跑: 无选择通道
    r_n = reg.dispatch("ask_user", json.dumps(
        {"question": "?", "options": [{"label": "A"}, {"label": "B"}]}), ctx_none)
    checks.append(("ask_user:无界面优雅降级(不发事件)",
                   (not r_n.ok) and "文字" in r_n.content and len(evs) == n_before, ""))
    return checks


def platform_selfcheck() -> list:
    """platform 工具: 无桥优雅降级 / 参数校验 / 假桥分发与事件."""
    checks = []
    reg = build_registry()
    evs = []
    bus = instr.EventBus("v_plat", [evs.append])
    ctx_none = tools.ToolCtx(cwd=".", bus=bus)          # REPL/批跑: 无界面桥
    r_n = reg.dispatch("platform",
                       json.dumps({"action": "goto", "page": "memlib"}), ctx_none)
    checks.append(("platform:无界面优雅降级(不发事件)",
                   (not r_n.ok) and "图形界面" in r_n.content and not evs, ""))
    calls = []

    def fake(action, **kw):
        calls.append((action, kw))
        if action == "goto":
            return {"ok": True, "result": "已跳到「%s」页" % kw.get("page")}
        if kw.get("prompt") == "炸":
            return {"ok": False, "err": "生成失败: 打桩"}
        return {"ok": True, "result": "已生成流水线(4 节点 3 连线)已放进画布并跳到组装厂"}

    ctx = tools.ToolCtx(cwd=".", bus=bus, platform=fake)
    bad = [reg.dispatch("platform", json.dumps({"action": "goto", "page": "no_such"}), ctx),
           reg.dispatch("platform", json.dumps({"action": "gen_pipeline"}), ctx),
           reg.dispatch("platform", json.dumps({"action": "nope"}), ctx)]
    r1 = reg.dispatch("platform", json.dumps({"action": "goto", "page": "memlib"}), ctx)
    r2 = reg.dispatch("platform", json.dumps(
        {"action": "gen_pipeline", "prompt": "翻译再总结"}), ctx)
    r3 = reg.dispatch("platform", json.dumps(
        {"action": "gen_pipeline", "prompt": "炸"}), ctx)
    acts = [e["data"] for e in evs if e["type"] == "platform_action"]
    checks.append(("platform:参数校验+假桥分发+platform_action事件",
                   all(not r.ok for r in bad)
                   and r1.ok and "memlib" in r1.content
                   and r2.ok and "放进画布" in r2.content
                   and (not r3.ok) and "打桩" in r3.content
                   and [c[0] for c in calls] == ["goto", "gen_pipeline", "gen_pipeline"]
                   and [a["ok"] for a in acts] == [True, True, False], ""))
    return checks


def memory_merge_selfcheck() -> list:
    """记忆卡合并(merge_from/源卡删留 .bak) + 卡名近似判定 + digest near 提示."""
    import memory as mem
    import tools as tools_mod
    checks = []
    old = mem.MEM_DIR
    d = tempfile.mkdtemp(prefix="at_v_mg_")
    try:
        mem.MEM_DIR = d
        reg = build_registry()
        checks.append(("near:包含命中/同名不算/无关不报/单字不报",
                       mem.similar_title("用户称呼偏好", "用户称呼")
                       and not mem.similar_title("口味", "口味")
                       and not mem.similar_title("部署流程", "口味")
                       and not mem.similar_title("部", "部署"), ""))
        # 覆写轮转兜底: 文件被读句柄占着(Windows 共享模式)时也必须留底 —— 绝不裸覆写
        mem.write_card("锁卡", "原稿不可丢")
        with open(os.path.join(d, "锁卡.md"), encoding="utf-8") as _hold:
            mem.write_card("锁卡", "新稿")
        checks.append(("覆写留底:被占用时兜底拷贝(原件不丢)",
                       "新稿" in mem.read_card("锁卡")
                       and os.path.exists(os.path.join(d, "锁卡.md.bak"))
                       and "原稿不可丢" in open(os.path.join(d, "锁卡.md.bak"),
                                                encoding="utf-8").read(), ""))
        # 多 agent 并发(乐观版本检查, 内容 sha1): 陈旧基线/期望不存在都判撞车, 好版本照写
        mem.write_card("G卡", "v1")
        m1 = mem.card_version("G卡")
        t1, w1 = mem.write_card_guarded("G卡", "v2", expect_version=m1)
        t2, w2 = mem.write_card_guarded("G卡", "v3", expect_version=m1)   # 陈旧基线
        t3, w3 = mem.write_card_guarded("新卡X", "x", expect_version="")
        t4, w4 = mem.write_card_guarded("G卡", "v4", expect_version="")  # 期望不存在却存在
        checks.append(("并发:乐观版本检查(陈旧/期望不存在=撞车, 不盲盖)",
                       w1 == "" and t1 == "G卡" and w2 == "raced" and t3 == "新卡X"
                       and w4 == "raced" and mem.read_card("G卡") == "v2", ""))
        # 撤回覆盖: 旧版写回 + 被撤的新内容另存; 无 .bak 拒
        mem.write_card("撤卡", "旧稿")
        mem.write_card("撤卡", "新稿")
        ok_rv, msg_rv = mem.revert_overwrite("撤卡")
        mem.write_card("无底卡", "独稿")
        ok_nb, msg_nb = mem.revert_overwrite("无底卡")
        checks.append(("撤回覆盖:旧版写回+新内容另存/无.bak拒",
                       ok_rv and mem.read_card("撤卡") == "旧稿"
                       and mem.card_exists("撤卡（更新）")
                       and "新稿" in mem.read_card("撤卡（更新）")
                       and (not ok_nb) and "留底" in msg_nb, msg_rv))
        # 并发撞车(确定性): "用户思考/确认"期间另一窗口改了卡 → 工具拒绝覆盖
        evs3 = []
        bus3 = instr.EventBus("v_mg3", [evs3.append])
        mem.write_card("争卡", "原版")

        def racy(question, header, options):
            mem.write_card("争卡", "别人抢改的")     # 模拟另一个窗口在确认期间动手
            return {"label": "覆盖更新"}

        ctx3 = tools_mod.ToolCtx(cwd=d, bus=bus3, ask_user=racy)
        r3 = reg.dispatch("memory_write", json.dumps(
            {"title": "争卡", "content": "我的新稿"}, ensure_ascii=False), ctx3)
        checks.append(("并发:确认期间被别窗改过→拒绝覆盖(乐观锁)",
                       (not r3.ok) and "被别处改过" in r3.content
                       and mem.read_card("争卡") == "别人抢改的"
                       and not [e for e in evs3 if e["type"] == "memory_write"], ""))
        # 读卡确认(M13.6): 拒绝=不读不标已读; 同意=读+memory_read 事件
        evr = []
        busr = instr.EventBus("v_mgr", [evr.append])
        mem.write_card("读数卡", "卡里的内容")
        ctx_r_no = tools_mod.ToolCtx(cwd=d, bus=busr,
                                     ask_user=lambda q, h, o: {"label": "不读"})
        r_no = reg.dispatch("memory", json.dumps(
            {"action": "read", "title": "读数卡"}, ensure_ascii=False), ctx_r_no)
        ctx_r_yes = tools_mod.ToolCtx(cwd=d, bus=busr,
                                      ask_user=lambda q, h, o: {"label": "读取注入"})
        r_yes = reg.dispatch("memory", json.dumps(
            {"action": "read", "title": "读数卡"}, ensure_ascii=False), ctx_r_yes)
        marks = [e["data"]["title"] for e in evr if e["type"] == "memory_read"]
        checks.append(("读卡确认:拒绝=不读不标已读/同意=读+memory_read",
                       r_no.ok and "没让读" in r_no.content
                       and "卡里的内容" not in r_no.content
                       and r_yes.ok and "卡里的内容" in r_yes.content
                       and marks == ["读数卡"], ""))
        # 设置策略: keep=不覆盖(不问直接另存); auto=直接覆盖(不问)
        called = []
        mem.write_card("策卡", "原件")
        ctx_k = tools_mod.ToolCtx(
            cwd=d, memory_overwrite="keep",
            ask_user=lambda q, h, o: called.append(1) or {"label": "覆盖更新"})
        r_k = reg.dispatch("memory_write", json.dumps(
            {"title": "策卡", "content": "新文"}, ensure_ascii=False), ctx_k)
        keep_card = mem.read_card("策卡")            # 快照: auto 写完再断言就看不到"原件"了
        keep_new = mem.read_card("策卡（更新）")
        ctx_a = tools_mod.ToolCtx(
            cwd=d, memory_overwrite="auto",
            ask_user=lambda q, h, o: called.append(1) or {"label": "取消"})
        r_a = reg.dispatch("memory_write", json.dumps(
            {"title": "策卡", "content": "自动覆盖稿"}, ensure_ascii=False), ctx_a)
        auto_card = mem.read_card("策卡")
        checks.append(("覆盖策略:keep=不问另存/auto=不问直覆",
                       r_k.ok and keep_card == "原件" and keep_new == "新文"
                       and r_a.ok and auto_card == "自动覆盖稿" and not called, ""))
        # 合并路: 甲/乙(留档区) + 丙(遗忘区) + 不存在的卡 → 一次 memory_write 并三张
        mem.write_card("甲", "甲内容")
        mem.write_card("乙", "乙内容")
        mem.write_card("丙", "丙内容", zone="forget")
        evs = []
        bus = instr.EventBus("v_mg", [evs.append])
        ctx = tools_mod.ToolCtx(cwd=d, bus=bus)
        r = reg.dispatch("memory_write", json.dumps(
            {"title": "合并卡", "content": "甲乙丙合并后的全文",
             "merge_from": ["甲", "乙", "丙", "不存在的卡"]}, ensure_ascii=False), ctx)
        import glob as _g
        bak_ok = True
        for p in (os.path.join(d, "甲.md.bak"), os.path.join(d, "乙.md.bak"),
                  os.path.join(d, "forget", "丙.md.bak")):
            try:
                with open(p, encoding="utf-8") as f:
                    bak_ok = bak_ok and bool(f.read().strip())
            except OSError:
                bak_ok = False
        marks = [e["data"] for e in evs if e["type"] == "memory_write"]
        checks.append(("merge:并三张(含遗忘区)+源卡删留.bak+事件+如实报缺",
                       r.ok and "甲乙丙合并后的全文" in mem.read_card("合并卡")
                       and not mem.card_exists("甲") and not mem.card_exists("乙")
                       and not mem.card_exists("丙") and bak_ok
                       and marks and marks[0].get("merged_from") == ["甲", "乙", "丙"]
                       and "已合并 3 张" in r.content
                       and "不存在的卡" in r.content, ""))
        # 源=目标(自己并自己): 剔除, 不报合并
        evs2 = []
        bus2 = instr.EventBus("v_mg2", [evs2.append])
        ctx2 = tools_mod.ToolCtx(cwd=d, bus=bus2)
        r2 = reg.dispatch("memory_write", json.dumps(
            {"title": "合并卡", "content": "改写", "merge_from": ["合并卡"]},
            ensure_ascii=False), ctx2)
        w2 = [e["data"] for e in evs2 if e["type"] == "memory_write"]
        checks.append(("merge:自并自己剔除+不报合并",
                       r2.ok and "已合并" not in r2.content
                       and w2 and not w2[0].get("merged_from"), ""))
        # digest near: 预置「口味」, 轮末整理出「口味偏好」→ memory_write 事件带 near
        evs4 = []
        bus4 = instr.EventBus("v_mg4", [evs4.append])
        fp4 = FakeProvider([{"content": "回复正文"},
                            {"content": "【记忆】口味偏好\n现在吃得清淡\n【/记忆】"}])
        loop4 = agent.AgentLoop(fp4, build_registry(), bus4, sysprompt="v", cwd=d,
                                auto_memory=True)
        mem.write_card("口味", "吃辣, 不吃香菜")
        loop4.run_turn("顺便说下, 我现在口味变清淡了")
        w4 = [e["data"] for e in evs4 if e["type"] == "memory_write"]
        checks.append(("digest-near:近似卡名提示(零额外 LLM 调用)",
                       len(w4) == 1 and w4[0].get("near") == ["口味"]
                       and w4[0].get("overwritten") is False
                       and "清淡" in mem.read_card("口味偏好"), ""))
        # digest 路 × 设置策略 keep: 同名块也不覆盖, 另存 + 事件 kept
        evs7 = []
        bus7 = instr.EventBus("v_mg7", [evs7.append])
        fp7 = FakeProvider([{"content": "回复"},
                            {"content": "【记忆】旧口味卡\n更细的口味描述\n【/记忆】"}])
        mem.write_card("旧口味卡", "老描述")
        loop7 = agent.AgentLoop(fp7, build_registry(), bus7, sysprompt="v", cwd=d,
                                auto_memory=True, memory_overwrite="keep")
        loop7.run_turn("细化一下我的口味")
        w7 = [e["data"] for e in evs7 if e["type"] == "memory_write"]
        checks.append(("覆盖策略:digest keep=同名块另存(事件kept)",
                       mem.read_card("旧口味卡") == "老描述"      # 原卡未动
                       and len(w7) == 1 and w7[0].get("kept") is True
                       and w7[0].get("kept_from") == "旧口味卡"
                       and "更细的口味描述" in mem.read_card(w7[0]["title"]), ""))
    finally:
        mem.MEM_DIR = old
        shutil.rmtree(d, ignore_errors=True)
    return checks


# ------ spawn/分身 self-check (M14) ------
def spawn_selfcheck() -> list:
    """分身: 工具层校验/深度守卫/模型门控(开关允许才可点名, 混家并行, 候选回喂)/
    单分身全流程/双分身并行(原序回填+真并行墙钟)/中断联动/计费并账/水位不染/
    MCP 并发/共享权限门串行弹框."""
    checks = []
    old_sp = agent.build_sub_sysprompt
    agent.build_sub_sysprompt = lambda cwd, registry=None, provider="", model="", agent_md=None: _SUB_SP

    def _is_child(payload):
        return any(m.get("role") == "system" and _SUB_SP in (m.get("content") or "")
                   for m in payload["messages"])

    def _has_tool(payload):
        return any(m.get("role") == "tool" for m in payload["messages"])

    def _task(payload):
        for m in payload["messages"]:
            if m.get("role") == "user":
                return m.get("content") or ""
        return ""

    def _init(payload):
        return not _is_child(payload) and not _has_tool(payload)

    def _fin(payload):
        return not _is_child(payload) and _has_tool(payload)

    def tc(mid, args):
        return {"id": mid, "type": "function",
                "function": {"name": "spawn", "arguments": json.dumps(args)}}

    def spawn_msg(mid, args):
        return {"content": "", "tool_calls": [tc(mid, args)]}

    d = tempfile.mkdtemp(prefix="at_v_sp_")
    try:
        reg = build_registry()

        # ① 工具层: 未启用降级 / 缺 prompt / label 清洗≤16 透传
        r0 = reg.dispatch("spawn", json.dumps({"prompt": "x"}), tools.ToolCtx(cwd=d))
        seen = []
        ctx_ok = tools.ToolCtx(cwd=d, spawn=lambda p, l, m: (
            seen.append((p, l, m)), tools.ToolRet(True, "ok"))[1])
        r1 = reg.dispatch("spawn", json.dumps({}), ctx_ok)
        r2 = reg.dispatch("spawn", json.dumps(
            {"prompt": "干活", "label": " 甲 乙 丙 丁 戊 己 庚 辛 壬 癸 "}), ctx_ok)
        lbl = seen[0][1] if seen else ""
        checks.append(("spawn:未启用降级/缺prompt拒/label清洗≤16透传",
                       (not r0.ok) and "未启用" in r0.content
                       and (not r1.ok) and "缺 prompt" in r1.content
                       and r2.ok and len(seen) == 1 and len(lbl) == 16
                       and lbl.startswith("甲 乙 丙") and "\n" not in lbl
                       and seen[0][0] == "干活", ""))

        # ② 深度守卫(子不能再派) + 无解析器环境给 model 的降级
        lp = agent.AgentLoop(RuleProvider([]), reg, instr.EventBus("v_sp_g", []),
                             sysprompt="verify", cwd=d)
        lp.ctx.sub = True
        rd = lp._spawn_one("活儿")
        lp.ctx.sub = False
        rm = lp._spawn_one("活儿", "", "glm/glm-5.2")
        checks.append(("spawn:深度守卫+无解析器给model明确报错",
                       (not rd.ok) and "不能再派分身" in rd.content
                       and (not rm.ok) and "本环境不支持指定分身模型" in rm.content, ""))

        # ③ 视图排除: 子 registry 没有 spawn(工具清单/schemas 同源干净, 不止 dispatch 拦)
        v8 = reg.view_of(exclude=("spawn",))
        r8 = v8.dispatch("spawn", "{}", tools.ToolCtx(cwd=d))
        checks.append(("spawn:子视图排掉spawn(schemas/清单同源干净)",
                       "spawn" not in v8.tools and len(v8.tools) == len(reg.tools) - 1
                       and (not r8.ok) and "unknown tool" in r8.content, ""))

        # ④ 子模型门控与解析: 开关允许才可点名换家 / 未开点名被拒并指路设置 /
        #    不点名跟父 / 允许但清单没有=回喂候选
        p_other = RuleProvider([(_is_child, {"content": "换家答案"})],
                               name="other", model="other-9")

        def resolver(spec):
            return p_other if spec == "other/other-9" else None

        def run_pair(spawn_args, allow=None):
            p_root = RuleProvider([(_is_child, {"content": "同家答案"}),
                                   (_init, spawn_msg("spx", spawn_args)),
                                   (_fin, {"content": "父收尾"})])
            evs = []
            lpx = agent.AgentLoop(p_root, reg, instr.EventBus("v_sp_m", [evs.append]),
                                  sysprompt="verify", cwd=d, sub_provider_fn=resolver,
                                  sub_allow_other=allow,
                                  sub_models=lambda: ["other/other-9", "rule/rule-model"])
            lpx.run_turn("干活")
            cps = {e["data"]["provider"] for e in evs
                   if e["type"] == "llm_request" and e["data"].get("sub")}
            tm = [m for m in lpx.messages if m.get("role") == "tool"]
            return cps, (tm[0]["content"] if tm else "")

        cp_a, ct_a = run_pair({"prompt": "查一下", "model": "other/other-9"}, allow=True)
        cp_b, ct_b = run_pair({"prompt": "查一下", "model": "other/other-9"})   # 开关未开
        cp_c, ct_c = run_pair({"prompt": "查一下"})                             # 不点名
        cp_d, ct_d = run_pair({"prompt": "查一下", "model": "ghost/x"}, allow=True)
        checks.append(("spawn:开关允许才可点名换家/未开点名被拒并指路/不点名跟父",
                       cp_a == {"other"} and "模型=other/other-9" in ct_a
                       and not cp_b and "未开" in ct_b and "设置" in ct_b
                       and cp_c == {"rule"} and "模型=rule/rule-model" in ct_c, ""))
        checks.append(("spawn:允许但清单没有=回喂候选清单自纠",
                       not cp_d and "当前可用的: other/other-9" in ct_d, ""))

        # ④b 混家并行: 一条消息里两个分身各点名不同家 → 各自换家(用户点名的能力)
        p_mix = RuleProvider([
            (_is_child, {"content": "同家答案"}),
            (_init, {"content": "", "tool_calls": [
                tc("x1", {"prompt": "任务X", "model": "other/other-9"}),
                tc("x2", {"prompt": "任务Y", "model": "mix/mix-1"})]}),
            (_fin, {"content": "混家汇总"}),
        ], name="mix-root", model="mix-root-1")
        p_other2 = RuleProvider([(_is_child, {"content": "乙家答案"})],
                                name="mix", model="mix-1")

        def resolver2(spec):
            return {"other/other-9": p_other, "mix/mix-1": p_other2}.get(spec)

        evs4b = []
        lp4b = agent.AgentLoop(p_mix, reg, instr.EventBus("v_sp_mix", [evs4b.append]),
                               sysprompt="verify", cwd=d, sub_provider_fn=resolver2,
                               sub_allow_other=True)
        s4b = lp4b.run_turn("两个分身各换一家")
        sub_provs = {e["data"]["provider"] for e in evs4b
                     if e["type"] == "llm_request" and e["data"].get("sub")}
        tm4b = [m["content"] for m in lp4b.messages if m.get("role") == "tool"]
        checks.append(("spawn:一条消息混家并行(两分身各点名一家, 结论各自回)",
                       s4b.final_text == "混家汇总" and sub_provs == {"other", "mix"}
                       and len(tm4b) == 2 and "换家答案" in tm4b[0]
                       and "乙家答案" in tm4b[1], str(sub_provs)))

        # ⑤ 单分身全流程(真 read + jsonl 落盘): 结论回传/配对/打标/sub非_前缀/并账
        with open(os.path.join(d, "a.txt"), "w", encoding="utf-8") as f:
            f.write("l1\nl2\nl3\n")
        tp = os.path.join(d, "one.jsonl")
        fp4 = FakeProvider([
            spawn_msg("sp1", {"prompt": "读 a.txt 数行数并报数字", "label": "数行"}),
            {"content": "", "tool_calls": [{"id": "r1", "type": "function",
                "function": {"name": "read", "arguments": "{\"path\": \"a.txt\"}"}}]},
            {"content": "a.txt 共 3 行"},
            {"content": "分身回报: 3 行"},
        ], count_sends=True)
        lp4 = agent.AgentLoop(fp4, build_registry(),
                              instr.EventBus("v_sp_single", [instr.jsonl_sink(tp)]),
                              sysprompt="verify", cwd=d)
        s4 = lp4.run_turn("数一下行数")
        raw4 = open(tp, encoding="utf-8").read()
        evs4 = [json.loads(x) for x in raw4.splitlines() if x.strip()]
        subs4 = [e for e in evs4 if (e.get("data") or {}).get("sub")]
        creq4 = [e for e in subs4 if e["type"] == "llm_request"]
        ctools4 = [t["function"]["name"] for t in
                   ((creq4[0]["data"].get("payload") or {}).get("tools") or [])] if creq4 else []
        tm4 = [m for m in lp4.messages if m.get("role") == "tool"]
        paired4 = {m.get("tool_call_id") for m in tm4}
        ids4 = [c.get("id") for m in lp4.messages if m.get("role") == "assistant"
                for c in (m.get("tool_calls") or [])]
        checks.append(("spawn:单分身全流程(真read/结论回传/配对/打标/sub非_前缀/子清单无spawn)",
                       s4.final_text == "分身回报: 3 行"
                       and tm4 and "—— 分身结论 ——" in tm4[0]["content"]
                       and "a.txt 共 3 行" in tm4[0]["content"]
                       and ids4 and all(i in paired4 for i in ids4)
                       and subs4 and all(e["data"].get("sub") == "s1" for e in subs4)
                       and '"sub"' in raw4 and '"_sub"' not in raw4
                       and ctools4 and "spawn" not in ctools4
                       and s4.usage_total["total_tokens"] == 18 * fp4.sends, ""))

        # ⑥ 双分身并行: 原序回填/父面事件序/真并行墙钟/账单并轮
        def _kid(name, ans):
            return ((lambda p: _is_child(p) and name in _task(p)),
                    {"content": ans, "_sleep": 0.6})

        p5 = RuleProvider([
            _kid("任务A", "答案甲"), _kid("任务B", "答案乙"),
            (_init, {"content": "", "tool_calls": [
                tc("a1", {"prompt": "任务A", "label": "甲"}),
                tc("b1", {"prompt": "任务B", "label": "乙"})]}),
            (_fin, {"content": "汇总完毕"}),
        ])
        evs5 = []
        lp5 = agent.AgentLoop(p5, build_registry(),
                              instr.EventBus("v_sp_par", [evs5.append]),
                              sysprompt="verify", cwd=d)
        t0 = time.time()
        s5 = lp5.run_turn("并行两个分身")
        wall5 = time.time() - t0
        tmsgs5 = [m for m in lp5.messages if m.get("role") == "tool"]
        tc5 = [e["data"]["call_id"] for e in evs5
               if e["type"] == "tool_call" and not e["data"].get("sub")]
        tr5 = [e["data"]["call_id"] for e in evs5
               if e["type"] == "tool_result" and not e["data"].get("sub")]
        sids5 = {e["data"].get("sub") for e in evs5 if e["data"].get("sub")}
        checks.append(("spawn:双分身并行(原序回填/父面事件序/真并行墙钟)",
                       s5.final_text == "汇总完毕"
                       and [m["tool_call_id"] for m in tmsgs5] == ["a1", "b1"]
                       and "答案甲" in tmsgs5[0]["content"]
                       and "答案乙" in tmsgs5[1]["content"]
                       and tc5 == ["a1", "b1"] and tr5 == ["a1", "b1"]
                       and sids5 == {"s1", "s2"} and wall5 < 1.0,
                       "wall=%.2f" % wall5))
        checks.append(("spawn:分身消耗并入父轮账单",
                       s5.usage_total["total_tokens"] == 18 * p5.sends and p5.sends == 4,
                       "usage=%s sends=%d" % (s5.usage_total, p5.sends)))

        # ⑦ 中断联动: 父 flag → 子收工; 未回如实; 全部 call 有配对
        p6 = RuleProvider([
            (_is_child, {"content": "慢答案", "_sleep": 1.2}),
            (_init, spawn_msg("z1", {"prompt": "慢活", "label": "慢"})),
        ])
        lp6 = agent.AgentLoop(p6, build_registry(),
                              instr.EventBus("v_sp_abort", []), sysprompt="verify", cwd=d)
        timer = threading.Timer(0.3, lp6.abort.set)
        timer.daemon = True
        timer.start()
        t0 = time.time()
        s6 = lp6.run_turn("派个慢分身")
        wall6 = time.time() - t0
        tm6 = [m["content"] for m in lp6.messages if m.get("role") == "tool"]
        paired6 = {m.get("tool_call_id") for m in lp6.messages if m.get("role") == "tool"}
        ids6 = [c.get("id") for m in lp6.messages if m.get("role") == "assistant"
                for c in (m.get("tool_calls") or [])]
        checks.append(("spawn:中断联动(子收工/全配对/未回如实)",
                       s6.aborted and wall6 < 2.0
                       and ids6 and all(i in paired6 for i in ids6)
                       and tm6 and ("中断" in tm6[0] or "未回" in tm6[0]),
                       "wall=%.2f c=%r" % (wall6, tm6[:1])))

        # ⑧ 水位不被分身污染(手工 trace: 子响应 999/777 不能盖过父的 50)
        import usage as usage_mod
        wl = os.path.join(d, "wl.jsonl")
        with open(wl, "w", encoding="utf-8") as f:
            f.write(json.dumps({"type": "llm_response",
                                "data": {"usage": {"prompt_tokens": 50}}}) + "\n")
            f.write(json.dumps({"type": "llm_response",
                                "data": {"sub": "s1",
                                         "usage": {"prompt_tokens": 999}}}) + "\n")
            f.write(json.dumps({"type": "llm_response",
                                "data": {"sub": "s2",
                                         "usage": {"prompt_tokens": 777}}}) + "\n")
        checks.append(("spawn:水位不被分身污染(context_level 只认父)",
                       usage_mod.context_level(wl) == 50, ""))

        # ⑨ MCP 2 路并发: 各自 id 配对(并发落同一 stdio 管道的实证) + 收尾退出
        reg9 = build_registry()
        mcp9 = mcpclient.boot_mcp(reg9, os.path.join(REQ, "mcp_fake.json"))
        out9 = {}

        def _call9(tag):
            out9[tag] = reg9.dispatch("mcp__fake__echo", json.dumps({"text": tag}),
                                      tools.ToolCtx(cwd=d))

        ths = [threading.Thread(target=_call9, args=(t,)) for t in ("甲", "乙")]
        for th in ths:
            th.start()
        for th in ths:
            th.join(15)
        ok9 = all(k in out9 and out9[k].ok and ("echo:mcp-ok:" + k) in out9[k].content
                  for k in ("甲", "乙"))
        for c in mcp9:
            c.shutdown()
        exited = bool(mcp9) and all(c.proc is not None and c.proc.poll() is not None
                                    for c in mcp9)
        checks.append(("spawn:MCP 2路并发各自配对+收尾退出", ok9 and exited,
                       str({k: v.content[:30] for k, v in out9.items()})))

        # ⑩ 共享权限门并行弹框: 两条同时过门 → 串行问人, 答案各回各家(串答案经典 bug)
        asked = []

        def ask_fn(tool, args):
            a = ["allow", "deny"][len(asked) % 2]
            asked.append((tool.get("name"), args.get("path"), a))
            time.sleep(0.05)
            return a

        perms10 = perms_mod.Perms(ask_fn=ask_fn)
        wcall = {"content": "", "tool_calls": [{"id": "w1", "type": "function",
                 "function": {"name": "write", "arguments": json.dumps(
                     {"path": "out.txt", "content": "数据"})}}]}
        kid_first = lambda p: _is_child(p) and not _has_tool(p)
        kid_refused = lambda p: (_is_child(p) and _has_tool(p)
                                 and "权限拒绝" in (p["messages"][-1].get("content") or ""))
        kid_allowed = lambda p: (_is_child(p) and _has_tool(p)
                                 and "权限拒绝" not in (p["messages"][-1].get("content") or ""))
        lp10 = agent.AgentLoop(
            RuleProvider([
                (kid_first, wcall), (kid_refused, {"content": "我被拒了"}),
                (kid_allowed, {"content": "我写成了"}),
                (_init, {"content": "", "tool_calls": [
                    tc("m1", {"prompt": "写A"}), tc("m2", {"prompt": "写B"})]}),
                (_fin, {"content": "父收尾"}),
            ]),
            build_registry(), instr.EventBus("v_sp_perm", []), sysprompt="verify",
            cwd=d, perms=perms10)
        lp10.run_turn("两个分身同时写")
        tm10 = [m["content"] for m in lp10.messages if m.get("role") == "tool"]
        conc10 = "".join(tm10)
        checks.append(("spawn:共享权限门并行弹框(串行问人/答案各回各家)",
                       len(asked) == 2 and all(a[0] == "write" for a in asked)
                       and sorted(a[2] for a in asked) == ["allow", "deny"]
                       and "我被拒了" in conc10 and "我写成了" in conc10
                       and os.path.exists(os.path.join(d, "out.txt")), str(asked)))
    finally:
        agent.build_sub_sysprompt = old_sp
        shutil.rmtree(d, ignore_errors=True)
    return checks


# ------ 视觉层 self-check (M15) ------
PNG_1PX = ("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8"
           "z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg==")


def vision_selfcheck() -> list:
    """视觉: 媒体池落盘去重 / 发送视图两形态 / 缺失与体积闸降级 / trace 脱敏 /
    画图三路(打桩 HTTP) + image_gen 事件红线(key 不进)."""
    import vision as vm
    checks = []
    d = tempfile.mkdtemp(prefix="at_v_vis_")
    old_media = os.environ.get("AT_MEDIA_DIR")
    os.environ["AT_MEDIA_DIR"] = d
    try:
        # ① 媒体池: 落盘/去重/扩展名/坏 b64
        r1 = instr.save_media(PNG_1PX, "image/png")
        r2 = instr.save_media(PNG_1PX, "image/png")
        checks.append(("vision:媒体池落盘+sha1去重+扩展名+坏b64拒",
                       bool(r1 and r2) and r1["sha1"] == r2["sha1"]
                       and r1["path"].endswith(".png") and os.path.isfile(r1["path"])
                       and instr.save_media("!!!", "image/png") is None, ""))
        # ② 发送视图: 视觉档块后注入 user 图消息 / 非视觉注记 / 原列表不动
        msgs = [{"role": "user", "content": "go"},
                {"role": "assistant", "content": "",
                 "tool_calls": [{"id": "t1", "type": "function",
                                 "function": {"name": "x", "arguments": "{}"}}]},
                {"role": "tool", "tool_call_id": "t1", "content": "图来了",
                 "_images": [r1]}]
        va = vm.api_messages(msgs, True)
        vb = vm.api_messages(msgs, False)
        checks.append(("vision:发送视图(视觉档注入user图消息/非视觉注记/原列表不动)",
                       va[-1]["role"] == "user"
                       and [p["type"] for p in va[-1]["content"]] == ["text", "image_url"]
                       and va[2]["content"] == "图来了"
                       and "_images" not in va[2] and "_images" not in vb[2]
                       and "不支持看图" in vb[2]["content"]
                       and "_images" in msgs[2], ""))
        # ③ 图缺失静默降级 + 超体积闸(注记不附)
        ghost = dict(r1, path=os.path.join(d, "ghost.png"))
        big = dict(r1, path=os.path.join(d, "big.png"))
        with open(big["path"], "wb") as f:
            f.write(b"\x89PNG\r\n\x1a\n" + b"0" * vm.IMG_CAP_B64)     # 超闸
        vg = vm.api_messages([{"role": "user", "content": "x"},
                              {"role": "tool", "tool_call_id": "t", "content": "y",
                               "_images": [ghost]}], True)
        vbig = vm.api_messages([{"role": "user", "content": "x"},
                                {"role": "tool", "tool_call_id": "t", "content": "y",
                                 "_images": [big]}], True)
        no_uri = lambda v: not any(           # 没附"图"(注记文本消息不算附图)
            isinstance(m.get("content"), list)
            and any(isinstance(p, dict) and p.get("type") == "image_url"
                    for p in m["content"]) for m in v)
        noted = lambda v: any(isinstance(m.get("content"), list)
                              and "上限" in m["content"][0]["text"] for m in v)
        checks.append(("vision:图缺失静默降级+超体积闸(注记不附)",
                       no_uri(vg) and no_uri(vbig) and noted(vg) and noted(vbig), ""))
        # ④ trace 脱敏: 副本无 b64 且 media 占位 / 原件仍真 / refs 对得上
        payload = {"model": "m", "messages": vm.api_messages(msgs, True)}
        scp, refs = vm.scrub_images(payload)
        dump_sc = json.dumps(scp, ensure_ascii=False)
        dump_or = json.dumps(payload, ensure_ascii=False)
        checks.append(("vision:trace脱敏(副本无b64+media占位/原件真/refs对齐)",
                       "base64" not in dump_sc and "media:" in dump_sc
                       and "base64" in dump_or and refs
                       and refs[0]["sha1"] == r1["sha1"], ""))
        # ⑤ 画图三路(打桩 HTTP) + 事件红线(key 绝不进事件)
        calls = {}
        def post_stub(url, key, body, timeout=180):
            calls.update(url=url, key=key, body=body)
            if body.get("prompt") == "boom":
                return False, "HTTP 400: bad"
            if body.get("prompt") == "viaurl":
                return True, {"data": [{"url": "http://x.invalid/a.png"}]}
            return True, {"data": [{"b64_json": PNG_1PX}]}
        old_post, old_fetch = vm.post_generation, vm.fetch_url
        vm.post_generation = post_stub
        vm.fetch_url = lambda u, timeout=180: (True, base64.b64decode(PNG_1PX))
        try:
            target = {"base_url": "https://x.invalid/api", "key": "sk-SECRET-NOLEAK",
                      "model": "cogview-x"}

            def run_gen(args, resolver):
                fp = FakeProvider([
                    {"content": "", "tool_calls": [{"id": "g1", "type": "function",
                        "function": {"name": "image_gen",
                                     "arguments": json.dumps(args)}}]},
                    {"content": "画好了"}])
                evs = []
                loop = agent.AgentLoop(fp, build_registry(),
                                       instr.EventBus("v_ig", [evs.append]),
                                       sysprompt="v", cwd=d)
                loop.set_image_gen(resolver)
                loop.run_turn("画图")
                tm = [m for m in loop.messages if m.get("role") == "tool"]
                ev = [e["data"] for e in evs if e["type"] == "image_gen"]
                return tm, ev, json.dumps(evs, ensure_ascii=False)

            tm1, ev1, dump1 = run_gen({"prompt": "一只猫"}, lambda s: target)
            tm2, ev2, _ = run_gen({"prompt": "viaurl"}, lambda s: target)
            tm3, ev3, _ = run_gen({"prompt": "boom"}, lambda s: target)
            tm4, ev4, _ = run_gen({"prompt": "x"}, None)
            checks.append(("vision:image_gen三路(b64/url下载/失败回喂)+无解析器指路",
                           tm1 and tm1[0].get("_images") and ev1 and ev1[0]["ok"]
                           and calls["url"].endswith("/images/generations")
                           and tm2 and tm2[0].get("_images")
                           and tm3 and "失败" in tm3[0]["content"]
                           and ev3 and ev3[0]["ok"] is False
                           and tm4 and "没配画图模型" in tm4[0]["content"]
                           and not ev4, ""))
            checks.append(("vision:image_gen 事件红线(key 绝不进事件/带图元数据)",
                           "SECRET" not in dump1 and "key" not in ev1[0]
                           and ev1[0]["images"] and ev1[0]["images"][0]["sha1"]
                           == r1["sha1"]
                           and ev1[0]["model"] == "cogview-x", ""))
        finally:
            vm.post_generation, vm.fetch_url = old_post, old_fetch
    finally:
        if old_media is None:
            os.environ.pop("AT_MEDIA_DIR", None)
        else:
            os.environ["AT_MEDIA_DIR"] = old_media
        shutil.rmtree(d, ignore_errors=True)
    return checks


# ------ 存储守卫 / key 探测 self-check (M15) ------
def secret_guard_selfcheck() -> list:
    """存 api 的地方 agent 不许碰(read/grep/write/edit 硬拒 + bash 文本扫描);
    发送前 key 探测器(宁可多问, 中文/纯数字不误报)."""
    checks = []
    home = os.path.expanduser("~")
    ctx = tools.ToolCtx(cwd=BASE)
    store_paths = [os.path.join(home, ".agent-term", n)
                   for n in ("keys.json", "models.json", "settings.json")]
    store_paths.append(os.path.join(home, "providers.json"))
    reads = [tools.run_read({"path": p}, ctx) for p in store_paths]
    writes = [tools.run_write({"path": p, "content": "x"}, ctx)
              for p in (store_paths[0],)]
    edits = [tools.run_edit({"path": store_paths[0],
                             "old_string": "a", "new_string": "b"}, ctx)]
    checks.append(("guard:read/write/edit 拒 .agent-term 树与 providers.json",
                   all(not r.ok and "不许读" in r.content for r in reads)
                   and all(not w.ok and "不许写" in w.content for w in writes)
                   and all(not e.ok and "不许改" in e.content for e in edits), ""))
    g = tools.run_grep({"pattern": "sk-", "path": os.path.join(home, ".agent-term")}, ctx)
    b1 = tools.run_bash({"command": "cat ~/.agent-term/keys.json"}, ctx)
    b2 = tools.run_bash({"command": "echo ok_guard"}, ctx)
    checks.append(("guard:grep 存储目录拒 + bash 文本扫描(硬拒/正常命令放行)",
                   (not g.ok) and (not b1.ok) and b2.ok
                   and "ok_guard" in b2.content, ""))
    import provider as pm2
    hit = pm2.looks_like_key("我的 sk-d911bf73946f483f9f3928342f74a54a 记一下")
    checks.append(("guard:发送前 key 探测(sk-/裸hex/智谱形命中; 中文纯数字路径不误报)",
                   len(hit) == 1 and hit[0].startswith("sk-")
                   and pm2.looks_like_key("这是 key: a1b2c3d4e5f6a7b8c9d0e1f2a3b4c5d6")
                   and pm2.looks_like_key("95416b5f8c7d4e0f9a1b.3F9aQwErTyyyyyyyyyyyyy")
                   and not pm2.looks_like_key("普通中文消息 1234567890123456789012345678901234567890")
                   and not pm2.looks_like_key("路径 D:/x/y/z https://api.example.com/v1"), ""))
    return checks


def kb_selfcheck() -> list:
    """问题库(kb): README 链接可达/条目齐 + 速查索引不悬空 + 提示词接入.
    机械保证 agent 按「扩充协议」沉淀时索引与条目文件同步(新增条目别忘补索引)."""
    import re
    import prompts as prompts_mod
    checks = []
    kb = os.path.join(BASE, "kb")
    idx = os.path.join(kb, "README.md")
    if not os.path.isfile(idx):
        checks.append(("kb:README 存在", False, idx))
        return checks
    with open(idx, encoding="utf-8") as f:
        txt = f.read()
    links = re.findall(r"\]\(([a-z0-9\-]+\.md)\)", txt)
    defined, missing = set(), []
    for fn in links:
        p = os.path.join(kb, fn)
        if not os.path.isfile(p):
            missing.append(fn)
            continue
        with open(p, encoding="utf-8") as f:
            defined |= set(re.findall(r"^### ([A-G]\d+)\b", f.read(), re.M))
    checks.append(("kb:类型文件齐(README 链接可达)且条目>=40",
                   not missing and len(defined) >= 40,
                   "缺=%s 条目=%d" % (missing, len(defined))))
    dangling = sorted(set(re.findall(r"\b([A-G]\d+)\b", txt)) - defined)
    checks.append(("kb:速查索引不悬空(引用的编号都有条目)", not dangling,
                   "悬空=%s" % dangling[:10]))
    sp = prompts_mod.build_sysprompt(BASE, registry=None)
    checks.append(("kb:提示词接入(BASE_RULES 行为条 + 环境块路径)",
                   "问题库" in prompts_mod.BASE_RULES and "kb" in sp
                   and "README" in sp, ""))
    return checks


# ------ Main ------
def main(argv):
    update = "--update-golden" in argv
    paths = sorted(glob.glob(os.path.join(REQ, "*.jsonl")))
    if not paths:
        print("req/ 里没有场景文件")
        return 1
    os.makedirs(GOLDEN, exist_ok=True)

    n_fail = 0
    print("== 回放回归(%d 个场景) ==" % len(paths))
    for p in paths:
        sc = load_scenario(p)
        try:
            canon, results, sb = run_scenario(sc)
        except Exception as ex:
            print("FAIL %-18s 跑挂: %s: %s" % (sc["name"], type(ex).__name__, ex))
            n_fail += 1
            continue
        bad = [r for r in results if not r[1]]
        gpath = os.path.join(GOLDEN, sc["name"] + ".golden.jsonl")
        if update or not os.path.exists(gpath):
            with open(gpath, "w", encoding="utf-8", newline="\n") as f:
                f.write("\n".join(canon) + "\n")
            status = "UPD" if update else "NEW"
        else:
            with open(gpath, encoding="utf-8") as f:
                golden = [ln.rstrip("\n") for ln in f if ln.strip()]
            status = "PASS" if golden == canon else "DIFF"
        detail = ""
        if bad:
            detail += " 断言✗: " + ", ".join("%s(%s)" % (r[0], r[2]) for r in bad)
        if status == "DIFF":
            with open(gpath, encoding="utf-8") as f:
                golden = [ln.rstrip("\n") for ln in f if ln.strip()]
            for i in range(max(len(golden), len(canon))):
                g = golden[i] if i < len(golden) else "<缺>"
                c = canon[i] if i < len(canon) else "<缺>"
                if g != c:
                    detail += " 首个差异@事件%d:\n    golden: %s\n    now   : %s" % (
                        i + 1, g[:160], c[:160])
                    break
        ok = (status in ("PASS", "NEW", "UPD")) and not bad
        if not ok:
            n_fail += 1
            detail += " 沙箱保留: %s" % sb
        else:
            shutil.rmtree(sb, ignore_errors=True)
        print("%-4s %-18s events=%-3d%s" % (status, sc["name"], len(canon), detail))

    print("== AT_CACHE 回放缓存自检 ==")
    for name, ok, detail in cache_selfcheck():
        print("%-4s %s %s" % ("PASS" if ok else "FAIL", name, detail if not ok else ""))
        if not ok:
            n_fail += 1

    print("== bash 选型自检(WSL 启动器免疫) ==")
    for name, ok, detail in bash_pick_selfcheck():
        print("%-4s %s %s" % ("PASS" if ok else "FAIL", name, detail if not ok else ""))
        if not ok:
            n_fail += 1

    print("== prompts/AGENT.md 自检 (M5) ==")
    for name, ok, detail in prompts_selfcheck():
        print("%-4s %s %s" % ("PASS" if ok else "FAIL", name, detail if not ok else ""))
        if not ok:
            n_fail += 1

    print("== /compact 自检 (M5) ==")
    for name, ok, detail in compact_selfcheck():
        print("%-4s %s %s" % ("PASS" if ok else "FAIL", name, detail if not ok else ""))
        if not ok:
            n_fail += 1

    print("== 旋钮层自检 (M6) ==")
    for name, ok, detail in knobs_selfcheck():
        print("%-4s %s %s" % ("PASS" if ok else "FAIL", name, detail if not ok else ""))
        if not ok:
            n_fail += 1

    print("== 流式层自检 (M6 SSE) ==")
    for name, ok, detail in stream_selfcheck():
        print("%-4s %s %s" % ("PASS" if ok else "FAIL", name, detail if not ok else ""))
        if not ok:
            n_fail += 1

    print("== 记忆卡自检 (M9) ==")
    for name, ok, detail in memory_selfcheck():
        print("%-4s %s %s" % ("PASS" if ok else "FAIL", name, detail if not ok else ""))
        if not ok:
            n_fail += 1

    print("== 轮末自动记忆自检 (M9.3) ==")
    for name, ok, detail in memory_digest_selfcheck():
        print("%-4s %s %s" % ("PASS" if ok else "FAIL", name, detail if not ok else ""))
        if not ok:
            n_fail += 1

    print("== 组装厂数据模型自检 (M10) ==")
    for name, ok, detail in factory_selfcheck():
        print("%-4s %s %s" % ("PASS" if ok else "FAIL", name, detail if not ok else ""))
        if not ok:
            n_fail += 1

    print("== 智能组装厂生成器自检 (M11.1) ==")
    for name, ok, detail in factory_gen_selfcheck():
        print("%-4s %s %s" % ("PASS" if ok else "FAIL", name, detail if not ok else ""))
        if not ok:
            n_fail += 1

    print("== 客制化与回滚自检 (M12a) ==")
    for name, ok, detail in version_selfcheck():
        print("%-4s %s %s" % ("PASS" if ok else "FAIL", name, detail if not ok else ""))
        if not ok:
            n_fail += 1

    print("== 客制化防护自检 (M12b) ==")
    for name, ok, detail in custom_selfcheck():
        print("%-4s %s %s" % ("PASS" if ok else "FAIL", name, detail if not ok else ""))
        if not ok:
            n_fail += 1

    print("== 批跑器自检 (M7) ==")
    for name, ok, detail in runlab_selfcheck():
        print("%-4s %s %s" % ("PASS" if ok else "FAIL", name, detail if not ok else ""))
        if not ok:
            n_fail += 1

    print("== M7 杂项自检(todo 续传/auto-compact) ==")
    for name, ok, detail in m7_selfcheck():
        print("%-4s %s %s" % ("PASS" if ok else "FAIL", name, detail if not ok else ""))
        if not ok:
            n_fail += 1

    print("== key 多槽/族推断自检 ==")
    for name, ok, detail in key_slots_selfcheck():
        print("%-4s %s %s" % ("PASS" if ok else "FAIL", name, detail if not ok else ""))
        if not ok:
            n_fail += 1

    print("== ask_user 选项提问自检 ==")
    for name, ok, detail in ask_user_selfcheck():
        print("%-4s %s %s" % ("PASS" if ok else "FAIL", name, detail if not ok else ""))
        if not ok:
            n_fail += 1

    print("== platform 界面直控自检 ==")
    for name, ok, detail in platform_selfcheck():
        print("%-4s %s %s" % ("PASS" if ok else "FAIL", name, detail if not ok else ""))
        if not ok:
            n_fail += 1

    print("== 记忆合并/near 自检 ==")
    for name, ok, detail in memory_merge_selfcheck():
        print("%-4s %s %s" % ("PASS" if ok else "FAIL", name, detail if not ok else ""))
        if not ok:
            n_fail += 1

    print("== spawn 分身自检 (M14) ==")
    for name, ok, detail in spawn_selfcheck():
        print("%-4s %s %s" % ("PASS" if ok else "FAIL", name, detail if not ok else ""))
        if not ok:
            n_fail += 1

    print("== 视觉层自检 (M15) ==")
    for name, ok, detail in vision_selfcheck():
        print("%-4s %s %s" % ("PASS" if ok else "FAIL", name, detail if not ok else ""))
        if not ok:
            n_fail += 1

    print("== 存储守卫/key 探测自检 (M15) ==")
    for name, ok, detail in secret_guard_selfcheck():
        print("%-4s %s %s" % ("PASS" if ok else "FAIL", name, detail if not ok else ""))
        if not ok:
            n_fail += 1

    print("== 问题库(kb)自检 ==")
    for name, ok, detail in kb_selfcheck():
        print("%-4s %s %s" % ("PASS" if ok else "FAIL", name, detail if not ok else ""))
        if not ok:
            n_fail += 1

    print()
    if n_fail:
        print("VERIFY FAILED: %d 项红" % n_fail)
        return 1
    print("VERIFY ALL PASS")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
