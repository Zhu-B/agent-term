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

import fnmatch
import glob as globmod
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
        self.todos = []   # M5: todo 工具的会话内任务清单状态


class ToolRegistry:
    """ToolDef = dict(name/description/input_schema/risk/run) —— 对齐 wechat-eye
    的 TOOLS 家法, MCP 工具(M4)转成同构 dict 挂进来即可一视同仁."""

    def __init__(self):
        self.tools = {}

    def register(self, tool):
        self.tools[tool["name"]] = tool

    def get(self, name):
        return self.tools.get(name)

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
        ok, args = parse_args(args_raw)
        if not ok:
            return ToolRet(False, "arguments 不是合法 JSON 对象: %r" % args_raw[:200])
        try:
            return tool["run"](args, ctx)
        except Exception as ex:
            return ToolRet(False, "tool crashed: %s: %s" % (type(ex).__name__, ex))


def parse_args(args_raw):
    """宽容解析工具 arguments → (ok, dict). agent 层问权限也用它拿 args 做展示."""
    if isinstance(args_raw, str):
        s = args_raw.strip()
        try:
            args = json.loads(s) if s else {}
        except Exception:
            return False, {}
    elif isinstance(args_raw, dict):
        args = args_raw
    else:
        args = {}
    if isinstance(args, dict):
        return True, args
    return False, {}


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


# WSL 启动器所在的目录名: 那个 bash.exe 是 WSL 的入口, 活在另一个文件系统世界,
# 且启动时往 stderr 吐 UTF-16 的 WSL 警告(如 localhost 代理提示), 会污染每次工具
# 输出(同事机器实测: echo 9B 变 145B, 回归网 DIFF 抓获) —— 选 bash 时跳过
WSL_LAUNCHER_DIRS = {"windowsapps", "system32", "syswow64", "wsl"}


def _find_bash():
    """PATH 顺序找真 bash(优先 Git Bash), 跳过 WSL 启动器; 找不到返回 None.

    WSL 启动器两条判据: ①目录名在名单里(WindowsApps/System32/SysWOW64/WSL);
    ②同目录躺着 wsl.exe(Store 版 WSL 装在 Program Files\\WSL, 目录名不一定在
    名单里). 同事机实测漏网后果: bash 工具整个跑进 /mnt 世界, 与 Windows 侧的
    cwd/路径互相不可达, powershell 也不在 WSL PATH —— 宁可退 cmd.exe 也不用它."""
    for dir_ in os.environ.get("PATH", "").split(os.pathsep):
        if not dir_:
            continue
        cand = os.path.join(dir_, "bash.exe")
        if not os.path.isfile(cand):
            continue
        if os.path.basename(os.path.normpath(dir_)).lower() in WSL_LAUNCHER_DIRS:
            continue
        if os.path.isfile(os.path.join(dir_, "wsl.exe")):
            continue  # bash 与 wsl 同目录 = WSL 入口, 不是真 bash
        return cand
    return None


def _bash_argv(cmd):
    """有 Git Bash 就走它(POSIX 语法+通配符展开, Claude Code 在 Windows 同款做法);
    argv 直传不经 shell, 免 cmd.exe 的引号/通配符两层坑. 只有 WSL 启动器或啥都
    没有时才退回 cmd.exe."""
    bash = _find_bash()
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
    # 行尾统一: cmd.exe 输出 CRLF, bash 是 LF —— 归一成 LF, 跨机器输出才一致
    out = out.replace("\r\n", "\n")
    err = err.replace("\r\n", "\n")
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


# ------ Tool: write / edit ------
def _backup(path):
    """写前备份(path.bak, 已有 .bak 就覆盖). 家法: 改文件永远留退路."""
    if os.path.exists(path):
        shutil.copy2(path, path + ".bak")
        return path + ".bak"
    return None


def run_write(args, ctx):
    orig = args.get("path") or args.get("file_path") or ""
    path = _resolve(ctx, orig)
    content = args.get("content")
    if not path:
        return ToolRet(False, "missing 'path'")
    if not isinstance(content, str):
        return ToolRet(False, "missing 'content' (string)")
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    bak = _backup(path)
    with open(path, "w", encoding="utf-8", newline="") as f:
        f.write(content)
    note = "旧文件已备份 %s.bak" % orig if bak else "新建文件"
    return ToolRet(True, "已写入 %s (%d 字符, %s)" % (orig, len(content), note))


def run_edit(args, ctx):
    orig = args.get("path") or args.get("file_path") or ""
    path = _resolve(ctx, orig)
    old = args.get("old_string")
    new = args.get("new_string", "")
    if not path:
        return ToolRet(False, "missing 'path'")
    if not isinstance(old, str) or not old:
        return ToolRet(False, "missing 'old_string' (非空 string, 要精确唯一匹配的原文)")
    if not isinstance(new, str):
        return ToolRet(False, "'new_string' 必须是 string")
    if old == new:
        return ToolRet(False, "old_string 与 new_string 相同, 无需编辑")
    if not os.path.isfile(path):
        return ToolRet(False, "no such file: %s" % orig)
    try:
        with open(path, "r", encoding="utf-8") as f:
            text = f.read()
    except UnicodeDecodeError:
        return ToolRet(False, "%s 不是 utf-8 文本, 拒绝盲改" % orig)
    except OSError as ex:
        return ToolRet(False, "read failed: %s" % ex)
    count = text.count(old)
    if count == 0:
        return ToolRet(False, "old_string 在 %s 中找不到(要求精确匹配含空白). 先 read 看原文再改." % orig)
    if count > 1:
        return ToolRet(False, "old_string 命中 %d 处, 必须唯一; 加长上下文再试" % count)
    _backup(path)
    new_text = text.replace(old, new, 1)
    with open(path, "w", encoding="utf-8", newline="") as f:
        f.write(new_text)
    line_no = new_text[:new_text.index(new)].count("\n") + 1 if new else text[:text.index(old)].count("\n") + 1
    return ToolRet(True, "已替换 %s 第 %d 行附近 (%d 字符 → %d 字符, 旧文件已备份 .bak)"
                   % (orig, line_no, len(old), len(new)))


WRITE = {
    "name": "write",
    "description": ("把整份内容写入文件(utf-8, 覆盖式). 覆盖已有文件前自动备份为 <path>.bak. "
                    "适合新建文件或整文件重写; 局部修改请用 edit(精确替换, 更省 token). "
                    "相对路径相对当前工作目录."),
    "input_schema": {
        "type": "object",
        "properties": {
            "path": {"type": "string", "description": "目标文件路径"},
            "content": {"type": "string", "description": "完整文件内容"},
        },
        "required": ["path", "content"],
    },
    "risk": "write",
    "run": run_write,
}

EDIT = {
    "name": "edit",
    "description": ("在文件里做一处精确文本替换: old_string 必须与原文完全一致(含缩进/空白)且全文件唯一, "
                    "命中 0 处或多处都会报错并说明. 改前自动备份 .bak. "
                    "改代码片段/配置行用它, 别整文件重写."),
    "input_schema": {
        "type": "object",
        "properties": {
            "path": {"type": "string", "description": "目标文件路径"},
            "old_string": {"type": "string", "description": "要被替换的原文(精确匹配, 须唯一)"},
            "new_string": {"type": "string", "description": "替换成的文本(空串=删除)"},
        },
        "required": ["path", "old_string", "new_string"],
    },
    "risk": "write",
    "run": run_edit,
}


# ------ Tool: grep / glob ------
SKIP_DIRS = {"run", "__pycache__", ".git", "node_modules", ".venv", "dist"}
SKIP_SUFFIX = (".exe", ".dll", ".png", ".jpg", ".zip", ".pyc", ".pdf", ".xlsx")


def _iter_files(root, glob_filter=None):
    """遍历 root 下文本文件(跳过 SKIP_DIRS/二进制后缀/大文件), 或 root 本身是文件时就它一个."""
    if os.path.isfile(root):
        yield root
        return
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS]
        for fn in sorted(filenames):
            if fn.endswith(SKIP_SUFFIX):
                continue
            if glob_filter and not fnmatch.fnmatch(fn, glob_filter):
                continue
            full = os.path.join(dirpath, fn)
            try:
                if os.path.getsize(full) > 4 * 1024 * 1024:
                    continue
            except OSError:
                continue
            yield full


def run_grep(args, ctx):
    pattern = args.get("pattern") or ""
    if not pattern:
        return ToolRet(False, "missing 'pattern' (正则)")
    root = _resolve(ctx, args.get("path") or ".")
    glob_filter = args.get("glob") or None
    ignore_case = bool(args.get("ignore_case", False))
    try:
        max_results = min(int(args.get("max_results", 200)), 1000)
    except (TypeError, ValueError):
        max_results = 200
    try:
        rx = re.compile(pattern, re.IGNORECASE if ignore_case else 0)
    except re.error as ex:
        return ToolRet(False, "正则错误: %s" % ex)
    if not os.path.exists(root):
        return ToolRet(False, "no such path: %s" % root)
    base = os.path.dirname(root) if os.path.isfile(root) else root
    hits, truncated = [], False
    for full in _iter_files(root, glob_filter):
        rel = os.path.relpath(full, base)
        try:
            with open(full, "rb") as f:
                if b"\x00" in f.read(1024):
                    continue  # 二进制
            with open(full, "r", encoding="utf-8", errors="replace") as f:
                for i, line in enumerate(f, 1):
                    if rx.search(line):
                        hits.append("%s:%d:%s" % (rel, i, line.strip()[:200]))
                        if len(hits) >= max_results:
                            truncated = True
                            break
        except OSError:
            continue
        if truncated:
            break
    if not hits:
        return ToolRet(True, "(无匹配: pattern=%s root=%s)" % (pattern, root))
    return ToolRet(True, "\n".join(hits), truncated)


def run_glob(args, ctx):
    pattern = args.get("pattern") or ""
    if not pattern:
        return ToolRet(False, "missing 'pattern' (如 '*.py' 或 '**/*.md')")
    root = _resolve(ctx, args.get("path") or ".")
    if not os.path.isdir(root):
        return ToolRet(False, "no such dir: %s" % root)
    rels = []
    for m in globmod.glob(os.path.join(root, pattern), recursive=True):
        rel = os.path.relpath(m, root)
        parts = rel.split(os.sep)
        if any(p in SKIP_DIRS for p in parts[:-1]):   # 跳过 run/.git 等, 与 grep 同规矩
            continue
        rels.append(rel)
    rels.sort()
    if not rels:
        return ToolRet(True, "(无匹配: %s)" % pattern)
    clipped, truncated = _clip("\n".join(rels), head=500, tail=0, max_chars=32000)
    return ToolRet(True, clipped, truncated or len(rels) > 500)


GREP = {
    "name": "grep",
    "description": ("在目录(或单文件)里按正则搜文本, 返回 文件:行号:内容. 默认搜当前工作目录, "
                    "可用 glob 参数过滤文件名(如 '*.py'), ignore_case 忽略大小写. "
                    "自动跳过 run/__pycache__/.git/二进制/大文件. 最多返回 200 条(可调)."),
    "input_schema": {
        "type": "object",
        "properties": {
            "pattern": {"type": "string", "description": "正则表达式"},
            "path": {"type": "string", "description": "搜索根路径, 默认当前目录"},
            "glob": {"type": "string", "description": "文件名过滤, 如 '*.py'"},
            "ignore_case": {"type": "boolean", "description": "忽略大小写, 默认 false"},
            "max_results": {"type": "integer", "description": "最大条数, 默认 200, 上限 1000"},
        },
        "required": ["pattern"],
    },
    "risk": "read",
    "run": run_grep,
}

GLOB = {
    "name": "glob",
    "description": "按通配符列文件路径, 如 '*.py'(当前层) 或 '**/*.md'(递归). 返回排序后的相对路径列表.",
    "input_schema": {
        "type": "object",
        "properties": {
            "pattern": {"type": "string", "description": "通配符, 支持 ** 递归"},
            "path": {"type": "string", "description": "根目录, 默认当前目录"},
        },
        "required": ["pattern"],
    },
    "risk": "read",
    "run": run_glob,
}


# ------ Tool: todo ------
TODO_STATUS = ("pending", "in_progress", "done")
TODO_MARK = {"pending": "[ ]", "in_progress": "[~]", "done": "[x]"}


def render_todos(items):
    """任务清单的可读形态(工具回喂与 TUI 渲染共用同一份, 口径永不漂移)."""
    return "\n".join("%d. %s %s" % (i + 1, TODO_MARK.get(x["status"], "[?]"), x["content"])
                     for i, x in enumerate(items))


def run_todo(args, ctx):
    """全量写式任务清单(对齐 Claude Code 的 TodoWrite): 每次提交完整列表, 不做增量."""
    items = args.get("items")
    if not isinstance(items, list) or not items:
        return ToolRet(False, "missing 'items' (非空数组, 每项 {content, status})")
    if len(items) > 50:
        return ToolRet(False, "items 最多 50 条, 拆分任务或合并条目")
    clean = []
    for i, it in enumerate(items):
        if not isinstance(it, dict):
            return ToolRet(False, "items[%d] 不是对象" % i)
        content = it.get("content")
        if not isinstance(content, str) or not content.strip():
            return ToolRet(False, "items[%d].content 缺失或为空" % i)
        status = it.get("status", "pending")
        if status not in TODO_STATUS:
            return ToolRet(False, "items[%d].status=%r 非法, 只许 %s"
                           % (i, status, "/".join(TODO_STATUS)))
        clean.append({"content": content.strip()[:200], "status": status})
    ctx.todos = clean
    if ctx.bus is not None:
        ctx.bus.emit("todo_update", items=clean)   # TUI/实验采集器可订阅
    if ctx.session is not None:
        try:
            ctx.session.append("todo", clean)      # M7 断电续传: 全量写式落 transcript
        except Exception:
            pass
    return ToolRet(True, "任务清单已更新(%d 条):\n%s" % (len(clean), render_todos(clean)))


TODO = {
    "name": "todo",
    "description": ("维护本次会话的任务清单: 每次提交完整列表(全量覆盖, 非增量). "
                    "多步任务开工前先列清单, 每完成一步把对应条目 status 改 done 并回传全表, "
                    "让用户随时可见进度. 状态只许 pending/in_progress/done."),
    "input_schema": {
        "type": "object",
        "properties": {
            "items": {
                "type": "array",
                "description": "完整任务列表, 每项 {content: 任务描述, status: pending|in_progress|done}",
                "items": {
                    "type": "object",
                    "properties": {
                        "content": {"type": "string"},
                        "status": {"type": "string", "enum": ["pending", "in_progress", "done"]},
                    },
                    "required": ["content"],
                },
            },
        },
        "required": ["items"],
    },
    "risk": "read",   # 纯会话内状态, 不碰文件系统, 无需确认
    "run": run_todo,
}


# ------ Tool: memory(M9 记忆卡) ------
def run_memory(args, ctx):
    """跨会话共享记忆卡: list=列卡名+摘要, read=读一张(发 memory_read 事件,
    UI 据此把该卡标成已读; trace 记账 = 记忆消费行为可回放). 只读, 免权限门."""
    import memory as memory_mod
    action = args.get("action", "list")
    if action == "list":
        cards = memory_mod.list_cards()          # 两区合并, 每张带 zone 标
        if not cards:
            return ToolRet(True, "记忆库是空的(没有记忆卡).")
        lines = ["共 %d 张记忆卡(新→旧):" % len(cards)]
        for c in cards:
            mark = "〔遗忘区·周末清理〕" if c.get("zone") == "forget" else ""
            lines.append("- %s%s (%s · %dB): %s"
                         % (c["title"], mark, memory_mod.fmt_mtime(c["mtime"]),
                            c["size"], c["head"][:50]))
        return ToolRet(True, "\n".join(lines))
    if action == "read":
        title = (args.get("title") or "").strip()
        text = memory_mod.read_card(title)
        if not text:
            return ToolRet(False, "没有这张记忆卡: %r (先 action=list 看清单; "
                                  "卡在 ~/.agent-term/memory/, 由用户在聊天窗左侧新建)"
                           % title)
        if ctx.bus is not None:
            ctx.bus.emit("memory_read", title=title)
        return ToolRet(True, "【记忆卡·%s】\n%s" % (title, text))
    return ToolRet(False, "action 只许 list/read, 收到 %r" % action)


MEMORY = {
    "name": "memory",
    "description": ("跨会话共享记忆卡: 存放持久事实/用户偏好/项目背景, 所有会话共用. "
                    "涉及历史背景、既有约定或拿不准的偏好时, 先 action=list 看有哪些卡, "
                    "再 action=read 读相关的卡; 记忆卡优先于你的猜测. 卡分留档区/遗忘区, "
                    "两区都可读 —— 遗忘区的卡每逢周末自动清理, 长期事实以留档区为准. "
                    "写入/更新用 memory_write 工具."),
    "input_schema": {
        "type": "object",
        "properties": {
            "action": {"type": "string", "enum": ["list", "read"],
                       "description": "list=列全部卡片(卡名+时间+摘要); read=读指定一张"},
            "title": {"type": "string", "description": "卡名(action=read 时必填, 见 list 结果)"},
        },
        "required": ["action"],
    },
    "risk": "read",
    "run": run_memory,
}


# ------ Tool: memory_write(M9: agent 自己存卡) ------
def run_memory_write(args, ctx):
    """把值得跨会话保留的信息存成记忆卡(新建/同名覆写留 .bak). 发 memory_write
    事件 → 各窗卡列热刷. 写类: 过权限门, 用户可'本会话总允许'."""
    import memory as memory_mod
    title = (args.get("title") or "").strip()
    content = (args.get("content") or "").strip()
    if not title:
        return ToolRet(False, "missing 'title' (卡名, 短而准)")
    if not content:
        return ToolRet(False, "missing 'content' (卡内容)")
    existed = memory_mod.card_exists(title)
    t = memory_mod.write_card(title, content)
    if not t:
        return ToolRet(False, "卡名清洗后为空(去掉 \\ / : * ? \" < > | 与换行再试)")
    if ctx.bus is not None:
        ctx.bus.emit("memory_write", title=t, overwritten=existed)
    note = "同名覆写, 旧版已留 .bak" if existed else "新建"
    return ToolRet(True, "记忆卡已保存(%s): %s\n所有会话可用 memory 工具读取, "
                         "用户在各聊天窗左侧可见这张卡。" % (note, t))


MEMORY_WRITE = {
    "name": "memory_write",
    "description": ("把值得跨会话保留的信息存成记忆卡(所有会话/用户可见): 用户偏好与"
                    "长期指示 / 项目背景与关键决定 / 工具核实过的稳定事实. "
                    "卡名短而准(同名=覆写更新, 旧版自动留底); 只存对未来会话真正有用的"
                    "事实, 不存临时上下文和一次性的任务细节."),
    "input_schema": {
        "type": "object",
        "properties": {
            "title": {"type": "string", "description": "卡名(唯一; 同名覆写)"},
            "content": {"type": "string", "description": "卡内容: 给未来会话读的事实, 直接可读的文本"},
        },
        "required": ["title", "content"],
    },
    "risk": "write",
    "run": run_memory_write,
}


# ------ Register ------
BUILTIN = [BASH, READ, WRITE, EDIT, GREP, GLOB, TODO, MEMORY, MEMORY_WRITE]


def build_registry(tools=None):
    reg = ToolRegistry()
    for t in (tools if tools is not None else BUILTIN):
        reg.register(t)
    return reg
