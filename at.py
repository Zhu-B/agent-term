# -*- coding: utf-8 -*-
"""at.py — agent-term 入口与装配(M5: 完整提示词/AGENT.md + todo + /compact).

用法:
  python at.py                  交互 REPL(M1 主用法, /help 看命令)
  python at.py "任务指令"       一次性跑一轮 agent
  python at.py --resume         续最近一次会话(可再叠 prompt 参数直接续跑)
  python at.py --list           列各 provider 可用性(key 只报 env 名, 不报值)
  python at.py --probe deepseek 连通探针(打一轮 ping, 花几分钱)
  可选: --provider 名称 --model 型号 --cwd 目录 --plain 无色降级渲染

M5:
  - 系统提示词 = prompts.build_sysprompt(准则 + 环境块 + 工具清单 + AGENT.md 注入)
  - /compact 压缩会话: 摘要调用换掉旧消息, transcript 轮转 .pre-compact 保留

红线:
  key 只读环境变量, 绝不落盘; trace/ 里永远只有 env 名.
  Windows 控制台先 reconfigure utf-8 + 开 VT/关 QuickEdit(tui.enable_vt),
  退出时恢复原始控制台模式, 崩溃也不留烂终端.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
import traceback

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

import agent
import instr
import knobs as knobs_mod
import mcpclient
import perms as perms_mod
import prompts as prompts_mod
import provider as provider_mod
import session as session_mod
import tui
import usage as usage_mod
from tools import build_registry

HISTORY_PATH = os.path.join(instr.RUN_DIR, "history.txt")


def _collect_knobs(args):
    """旋钮来源合并: CLI 便捷 flag + --knob 任意对 + AT_KNOBS env.
    REPL 里 /knob 的改动直接进 loop.knobs(优先级最高, 不回写 env/CLI)."""
    cli = {}
    if getattr(args, "effort", None):
        cli["effort"] = args.effort
    for flag, key in (("temperature", "temperature"), ("top_p", "top_p"),
                      ("max_tokens", "max_tokens")):
        v = getattr(args, flag, None)
        if v is not None:
            cli[key] = v
    return knobs_mod.merge(knobs_mod.parse_env(os.environ.get("AT_KNOBS", "")),
                           knobs_mod.parse_pairs(getattr(args, "knob", None)),
                           cli)


def _sysprompt(p, cwd, registry):
    """装配系统提示词, 顺带返回 AGENT.md 发现结果(banner 展示用)."""
    md = prompts_mod.discover_agent_md(cwd)
    sp = prompts_mod.build_sysprompt(cwd, registry=registry,
                                     provider=p.name, model=p.model, agent_md=md)
    return sp, md


# ------ /compact ------
COMPACT_MIN_CHARS = 2000        # 会话小于此规模不压(摘要本身也花钱, 不做亏本买卖)

SUMMARIZER_PROMPT = (
    "你是会话压缩器. 把给定的 agent 对话历史压缩成一份'接续摘要', 供同一个 agent "
    "无损接续工作. 必须保留: 用户的目标与偏好指示 / 已做的关键决定及其理由 / "
    "涉及到的文件路径与命令 / 工具核实过的事实与数字 / 未完成事项与下一步. "
    "丢弃: 寒暄 / 失败尝试的细节(只留'试过X不行'一句) / 工具原始输出的原文. "
    "用中文条目式输出, 不超过 1200 字, 不要调用任何工具."
)


def _render_for_summary(messages):
    """把消息列渲染成给摘要器的纯文本(tool_calls/长内容都裁剪)."""
    lines = []
    for m in messages:
        role = m.get("role", "?")
        if role == "tool":
            content = (m.get("content") or "")[:300]
            lines.append("tool[%s]: %s" % (m.get("tool_call_id", ""), content))
            continue
        text = (m.get("content") or "")[:2000]
        calls = m.get("tool_calls") or []
        if calls:
            rendered = "; ".join("%s(%s)" % (
                (c.get("function") or {}).get("name", ""),
                ((c.get("function") or {}).get("arguments") or "")[:200])
                for c in calls)
            text = (text + " " if text else "") + "[调用 " + rendered + "]"
        lines.append("%s: %s" % (role, text))
    return "\n".join(lines)


def do_compact(p, loop, sess, bus, cwd, registry, perms, knobs=None):
    """/compact 的核心(纯参数, 供 REPL 与回归网共用).

    流程: 会话太小 → 不压; 否则摘要调用(无工具, 事件照发走记账) →
    消息替换为 [新系统提示词, 前情摘要] → transcript 轮转(旧文件改名
    .pre-compact 保留, 同 sid 新文件记 compact meta + 压缩后消息) → 新 loop.
    返回 (stats dict, ""); 失败返回 (None, 原因)."""
    msgs = loop.messages
    chars = sum(len(json.dumps(m, ensure_ascii=False)) for m in msgs)
    if len(msgs) < 4 or chars < COMPACT_MIN_CHARS:
        return None, "会话还小(%d 条 / %d 字符 < %d), 不值得压缩" % (
            len(msgs), chars, COMPACT_MIN_CHARS)

    sum_msgs = [{"role": "system", "content": SUMMARIZER_PROMPT},
                {"role": "user",
                 "content": "把以下 agent 对话历史压缩成接续摘要:\n\n"
                            + _render_for_summary(msgs)}]
    payload = p.build_payload(sum_msgs, tools=None)
    sha = instr.payload_sha1(payload)
    bus.emit("llm_request", provider=p.name, model=p.model,
             payload=payload, payload_sha1=sha)
    result = p.send(payload)
    if result is None:
        return None, "摘要调用失败: %s (会话未动)" % p.last_error
    bus.emit("llm_response", provider=p.name, model=p.model,
             message=result.message, usage=result.usage,
             finish_reason=result.finish_reason, latency_ms=result.latency_ms,
             cached=result.cached, _raw=result.raw)
    summary = (result.message.get("content") or "").strip()
    if not summary:
        return None, "摘要为空, 放弃压缩 (会话未动)"

    sp, _ = _sysprompt(p, cwd, registry)
    new_msgs = [{"role": "system", "content": sp},
                {"role": "user",
                 "content": "[前情摘要] 以下是此前会话的机器压缩, 事实以此为准, "
                            "从这里继续协助用户:\n\n" + summary}]
    new_chars = sum(len(json.dumps(m, ensure_ascii=False)) for m in new_msgs)

    # transcript 轮转: 先关句柄(Windows 打开中的文件不能 rename), 旧档保留
    sess.close()
    rot = sess.path + ".pre-compact"
    n = 1
    while os.path.exists(rot):
        n += 1
        rot = "%s.pre-compact-%d" % (sess.path, n)
    os.rename(sess.path, rot)
    new_sess = session_mod.Session(sess.sid, sess.path)
    new_sess.meta(event="compact", before_messages=len(msgs), before_chars=chars,
                  after_messages=len(new_msgs), after_chars=new_chars,
                  rotated_from=os.path.basename(rot))
    for m in new_msgs:
        new_sess.append("message", m)
    new_loop = agent.AgentLoop(p, registry, bus, preload=new_msgs,
                               cwd=cwd, session=new_sess, perms=perms,
                               knobs=knobs if knobs is not None else loop.knobs)
    return {"loop": new_loop, "session": new_sess, "rotated": rot,
            "before": (len(msgs), chars), "after": (len(new_msgs), new_chars),
            "usage": result.usage or {}}, ""


def die(msg, code=2):
    print("[at] %s" % msg)
    raise SystemExit(code)


def pick_provider(providers, want):
    """选择链: --provider 参数 > AT_PROVIDER env > providers.json 顺序里第一个有 key 的."""
    if want:
        p = providers.get(want)
        if p is None:
            die("providers.json 里没有 %r (有: %s)" % (want, ", ".join(providers)))
        if not p.available:
            die("%s 的环境变量 %s 未设置. 先 setx %s <key> 再跑(新开终端生效), key 绝不落盘."
                % (want, p.key_env, p.key_env))
        return p
    env_pick = os.environ.get("AT_PROVIDER")
    if env_pick and env_pick in providers and providers[env_pick].available:
        return providers[env_pick]
    for p in providers.values():
        if p.available:
            return p
    die("五家 provider 都没有 key. 任选一家设置环境变量后重跑, 例如:\n"
        "  setx DEEPSEEK_API_KEY <你的key>   (deepseek, 新开终端生效)\n"
        "  setx ZHIPU_API_KEY <你的key>      (glm-4-flash 免费档)")
    return None  # unreachable


# ------ Assembly ------
def make_session_and_loop(p, args, mode, preload=None, perms=None, registry=None,
                          knobs=None):
    """会话 + 总线 + 循环的一次性装配(REPL 的 /resume /clear 也走这里重建)."""
    cwd = args.cwd or os.getcwd()
    registry = registry or build_registry()
    knobs = knobs if knobs is not None else _collect_knobs(args)
    if getattr(args, "resume", None) and session_mod.Session.latest():
        sess = session_mod.Session.resume(args.resume)
    else:
        sess = session_mod.Session.new(cwd=cwd)
    sess.meta(provider=p.name, model=p.model, cwd=cwd, mode=mode)
    trace_path = os.path.join(instr.TRACE_DIR, sess.sid + ".jsonl")
    bus = instr.EventBus(sess.sid,
                         [instr.raw_store_sink(),
                          instr.jsonl_sink(trace_path),
                          instr.plain_sink() if args.plain else tui.render_sink()])
    sp, _ = _sysprompt(p, cwd, registry)
    loop = agent.AgentLoop(p, registry, bus, sysprompt=sp,
                           cwd=cwd, session=sess, preload=preload, perms=perms,
                           knobs=knobs)
    return sess, trace_path, bus, loop


def banner(p, sess, trace_path, agent_md=None, knobs=None):
    cwd = os.getcwd().replace("\\", "/")
    print("%sagent-term M6%s · %s/%s" % (tui.BOLD, tui.RST, p.name, p.model))
    md_note = " · AGENT.md ×%d" % len(agent_md) if agent_md else ""
    print("%s工作目录 %s · 会话 %s%s%s" % (tui.DIM, cwd, sess.sid, md_note, tui.RST))
    if knobs:
        print("%s旋钮 %s%s" % (tui.DIM, json.dumps(knobs, ensure_ascii=False), tui.RST))
    print("%s/help 看命令 · Ctrl+C 中断当前轮 · 双击 Ctrl+C 退出 · trace %s%s"
          % (tui.DIM, trace_path, tui.RST))


def after_turn(summary):
    tail = " · 被中断" if summary.aborted else ""
    print("%s[%d 轮 · in %d / out %d tokens%s]%s"
          % (tui.DIM, summary.iterations, summary.usage_total["prompt_tokens"],
             summary.usage_total["completion_tokens"], tail, tui.RST), flush=True)


# ------ Slash commands ------
# 裸写整行命中也当命令(实测坑: 用户裸写 exit, 结果被当任务发给模型白烧 token);
# 只有"整行恰好等于"才命中, "q learning 是什么" 这类带尾巴的不误杀
BARE_COMMANDS = {"exit": "exit", "quit": "exit", "q": "exit",
                 "help": "help", "usage": "usage", "resume": "resume",
                 "clear": "clear", "compact": "compact",
                 "knobs": "knobs", "knob": "knob"}


def _slash(cmd, st, rest="") -> str:
    """处理命令(已归一化的命令词 + 命令后的尾巴参数). st 是 REPL 状态袋
    (loop/session/trace_path 可被 /resume /clear 重建). 返回 "exit" 表示退出."""
    p, args = st["provider"], st["args"]
    if cmd in ("exit", "quit", "q"):
        return "exit"
    if cmd == "help":
        print("命令: usage 本会话token账 · resume 续上一会话 · clear 新会话 · "
              "compact 压缩会话(摘要替换旧消息, 省token) · "
              "knobs 看当前旋钮 · knob k=v 设/改(k= 清除) · "
              "exit 退出(或双击 Ctrl+C). 斜杠 /usage 和裸写 usage 都行")
    elif cmd == "knob":
        kv = knobs_mod.parse_pairs([rest])
        if not kv:
            print("用法: /knob effort=low (设) · /knob effort= (清除) · /knobs 查看")
            return None
        for k, v in kv.items():
            if v == "":
                st["loop"].knobs.pop(k, None)
                print("已清除旋钮 %s" % k)
            else:
                st["loop"].knobs[k] = v
                applied = knobs_mod.apply({}, {k: v},
                                          getattr(p, "family", ""))[1].get(k, {})
                note = applied.get("note", "")
                print("已设 %s=%r (%s)" % (k, v, note if applied.get("applied")
                                           else "⚠ " + note))
    elif cmd == "knobs":
        ks = st["loop"].knobs
        if not ks:
            print("当前无旋钮 (来源: 启动 flag/--knob/AT_KNOBS env/会话内 /knob)")
            return None
        rec = knobs_mod.apply({}, ks, getattr(p, "family", ""))[1]
        for k, v in ks.items():
            r = rec.get(k, {})
            print("  %-14s = %-20r → %s" % (k, v,
                                            r.get("field") if r.get("applied")
                                            else "不注入(" + r.get("note", "?") + ")"))
    elif cmd == "usage":
        print(usage_mod.report_for_session(st["trace_path"]))
    elif cmd == "resume":
        try:
            files = sorted(f for f in os.listdir(session_mod.SESSIONS_DIR)
                           if f.endswith(".jsonl"))
        except OSError:
            files = []
        cur = os.path.basename(st["session"].path)
        cands = [f for f in files if f != cur] or files
        if not cands:
            print("没有别的可续会话")
            return None
        path = os.path.join(session_mod.SESSIONS_DIR, cands[-1])
        msgs = session_mod.Session.resume(path).messages()
        st["session"] = session_mod.Session.resume(path)
        st["session"].meta(provider=p.name, model=p.model, event="resume_in_repl")
        st["trace_path"] = os.path.join(instr.TRACE_DIR, st["session"].sid + ".jsonl")
        st["bus"] = instr.EventBus(st["session"].sid,
                                   [instr.raw_store_sink(),
                                    instr.jsonl_sink(st["trace_path"]),
                                    instr.plain_sink() if args.plain else tui.render_sink()])
        st["loop"] = agent.AgentLoop(p, st.get("registry") or build_registry(), st["bus"],
                                     sysprompt=_sysprompt(p, st["cwd"], st.get("registry") or build_registry())[0],
                                     cwd=st["cwd"], session=st["session"], preload=msgs,
                                     perms=st.get("perms"), knobs=st.get("knobs"))
        print("已续上 %s(%d 条消息) · trace %s"
              % (cands[-1], len(msgs), st["trace_path"]))
    elif cmd == "clear":
        sess_new = session_mod.Session.new(cwd=st["cwd"])
        sess_new.meta(provider=p.name, model=p.model, event="clear_in_repl")
        st["session"] = sess_new
        st["trace_path"] = os.path.join(instr.TRACE_DIR, sess_new.sid + ".jsonl")
        st["bus"] = instr.EventBus(sess_new.sid,
                                   [instr.raw_store_sink(),
                                    instr.jsonl_sink(st["trace_path"]),
                                    instr.plain_sink() if args.plain else tui.render_sink()])
        st["loop"] = agent.AgentLoop(p, st.get("registry") or build_registry(), st["bus"],
                                     sysprompt=_sysprompt(p, st["cwd"], st.get("registry") or build_registry())[0],
                                     cwd=st["cwd"], session=sess_new,
                                     perms=st.get("perms"), knobs=st.get("knobs"))
        print("新会话 %s" % sess_new.sid)
    elif cmd == "compact":
        stats, err = do_compact(p, st["loop"], st["session"], st["bus"], st["cwd"],
                                st.get("registry") or build_registry(),
                                st.get("perms"))
        if stats is None:
            print("%s%s%s" % (tui.YELLOW, err, tui.RST))
            return None
        st["loop"] = stats["loop"]
        st["session"] = stats["session"]
        bn, bc = stats["before"]
        an, ac = stats["after"]
        u = stats["usage"]
        print("已压缩: %d 条 / %d 字符 → %d 条 / %d 字符 (省 %.0f%%)"
              % (bn, bc, an, ac, 100.0 * (bc - ac) / max(bc, 1)))
        print("%s旧档 %s · 摘要调用 in %s / out %s tokens · 下一轮 prompt 将显著变小%s"
              % (tui.DIM, stats["rotated"],
                 u.get("prompt_tokens", "?"), u.get("completion_tokens", "?"), tui.RST))
    else:
        print("未知命令 %s, /help 看清单" % cmd)
    return None


# ------ REPL ------
def repl(p, args, editor_factory=None):
    """交互主循环. editor_factory 是测试缝: 注入 ScriptedEditor 即可无 tty 全链路测
    (测试模式不自动挂真 MCP, 免得单测去 spawn wechat-eye)."""
    perms = perms_mod.Perms(ask_fn=tui.confirm)   # 交互模式: 写/执行类弹确认框
    registry = build_registry()
    mcp = [] if editor_factory else mcpclient.boot_mcp(registry)
    sess, trace_path, bus, loop = make_session_and_loop(p, args, mode="repl",
                                                        perms=perms, registry=registry)
    st = {"provider": p, "args": args, "session": sess, "trace_path": trace_path,
          "bus": bus, "loop": loop, "perms": perms, "registry": registry,
          "cwd": args.cwd or os.getcwd(), "knobs": loop.knobs}

    hist = [] if editor_factory else tui.load_history(HISTORY_PATH)
    editor = (editor_factory() if editor_factory
              else tui.LineEditor(prompt="at> ", history=hist))
    restore = None if editor_factory else tui.enable_vt()

    banner(p, sess, trace_path,
           agent_md=prompts_mod.discover_agent_md(args.cwd or os.getcwd()),
           knobs=loop.knobs)
    last_ctrl_c = 0.0
    try:
        while True:
            line = editor.readline()
            if line is None:  # Ctrl+C: 一秒内第二次才退出
                now = time.time()
                if now - last_ctrl_c < 1.0:
                    break
                last_ctrl_c = now
                print("%s(再按一次 Ctrl+C 退出)%s" % (tui.DIM, tui.RST))
                continue
            last_ctrl_c = 0.0
            text = line.strip()
            if not text:
                continue
            cmd = None
            first = text.split()[0].lower()
            if first.startswith("/"):
                cmd = first[1:] or None          # /usage → usage
            elif text.lower() in BARE_COMMANDS:  # 裸写整行命中 → 命令
                cmd = BARE_COMMANDS[text.lower()]
            if cmd:
                if _slash(cmd, st, text[len(first):].strip()) == "exit":
                    break
                continue
            try:
                summary = st["loop"].run_turn(text)
            except KeyboardInterrupt:  # 兜底: 正常应由 run_turn 内部接住并收好尾
                print("%s[已中断]%s" % (tui.RED, tui.RST))
                continue
            after_turn(summary)
    finally:
        if not editor_factory:
            tui.save_history(HISTORY_PATH, getattr(editor, "history", []))
            if restore:
                restore()
        for c in mcp:
            c.shutdown()
    print("%s再见.%s" % (tui.DIM, tui.RST))
    return 0


# ------ One-shot ------
def run_oneshot(providers, args):
    p = pick_provider(providers, args.provider)
    if args.model:
        p.model = args.model
    # one-shot 无 stdin 可问人: 默认全拒写/执行(安全), --yes 才放行
    perms = perms_mod.Perms(auto="allow" if args.yes else "deny")
    registry = build_registry()
    mcp = mcpclient.boot_mcp(registry)
    try:
        sess, trace_path, bus, loop = make_session_and_loop(p, args, mode="oneshot",
                                                            perms=perms, registry=registry)
        t0 = time.time()
        summary = loop.run_turn(args.prompt)
        wall = time.time() - t0
        print()
        print("[turn] %d 轮 · prompt %d / completion %d tokens · 墙钟 %.1fs%s"
              % (summary.iterations, summary.usage_total["prompt_tokens"],
                 summary.usage_total["completion_tokens"], wall,
                 " · 被中断" if summary.aborted else ""))
        print("[session] %s" % sess.path)
        print("[trace] %s" % trace_path)
        if summary.error:
            print("[error] %s" % summary.error)
            return 1
        return 0
    finally:
        for c in mcp:
            c.shutdown()


# ------ Main ------
def main(argv=None):
    ap = argparse.ArgumentParser(prog="at.py",
                                 description="agent-term — 类 Claude Code 终端 agent (M1)")
    ap.add_argument("prompt", nargs="?", help="一次性任务指令; 不给则进交互 REPL")
    ap.add_argument("--provider", help="providers.json 里的家名(deepseek/qwen/glm/...)")
    ap.add_argument("--model", help="覆盖 provider 默认型号")
    ap.add_argument("--probe", metavar="NAME", help="连通探针: 打一轮 ping 看各家死活")
    ap.add_argument("--list", action="store_true", help="列 provider 可用性, 不发请求")
    ap.add_argument("--cwd", help="agent 工作目录(默认当前目录)")
    ap.add_argument("--resume", action="store_true", help="续最近一次会话")
    ap.add_argument("--plain", action="store_true", help="无色降级渲染(调试/管道)")
    ap.add_argument("--yes", action="store_true",
                    help="one-shot 模式自动放行写/执行类工具(默认全拒, 拒绝消息会回喂模型)")
    # M6 实验旋钮: 便捷 flag + 任意注入; 同值也可 AT_KNOBS env / REPL /knob 设置
    ap.add_argument("--effort", help="思考力度旋钮(各家词表不同: low/medium/high/max...)")
    ap.add_argument("--temperature", type=float, help="采样温度")
    ap.add_argument("--top-p", dest="top_p", type=float, help="核采样 top_p")
    ap.add_argument("--max-tokens", dest="max_tokens", type=int,
                    help="completion 上限 tokens")
    ap.add_argument("--knob", action="append", metavar="K=V",
                    help="任意旋钮直通注入(可重复), 如 --knob seed=42 "
                         "--knob 'thinking={\"type\":\"enabled\"}'")
    args = ap.parse_args(argv)

    providers = provider_mod.load_providers()
    if not providers:
        die("找不到 providers.json (找过: %s)"
            % ", ".join(x for x in provider_mod.PROVIDERS_CHAIN if x))

    if args.list:
        print("%-14s %-22s %-10s %s" % ("name", "model", "family", "key"))
        for name, p in providers.items():
            print("%-14s %-22s %-10s %s" % (name, p.model, p.family or "-",
                                            "SET (" + p.key_env + ")" if p.available
                                            else "missing " + p.key_env))
        return 0

    if args.probe:
        print(provider_mod.probe(providers, args.probe))
        return 0

    if args.prompt:
        return run_oneshot(providers, args)

    p = pick_provider(providers, args.provider)   # 进 REPL 前先确保有可用 provider
    if args.model:
        p.model = args.model
    return repl(p, args)


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        print("\n[at] 已中断(Ctrl+C). trace/session 均按行落盘, 不丢事件.")
        raise SystemExit(130)
    except SystemExit:
        raise
    except Exception:
        traceback.print_exc()
        raise SystemExit(1)
