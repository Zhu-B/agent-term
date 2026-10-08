# -*- coding: utf-8 -*-
"""tools.py — 工具注册表 + 内置工具(M0 范围: bash / read; write/edit/grep/glob/todo
是 M2/M5 的活, 挂进 BUILTIN 列表即可).

铁律(从 wechat-eye/server.py 原样搬, 血泪教训):
  bash 的子进程必须 stdin=DEVNULL —— 子进程若继承我们的 stdin, 会吃掉待读的通道输入.
  (M4 的 MCP client 用 stdin=PIPE 与此不矛盾: 那是我们主动喂的协议通道, 这里防的是意外继承.)

工具错误处理约定:
  一律返回 error ToolRet(ok=False, content=错误说明) 回喂模型 —— 模型看到错误后通常
  自己换姿势重试, 这是 agent 自纠能力的来源; 绝不向上抛异常炸掉整轮.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess


# ------ Types ------
class ToolRet:
    def __init__(self, ok, content, truncated=False):
        self.ok = ok
        self.content = content
        self.truncated = truncated


class ToolCtx:
    """工具执行的上下文. session/perms 等字段后续里程碑陆续启用, M0 只用 cwd."""

    def __init__(self, cwd, bus=None, abort=None, session=None, perms=None):
        self.cwd = cwd
        self.bus = bus
        self.abort = abort
        self.session = session
        self.perms = perms


class ToolRegistry:
    """ToolDef = dict(name/description/input_schema/risk/run) —— 对齐 wechat-eye
    的 TOOLS 家法, MCP 工具(M4)转成同构 dict 挂进来即可一视同仁."""

    def __init__(self):
        self.tools = {}

    def register(self, tool):
        self.tools[tool["name"]] = tool

    def schemas(self):
        """转 OpenAI tools 参数. 调用方注意: 返回空列表时整键不发(见 provider.build_payload)."""
        return [{"type": "function",
                 "function": {"name": t["name"],
                              "description": t["description"],
                              "parameters": t["input_schema"]}}
                for t in self.tools.values()]

    def dispatch(self, name, args_raw, ctx):
        """按名分发. arguments 宽容解析: 坏 JSON → error ToolRet 回喂自纠, 绝不崩."""
        tool = self.tools.get(name)
        if tool is None:
            return ToolRet(False, "unknown tool: %s (可用工具: %s)"
                           % (name, ", ".join(sorted(self.tools))))
        if isinstance(args_raw, str):
            s = args_raw.strip()
            try:
                args = json.loads(s) if s else {}
            except Exception:
                return ToolRet(False, "arguments 不是合法 JSON: %r" % args_raw[:200])
        elif isinstance(args_raw, dict):
            args = args_raw
        else:
            args = {}
        if not isinstance(args, dict):
            return ToolRet(False, "arguments 必须是 JSON 对象: %r" % args_raw[:200])
        try:
            return tool["run"](args, ctx)
        except Exception as ex:
            return ToolRet(False, "tool crashed: %s: %s" % (type(ex).__name__, ex))


# ------ Helpers ------
def _clip(text, head=30, tail=10, max_chars=16000):
    """超长输出截断: head N 行 + …(还有 X 行) + tail M 行, 再按字符数封顶."""
    lines = text.splitlines()
    out, truncated = text, False
    if len(lines) > head + tail + 2:
        out = "\n".join(lines[:head] + ["…(还有 %d 行)" % (len(lines) - head - tail)]
                        + lines[-tail:])
        truncated = True
    if len(out) > max_chars:
        out = out[:max_chars] + "\n…(超出 %d 字符截断)" % max_chars
        truncated = True
    return out, truncated


def _resolve(ctx, path):
    return os.path.abspath(os.path.join(ctx.cwd, path)) if path else ""


# ------ Tool: bash ------
def _decode_console(b: bytes) -> str:
    """子进程输出解码: utf-8 严格优先(python/现代工具), 失败回退 gb18030(cmd.exe 的
    dir 等在中文 Windows 上输出 GBK, 按 utf-8 解会乱码 —— E2E 实测的坑)."""
    if not b:
        return ""
    try:
        return b.decode("utf-8")
    except UnicodeDecodeError:
        return b.decode(os.environ.get("AT_FALLBACK_ENCODING", "gb18030"), "replace")


def _bash_argv(cmd):
    """有 Git Bash 就走它(POSIX 语法+通配符展开, Claude Code 在 Windows 同款做法);
    argv 直传不经 shell, 免 cmd.exe 的引号/通配符两层坑. 没有才退回 cmd.exe."""
    bash = shutil.which("bash")
    if bash:
        return [bash, "-c", cmd], False
    return cmd, True  # shell=True → cmd.exe


# C:\ 式 Windows 路径 → bash 模式下要给模型加提示(E2E 实测坑: 反斜杠被当转义符吃掉)
_WIN_BACKSLASH_PATH = re.compile(r"[A-Za-z]:\\")


def run_bash(args, ctx):
    cmd = args.get("command") or args.get("cmd") or ""
    if not isinstance(cmd, str) or not cmd.strip():
        return ToolRet(False, "missing 'command' (string)")
    try:
        timeout = int(args.get("timeout", 120))
    except (TypeError, ValueError):
        timeout = 120
    timeout = max(5, min(timeout, 600))
    argv, use_shell = _bash_argv(cmd)
    try:
        # stdin=DEVNULL 是铁律: 见模块 docstring / wechat-eye 的血泪注释
        r = subprocess.run(argv, shell=use_shell, capture_output=True, timeout=timeout,
                           cwd=ctx.cwd, stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        return ToolRet(False, "timeout after %ds: %s" % (timeout, cmd[:200]))
    out = _decode_console(r.stdout or b"")
    err = _decode_console(r.stderr or b"")
    if not use_shell and _WIN_BACKSLASH_PATH.search(cmd):
        # 给模型的纠错信号(E2E 实测: glm 拿 C:\Users 喂 bash -c, 反斜杠被当转义符吃掉)
        out += "\n(hint: 这台机器的 bash 会把反斜杠当转义符吃掉, Windows 路径请用" \
               "正斜杠 C:/Users/... 或 /c/Users/...; dir /s /b 等 cmd 语法也不可用, 用 ls/find)"
    text = out.rstrip("\n")
    if err.strip():
        text += ("\n[stderr]\n" if text else "") + err.rstrip("\n")
    if not text:
        text = "(no output, exit code %d)" % r.returncode
    elif r.returncode != 0:
        text += "\n(exit code %d)" % r.returncode
    clipped, truncated = _clip(text)
    return ToolRet(True, clipped, truncated)


BASH = {
    "name": "bash",
    "description": ("执行一条 shell 命令并返回 stdout+stderr. 走 bash(Git Bash): 用 POSIX 语法 "
                    "(ls/wc/grep/find/cat, 通配符正常展开, dir/type 等 cmd 语法不可用). "
                    "Windows 路径必须用正斜杠: C:/Users/... 或 /c/Users/... (反斜杠会被 bash 转义吃掉). "
                    "用于列目录、跑脚本、查进程、git 等一切命令行活. "
                    "输出超长自动截断(头30行+尾10行), 默认 120 秒超时. "
                    "命令收不到交互输入, 不要发会等待输入的命令."),
    "input_schema": {
        "type": "object",
        "properties": {
            "command": {"type": "string", "description": "要执行的命令, POSIX/bash 语法"},
            "timeout": {"type": "integer", "description": "超时秒数, 5-600, 默认 120"},
        },
        "required": ["command"],
    },
    "risk": "exec",
    "run": run_bash,
}


# ------ Tool: read ------
def run_read(args, ctx):
    path = args.get("path") or args.get("file_path") or ""
    full = _resolve(ctx, path)
    if not full:
        return ToolRet(False, "missing 'path'")
    if not os.path.exists(full):
        return ToolRet(False, "no such file: %s (cwd=%s)" % (full, ctx.cwd))
    if os.path.isdir(full):
        names = sorted(os.listdir(full))
        clipped, truncated = _clip("\n".join(names) or "(空目录)")
        return ToolRet(True, clipped, truncated)
    try:
        with open(full, "r", encoding="utf-8", errors="replace") as f:
            lines = f.read().splitlines()
    except OSError as ex:
        return ToolRet(False, "read failed: %s" % ex)
    try:
        offset = max(1, int(args.get("offset", 1)))
    except (TypeError, ValueError):
        offset = 1
    try:
        limit = int(args.get("limit", 2000))
    except (TypeError, ValueError):
        limit = 2000
    limit = max(1, min(limit, 2000))
    sel = lines[offset - 1:offset - 1 + limit]
    body = "\n".join("%6d\t%s" % (offset + i, ln) for i, ln in enumerate(sel))
    if not body:
        body = "(空文件或 offset 超出范围, 共 %d 行)" % len(lines)
    truncated = offset > 1 or offset - 1 + limit < len(lines)
    clipped, c2 = _clip(body, head=2000, tail=0, max_chars=64000)
    return ToolRet(True, clipped, truncated or c2)


READ = {
    "name": "read",
    "description": ("读一个文本文件, 返回带行号的内容(cat -n 风格, tab 分隔). 默认从头读 2000 行, "
                    "大文件用 offset(1 起始行号)/limit 控制分段读. 相对路径相对当前工作目录. "
                    "也可以读目录: 给目录路径返回排序后的文件名列表."),
    "input_schema": {
        "type": "object",
        "properties": {
            "path": {"type": "string", "description": "文件或目录路径"},
            "offset": {"type": "integer", "description": "起始行号(1 起始), 默认 1"},
            "limit": {"type": "integer", "description": "最多读多少行, 默认 2000"},
        },
        "required": ["path"],
    },
    "risk": "read",
    "run": run_read,
}


# ------ Register ------
BUILTIN = [BASH, READ]


def build_registry(tools=None):
    reg = ToolRegistry()
    for t in (tools if tools is not None else BUILTIN):
        reg.register(t)
    return reg
