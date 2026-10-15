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
import perms as perms_mod
import provider as provider_mod
import tui
import usage as usage_mod
import tools
from driver import AgentApp, build_sysprompt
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
    """装配系统提示词(driver.build_sysprompt 的兼容别名, e2e 脚本在用)."""
    return build_sysprompt(p, cwd, registry)


# ------ /compact ------
# M7: 压缩核心已下沉为 AgentLoop.compact()(手动/自动共用), 这里只留兼容薄包装
def do_compact(p, loop, sess, bus, cwd, registry, perms, knobs=None):
    """兼容包装(旧签名): 委托 loop.compact(). 返回 stats 带 "loop" 键(同一对象)."""
    stats, err = loop.compact()
    if stats is None:
        return None, err
    return {**stats, "loop": loop, "session": loop.session}, ""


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
# M7: 装配已下沉 driver.AgentApp(会话+总线+循环+resume/clear/compact/sessions);
# at.py 只剩 CLI 与终端呈现. make_session_and_loop 被 AgentApp 取代.


def banner(p, sess, trace_path, agent_md=None, knobs=None):
    cwd = os.getcwd().replace("\\", "/")
    print("%sagent-term M7%s · %s/%s" % (tui.BOLD, tui.RST, p.name, p.model))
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
                 "knobs": "knobs", "knob": "knob", "todos": "todos",
                 "sessions": "sessions", "stream": "stream"}


def _slash(cmd, st, rest="") -> str:
    """处理命令(纯终端呈现层): 业务动作全部委托 st["app"](driver.AgentApp).
    返回 "exit" 表示退出 REPL."""
    app, p = st["app"], st["provider"]
    if cmd in ("exit", "quit", "q"):
        return "exit"
    if cmd == "help":
        print("命令: usage 本会话token账 · sessions 会话列表 · resume [sid前缀] 续会话 · "
              "clear 新会话 · compact 压缩会话(摘要替换旧消息, 省token) · "
              "knobs 看当前旋钮 · knob k=v 设/改(k= 清除) · todos 任务清单 · "
              "stream 切换SSE流式输出 · exit 退出(或双击 Ctrl+C). "
              "斜杠 /usage 和裸写 usage 都行")
    elif cmd == "knob":
        kv = knobs_mod.parse_pairs([rest])
        if not kv:
            print("用法: /knob effort=low (设) · /knob effort= (清除) · /knobs 查看")
            return None
        for k, v in kv.items():
            if v == "":
                app.knob_clear(k)
                print("已清除旋钮 %s" % k)
            else:
                app.knob_set(k, v)
                applied = knobs_mod.apply({}, {k: v},
                                          getattr(p, "family", ""))[1].get(k, {})
                note = applied.get("note", "")
                print("已设 %s=%r (%s)" % (k, v, note if applied.get("applied")
                                           else "⚠ " + note))
    elif cmd == "knobs":
        ks = app.loop.knobs
        if not ks:
            print("当前无旋钮 (来源: 启动 flag/--knob/AT_KNOBS env/会话内 /knob)")
            return None
        rec = knobs_mod.apply({}, ks, getattr(p, "family", ""))[1]
        for k, v in ks.items():
            r = rec.get(k, {})
            print("  %-14s = %-20r → %s" % (k, v,
                                            r.get("field") if r.get("applied")
                                            else "不注入(" + r.get("note", "?") + ")"))
    elif cmd == "stream":
        app.loop.stream = not app.loop.stream
        print("流式输出: %s" % ("开(逐字呈现, 中断仍在当前请求返回后生效)"
                               if app.loop.stream else "关(整块返回)"))
    elif cmd == "usage":
        print(usage_mod.report_for_session(app.trace_path))
        lvl = usage_mod.context_level(app.trace_path)
        print("上下文水位: 最近请求 %s tokens · 自动压缩阈值 %s (AT_AUTOCOMPACT_TOK, 0=关)"
              % ("?" if lvl is None else lvl, app.loop.autocompact_tokens))
    elif cmd == "todos":
        items = app.todos()
        print("当前任务清单(%d 条):" % len(items))
        print(tools.render_todos(items) or "(空)")
    elif cmd == "sessions":
        rows = app.sessions()
        if not rows:
            print("没有历史会话")
            return None
        print("%-24s %-10s %-12s %6s  %s"
              % ("sid", "provider", "model", "msgs", "时间"))
        for r in rows:
            when = time.strftime("%m-%d %H:%M", time.localtime(r["mtime"]))
            print("%-24s %-10s %-12s %6d  %s%s"
                  % (r["sid"], r["provider"] or "-", r["model"] or "-",
                     r["messages"], when, "  ← 当前" if r["current"] else ""))
    elif cmd == "resume":
        sess, err = app.resume(rest or None)
        if sess is None:
            print("%s%s%s" % (tui.YELLOW, err, tui.RST))
            return None
        print("已续上 %s(%d 条消息) · trace %s"
              % (sess.sid, len(app.loop.messages), app.trace_path))
    elif cmd == "clear":
        sess = app.clear()
        print("新会话 %s" % sess.sid)
    elif cmd == "compact":
        stats, err = app.compact()
        if stats is None:
            print("%s%s%s" % (tui.YELLOW, err, tui.RST))
            return None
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
    """交互主循环(终端壳). editor_factory 是测试缝: 注入 ScriptedEditor 即可无 tty
    全链路测(测试模式不自动挂真 MCP, 免得单测去 spawn wechat-eye)."""
    perms = perms_mod.Perms(ask_fn=tui.confirm)   # 交互模式: 写/执行类弹确认框
    import hooks as hooks_mod   # M25: REPL 同吃 pre/post 钩子(设置页 hooks 节)
    app = AgentApp(p, cwd=args.cwd or os.getcwd(), plain=args.plain, perms=perms,
                   registry=build_registry(), knobs=_collect_knobs(args),
                   hooks=hooks_mod.load_hooks(),
                   resume=getattr(args, "resume", False), mode="repl",
                   stream=getattr(args, "stream", False),
                   auto_memory=getattr(args, "auto_memory", False))
    if not editor_factory:
        app.attach_mcp()
    st = {"app": app, "provider": p, "args": args}

    hist = [] if editor_factory else tui.load_history(HISTORY_PATH)
    editor = (editor_factory() if editor_factory
              else tui.LineEditor(prompt="at> ", history=hist))
    restore = None if editor_factory else tui.enable_vt()

    _, md = build_sysprompt(p, app.cwd, app.registry)
    banner(p, app.session, app.trace_path, agent_md=md, knobs=app.loop.knobs)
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
                summary = app.send(text)
            except KeyboardInterrupt:  # 兜底: 正常应由 run_turn 内部接住并收好尾
                print("%s[已中断]%s" % (tui.RED, tui.RST))
                continue
            after_turn(summary)
    finally:
        if not editor_factory:
            tui.save_history(HISTORY_PATH, getattr(editor, "history", []))
            if restore:
                restore()
        app.shutdown()
    print("%s再见.%s" % (tui.DIM, tui.RST))
    return 0


# ------ One-shot ------
def run_oneshot(providers, args):
    p = pick_provider(providers, args.provider)
    if args.model:
        p.model = args.model
    # one-shot 无 stdin 可问人: 默认全拒写/执行(安全), --yes 才放行
    perms = perms_mod.Perms(auto="allow" if args.yes else "deny")
    import hooks as hooks_mod   # M25: one-shot 同吃钩子(fail-open, 不拦就放行)
    app = AgentApp(p, cwd=args.cwd or os.getcwd(), plain=args.plain, perms=perms,
                   registry=build_registry(), knobs=_collect_knobs(args),
                   hooks=hooks_mod.load_hooks(),
                   resume=getattr(args, "resume", False), mode="oneshot",
                   stream=getattr(args, "stream", False),
                   auto_memory=getattr(args, "auto_memory", False))
    app.attach_mcp()
    try:
        t0 = time.time()
        summary = app.send(args.prompt)
        wall = time.time() - t0
        print()
        print("[turn] %d 轮 · prompt %d / completion %d tokens · 墙钟 %.1fs%s"
              % (summary.iterations, summary.usage_total["prompt_tokens"],
                 summary.usage_total["completion_tokens"], wall,
                 " · 被中断" if summary.aborted else ""))
        print("[session] %s" % app.session.path)
        print("[trace] %s" % app.trace_path)
        if summary.error:
            print("[error] %s" % summary.error)
            return 1
        return 0
    finally:
        app.shutdown()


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
    ap.add_argument("--stream", action="store_true",
                    help="SSE 流式输出(逐字呈现; 会话内 /stream 可随时切换)")
    ap.add_argument("--auto-memory", action="store_true",
                    help="每轮收工自动整理记忆卡(默认关; 前端恒开, runlab 恒关)")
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
