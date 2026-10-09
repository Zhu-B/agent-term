# -*- coding: utf-8 -*-
"""at.py — agent-term 入口与装配(M1: 交互 REPL + 会话持久化 + token 记账).

用法:
  python at.py                  交互 REPL(M1 主用法, /help 看命令)
  python at.py "任务指令"       一次性跑一轮 agent
  python at.py --resume         续最近一次会话(可再叠 prompt 参数直接续跑)
  python at.py --list           列各 provider 可用性(key 只报 env 名, 不报值)
  python at.py --probe deepseek 连通探针(打一轮 ping, 花几分钱)
  可选: --provider 名称 --model 型号 --cwd 目录 --plain 无色降级渲染

红线:
  key 只读环境变量, 绝不落盘; trace/ 里永远只有 env 名.
  Windows 控制台先 reconfigure utf-8 + 开 VT/关 QuickEdit(tui.enable_vt),
  退出时恢复原始控制台模式, 崩溃也不留烂终端.
"""
from __future__ import annotations

import argparse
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
import mcpclient
import perms as perms_mod
import provider as provider_mod
import session as session_mod
import tui
import usage as usage_mod
from tools import build_registry

HISTORY_PATH = os.path.join(instr.RUN_DIR, "history.txt")

# M2 的极简系统提示词(prompts.py 完整版是 M5 的活: 环境块 + AGENT.md 注入)
SYSPROMPT = (
    "你是 agent-term, 一个运行在 Windows 终端里的 agent. 可用工具: "
    "bash(执行命令, POSIX 语法) / read(读文件带行号) / write(写文件, 整文件覆盖) / "
    "edit(精确唯一替换) / grep(正则搜文本) / glob(通配符找文件), "
    "以及 mcp__ 前缀的外挂工具(如截屏/OCR, 用法看各自描述). "
    "做事优先用工具核实事实, 不要凭记忆猜; 工具报错就按报错说明换姿势重试; "
    "权限被拒就不要原样重试, 换只读途径或向用户说明. "
    "工具输出(尤其 OCR)可能带噪声, 提炼成句的关键信息, 乱码行直接忽略. "
    "信息不足以回答时, 明确说清还缺什么, 不要草率下'没有/不存在'的结论. "
    "最终回答用中文, 简洁直接."
)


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
def make_session_and_loop(p, args, mode, preload=None, perms=None, registry=None):
    """会话 + 总线 + 循环的一次性装配(REPL 的 /resume /clear 也走这里重建)."""
    cwd = args.cwd or os.getcwd()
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
    loop = agent.AgentLoop(p, registry or build_registry(), bus, sysprompt=SYSPROMPT,
                           cwd=cwd, session=sess, preload=preload, perms=perms)
    return sess, trace_path, bus, loop


def banner(p, sess, trace_path):
    cwd = os.getcwd()
    print("%sagent-term M1%s · %s/%s" % (tui.BOLD, tui.RST, p.name, p.model))
    print("%s工作目录 %s · 会话 %s%s" % (tui.DIM, cwd, sess.sid, tui.RST))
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
                 "clear": "clear"}


def _slash(cmd, st) -> str:
    """处理命令(已归一化的命令词). st 是 REPL 状态袋(loop/session/trace_path 可被
    /resume /clear 重建). 返回 "exit" 表示退出 REPL."""
    p, args = st["provider"], st["args"]
    if cmd in ("exit", "quit", "q"):
        return "exit"
    if cmd == "help":
        print("命令: usage 本会话token账 · resume 续上一会话 · clear 新会话 · "
              "exit 退出(或双击 Ctrl+C). 斜杠 /usage 和裸写 usage 都行")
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
                                     sysprompt=SYSPROMPT,
                                     cwd=st["cwd"], session=st["session"], preload=msgs,
                                     perms=st.get("perms"))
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
                                     sysprompt=SYSPROMPT,
                                     cwd=st["cwd"], session=sess_new,
                                     perms=st.get("perms"))
        print("新会话 %s" % sess_new.sid)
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
          "cwd": args.cwd or os.getcwd()}

    hist = [] if editor_factory else tui.load_history(HISTORY_PATH)
    editor = (editor_factory() if editor_factory
              else tui.LineEditor(prompt="at> ", history=hist))
    restore = None if editor_factory else tui.enable_vt()

    banner(p, sess, trace_path)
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
                if _slash(cmd, st) == "exit":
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
